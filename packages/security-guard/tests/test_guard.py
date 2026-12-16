"""Budget kill switch: parsing, decision, Service Usage calls, HTTP layer."""
import base64
import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import guard  # noqa: E402
import main  # noqa: E402


def envelope(cost=25.0, amount=20.0, start="2026-12-01T08:00:00Z", **extra) -> bytes:
    payload = {"budgetDisplayName": "taxasge-dev garde-fou", "costAmount": cost,
               "budgetAmount": amount, "costIntervalStart": start, "currencyCode": "USD", **extra}
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    return json.dumps({"message": {"data": data, "messageId": "1"}, "subscription": "s"}).encode()


class FakeHttp:
    """Records calls; answers metadata token, service state and disable."""

    def __init__(self, state="ENABLED", disable_status=200, get_status=200, token_status=200):
        self.state, self.disable_status = state, disable_status
        self.get_status, self.token_status = get_status, token_status
        self.calls = []

    def __call__(self, method, url, data, headers):
        self.calls.append((method, url, data, headers))
        if url == guard.METADATA_TOKEN_URL:
            assert headers == {"Metadata-Flavor": "Google"}
            return self.token_status, json.dumps({"access_token": "tok"}).encode()
        assert headers["Authorization"] == "Bearer tok"
        if method == "GET":
            return self.get_status, json.dumps({"state": self.state}).encode()
        assert url.endswith("/services/aiplatform.googleapis.com:disable")
        body = json.loads(data)
        assert body == {"disableDependentServices": False, "checkIfServiceHasUsage": "SKIP"}
        return self.disable_status, b"{}"


def run(body, http=None, exempt=frozenset()):
    usage = guard.ServiceUsage("taxasge-dev", http or FakeHttp())
    return guard.handle_budget(body, "taxasge-dev", exempt, usage)


# --- parsing -----------------------------------------------------------------

def test_parse_valid_envelope():
    n = guard.parse_push_envelope(envelope(cost=12.5))
    assert (n.cost, n.budget, n.period, n.currency) == (12.5, 20.0, "2026-12", "USD")


@pytest.mark.parametrize("body", [
    b"", b"not json", b"{}", json.dumps({"message": {}}).encode(),
    json.dumps({"message": {"data": "!!!"}}).encode(),
    json.dumps({"message": {"data": base64.b64encode(b'{"costAmount": 1}').decode()}}).encode(),
])
def test_parse_rejects_malformed(body):
    with pytest.raises(ValueError):
        guard.parse_push_envelope(body)


# --- decision ----------------------------------------------------------------

@pytest.mark.parametrize("cost,expected", [(0.0, False), (19.99, False), (20.0, True), (113.27, True)])
def test_threshold_is_inclusive(cost, expected):
    assert guard.should_cut(guard.parse_push_envelope(envelope(cost=cost)), frozenset()) is expected


def test_zero_budget_always_cuts():
    assert guard.should_cut(guard.parse_push_envelope(envelope(cost=0.01, amount=0)), frozenset())


def test_exempt_period_never_cuts():
    n = guard.parse_push_envelope(envelope(cost=500))
    assert not guard.should_cut(n, frozenset({"2026-12"}))
    assert guard.should_cut(guard.parse_push_envelope(envelope(cost=500, start="2027-01-01T08:00:00Z")),
                            frozenset({"2026-12"}))


# --- action ------------------------------------------------------------------

def test_below_threshold_makes_no_api_call():
    http = FakeHttp()
    assert run(envelope(cost=5), http)["action"] == "below-threshold"
    assert http.calls == []


def test_over_budget_disables_vertex():
    http = FakeHttp()
    assert run(envelope(cost=25), http)["action"] == "vertex-disabled"
    assert [c[0] for c in http.calls] == ["GET", "GET", "POST"]


def test_already_disabled_is_idempotent():
    http = FakeHttp(state="DISABLED")
    assert run(envelope(cost=25), http)["action"] == "vertex-already-disabled"
    assert all(c[0] == "GET" for c in http.calls)


def test_exempt_period_reports_without_calling():
    http = FakeHttp()
    assert run(envelope(cost=25), http, frozenset({"2026-12"}))["action"] == "exempt-period"
    assert http.calls == []


@pytest.mark.parametrize("fake", [
    FakeHttp(disable_status=403), FakeHttp(get_status=500), FakeHttp(token_status=404),
])
def test_api_failure_raises_guard_error(fake):
    with pytest.raises(guard.GuardError):
        run(envelope(cost=25), fake)


# --- HTTP layer --------------------------------------------------------------

@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "taxasge-dev")
    monkeypatch.setenv("GUARD_EXEMPT_PERIODS", "")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), main.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield httpd.server_address[1]
    httpd.shutdown()


def post(port, path, body):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", path, body=body, headers={"Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_http_malformed_is_acked_not_retried(server, capsys):
    # 4xx would make Pub/Sub redeliver the poison message for 24 h.
    assert post(server, "/budget", b"garbage")[0] == 204
    assert "budget_message_rejected" in capsys.readouterr().out


def test_http_ack_codes_are_pubsub_acks():
    assert main.POISON_ACK in {102, 200, 201, 202, 204}


def test_http_unknown_path_is_404(server):
    assert post(server, "/other", envelope())[0] == 404


def test_http_below_threshold_200(server):
    status, body = post(server, "/budget", envelope(cost=1))
    assert status == 200 and body["action"] == "below-threshold"


def test_http_action_failure_is_500_for_retry(server, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise guard.GuardError("disable failed")
    monkeypatch.setattr(main, "handle_budget", boom)
    assert post(server, "/budget", envelope(cost=25))[0] == 500
    assert "VERTEX_KILL_SWITCH_FAILED" in capsys.readouterr().out


def test_http_trip_logs_critical(server, monkeypatch, capsys):
    monkeypatch.setattr(main, "handle_budget",
                        lambda *a, **k: {"action": "vertex-disabled", "cost": 25.0})
    assert post(server, "/budget", envelope(cost=25))[0] == 200
    line = json.loads([ln for ln in capsys.readouterr().out.splitlines() if "TRIPPED" in ln][0])
    assert line["severity"] == "CRITICAL" and line["event"] == "VERTEX_KILL_SWITCH_TRIPPED"


def test_exempt_periods_env_parsing(monkeypatch):
    monkeypatch.setenv("GUARD_EXEMPT_PERIODS", " 2026-12 , ,2027-01")
    assert main._exempt_periods() == frozenset({"2026-12", "2027-01"})
    monkeypatch.delenv("GUARD_EXEMPT_PERIODS")
    assert main._exempt_periods() == frozenset()


def test_dockerfile_installs_nothing_and_runs_unprivileged():
    lines = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8").splitlines()
    df = "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))
    assert "pip" not in df
    assert "USER 10001" in df
    assert "@sha256:" in df


def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path)
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_health_path_is_reachable_on_cloud_run(server):
    # Cloud Run's front end swallows paths ending in "z" (/healthz -> 404 from Google).
    assert not main.HEALTH_PATH.endswith("z")
    assert get(server, main.HEALTH_PATH) == (200, {"ok": True})
    assert get(server, "/healthz")[0] == 404


def test_deploy_workflow_probes_the_real_health_path():
    wf = (Path(__file__).resolve().parents[3] / ".github/workflows/deploy-security-guard.yml").read_text()
    assert f'"$URL{main.HEALTH_PATH}"' in wf
    assert "healthz" not in wf


# --- fail-closed: errors while ACTING are never acknowledged as poison --------

class BrokenStateHttp(FakeHttp):
    """Service Usage answers 200 with a non-JSON body (JSONDecodeError is a ValueError)."""

    def __call__(self, method, url, data, headers):
        if method == "GET" and url != guard.METADATA_TOKEN_URL:
            return 200, b"<html>not json</html>"
        return super().__call__(method, url, data, headers)


class NetworkDownHttp(FakeHttp):
    def __call__(self, method, url, data, headers):
        raise OSError("connection reset")


@pytest.mark.parametrize("http_cls", [BrokenStateHttp, NetworkDownHttp])
def test_action_errors_become_guard_error_not_poison(http_cls):
    with pytest.raises(guard.GuardError) as exc:
        run(envelope(cost=25), http_cls())
    assert not isinstance(exc.value, ValueError)


def test_only_parse_errors_are_poison():
    with pytest.raises(guard.PoisonMessage):
        run(b"garbage")


def test_http_action_value_error_is_500_not_acked(server, monkeypatch, capsys):
    monkeypatch.setattr(guard, "ServiceUsage", lambda project: guard.ServiceUsage(project, BrokenStateHttp()))
    assert post(server, "/budget", envelope(cost=25))[0] == 500
    assert "VERTEX_KILL_SWITCH_FAILED" in capsys.readouterr().out
