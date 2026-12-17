"""
SQL injection guard-rails (static, AST-based — run without a database).

2026-12-17: GET /service-requests/agent/history/statistics quoted the
`workflow_codes` query values straight into the SQL text
(", ".join(f"'{w}'" for w in workflow_codes)), so any service_request.view
holder could UNION-select any table. Values must travel as bound parameters
($1, ANY($1::text[])); only allowlisted identifiers may be interpolated.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"


def _quoted_value_fstrings(tree: ast.AST):
    """f-strings that wrap an interpolated value in single quotes: f"'{x}'"."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        parts = node.values
        for i, part in enumerate(parts):
            if not isinstance(part, ast.FormattedValue):
                continue
            before = parts[i - 1] if i > 0 else None
            after = parts[i + 1] if i + 1 < len(parts) else None
            if (isinstance(before, ast.Constant) and str(before.value).endswith("'")
                    and isinstance(after, ast.Constant) and str(after.value).startswith("'")):
                yield node


def test_no_quoted_value_list_is_joined_into_sql():
    """The classic injection idiom: ", ".join(f"'{v}'" for v in values)."""
    offenders = []
    for path in APP.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "join" and node.args
                    and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp))
                    and isinstance(node.args[0].elt, ast.JoinedStr)
                    and any(True for _ in _quoted_value_fstrings(node.args[0].elt))):
                offenders.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert not offenders, f"quoted values joined into SQL text: {offenders}"


def test_history_statistics_binds_its_parameters():
    src = (APP / "modules/service_requests/api/agent_routes.py").read_text(encoding="utf-8")
    body = src[src.index("async def get_history_statistics("):]
    body = body[:body.index("\n@router.")]
    assert "ANY($1::text[])" in body
    assert "make_interval(days => $2)" in body
    assert "{days}" not in body
    assert body.count("*params)") == 4  # the four queries all receive the bound values
    assert "h.request_id" not in body  # the column is service_request_id
