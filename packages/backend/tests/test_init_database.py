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
