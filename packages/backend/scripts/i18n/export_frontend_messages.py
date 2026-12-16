"""
Export the `frontend.*` translations from the database into the frontend
message files (packages/web/messages/{es,fr,en}.json).

Run by .github/workflows/publish-translations.yml, which then opens a pull
request with the diff (develop is protected: PR + CI required). Keys present
in the files but not in the database are kept; database values win.

Usage (from packages/backend):
    DATABASE_URL=postgresql://... python scripts/i18n/export_frontend_messages.py \
        --messages-dir ../web/messages

Exit codes: 0 = files written or already up to date (changed files are listed
on stdout, one per line), 2 = configuration or database error.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

from app.core.i18n_json import fetch_db_messages, merge_into_message_files  # noqa: E402


async def export(database_url: str, messages_dir: Path) -> list[str]:
    import asyncpg

    # statement_cache_size=0: the Supabase pooler (PgBouncer) used by GitHub
    # runners does not support prepared-statement caching across sessions.
    conn = await asyncpg.connect(database_url, statement_cache_size=0, timeout=30)
    try:
        db_messages = await fetch_db_messages(conn)
    finally:
        await conn.close()
    return merge_into_message_files(messages_dir, db_messages)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--messages-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    if not args.messages_dir.is_dir():
        print(f"messages dir not found: {args.messages_dir}", file=sys.stderr)
        return 2
    try:
        changed = asyncio.run(export(database_url, args.messages_dir))
    except Exception as exc:  # report the cause, never the connection string
        print(f"export failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    for name in changed:
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
