"""
Architecture guard-rails (static, AST-based): fail CI if a regression reintroduces
an unprotected debug route, an anonymous translation write route, or a
service-account JSON key code path. Static so it runs without DB/network.
"""

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "app"
ROUTE_DECORATORS = {"get", "post", "put", "patch", "delete"}


def _route_functions(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr in ROUTE_DECORATORS
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
            ):
                yield node, dec, dec.func.attr, dec.args[0].value


def _uses(node, dec, name: str) -> bool:
    src = ast.unparse(dec) + "\n" + ast.unparse(node.args)
    return name in src


def _permissions(node) -> set:
    """Permission names passed to permission_required(...) in the signature defaults."""
    found = set()
    for sub in ast.walk(node.args):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id == "permission_required"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
        ):
            found.add(sub.args[0].value)
    return found


def _all_py():
    return list(APP.rglob("*.py"))


def test_every_debug_route_is_guarded():
    offenders = []
    for path in _all_py():
        for node, dec, _method, route in _route_functions(path):
            if "/debug" in str(route) and not _uses(node, dec, "DEBUG_ENDPOINT_DEPENDENCIES"):
                offenders.append(f"{path.relative_to(APP)}::{node.name} {route}")
    assert offenders == [], f"Unguarded debug routes: {offenders}"


@pytest.mark.parametrize(
    "rel",
    [
        "modules/translations/api/translation_routes.py",
        "modules/translations/api/frontend_translation_routes.py",
        "modules/translations/api/entity_translation_routes.py",
    ],
)
def test_translation_write_routes_require_permission(rel):
    offenders = []
    for node, dec, method, route in _route_functions(APP / rel):
        if method in {"post", "put", "patch", "delete"} and not _permissions(node):
            offenders.append(f"{method.upper()} {route} ({node.name})")
    assert offenders == [], f"Write routes without permission: {offenders}"


def test_runtime_holds_no_github_write_token():
    """The stolen `github-pat` secret let the backend commit to the repo. The
    runtime no longer talks to the GitHub API: translations are published by
    the publish-translations.yml job through a pull request."""
    routes = [r for _n, _d, _m, r in _route_functions(APP / "modules/translations/api/frontend_translation_routes.py")]
    assert "/publish-to-github" not in routes
    offenders = [
        str(p.relative_to(APP))
        for p in _all_py()
        if any(t in p.read_text(encoding="utf-8", errors="ignore") for t in ("github-pat", "api.github.com"))
    ]
    assert offenders == [], f"GitHub token / API usage in runtime code: {offenders}"


def test_admin_users_info_route_requires_permission():
    for node, dec, _m, route in _route_functions(APP / "modules/admin/api/user_management_routes.py"):
        if route == "/" and node.name == "get_users_info":
            assert "admin.view_user" in _permissions(node)
            return
    pytest.fail("get_users_info route not found")


FORBIDDEN_KEY_PATTERNS = (
    "FIREBASE_SERVICE_ACCOUNT_TAXASGE",
    "FIREBASE_ADMIN_KEY_",
    "from_service_account_info(",
    "credentials.Certificate(",
    "firebase-admin-key-",
)


def test_no_service_account_json_key_code_paths():
    offenders = []
    for path in _all_py():
        text = path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_KEY_PATTERNS:
            if pattern in text:
                offenders.append(f"{path.relative_to(APP)}: {pattern}")
    assert offenders == [], f"Service-account key code paths found: {offenders}"


WORKFLOWS = Path(__file__).resolve().parents[4] / ".github" / "workflows"


@pytest.mark.parametrize("name", ["ci.yml", "deploy-backend-staging.yml", "deploy-frontend-staging.yml"])
def test_workflows_inject_no_unused_or_key_material(name):
    """No SA JSON keys, no Supabase API keys (unused, legacy keys disabled), no
    secret passed as a plain Cloud Run env var."""
    lines = [
        line for line in (WORKFLOWS / name).read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    text = "\n".join(lines)
    for forbidden in (
        "credentials_json",
        "GCP_SERVICE_ACCOUNT_KEY",
        "FIREBASE_SERVICE_ACCOUNT_TAXASGE",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "GEMINI_API_KEY",
        "GH_PAT",
        "JWT_SECRET_KEY }}",  # JWT only via Secret Manager (--set-secrets), never a GitHub secret
    ):
        assert forbidden not in text, f"{name}: '{forbidden}' must not be injected"
    for line in lines:
        if "--set-env-vars" in line:
            assert "secrets." not in line, f"{name}: secret in plain env var: {line.strip()}"


def test_every_workflow_action_is_pinned_to_a_commit_sha():
    """Supply chain: a moved tag (e.g. auth@v2) would run foreign code with the
    deployer's keyless GCP access. Pin to 40-hex SHAs (Dependabot updates them
    thanks to the trailing '# vX.Y.Z' comment)."""
    import re
    offenders = []
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        for n, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            m = re.match(r"\s*-?\s*uses:\s*([^\s#]+)", line)
            if m and not m.group(1).startswith("./") and not re.search(r"@[0-9a-f]{40}$", m.group(1)):
                offenders.append(f"{wf.name}:{n} {m.group(1)}")
    assert offenders == [], f"Unpinned actions: {offenders}"


def _fastapi_app_kwargs():
    tree = ast.parse((APP / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FastAPI":
            return {k.arg: ast.unparse(k.value) for k in node.keywords}
    pytest.fail("FastAPI(...) app construction not found in main.py")


def test_api_schema_and_docs_are_gated_by_enable_api_docs():
    """/openapi.json was downloaded 4x for recon (2026-12-14): it must be gated
    too, not only /docs (FastAPI serves the schema even when docs_url=None)."""
    kwargs = _fastapi_app_kwargs()
    for key in ("docs_url", "redoc_url", "openapi_url"):
        assert key in kwargs, f"FastAPI(...) must set {key} explicitly"
        assert "ENABLE_API_DOCS" in kwargs[key], f"{key} must depend on ENABLE_API_DOCS"


def test_api_docs_disabled_by_default():
    from app.config import get_settings
    assert get_settings().ENABLE_API_DOCS is False


def test_staging_deploy_runs_without_debug_mode():
    """DEBUG=True disabled Sentry/HSTS, allowed any Host and localhost CORS."""
    text = (WORKFLOWS / "deploy-backend-staging.yml").read_text(encoding="utf-8")
    assert '--set-env-vars="DEBUG=false"' in text


@pytest.mark.parametrize("name", ["deploy-backend-staging.yml", "deploy-frontend-staging.yml"])
def test_cloud_build_stays_on_free_tier_machine(name):
    """Only the default e2-standard-2 machine is covered by the Cloud Build
    free tier (2,500 build-min/month): no machineType override."""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    assert "machineType" not in text and "--machine-type" not in text


def test_every_pisa_render_uses_safe_link_callback():
    offenders = []
    for path in _all_py():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "CreatePDF"
            ):
                kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
                if kw.get("link_callback") != "safe_link_callback":
                    offenders.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert offenders == [], f"pisa.CreatePDF without safe_link_callback: {offenders}"


def test_no_workflow_uses_a_personal_access_token():
    """Incident 2026-12-14: a GitHub token was stolen and abused. Workflows use
    the short-lived GITHUB_TOKEN only (auto-tag dispatches downstream builds
    with `gh workflow run`), never a long-lived PAT stored as a secret."""
    offenders = [
        f"{wf.name}:{n}"
        for wf in sorted(WORKFLOWS.glob("*.y*ml"))
        for n, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1)
        if not line.lstrip().startswith("#")
        and any(t in line for t in ("secrets.GH_PAT", "secrets.GITHUB_PAT", "secrets.PAT"))
    ]
    assert offenders == [], f"PAT referenced in workflows: {offenders}"
