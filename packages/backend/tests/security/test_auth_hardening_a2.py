"""
Phase A2 (availability and logs) regression tests.

- response floor: "forgot password" / "verification code" answer at the same
  time whether the address has an account or not;
- per-IP limits on those endpoints, on top of the per-address limits;
- the domain check no longer blocks the loop nor changes the process-wide
  socket timeout;
- bcrypt runs on its own bounded pool;
- RBACListener reconnects (termination, failed probe, failed first connect)
  and drops every permission cache after a reconnection;
- logs: no variable values in tracebacks, e-mails and phones masked;
  Sentry sends no frame locals (tests/security/test_sentry_init.py).
"""

import asyncio
import importlib
import inspect
import io
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

auth_routes = importlib.import_module("app.modules.auth.api.auth_routes")


# ----------------------------------------------------------- response floor
@pytest.mark.asyncio
async def test_response_floor_pads_fast_and_failing_calls_alike():
    from app.core.response_floor import response_floor

    @response_floor(0.3)
    async def fast(x):
        return x * 2

    @response_floor(0.3)
    async def failing():
        raise ValueError("boom")

    t0 = time.monotonic()
    assert await fast(21) == 42
    assert time.monotonic() - t0 >= 0.29
    t0 = time.monotonic()
    with pytest.raises(ValueError):
        await failing()
    assert time.monotonic() - t0 >= 0.29


@pytest.mark.asyncio
async def test_response_floor_adds_nothing_to_slow_calls():
    from app.core.response_floor import response_floor

    @response_floor(0.1)
    async def slow():
        await asyncio.sleep(0.3)

    t0 = time.monotonic()
    await slow()
    assert time.monotonic() - t0 < 0.38


@pytest.mark.parametrize("name", ["request_password_reset", "request_verification_code"])
def test_account_disclosure_endpoints_are_floored_and_keep_their_signature(name):
    from fastapi.dependencies.utils import get_dependant
    from app.core.response_floor import ACCOUNT_DISCLOSURE_FLOOR_SECONDS

    endpoint = getattr(auth_routes, name)
    assert inspect.getclosurevars(endpoint).nonlocals["seconds"] == ACCOUNT_DISCLOSURE_FLOOR_SECONDS
    dependant = get_dependant(path="/x", call=endpoint)
    assert [p.name for p in dependant.body_params] == ["request"]
    assert dependant.request_param_name == "req"
    route_endpoints = {r.endpoint for r in auth_routes.router.routes if hasattr(r, "endpoint")}
    assert endpoint in route_endpoints  # the router serves the floored wrapper


@pytest.mark.asyncio
async def test_reset_request_takes_as_long_for_an_unknown_address(monkeypatch):
    from app.core.response_floor import ACCOUNT_DISCLOSURE_FLOOR_SECONDS

    async def reset(email):
        if email.startswith("known"):
            await asyncio.sleep(0.4)  # token write + SMTP
            return True
        return False  # unknown address: nothing to do

    monkeypatch.setattr(auth_routes, "check_rate_limit", AsyncMock(return_value=(True, 2)))
    monkeypatch.setattr(auth_routes, "get_auth_service", lambda: SimpleNamespace(request_password_reset=reset))
    req = SimpleNamespace(headers={}, client=None)

    async def timed(email):
        t0 = time.monotonic()
        await auth_routes.request_password_reset(auth_routes.PasswordResetRequestRequest(email=email), req)
        return time.monotonic() - t0

    known, unknown = await asyncio.gather(timed("known@facil-test.org"), timed("nobody@facil-test.org"))
    assert known >= ACCOUNT_DISCLOSURE_FLOOR_SECONDS - 0.01
    assert unknown >= ACCOUNT_DISCLOSURE_FLOOR_SECONDS - 0.01
    assert abs(known - unknown) < 0.15


# ------------------------------------------------------------ per-IP limits
def _limiter(denied_endpoint):
    calls = []

    async def check(identifier, endpoint, max_requests, window_seconds):
        calls.append((endpoint, identifier))
        return (endpoint != denied_endpoint, 0)

    return check, calls


@pytest.mark.asyncio
async def test_reset_request_is_also_limited_per_ip(monkeypatch):
    check, calls = _limiter("/auth/password-reset-request:ip")
    reset = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, "check_rate_limit", check)
    monkeypatch.setattr(auth_routes, "get_auth_service", lambda: SimpleNamespace(request_password_reset=reset))
    monkeypatch.setattr(auth_routes, "get_client_ip", lambda req: "198.51.100.7")
    monkeypatch.setattr("app.core.response_floor.asyncio.sleep", AsyncMock())

    resp = await auth_routes.request_password_reset(
        auth_routes.PasswordResetRequestRequest(email="ana@facil-test.org"), SimpleNamespace())
    assert "receive a password reset link" in resp.message  # same answer
    reset.assert_not_awaited()
    assert ("/auth/password-reset-request:ip", "198.51.100.7") in calls


@pytest.mark.asyncio
async def test_verification_code_request_is_also_limited_per_ip(monkeypatch):
    from app.utils import email_validator as validator_mod

    check, calls = _limiter("/auth/request-verification-code:ip")
    validate = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(auth_routes, "check_rate_limit", check)
    monkeypatch.setattr(auth_routes, "get_client_ip", lambda req: "198.51.100.7")
    monkeypatch.setattr(validator_mod.EmailValidator, "validate_email", validate)
    monkeypatch.setattr("app.core.response_floor.asyncio.sleep", AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await auth_routes.request_verification_code(
            auth_routes.RequestVerificationRequest(email="ana@facil-test.org"), SimpleNamespace())
    assert exc.value.status_code == 429
    validate.assert_not_awaited()
    assert ("/auth/request-verification-code:ip", "198.51.100.7") in calls


# --------------------------------------------------------- domain DNS check
@pytest.mark.asyncio
async def test_domain_check_uses_the_loop_resolver_and_keeps_the_socket_default(monkeypatch):
    from app.utils.email_validator import EmailValidator

    loop = asyncio.get_running_loop()
    before = socket.getdefaulttimeout()

    async def unknown(host, port):
        raise socket.gaierror("nodename nor servname provided")

    monkeypatch.setattr(loop, "getaddrinfo", unknown)
    ok, msg = await EmailValidator.validate_email("a@no-such-domain.facil-test.org")
    assert not ok and "does not exist" in msg

    async def slow(host, port):
        await asyncio.sleep(10)

    monkeypatch.setattr("app.utils.email_validator.DNS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(loop, "getaddrinfo", slow)
    assert await EmailValidator.validate_email("a@slow.facil-test.org") == (True, "")  # fail open
    assert await EmailValidator.validate_email("not-an-email") == (False, "Invalid email format")
    assert socket.getdefaulttimeout() == before


# ------------------------------------------------------------- bcrypt pool
@pytest.mark.asyncio
async def test_bcrypt_runs_on_its_dedicated_pool(monkeypatch):
    from app.modules.auth.services import password_service as ps

    seen = []
    real = ps.PasswordService._verify_password_sync

    def spy(self, password, hashed):
        seen.append(threading.current_thread().name)
        return real(self, password, hashed)

    monkeypatch.setattr(ps.PasswordService, "_verify_password_sync", spy)
    svc = ps.PasswordService(rounds=4)
    hashed = await svc.hash_password("Correct-horse-9")
    assert await svc.verify_password("Correct-horse-9", hashed)
    assert seen and seen[0].startswith("bcrypt")
    assert 2 <= ps._bcrypt_executor._max_workers <= 4


# ------------------------------------------------------------ RBAC listener
class _Conn:
    def __init__(self, probe_fails=False):
        self.closed = False
        self.probe_fails = probe_fails
        self.listening = False
        self.term = []

    def is_closed(self):
        return self.closed

    async def add_listener(self, channel, cb):
        self.listening = True

    async def remove_listener(self, channel, cb):
        self.listening = False

    def add_termination_listener(self, cb):
        self.term.append(cb)

    def remove_termination_listener(self, cb):
        self.term.remove(cb)

    async def fetchval(self, query):
        if self.probe_fails:
            raise ConnectionResetError("peer gone")
        return 1

    def terminate(self):
        self.closed = True

    def drop(self):  # server side close
        self.closed = True
        for cb in list(self.term):
            cb(self)


class _Pool:
    def __init__(self, *items):
        self.items = list(items)
        self.acquired = 0
        self.released = []

    async def acquire(self):
        self.acquired += 1
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def release(self, conn):
        self.released.append(conn)


async def _until(predicate, timeout=3.0):
    t0 = time.monotonic()
    while not predicate():
        if time.monotonic() - t0 > timeout:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


@pytest.fixture
def listener_mod(monkeypatch):
    mod = importlib.import_module("app.core.rbac_listener")
    invalidate = AsyncMock()
    monkeypatch.setattr(mod, "invalidate_all_permissions_cache", invalidate)
    return mod, invalidate


@pytest.mark.asyncio
async def test_listener_reconnects_after_termination_and_drops_caches(listener_mod):
    mod, invalidate = listener_mod
    first, second = _Conn(), _Conn()
    pool = _Pool(first, second)
    listener = mod.RBACListener()
    await listener.start(pool)
    assert listener.connected and first.listening
    invalidate.assert_not_awaited()  # fresh start: nothing missed
    await asyncio.sleep(0.05)  # supervisor now waiting (probe every 30 s)

    first.drop()  # only the termination callback can wake it this soon
    await _until(lambda: pool.acquired == 2 and listener.connected)
    assert second.listening and first in pool.released
    await _until(lambda: invalidate.await_count == 1)
    await listener.stop()
    assert second in pool.released and not listener.connected


@pytest.mark.asyncio
async def test_listener_reconnects_when_the_probe_fails(listener_mod, monkeypatch):
    mod, invalidate = listener_mod
    monkeypatch.setattr(mod, "WATCHDOG_INTERVAL_SECONDS", 0.05)
    first, second = _Conn(probe_fails=True), _Conn()
    pool = _Pool(first, second)
    listener = mod.RBACListener()
    await listener.start(pool)
    await _until(lambda: pool.acquired == 2 and listener.connected)
    await _until(lambda: invalidate.await_count == 1)
    await listener.stop()


@pytest.mark.asyncio
async def test_listener_keeps_retrying_when_the_first_connect_fails(listener_mod):
    mod, invalidate = listener_mod
    conn = _Conn()
    pool = _Pool(OSError("database starting"), OSError("still starting"), conn)
    listener = mod.RBACListener()
    await listener.start(pool)
    assert not listener.connected
    await _until(lambda: listener.connected, timeout=4.0)  # retried after a 1 s backoff
    assert pool.acquired == 3
    await _until(lambda: invalidate.await_count == 1)
    await listener.stop()


# -------------------------------------------------------------------- logs
def test_masking_covers_emails_and_phones():
    from app.core.log_safety import mask_personal_data

    out = mask_personal_data(
        "invite jose.obiang@gmail.com phone +240 222 123 456 alt 240555123456 amount 1500000 id 42")
    assert "jose.obiang" not in out and "j***@g***.com" in out
    assert "222 123 456" not in out and "555123456" not in out
    assert "+240" in out and "1500000" in out and "id 42" in out


def test_tracebacks_carry_no_variable_values_and_masked_messages():
    from loguru import logger
    from app.core.log_safety import configure_logging

    buf = io.StringIO()
    configure_logging("DEBUG", stream=buf)
    # Values built at run time: the traceback shows source lines, so only a
    # rendered variable value could put them in the output.
    secret = "".join(["S3", "cret", "-old"])
    address = "ana.mbasogo" + "@facil-test.org"
    try:
        def login(email, password):
            new_password = password.replace("old", "new")  # noqa: F841
            raise ValueError(f"duplicate key (email)=({email})")

        try:
            login(address, secret)
        except ValueError:
            logger.exception(f"login failed for {address}")
    finally:
        configure_logging("INFO")
    text = buf.getvalue()
    assert "Traceback" in text and "ValueError" in text
    assert "S3cret" not in text and "S3" + "cret" not in text
    assert "ana.mbasogo" not in text and "a***@f***.org" in text


def test_dead_logger_module_with_diagnose_is_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.utils.logger")


def test_main_installs_the_masked_handler_at_import():
    import ast
    from pathlib import Path

    main = Path(__file__).resolve().parents[2] / "app" / "main.py"
    tree = ast.parse(main.read_text(encoding="utf-8"))
    top_level_calls = [
        n.value.func.id for n in tree.body
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
    ]
    assert "configure_logging" in top_level_calls



# ------------------------------------------------- review follow-ups (A2)
@pytest.mark.asyncio
async def test_finish_within_answers_at_the_deadline_and_lets_slow_work_finish():
    from app.core import response_floor as rf

    done = asyncio.Event()

    async def slow_send():
        await asyncio.sleep(0.5)
        done.set()

    @rf.response_floor(0.1)
    async def endpoint():
        await rf.finish_within(slow_send())

    t0 = time.monotonic()
    await endpoint()
    assert time.monotonic() - t0 < 0.3  # did not wait for the slow relay
    assert len(rf._overrunning) == 1  # kept alive past the request
    await asyncio.wait_for(done.wait(), 2)
    await asyncio.sleep(0)
    assert not rf._overrunning


@pytest.mark.asyncio
async def test_the_work_and_the_floor_share_one_deadline():
    from app.core.response_floor import finish_within, response_floor

    @response_floor(0.3)
    async def endpoint():
        await asyncio.sleep(0.2)  # pre-work (rate limits, DNS) before the account work
        await finish_within(asyncio.sleep(1))

    t0 = time.monotonic()
    await endpoint()
    assert time.monotonic() - t0 < 0.4  # 0.3 floor, not 0.2 + 0.3


@pytest.mark.asyncio
async def test_finish_within_never_raises_and_needs_a_floor():
    from app.core.response_floor import finish_within, response_floor

    async def broken():
        raise RuntimeError("smtp down")

    @response_floor(0.05)
    async def endpoint():
        await finish_within(broken())  # logged, not raised

    await endpoint()
    coro = broken()
    with pytest.raises(RuntimeError, match="outside a @response_floor"):
        await finish_within(coro)
    coro.close()


@pytest.mark.asyncio
async def test_new_address_with_failing_smtp_gets_the_same_answer_and_no_stale_code(monkeypatch):
    from app.modules.communications.services import email_service as email_mod
    from app.repositories import pending_registration_repository as legacy_pending
    from app.repositories import user_repository as legacy_user_repo
    from app.utils import email_validator as validator_mod

    monkeypatch.setattr(auth_routes, "check_rate_limit", AsyncMock(return_value=(True, 2)))
    monkeypatch.setattr(validator_mod.EmailValidator, "validate_email", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(legacy_user_repo.UserRepository, "find_by_email", AsyncMock(return_value=None))
    create = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(legacy_pending.PendingRegistrationRepository, "create", create)
    monkeypatch.setattr(legacy_pending.PendingRegistrationRepository, "delete_unsent_code", delete)
    monkeypatch.setattr(email_mod.EmailService, "send_verification_code", lambda self, **kw: False)
    monkeypatch.setattr("app.core.response_floor.asyncio.sleep", AsyncMock())

    resp = await auth_routes.request_verification_code(
        auth_routes.RequestVerificationRequest(email="new@facil-test.org"), SimpleNamespace(headers={}, client=None))
    assert resp.expires_in == 900  # was a 500 for new addresses only
    create.assert_awaited_once()
    code = create.await_args.args[1]
    delete.assert_awaited_once_with("new@facil-test.org", code)  # only this request's code


@pytest.mark.asyncio
@pytest.mark.parametrize("route,ip_endpoint", [
    ("request_password_reset", "/auth/password-reset-request:ip"),
    ("request_verification_code", "/auth/request-verification-code:ip"),
])
async def test_ip_limit_is_checked_before_the_address_quota(monkeypatch, route, ip_endpoint):
    check, calls = _limiter(ip_endpoint)
    monkeypatch.setattr(auth_routes, "check_rate_limit", check)
    monkeypatch.setattr(auth_routes, "get_client_ip", lambda req: "198.51.100.7")
    monkeypatch.setattr("app.core.response_floor.asyncio.sleep", AsyncMock())
    body = (auth_routes.PasswordResetRequestRequest if route == "request_password_reset"
            else auth_routes.RequestVerificationRequest)(email="victim@facil-test.org")
    try:
        await getattr(auth_routes, route)(body, SimpleNamespace())
    except HTTPException:
        pass
    assert [c[0] for c in calls] == [ip_endpoint]  # the victim's counter is untouched


def test_email_masking_is_linear_on_hostile_input():
    from app.core.log_safety import mask_personal_data

    t0 = time.perf_counter()
    mask_personal_data("a" * 200_000)
    mask_personal_data(("x@" + "b" * 300 + " ") * 600)
    assert time.perf_counter() - t0 < 0.5  # the unbounded form took 1.1 s on 40 KB
    assert mask_personal_data("contact: jose.obiang@gmail.com.") == "contact: j***@g***.com."
    long_local = "x" * 100 + "@gmail.com"  # over the RFC size: still masked whole
    assert mask_personal_data(f"to {long_local}") == "to x***@g***.com"


def test_oversized_records_are_truncated_before_masking():
    from loguru import logger
    from app.core.log_safety import MAX_RECORD_CHARS, configure_logging

    buf = io.StringIO()
    configure_logging("INFO", stream=buf)
    try:
        logger.info("payload " + "z" * (MAX_RECORD_CHARS * 2))
    finally:
        configure_logging("INFO")
    out = buf.getvalue()
    assert len(out) < MAX_RECORD_CHARS + 200 and "[truncated" in out
