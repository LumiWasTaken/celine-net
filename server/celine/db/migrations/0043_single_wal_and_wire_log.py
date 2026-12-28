"""Move operational tables (`events`, `global_events`, `terminal_commands` and
metadata-only `requests`) into `celine.db`, copy rows and drone changed-file lists from
any legacy `var/log.db`, remove `log.db*`, `var/requests/` and `var/backups/log/`, and
switch `messages_fts` to settle-only indexing over `messages_fts_view`."""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL,
  seq             INTEGER NOT NULL,
  type            TEXT NOT NULL,
  data            TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  UNIQUE (conversation_id, seq)
);
CREATE INDEX IF NOT EXISTS events_tail ON events(conversation_id, seq);

CREATE TABLE IF NOT EXISTS global_events (
  id         INTEGER PRIMARY KEY,
  type       TEXT NOT NULL,
  data       TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS requests (
  message_id        TEXT NOT NULL,
  step              INTEGER NOT NULL,
  turn_id           TEXT NOT NULL,
  provider          TEXT NOT NULL,
  model             TEXT NOT NULL,
  estimate          INTEGER,
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  window            INTEGER,
  finish_reason     TEXT,
  first_token_ms    INTEGER,
  cache_read        INTEGER,
  created_at        TEXT NOT NULL,
  PRIMARY KEY (message_id, step)
);
CREATE INDEX IF NOT EXISTS requests_turn ON requests(turn_id);

CREATE TABLE IF NOT EXISTS terminal_commands (
  id          TEXT PRIMARY KEY,
  terminal_id TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('line','control')),
  text        TEXT NOT NULL,
  result      TEXT,
  note        TEXT,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_commands_at ON terminal_commands(created_at DESC);
"""

_FTS_SQL = """
ALTER TABLE messages ADD COLUMN streaming INTEGER NOT NULL DEFAULT 0;

DROP TRIGGER IF EXISTS messages_fts_ai;
DROP TRIGGER IF EXISTS messages_fts_ad;
DROP TRIGGER IF EXISTS messages_fts_au;
DROP TRIGGER IF EXISTS messages_fts_au_ins;
DROP TRIGGER IF EXISTS messages_fts_au_del;
DROP TRIGGER IF EXISTS messages_fts_au_upd;
DROP TABLE IF EXISTS messages_fts;
DROP VIEW IF EXISTS messages_fts_view;

CREATE VIEW messages_fts_view AS
  SELECT rowid, content
    FROM messages
   WHERE streaming = 0 AND role IN ('user', 'assistant');

CREATE VIRTUAL TABLE messages_fts USING fts5(
  content,
  content='messages_fts_view',
  content_rowid='rowid',
  tokenize='porter unicode61'
);

CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages
WHEN new.streaming = 0 AND new.role IN ('user', 'assistant')
BEGIN
  INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
END;

CREATE TRIGGER messages_fts_ad AFTER DELETE ON messages
WHEN old.streaming = 0 AND old.role IN ('user', 'assistant')
BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.rowid, old.content);
END;

CREATE TRIGGER messages_fts_au_ins AFTER UPDATE OF content, streaming, role ON messages
WHEN NOT (old.streaming = 0 AND old.role IN ('user', 'assistant'))
 AND (new.streaming = 0 AND new.role IN ('user', 'assistant'))
BEGIN
  INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
END;

CREATE TRIGGER messages_fts_au_del AFTER UPDATE OF content, streaming, role ON messages
WHEN (old.streaming = 0 AND old.role IN ('user', 'assistant'))
 AND NOT (new.streaming = 0 AND new.role IN ('user', 'assistant'))
BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.rowid, old.content);
END;

CREATE TRIGGER messages_fts_au_upd AFTER UPDATE OF content, streaming, role ON messages
WHEN (old.streaming = 0 AND old.role IN ('user', 'assistant'))
 AND (new.streaming = 0 AND new.role IN ('user', 'assistant'))
 AND old.content IS NOT new.content
BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.rowid, old.content);
  INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
END;

INSERT INTO messages_fts(messages_fts) VALUES ('rebuild');
"""


def _run_script(conn: sqlite3.Connection, sql: str) -> None:
    try:
        conn.executescript(f"BEGIN;\n{sql}\nCOMMIT;\n")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _migrate_old_log(conn: sqlite3.Connection, root: Path) -> None:
    old_log = root / "log.db"
    if old_log.is_file():
        conn.execute("ATTACH DATABASE ? AS old_log", (str(old_log),))
        try:
            old_tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM old_log.sqlite_master WHERE type='table'"
                )
            }
            req_cols = (
                {r[1] for r in conn.execute("PRAGMA old_log.table_info(requests)")}
                if "requests" in old_tables else set()
            )
            conn.execute("BEGIN")
            if "events" in old_tables:
                conn.execute(
                    "INSERT OR IGNORE INTO main.events("
                    "id, conversation_id, seq, type, data, created_at) "
                    "SELECT id, conversation_id, seq, type, data, created_at "
                    "FROM old_log.events"
                )
            if "global_events" in old_tables:
                conn.execute(
                    "INSERT OR IGNORE INTO main.global_events(id, type, data, created_at) "
                    "SELECT id, type, data, created_at FROM old_log.global_events"
                )
            if "terminal_commands" in old_tables:
                conn.execute(
                    "INSERT OR IGNORE INTO main.terminal_commands("
                    "id, terminal_id, kind, text, result, note, created_at) "
                    "SELECT id, terminal_id, kind, text, result, note, created_at "
                    "FROM old_log.terminal_commands"
                )
            if "requests" in old_tables:
                ft = "first_token_ms" if "first_token_ms" in req_cols else "NULL"
                cr = "cache_read" if "cache_read" in req_cols else "NULL"
                conn.execute(
                    "INSERT OR IGNORE INTO main.requests("
                    "message_id, step, turn_id, provider, model, estimate, prompt_tokens, "
                    "completion_tokens, window, finish_reason, first_token_ms, cache_read, "
                    "created_at) "
                    f"SELECT message_id, step, turn_id, provider, model, estimate, "
                    f"prompt_tokens, completion_tokens, window, finish_reason, {ft}, {cr}, "
                    f"created_at FROM old_log.requests"
                )
            if "raw_responses" in old_tables:
                conn.execute(
                    "UPDATE main.messages "
                    "SET meta = json_set(coalesce(meta, '{}'), '$.files', "
                    "json_extract(r.body, '$.files')) "
                    "FROM old_log.raw_responses r "
                    "WHERE r.message_id = main.messages.id "
                    "AND json_valid(r.body) "
                    "AND json_type(r.body, '$.files') = 'array'"
                )
            conn.execute("COMMIT")
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.execute("DETACH DATABASE old_log")

    for suffix in ("", "-wal", "-shm", "-journal"):
        (root / f"log.db{suffix}").unlink(missing_ok=True)
    for bak in root.glob("log.db.pre-*.bak*"):
        bak.unlink(missing_ok=True)
    shutil.rmtree(root / "requests", ignore_errors=True)
    shutil.rmtree(root / "backups" / "log", ignore_errors=True)


def up(conn: sqlite3.Connection, db_path: Path) -> None:
    db_path = Path(db_path)
    _run_script(conn, _TABLES_SQL)
    _migrate_old_log(conn, db_path.parent)
    msg_cols = {r[1] for r in conn.execute("PRAGMA main.table_info(messages)")}
    if "streaming" not in msg_cols:
        _run_script(conn, _FTS_SQL)
