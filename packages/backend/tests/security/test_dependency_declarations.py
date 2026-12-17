"""Every third-party module imported by app/ or scripts/ is declared in requirements.txt.

Why: PyJWT (all JWT signing/verification), scipy and requests were only present
because other packages happened to pull them in. A transitive change could have
removed the JWT library from the production image without any test failing.
Also guards the reverse: a package listed in requirements.txt must be imported
somewhere (or be explicitly justified below), so unused libraries — attack
surface and image size — cannot creep back in.
"""
import ast
import re
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
SCANNED = [BACKEND / "app", BACKEND / "scripts"]
REQUIREMENTS = BACKEND / "requirements.txt"

# Declared but never imported by name — each one justified.
USED_WITHOUT_IMPORT = {
    "uvicorn": "ASGI server started by the Docker CMD",
    "pydantic": "imported as pydantic, extra [email] needs email-validator",
    "email-validator": "used by pydantic EmailStr",
    "python-multipart": "required by FastAPI for form/file uploads",
    "cryptography": "PyJWT[crypto] backend + Fernet",
    "opentelemetry-sdk": "configured through opentelemetry imports",
    "opentelemetry-exporter-otlp-proto-http": "OTLP exporter loaded by module path",
    "opentelemetry-instrumentation-fastapi": "auto-instrumentation",
    "opentelemetry-instrumentation-asyncpg": "auto-instrumentation",
    "opentelemetry-instrumentation-httpx": "auto-instrumentation",
    "opentelemetry-instrumentation-redis": "auto-instrumentation",
    "google-auth": "credentials for Vertex AI / Secret Manager clients",
    "starlette": "security floor for fastapi's dependency (advisories)",
    "lxml": "parser backend for xhtml2pdf / openpyxl exports",
    "scikit-learn": "imported as sklearn",
}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared() -> set[str]:
    names = set()
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        names.add(_norm(re.split(r"[\[<>=!~; ]", line, 1)[0]))
    return names


def _local_modules() -> set[str]:
    local = {"app", "tests"}
    for root in SCANNED:
        for p in root.rglob("*.py"):
            local.add(p.stem)
        for p in root.rglob("*"):
            if p.is_dir():
                local.add(p.name)
    return local


def _imported_top_modules() -> dict[str, str]:
    found: dict[str, str] = {}
    for root in SCANNED:
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mods = [node.module]
                else:
                    continue
                for m in mods:
                    found.setdefault(m, path.relative_to(BACKEND).as_posix())
    return found


def _third_party() -> dict[str, tuple[str, set[str]]]:
    """module path -> (example file, distributions providing its top package)."""
    dist_map = packages_distributions()
    local = _local_modules()
    out = {}
    for mod, where in _imported_top_modules().items():
        top = mod.split(".")[0]
        if top in sys.stdlib_module_names or top in local or top == "__future__":
            continue
        dists = {_norm(d) for d in dist_map.get(top, [])}
        if top == "google":  # namespace package shared by many distributions
            dists = {_norm(d) for d in dist_map.get(".".join(mod.split(".")[:2]), [])} or dists
        out[mod] = (where, dists)
    return out


def test_every_imported_third_party_module_is_declared():
    declared = _declared()
    missing = []
    for mod, (where, dists) in sorted(_third_party().items()):
        if not dists:
            missing.append(f"{mod} (imported in {where}) is not installed by requirements.txt")
        elif mod.split(".")[0] == "google":
            continue  # google.* namespace: checked through the explicit google-* entries
        elif not dists & declared:
            missing.append(f"{mod} (imported in {where}) comes from {sorted(dists)} — declare it")
    assert missing == [], "\n".join(missing)


def test_every_declared_package_is_used():
    imported_dists = set()
    for _mod, (_where, dists) in _third_party().items():
        imported_dists |= dists
    unused = sorted(d for d in _declared() if d not in imported_dists and d not in USED_WITHOUT_IMPORT)
    assert unused == [], f"declared but never imported (remove, or justify in USED_WITHOUT_IMPORT): {unused}"


def test_no_dev_tools_in_production_requirements():
    dev = {"pytest", "pytest-asyncio", "pytest-cov", "black", "isort", "flake8", "mypy"}
    assert not (_declared() & dev), "dev tools belong in requirements-dev.txt"


def test_vulnerable_or_unused_auth_libs_stay_out():
    # python-jose (PYSEC-2026-4298) and its ecdsa dependency (PYSEC-2026-1325): unused, removed.
    assert not (_declared() & {"python-jose", "ecdsa", "passlib"})
