"""Numbered migrations, applied in order. The first file is the whole schema (a fresh
database applies it); later files apply on top of it. A `.sql` step runs in one
transaction with its version bump. A `.py` step is a module with `up(conn, db_path)`,
called with no transaction open (so it may ATTACH another file and commit on its own);
it is idempotent, since a crash between its commit and the version bump runs it again.

Every SQLite file (the main db, the notebook's index, optional wire.db, each knowledge
base, auth.db) uses this runner with its own directory, records each applied step in
`schema_migrations`, and keeps its version in the file's header (PRAGMA user_version),
set in the transaction of the migration.

Before a migration changes a file that has data, the file is copied beside it as
<file>.pre-<version>.bak (an online backup, so a running reader is no matter); the
last COPIES_KEPT copies of each file are kept."""
from __future__ import annotations

import contextlib
import importlib.util
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("celine.db")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
NOTEBOOK_MIGRATIONS = MIGRATIONS_DIR / "notebook"
WIRE_MIGRATIONS = MIGRATIONS_DIR / "wire"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.(sql|py)$")
BUSY_MS = 5000          # how long a connection waits for another's lock (core/store.py too)
COPIES_KEPT = 3         # copies made before a migration, per file
_SCHEMA_MIGRATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version INTEGER PRIMARY KEY, "
    "name TEXT NOT NULL, "
    "applied_at TEXT NOT NULL"
    ");"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Failed(RuntimeError):
    """A database this build cannot open or bring to its schema. The message is the whole
    reason and names the copy to go back to when there is one; the file itself is as it
    was before the step that failed (each step is one transaction)."""


def _before(db_path: Path, version: int) -> str:
    """A sentence naming the copy made before the first update past schema `version`
    (`_copy`), "" without one."""
    pattern = re.compile(re.escape(db_path.name) + r"\.pre-(\d+)\.bak$")
    copies = sorted((int(mm.group(1)), q) for q in db_path.parent.iterdir()
                    if (mm := pattern.match(q.name)) and int(mm.group(1)) > version)
    return f" {copies[0][1]} is the file from before that update." if copies else ""


def _migrations(directory: Path | None = None) -> list[tuple[int, Path]]:
    out = []
    for p in sorted((directory or MIGRATIONS_DIR).iterdir()):
        if p.suffix not in (".sql", ".py"):
            continue
        m = _NAME.match(p.name)
        if not m:
            raise RuntimeError(f"migration {p.name} is not NNNN_lower_snake.sql or .py")
        out.append((int(m.group(1)), p))
    versions = [v for v, _ in out]
    if len(set(versions)) != len(versions):
        raise RuntimeError(f"duplicate migration numbers: {versions}")
    return out


def _version(conn: sqlite3.Connection, name: str) -> int:
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    if v == 0 and conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone():
        raise Failed(f"{name} has no schema version; delete it and let Celine "
                     f"build it again.")
    return v


def schema_version(conn: sqlite3.Connection) -> int:
    """celine.db's version, 0 for a fresh one."""
    return _version(conn, "celine.db")


@contextlib.contextmanager
def read_only(path: Path):
    """A read-only connection to a database file, closed after."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
        yield conn
    finally:
        conn.close()


def wire_path(db_path: Path) -> Path:
    """var/wire.db: model request bodies and raw responses, beside celine.db."""
    return db_path.parent / "wire.db"


def notebook_db(db_path: Path) -> Path:
    """var/notebook/.index.db: the index of its notes, beside them (hidden, as every
    notebook walk skips dot entries)."""
    return db_path.parent / "notebook" / ".index.db"


def _has_pending(path: Path, migrations_dir: Path | None = None) -> tuple[bool, int]:
    migrations = _migrations(migrations_dir)
    latest = migrations[-1][0] if migrations else 0
    if not path.is_file():
        return False, latest
    with read_only(path) as conn:
        current = _version(conn, path.name)
    return 0 < current < latest, latest


def migrate_all(db_path: Path, *, wire: bool = False) -> int:
    """celine.db, the notebook's index, and wire.db while wire_log is on, each its own
    chain. -> celine.db's version. Backs up all existing DBs up front whenever any chain
    has pending migrations so cross-DB .py migrations never leave sibling DBs unprotected."""
    targets: list[tuple[Path, Path | None]] = [
        (notebook_db(db_path), NOTEBOOK_MIGRATIONS),
        *(([(wire_path(db_path), WIRE_MIGRATIONS)] if wire else [])),
        (db_path, None),
    ]
    states = [_has_pending(p, d) for p, d in targets]
    if any(has for has, _ in states):
        for (p, _), (_, latest) in zip(targets, states):
            if p.is_file():
                conn = sqlite3.connect(p, isolation_level=None)
                try:
                    conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
                    if _version(conn, p.name) > 0:
                        _copy(conn, p, latest)
                finally:
                    conn.close()
    migrate(notebook_db(db_path), NOTEBOOK_MIGRATIONS)
    if wire:
        migrate(wire_path(db_path), WIRE_MIGRATIONS)
    return migrate(db_path)


def migrate(db_path: Path, migrations_dir: Path | None = None) -> int:
    """Bring the database to the latest schema of `migrations_dir`. Returns the version."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    migrations = _migrations(migrations_dir)
    latest = migrations[-1][0] if migrations else 0

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        # off while tables are rebuilt, or DROP TABLE fires ON DELETE actions; checked after
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
        current = _version(conn, db_path.name)
        if current > latest:
            raise Failed(
                f"{db_path.name} is at schema version {current} and this build knows "
                f"{latest}. Start the release that wrote it.{_before(db_path, latest)}"
            )
        baseline = migrations[0][0] if migrations else 0
        if 0 < current < baseline:
            raise Failed(
                f"{db_path.name} is at schema version {current}, older than "
                f"{migrations[0][1].name} this build starts from; delete it and let Celine "
                f"build it again."
            )
        pending = [(v, p) for v, p in migrations if v > current]
        if pending and current > 0:
            _copy(conn, db_path, latest)
        if current > 0 and not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone():
            applied_at = _now_iso()
            conn.execute("BEGIN")
            try:
                conn.execute(_SCHEMA_MIGRATIONS_DDL)
                conn.executemany(
                    "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) "
                    "VALUES (?, ?, ?)",
                    [(v, p.name, applied_at) for v, p in migrations if v <= current],
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        for version, path in pending:
            try:
                _apply(conn, path, version, db_path)
            except Exception as e:
                at = conn.execute("PRAGMA user_version").fetchone()[0]
                raise Failed(f"{db_path.name} stays at schema version {at}: {path.name} "
                             f"failed ({e}).{_before(db_path, at)}") from e
        return latest
    finally:
        conn.close()


def _copy(conn: sqlite3.Connection, db_path: Path, version: int) -> None:
    """The file as it is, to <file>.pre-<version>.bak beside it (through a temp name, so a
    copy is whole or absent); the older copies past COPIES_KEPT go. A copy already there
    is kept: it is the file before an upgrade that failed part way, the one to go back to."""
    out = db_path.with_name(f"{db_path.name}.pre-{version}.bak")
    if out.exists():
        return
    tmp = out.with_name(out.name + ".tmp")
    tmp.unlink(missing_ok=True)
    dst = sqlite3.connect(tmp)
    try:
        conn.backup(dst)
    finally:
        dst.close()
    tmp.replace(out)
    log.info("copied before migrating", extra={"event": "db.copy", "file": str(out)})
    pattern = re.compile(re.escape(db_path.name) + r"\.pre-(\d+)\.bak$")
    copies = sorted((int(mm.group(1)), q) for q in db_path.parent.iterdir()
                    if (mm := pattern.match(q.name)))
    for _, old in copies[:-COPIES_KEPT]:
        old.unlink()


def _apply(conn: sqlite3.Connection, path: Path, version: int, db_path: Path) -> None:
    """One script and its version bump in one transaction; a `.py` step's `up` first."""
    # LogRecord reserves name/module/filename as extra keys
    log.info("applying migration", extra={"event": "db.migrate", "version": version,
                                          "migration": path.name})
    if path.suffix == ".py":
        spec = importlib.util.spec_from_file_location(f"_migration_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.up(conn, db_path)
        if conn.in_transaction:
            raise RuntimeError(f"migration {path.name} left a transaction open")
        script = f"BEGIN;\n{_SCHEMA_MIGRATIONS_DDL}\nPRAGMA user_version = {int(version)};\n"
    else:
        script = (
            f"BEGIN;\n{path.read_text()}\n"
            f"{_SCHEMA_MIGRATIONS_DDL}\nPRAGMA user_version = {int(version)};\n"
        )
    # executescript() issues an implicit COMMIT first, so BEGIN goes inside the script;
    # the COMMIT comes after schema_migrations and the foreign key check, so a migration
    # that breaks one is rolled back with its version bump
    try:
        conn.executescript(script)
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, name, applied_at) "
            "VALUES (?, ?, ?)",
            (int(version), path.name, _now_iso()),
        )
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise RuntimeError(f"migration {path.name} left {len(broken)} broken "
                               f"foreign key rows: {broken[:3]}")
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
