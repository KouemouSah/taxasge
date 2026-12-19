"""Every ``db_manager.<attr>`` used in the app must exist on DatabaseManager.

Regression: app/main.py event handlers called ``db_manager.acquire()``, which
does not exist. The AttributeError was swallowed by a broad ``except`` and
logged as a warning, so licence counter refresh and attestation storage
silently never ran.
"""
import ast
import pathlib

from app.database.connection import DatabaseManager, db_manager as _instance

APP_DIR = pathlib.Path(__file__).resolve().parents[2] / "app"


def _db_manager_attributes():
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "db_manager"
            ):
                yield path.relative_to(APP_DIR.parent), node.lineno, node.attr


def test_every_db_manager_attribute_exists():
    missing = [
        f"{p}:{line} db_manager.{attr}"
        for p, line, attr in _db_manager_attributes()
        if not (hasattr(DatabaseManager, attr) or hasattr(_instance, attr))
    ]
    assert not missing, "Unknown DatabaseManager attributes:\n" + "\n".join(missing)
