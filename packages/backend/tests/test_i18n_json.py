"""DB -> packages/web/messages export (publish-translations.yml job)."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from app.core import i18n_json
from app.core.i18n_json import (
    deep_merge_dicts,
    fetch_db_messages,
    merge_into_message_files,
    render_messages,
    rows_to_messages,
    unflatten_json,
)

BACKEND = Path(__file__).resolve().parents[1]
WEB_MESSAGES = BACKEND.parent / "web" / "messages"


def test_unflatten_and_conflicting_leaf():
    assert unflatten_json({"common.save": "Guardar", "common.cancel": "Cancelar"}) == {
        "common": {"save": "Guardar", "cancel": "Cancelar"}
    }
    # a leaf later used as a namespace is replaced, not crashed on
    assert unflatten_json({"a": "x", "a.b": "y"}) == {"a": {"b": "y"}}


def test_deep_merge_db_wins_and_file_only_keys_survive():
    base = {"nav": {"home": "old", "fileOnly": "kept"}, "other": 1}
    merged = deep_merge_dicts(base, {"nav": {"home": "new"}})
    assert merged == {"nav": {"home": "new", "fileOnly": "kept"}, "other": 1}
    assert base["nav"]["home"] == "old"  # inputs are not mutated


def test_rows_to_messages_null_becomes_empty_and_namespace_only_key():
    rows = [
        {"namespace": "nav", "key_code": "home", "translation": "Inicio"},
        {"namespace": "nav", "key_code": "missing", "translation": None},
        {"namespace": "title", "key_code": "", "translation": "Facil"},
    ]
    assert rows_to_messages(rows) == {"nav": {"home": "Inicio", "missing": ""}, "title": "Facil"}


class FakeConn:
    def __init__(self):
        self.calls = []

    async def fetch(self, query, *args):
        self.calls.append((query, args))
        lang = query.split("AS translation")[0].split(",")[-1].strip()
        return [{"namespace": "nav", "key_code": "home", "translation": f"home-{lang}"}]


def test_fetch_db_messages_reads_each_language_with_prefix_parameter():
    conn = FakeConn()
    out = asyncio.run(fetch_db_messages(conn))
    assert out == {lang: {"nav": {"home": f"home-{lang}"}} for lang in ("es", "fr", "en")}
    assert all(args == ("frontend.%",) for _q, args in conn.calls)
    assert all("substr(category, 10)" in q for q, _a in conn.calls)  # len("frontend.") + 1


def test_fetch_db_messages_rejects_non_allowlisted_column():
    with pytest.raises(ValueError):
        asyncio.run(fetch_db_messages(FakeConn(), languages=["es; DROP TABLE users"]))


def test_merge_into_files_reports_only_real_changes(tmp_path):
    (tmp_path / "es.json").write_text(render_messages({"nav": {"home": "Inicio", "fileOnly": "x"}}), encoding="utf-8")
    (tmp_path / "fr.json").write_text(render_messages({"nav": {"home": "Accueil"}}), encoding="utf-8")

    changed = merge_into_message_files(
        tmp_path,
        {"es": {"nav": {"home": "Inicio"}}, "fr": {"nav": {"home": "Accueil (DB)"}}, "en": {"nav": {"home": "Home"}}},
    )
    assert changed == ["fr.json", "en.json"]  # es unchanged, en created
    assert json.loads((tmp_path / "es.json").read_text(encoding="utf-8"))["nav"]["fileOnly"] == "x"
    assert json.loads((tmp_path / "fr.json").read_text(encoding="utf-8"))["nav"]["home"] == "Accueil (DB)"
    # second run is a no-op
    assert merge_into_message_files(tmp_path, {"fr": {"nav": {"home": "Accueil (DB)"}}}) == []


def test_merge_aborts_on_corrupt_file_instead_of_dropping_keys(tmp_path):
    (tmp_path / "es.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        merge_into_message_files(tmp_path, {"es": {"a": "b"}})
    assert (tmp_path / "es.json").read_text(encoding="utf-8") == "{not json"


@pytest.mark.parametrize("lang", i18n_json.FRONTEND_LANGUAGES)
def test_committed_message_files_round_trip_without_noise(lang):
    """A sync with an empty DB result must not rewrite the committed files
    (otherwise every PR would carry formatting-only diffs)."""
    path = WEB_MESSAGES / f"{lang}.json"
    text = path.read_text(encoding="utf-8")
    assert render_messages(json.loads(text)) == text


def test_cli_fails_cleanly_without_database_url(monkeypatch, tmp_path):
    sys.path.insert(0, str(BACKEND / "scripts" / "i18n"))
    import export_frontend_messages as cli

    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["--messages-dir", str(tmp_path)]) == 2
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/db")
    assert cli.main(["--messages-dir", str(tmp_path / "missing")]) == 2
