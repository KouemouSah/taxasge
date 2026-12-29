"""
No blocking SMTP send or bcrypt call directly inside an ``async def``.

A synchronous smtplib send (up to 10 s) or bcrypt hash (~250 ms) run on the
event loop freezes every request of the worker. Async code must go through
email_dispatch.deliver / PasswordService. The scan walks every async function
body under app/ (nested sync functions and lambdas excluded: they run
elsewhere) and reports direct calls.
"""

import ast
import inspect
from pathlib import Path

import pytest

from app.modules.communications.services.email_service import EmailService

APP = Path(__file__).resolve().parents[2] / "app"

# Public synchronous send methods of EmailService (computed, so a new one is
# covered automatically).
SYNC_EMAIL_METHODS = {
    name for name, fn in inspect.getmembers(EmailService, inspect.isfunction)
    if name.startswith("send") and not inspect.iscoroutinefunction(fn)
} | {"_send_legacy_template"}

BCRYPT_CALLS = {"hashpw", "checkpw", "gensalt"}


def _direct_calls(fn: ast.AsyncFunctionDef):
    """Call nodes executed by ``fn`` itself (not by nested defs/lambdas),
    excluding calls that are awaited (those are coroutines)."""
    awaited = set()
    stack = list(fn.body)
    calls = []
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            awaited.add(id(node.value))
        if isinstance(node, ast.Call):
            calls.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return [c for c in calls if id(c) not in awaited]


def _violations():
    found = []
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            for call in _direct_calls(fn):
                f = call.func
                if not isinstance(f, ast.Attribute):
                    continue
                rel = path.relative_to(APP.parent).as_posix()
                if f.attr in SYNC_EMAIL_METHODS:
                    found.append(f"{rel}:{call.lineno} {fn.name} -> .{f.attr}() (use email_dispatch.deliver)")
                if f.attr in BCRYPT_CALLS and isinstance(f.value, ast.Name) and f.value.id == "bcrypt":
                    found.append(f"{rel}:{call.lineno} {fn.name} -> bcrypt.{f.attr}() (use PasswordService)")
    return found


def test_sync_email_method_set_is_not_empty():
    assert {"send_email", "send_verification_code", "send_password_reset_email"} <= SYNC_EMAIL_METHODS


def test_no_blocking_smtp_or_bcrypt_in_async_functions():
    violations = _violations()
    assert not violations, "Blocking call on the event loop:\n" + "\n".join(sorted(violations))


def test_scanner_detects_a_direct_call(tmp_path, monkeypatch):
    src = (
        "async def f(svc):\n"
        "    svc.send_email('a', 'b', 'c')\n"
        "    await deliver(svc.send_email, 'a')\n"
        "    def inner():\n"
        "        svc.send_email('x')\n"
        "    await svc.send_with_template('x')\n"
    )
    fn = ast.parse(src).body[0]
    names = [c.func.attr for c in _direct_calls(fn) if isinstance(c.func, ast.Attribute)]
    assert names.count("send_email") == 1  # direct call only; deliver arg and nested def ignored
    assert "send_with_template" not in names  # awaited -> coroutine


@pytest.mark.asyncio
async def test_deliver_runs_off_the_loop_thread():
    import threading
    from app.modules.communications.services.email_dispatch import deliver

    loop_thread = threading.get_ident()
    seen = await deliver(lambda a, b=0: (threading.get_ident(), threading.current_thread().name, a + b), 2, b=3)
    assert seen[0] != loop_thread
    assert seen[1].startswith("smtp")
    assert seen[2] == 5
