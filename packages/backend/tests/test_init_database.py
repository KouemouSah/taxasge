"""Unit tests for scripts/deploy/init_database.py — Phase A of the
MIGRATIONS_BASELINE_REFACTOR_PLAN.

These are *pure-function* tests that do NOT require a live Postgres
connection. The integration tests (advisory lock, schema_migrations table,
end-to-end apply) live separately in tests/integration/ and run against a
real DB in CI when DATABASE_URL is configured.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

# Add scripts/ to sys.path so we can import the module (it's not a package).
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.deploy import init_database as init_db  # noqa: E402


# ---------------------------------------------------------------------------
# MigrationFile.from_path
# ---------------------------------------------------------------------------

class TestMigrationFile:
    def test_from_path_computes_correct_checksum(self, tmp_path: Path) -> None:
        f = tmp_path / "001_test.sql"
        content = b"SELECT 1;"
        f.write_bytes(content)
        expected = hashlib.sha256(content).hexdigest()

        mig = init_db.MigrationFile.from_path(f)

        assert mig.checksum == expected
        assert mig.version == "001_test"
        assert mig.filename == "001_test.sql"
        assert mig.filetype == "migration"

    def test_from_path_filetype_override(self, tmp_path: Path) -> None:
        f = tmp_path / "001_seed.sql"
        f.write_text("INSERT INTO foo VALUES (1);")
        mig = init_db.MigrationFile.from_path(f, filetype="seed")
        assert mig.filetype == "seed"

    def test_checksum_changes_on_edit(self, tmp_path: Path) -> None:
        f = tmp_path / "001_test.sql"
        f.write_text("SELECT 1;")
        c1 = init_db.MigrationFile.from_path(f).checksum
        f.write_text("SELECT 2;")
        c2 = init_db.MigrationFile.from_path(f).checksum
        assert c1 != c2


# ---------------------------------------------------------------------------
# discover_files
# ---------------------------------------------------------------------------

class TestDiscoverFiles:
    def test_returns_sorted_by_filename(self, tmp_path: Path) -> None:
        (tmp_path / "002_b.sql").write_text("SELECT 2;")
        (tmp_path / "001_a.sql").write_text("SELECT 1;")
        (tmp_path / "010_c.sql").write_text("SELECT 10;")

        files = init_db.discover_files(tmp_path, filetype="migration")

        assert [f.filename for f in files] == [
            "001_a.sql", "002_b.sql", "010_c.sql"
        ]

    def test_empty_directory(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        assert init_db.discover_files(empty, filetype="migration") == []

    def test_nonexistent_directory(self, tmp_path: Path) -> None:
        ghost = tmp_path / "nonexistent"
        assert init_db.discover_files(ghost, filetype="migration") == []

    def test_only_sql_files(self, tmp_path: Path) -> None:
        (tmp_path / "001.sql").write_text("SELECT 1;")
        (tmp_path / "README.md").write_text("# notes")
        (tmp_path / "002.txt").write_text("not a migration")

        files = init_db.discover_files(tmp_path, filetype="migration")

        assert [f.filename for f in files] == ["001.sql"]


# ---------------------------------------------------------------------------
# split_statements
# ---------------------------------------------------------------------------

class TestSplitStatements:
    def test_splits_on_semicolons(self) -> None:
        sql = "SELECT 1; SELECT 2; SELECT 3"
        assert init_db.split_statements(sql) == [
            "SELECT 1", "SELECT 2", "SELECT 3"
        ]

    def test_strips_empty_statements(self) -> None:
        sql = "SELECT 1;;SELECT 2;"
        assert init_db.split_statements(sql) == ["SELECT 1", "SELECT 2"]

    def test_skips_comment_only_statements(self) -> None:
        sql = "-- A header comment;\nSELECT 1;-- trailing comment"
        result = init_db.split_statements(sql)
        # Only the SELECT survives; both '--' lines are filtered.
        assert "SELECT 1" in result
        assert all(not s.startswith("--") for s in result)


# ---------------------------------------------------------------------------
# is_already_exists_error
# ---------------------------------------------------------------------------

class TestIsAlreadyExistsError:
    @pytest.mark.parametrize("msg", [
        "relation \"users\" already exists",
        "duplicate key value violates unique constraint",
        "constraint already exists",
        "DUPLICATE OBJECT",
    ])
    def test_matches_idempotent_errors(self, msg: str) -> None:
        assert init_db.is_already_exists_error(Exception(msg))

    @pytest.mark.parametrize("msg", [
        "syntax error at or near \"SELCT\"",
        "permission denied for table users",
        "could not connect to server",
        "deadlock detected",
    ])
    def test_does_not_match_real_errors(self, msg: str) -> None:
        assert not init_db.is_already_exists_error(Exception(msg))


# ---------------------------------------------------------------------------
# Constants safety
# ---------------------------------------------------------------------------

class TestConstants:
    def test_advisory_lock_id_is_signed_bigint(self) -> None:
        """Postgres pg_advisory_lock takes a signed bigint."""
        max_signed_bigint = 2**63 - 1
        assert 0 <= init_db.ADVISORY_LOCK_ID <= max_signed_bigint

    def test_advisory_lock_id_is_stable(self) -> None:
        """Must NOT depend on Python's randomized hash()."""
        # Re-importing should yield the same constant (no module-level hash()).
        from importlib import reload
        reload(init_db)
        # If this assertion fails, someone introduced randomness.
        assert init_db.ADVISORY_LOCK_ID == 0x7461_7861_7367_6569

    def test_lock_timeout_is_reasonable(self) -> None:
        # 60s is the chosen value; if changed, update the docstring too.
        assert 10 <= init_db.ADVISORY_LOCK_TIMEOUT_SEC <= 300

    def test_repo_paths_resolve_under_backend(self) -> None:
        """REPO_ROOT must point at packages/backend/, not deeper or higher."""
        assert init_db.REPO_ROOT.name == "backend"
        assert init_db.REPO_ROOT.parent.name == "packages"
        assert init_db.MIGRATIONS_DIR == init_db.REPO_ROOT / "database" / "migrations"

    def test_baseline_dir_path(self) -> None:
        """BASELINE_DIR points at database/baseline/ — used for fresh-DB fast path."""
        assert init_db.BASELINE_DIR == init_db.REPO_ROOT / "database" / "baseline"

    def test_seeds_dir_path(self) -> None:
        assert init_db.SEEDS_DIR == init_db.REPO_ROOT / "database" / "seeds"


# ---------------------------------------------------------------------------
# is_database_empty — query shape (no live DB)
# ---------------------------------------------------------------------------

class TestIsDatabaseEmptySignature:
    """Cannot exercise is_database_empty without a live DB; assert the
    function exists, is async, and is reachable through the module surface
    so the baseline-first branch in main() can call it."""

    def test_function_exists(self) -> None:
        assert hasattr(init_db, "is_database_empty")

    def test_function_is_async(self) -> None:
        import asyncio
        coro = init_db.is_database_empty
        # Calling on a sentinel should produce a coroutine.
        # We can't await it (no conn), but we can detect the wrapping.
        assert asyncio.iscoroutinefunction(coro)


# ---------------------------------------------------------------------------
# apply_one_file — whole-file execution (regression: migration 337, 2026-12-15)
# ---------------------------------------------------------------------------

DO_BLOCK_SQL = """BEGIN;
UPDATE roles SET code = code WHERE false;
DO $$
DECLARE
    v_pointing_correct INTEGER;
BEGIN
    SELECT 1 INTO v_pointing_correct;
    RAISE NOTICE 'n=%', v_pointing_correct;
END $$;
COMMIT;
"""


class _FakeConn:
    """Records execute() calls; raises `fail_with` for the first call if set."""

    def __init__(self, fail_with: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._fail_with = fail_with

    async def execute(self, sql: str, *args) -> str:
        self.calls.append(sql)
        if self._fail_with is not None and len(self.calls) == 1:
            raise self._fail_with
        return "OK"


def _mig(tmp_path: Path, sql: str = DO_BLOCK_SQL) -> "init_db.MigrationFile":
    f = tmp_path / "337_example.sql"
    f.write_text(sql, encoding="utf-8")
    return init_db.MigrationFile.from_path(f)


def _run(coro):
    import asyncio
    return asyncio.run(coro)


class TestApplyOneFileWholeFile:
    @pytest.mark.parametrize("mode", ["migrations-only", "hybrid", "strict", "auto"])
    def test_do_block_sent_intact_in_one_call(self, tmp_path: Path, mode: str) -> None:
        conn, result = _FakeConn(), init_db.ApplyResult()
        _run(init_db.apply_one_file(conn, _mig(tmp_path), mode=mode,
                                    applied_by="test", result=result))
        assert conn.calls[0] == DO_BLOCK_SQL           # whole file, untouched
        assert "INSERT INTO schema_migrations" in conn.calls[1]
        assert len(conn.calls) == 2
        assert result.applied == 1 and result.failed == 0

    def test_failure_is_counted_and_not_recorded(self, tmp_path: Path) -> None:
        conn = _FakeConn(fail_with=RuntimeError('syntax error at or near "x"'))
        result = init_db.ApplyResult()
        _run(init_db.apply_one_file(conn, _mig(tmp_path), mode="migrations-only",
                                    applied_by="test", result=result))
        assert result.failed == 1 and result.applied == 0
        assert not any("schema_migrations" in c for c in conn.calls)

    def test_strict_mode_raises(self, tmp_path: Path) -> None:
        conn = _FakeConn(fail_with=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            _run(init_db.apply_one_file(conn, _mig(tmp_path), mode="strict",
                                        applied_by="test", result=init_db.ApplyResult()))

    def test_hybrid_falls_back_to_split_on_already_exists(self, tmp_path: Path) -> None:
        conn = _FakeConn(fail_with=RuntimeError('relation "t" already exists'))
        result = init_db.ApplyResult()
        sql = "CREATE TABLE t (id int);\nCREATE INDEX i ON t(id);\n"
        _run(init_db.apply_one_file(conn, _mig(tmp_path, sql), mode="hybrid",
                                    applied_by="test", result=result))
        # 1 whole-file attempt + 2 split statements + 1 schema_migrations insert
        assert conn.calls[1:3] == ["CREATE TABLE t (id int)", "CREATE INDEX i ON t(id)"]
        assert result.applied == 1 and result.failed == 0

    def test_legacy_compat_keeps_statement_split(self, tmp_path: Path) -> None:
        conn, result = _FakeConn(), init_db.ApplyResult()
        sql = "SELECT 1;\nSELECT 2;\n"
        _run(init_db.apply_one_file(conn, _mig(tmp_path, sql), mode="legacy-compat",
                                    applied_by="test", result=result))
        assert conn.calls[:2] == ["SELECT 1", "SELECT 2"]


def test_real_migration_337_is_not_split():
    """The shipped 337 contains a DO block: it must be applied as one call."""
    path = ROOT / "database" / "migrations" / "337_force_supervisor_oms_dashboard_hrefs.sql"
    conn, result = _FakeConn(), init_db.ApplyResult()
    _run(init_db.apply_one_file(conn, init_db.MigrationFile.from_path(path),
                                mode="migrations-only", applied_by="test", result=result))
    assert conn.calls[0] == path.read_text(encoding="utf-8")
    assert result.applied == 1


# ---------------------------------------------------------------------------
# Fresh-install plan (2026-12-23): baseline -> seeds -> migrations, seeds
# never replayed on a live DB, stop at the first failed migration.
# ---------------------------------------------------------------------------

class TestPlanSteps:
    @pytest.mark.parametrize(
        "mode, db_empty, has_baseline, expected",
        [
            # fresh DB: the root migrations are APPLIED after the baseline
            ("hybrid", True, True, ["baseline", "seeds", "migrations"]),
            ("auto", True, True, ["baseline", "seeds", "migrations"]),
            # live DB: pending migrations only, the seed snapshot is not replayed
            ("hybrid", False, True, ["migrations"]),
            ("auto", False, True, ["migrations"]),
            ("strict", False, True, ["migrations"]),
            ("migrations-only", False, True, ["migrations"]),
            ("legacy-compat", False, True, ["migrations"]),
            # baseline only in auto/hybrid
            ("strict", True, True, ["migrations"]),
            ("hybrid", True, False, ["migrations"]),
            # explicit reseed
            ("seeds-only", False, True, ["seeds"]),
            ("seeds-only", True, True, ["seeds"]),
        ],
    )
    def test_plan(self, mode, db_empty, has_baseline, expected) -> None:
        assert init_db.plan_steps(mode, db_empty=db_empty, has_baseline=has_baseline) == expected


def test_root_migrations_are_all_later_than_the_baseline() -> None:
    """plan_steps() applies every root migration after the baseline: this is
    only correct if the baseline covers exactly migrations/historical/."""
    def numbers(directory: Path) -> list[int]:
        return [int(p.name.split("_", 1)[0]) for p in directory.glob("*.sql")
                if p.name.split("_", 1)[0].isdigit()]

    historical = numbers(init_db.MIGRATIONS_DIR / "historical")
    root = numbers(init_db.MIGRATIONS_DIR)
    assert historical and root
    assert min(root) > max(historical)


class TestApplyDirectoryStopsOnFailure:
    def _files(self, tmp_path: Path) -> list:
        out = []
        for name in ("401_a.sql", "402_b.sql", "403_c.sql"):
            f = tmp_path / name
            f.write_text(f"SELECT '{name}';", encoding="utf-8")
            out.append(init_db.MigrationFile.from_path(f))
        return out

    def _run_with_failure_on(self, monkeypatch, files, mode: str, failing: str) -> list[str]:
        applied: list[str] = []

        async def fake_apply_one_file(conn, mig, *, mode, applied_by, result):
            applied.append(mig.filename)
            if mig.filename == failing:
                result.failed += 1
            else:
                result.applied += 1

        monkeypatch.setattr(init_db, "apply_one_file", fake_apply_one_file)
        _run(init_db.apply_directory(
            None, files, mode=mode, applied_by="test",
            applied_versions={}, result=init_db.ApplyResult(),
        ))
        return applied

    @pytest.mark.parametrize("mode", ["hybrid", "auto", "strict", "migrations-only"])
    def test_later_files_not_applied_after_failure(self, tmp_path, monkeypatch, mode) -> None:
        applied = self._run_with_failure_on(monkeypatch, self._files(tmp_path), mode, "402_b.sql")
        assert applied == ["401_a.sql", "402_b.sql"]

    def test_legacy_compat_keeps_going(self, tmp_path, monkeypatch) -> None:
        applied = self._run_with_failure_on(
            monkeypatch, self._files(tmp_path), "legacy-compat", "402_b.sql"
        )
        assert applied == ["401_a.sql", "402_b.sql", "403_c.sql"]


class TestHasActiveAdmin:
    class _Conn:
        def __init__(self, value):
            self.value, self.sql = value, ""

        async def fetchval(self, sql, *args):
            self.sql = sql
            return self.value

    @pytest.mark.parametrize("value, expected", [(True, True), (False, False), (None, False)])
    def test_reports_presence(self, value, expected) -> None:
        conn = self._Conn(value)
        assert _run(init_db.has_active_admin(conn)) is expected
        assert "super_admin" in conn.sql and "status = 'active'" in conn.sql


# ---------------------------------------------------------------------------
# Fresh-install fixes found on a throwaway Postgres (2026-12-24)
# ---------------------------------------------------------------------------

class TestSplitStatementsQuoteAware:
    def test_semicolon_inside_string_is_kept(self) -> None:
        sql = "INSERT INTO t VALUES ('a;b', 'style=\"x;max-width:1px\"'); SELECT 2;"
        assert init_db.split_statements(sql) == [
            "INSERT INTO t VALUES ('a;b', 'style=\"x;max-width:1px\"')", "SELECT 2",
        ]

    def test_doubled_quote_does_not_end_the_string(self) -> None:
        sql = "SELECT 'it''s; fine'; SELECT 3"
        assert init_db.split_statements(sql) == ["SELECT 'it''s; fine'", "SELECT 3"]

    def test_dollar_quoted_body_is_one_statement(self) -> None:
        sql = "DO $$ BEGIN PERFORM 1; PERFORM 2; END $$; SELECT 1;"
        assert init_db.split_statements(sql) == [
            "DO $$ BEGIN PERFORM 1; PERFORM 2; END $$", "SELECT 1",
        ]

    def test_tagged_dollar_quote(self) -> None:
        sql = "CREATE FUNCTION f() RETURNS int AS $fn$ SELECT 1; $fn$ LANGUAGE sql; SELECT 9"
        assert init_db.split_statements(sql)[0].endswith("$fn$ LANGUAGE sql")

    def test_statement_after_comment_line_is_not_dropped(self) -> None:
        # The naive split dropped any statement starting with a comment line.
        sql = "-- create the table\nCREATE TABLE t (id int);\n/* note; here */ SELECT 1;"
        assert init_db.split_statements(sql) == ["CREATE TABLE t (id int)", "SELECT 1"]

    def test_semicolon_in_comment_does_not_split(self) -> None:
        assert init_db.split_statements("SELECT 1 -- a; b\n + 1;") == ["SELECT 1 -- a; b\n + 1"]


class _TxConn:
    def __init__(self, in_tx: bool, fail: bool = False) -> None:
        self.calls: list[str] = []
        self._in_tx, self._fail = in_tx, fail

    def is_in_transaction(self) -> bool:
        return self._in_tx

    async def execute(self, sql: str, *args) -> str:
        self.calls.append(sql)
        if self._fail:
            raise RuntimeError("permission denied to set parameter")
        return "OK"


class TestRollbackAndSeedMode:
    def test_aborted_transaction_is_rolled_back(self) -> None:
        conn = _TxConn(in_tx=True)
        _run(init_db.rollback_aborted_transaction(conn))
        assert conn.calls == ["ROLLBACK"]

    def test_no_rollback_outside_a_transaction(self) -> None:
        conn = _TxConn(in_tx=False)
        _run(init_db.rollback_aborted_transaction(conn))
        assert conn.calls == []

    def test_seed_mode_disables_triggers_for_the_session(self) -> None:
        conn = _TxConn(in_tx=False)
        assert _run(init_db.enter_seed_load_mode(conn)) is True
        _run(init_db.leave_seed_load_mode(conn))
        assert conn.calls == [
            "SET session_replication_role = replica",
            "RESET session_replication_role",
        ]

    def test_seed_mode_refused_is_reported(self) -> None:
        assert _run(init_db.enter_seed_load_mode(_TxConn(in_tx=False, fail=True))) is False


class TestRunPlanStopsAfterFailedStep:
    def _run_plan(self, monkeypatch, failing_step: str, orphans=()) -> tuple[list[str], int | None, "init_db.ApplyResult"]:
        seen: list[str] = []

        async def fake_apply_directory(conn, files, *, mode, applied_by, applied_versions, result):
            step = files[0]
            seen.append(step)
            if step == failing_step:
                result.failed += 1

        async def ok(*a, **k):
            return True

        monkeypatch.setattr(init_db, "discover_files", lambda d, filetype: [filetype])
        monkeypatch.setattr(init_db, "apply_directory", fake_apply_directory)
        monkeypatch.setattr(init_db, "enter_seed_load_mode", ok)
        monkeypatch.setattr(init_db, "leave_seed_load_mode", ok)
        monkeypatch.setattr(init_db, "sync_sequences", lambda conn: _zero())

        async def fake_orphans(conn):
            return list(orphans)

        monkeypatch.setattr(init_db, "find_orphan_references", fake_orphans)
        monkeypatch.setattr(init_db, "has_active_admin", ok)
        result = init_db.ApplyResult()
        code = _run(init_db.run_plan(
            None, ["baseline", "seeds", "migrations"], mode="hybrid",
            applied_by="t", applied_versions={}, result=result,
        ))
        return seen, code, result

    def test_failed_baseline_skips_seeds_and_migrations(self, monkeypatch) -> None:
        seen, code, result = self._run_plan(monkeypatch, "baseline")
        assert seen == ["baseline"]
        assert code is None and result.failed == 1

    def test_failed_seeds_skip_migrations(self, monkeypatch) -> None:
        seen, _, _ = self._run_plan(monkeypatch, "seed")
        assert seen == ["baseline", "seed"]

    def test_dangling_seed_references_stop_before_migrations(self, monkeypatch) -> None:
        seen, code, result = self._run_plan(
            monkeypatch, "none",
            orphans=["service_bundle_items(zone_id) -> commerce_zones: 1062 row(s)"],
        )
        assert seen == ["baseline", "seed"]
        assert code is None and result.failed == 1

    def test_all_steps_run_when_nothing_fails(self, monkeypatch) -> None:
        seen, code, _ = self._run_plan(monkeypatch, "none")
        assert seen == ["baseline", "seed", "migration"] and code is None


async def _zero() -> int:
    return 0


class _SeqConn:
    """sync_sequences fake: two columns share seq_a; seq_b is already ahead."""

    def __init__(self) -> None:
        self.setvals: list[tuple] = []

    async def fetch(self, sql: str):
        return [
            {"seq": "seq_a", "tbl": "t1", "col": "id"},
            {"seq": "seq_a", "tbl": "t2", "col": "id"},
            {"seq": "seq_b", "tbl": "t3", "col": "id"},
            {"seq": "seq_c", "tbl": "empty", "col": "id"},
        ]

    async def fetchval(self, sql: str):
        maxima = {"t1": 5, "t2": 12, "t3": 3, "empty": None}
        last = {"seq_a": 1, "seq_b": 40}
        for name, value in maxima.items():
            if f"FROM {name}" in sql:
                return value
        for name, value in last.items():
            if f"FROM {name}" in sql:
                return value
        raise AssertionError(sql)

    async def execute(self, sql: str, *args) -> str:
        self.setvals.append(args)
        return "OK"


def test_sync_sequences_moves_forward_only() -> None:
    conn = _SeqConn()
    moved = _run(init_db.sync_sequences(conn))
    assert moved == 1
    assert conn.setvals == [("seq_a", 12)]   # max over both tables; seq_b untouched


# ---------------------------------------------------------------------------
# Committed baseline: structural guard-rails (no database needed)
# ---------------------------------------------------------------------------

class TestBaselineInstallsOnAFreshDatabase:
    @pytest.fixture(scope="class")
    def sql(self) -> str:
        files = init_db.discover_files(init_db.BASELINE_DIR, filetype="baseline")
        assert len(files) == 1
        return files[0].path.read_text(encoding="utf-8")

    def test_pgvector_extension_is_created(self, sql: str) -> None:
        assert 'CREATE EXTENSION IF NOT EXISTS "vector";' in sql

    def test_vector_columns_keep_their_dimension(self, sql: str) -> None:
        import re
        assert not re.search(r'"public"\."vector"(?!\()', sql)

    def test_no_semicolon_before_with_no_data(self, sql: str) -> None:
        assert ";\nWITH NO DATA" not in sql.replace("\r\n", "\n")

    def test_functions_come_before_constraints_and_indexes(self, sql: str) -> None:
        f = sql.index("-- ---------- 5b. Functions ----------")
        assert f < sql.index("-- ---------- 8. CHECK constraints ----------")
        assert f < sql.index("-- ---------- 10. Indexes ----------")
        assert sql.index("SET check_function_bodies = false;") < f

    def test_matview_indexes_follow_the_views(self, sql: str) -> None:
        assert sql.index("-- ---------- 13. Views and materialized views") < sql.index(
            "-- ---------- 15. Materialized view indexes ----------"
        )


def test_orphan_count_sql_matches_composite_keys_and_ignores_nulls() -> None:
    sql = init_db.orphan_count_sql(
        "public.child", "public.parent", ["a_id", 'we"ird'], ["id", "code"],
    )
    assert sql == (
        'SELECT count(*) FROM public.child c WHERE c."a_id" IS NOT NULL AND '
        'c."we""ird" IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.parent p '
        'WHERE c."a_id" = p."id" AND c."we""ird" = p."code")'
    )


class _FkConn:
    async def fetch(self, sql):
        return [
            {"conname": "f1", "child": "cities", "parent": "commerce_zones",
             "child_cols": ["zone_id"], "parent_cols": ["id"]},
            {"conname": "f2", "child": "roles", "parent": "users",
             "child_cols": ["created_by"], "parent_cols": ["id"]},
        ]

    async def fetchval(self, sql):
        return 17 if "FROM cities" in sql else 0


def test_find_orphan_references_reports_only_violated_keys() -> None:
    assert _run(init_db.find_orphan_references(_FkConn())) == [
        "cities(zone_id) -> commerce_zones: 17 row(s)"
    ]


def test_committed_seeds_cover_commerce_zones() -> None:
    names = [f.path.name for f in init_db.discover_files(init_db.SEEDS_DIR, filetype="seed")]
    assert "040_commerce_zones.sql" in names
