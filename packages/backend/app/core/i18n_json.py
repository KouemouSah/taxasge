"""
Frontend message files (packages/web/messages/{lang}.json) <-> `translations` table.

Pure helpers shared by the translations API and by the GitHub Actions job
`publish-translations.yml` (scripts/i18n/export_frontend_messages.py).
The job replaced the backend "publish-to-github" endpoint, which needed a
long-lived GitHub token in the runtime (stolen during incident 2026-12-14).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping

FRONTEND_LANGUAGES = ("es", "fr", "en")
FRONTEND_CATEGORY_PREFIX = "frontend."


def unflatten_json(data: Mapping[str, Any], sep: str = ".") -> dict:
    """{"common.save": "Guardar"} -> {"common": {"save": "Guardar"}}"""
    result: dict = {}
    for key, value in data.items():
        parts = key.split(sep)
        current = result
        for part in parts[:-1]:
            if not isinstance(current.get(part), dict):
                current[part] = {}
            current = current[part]
        current[parts[-1]] = value
    return result


def deep_merge_dicts(base: Mapping[str, Any], updates: Mapping[str, Any]) -> dict:
    """Values from `updates` win; keys only present in `base` are preserved."""
    result = dict(base)
    for key, value in updates.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = deep_merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


def rows_to_messages(rows: Iterable[Mapping[str, Any]]) -> dict:
    """Rows (namespace, key_code, translation) of one language -> nested JSON.

    `namespace` is the category without the "frontend." prefix. A NULL
    translation becomes "" (same behaviour as the former endpoint)."""
    flat: Dict[str, Any] = {}
    for row in rows:
        namespace, key = row["namespace"], row["key_code"]
        flat[f"{namespace}.{key}" if key else namespace] = row["translation"] or ""
    return unflatten_json(flat)


async def fetch_db_messages(conn: Any, languages: Iterable[str] = FRONTEND_LANGUAGES) -> Dict[str, dict]:
    """Read every `frontend.*` translation, one nested dict per language.

    The language is interpolated as a column name, so it is checked against
    the fixed allowlist first (never user input)."""
    messages: Dict[str, dict] = {}
    for lang in languages:
        if lang not in FRONTEND_LANGUAGES:
            raise ValueError(f"unsupported language column: {lang!r}")
        rows = await conn.fetch(
            f"""
            SELECT substr(category, {len(FRONTEND_CATEGORY_PREFIX) + 1}) AS namespace,
                   key_code,
                   {lang} AS translation
            FROM translations
            WHERE category LIKE $1
            ORDER BY category, key_code
            """,
            f"{FRONTEND_CATEGORY_PREFIX}%",
        )
        messages[lang] = rows_to_messages(rows)
    return messages


def render_messages(content: Mapping[str, Any]) -> str:
    """Serialisation used for the committed files (stable, reviewable diffs)."""
    return json.dumps(content, ensure_ascii=False, indent=2) + "\n"


def merge_into_message_files(messages_dir: Path, db_messages: Mapping[str, dict]) -> List[str]:
    """Merge DB messages into `<messages_dir>/<lang>.json`; return changed files.

    A file that exists but is not valid JSON aborts the run: overwriting it
    with DB content alone would silently drop every key missing from the DB."""
    changed: List[str] = []
    for lang, db_content in db_messages.items():
        path = Path(messages_dir) / f"{lang}.json"
        before = path.read_text(encoding="utf-8") if path.exists() else ""
        existing = json.loads(before) if before.strip() else {}
        after = render_messages(deep_merge_dicts(existing, db_content))
        if after != before:
            path.write_text(after, encoding="utf-8", newline="\n")
            changed.append(path.name)
    return changed
