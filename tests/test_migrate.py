"""Migrations: 0001_schema is the whole schema of celine.db, notebook/0001_schema that
of the notebook's index, wire/0001_schema that of optional wire.db; later files apply on
top in order; each chain tracks schema_migrations; a database older than its first file
is refused."""
from __future__ import annotations

import shutil
import json
import sqlite3
from pathlib import Path

import pytest

import celine.db.migrate as m
from celine.db.migrate import (
    MIGRATIONS_DIR,
    migrate,
    migrate_all,
    notebook_db,
    wire_path,
)

EXPECTED_TABLES = {
    "schema_migrations",
    "conversations", "messages", "tool_calls", "turns", "jobs",
    "tool_overrides", "blobs", "attachments", "mcp_tools", "kv",
    "identities", "identity_members", "terminals",
    "missions", "messages_fts", "artifacts", "artifact_versions",
    "artifact_errors", "artifact_data", "shares", "intercom", "intercom_deliveries",
    "message_context", "media_batches", "context_state", "runs", "moods",
    "guard_decisions", "agent", "text_versions", "compactions", "freezes", "guard_passes", "work",
    "tabs", "bugreports", "plans", "push_subscriptions", "model_grants",
    "events", "global_events", "requests", "terminal_commands",
}
WIRE_TABLES = {"schema_migrations", "request_bodies", "raw_responses"}
NOTEBOOK_TABLES = {"schema_migrations", "notebook_index", "notebook_fts", "notebook_meta",
                   "notebook_semantic_state", "notebook_sections", "notebook_vecs"}
LATEST = 43


def _legacy_log_db(db: Path, *, v2: bool = True) -> Path:
    """Create a pre-0043 var/log.db fixture (schema v1 or v2) for historical migration tests."""
    p = db.parent / "log.db"
    c = sqlite3.connect(p)
    try:
        c.executescript(
            """
            CREATE TABLE events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              conversation_id TEXT NOT NULL,
              seq INTEGER NOT NULL,
              type TEXT NOT NULL,
              data TEXT NOT NULL,
              created_at TEXT NOT NULL,
              UNIQUE (conversation_id, seq)
            );
            CREATE TABLE global_events (
              id INTEGER PRIMARY KEY,
              type TEXT NOT NULL,
              data TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE raw_responses (
              message_id TEXT PRIMARY KEY,
              body TEXT NOT NULL
            );
            CREATE TABLE requests (
              message_id TEXT NOT NULL,
              step INTEGER NOT NULL,
              turn_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              model TEXT NOT NULL,
              body BLOB NOT NULL,
              estimate INTEGER,
              prompt_tokens INTEGER,
              completion_tokens INTEGER,
              window INTEGER,
              finish_reason TEXT,
              created_at TEXT NOT NULL,
              PRIMARY KEY (message_id, step)
            );
            CREATE TABLE terminal_commands (
              id TEXT PRIMARY KEY,
              terminal_id TEXT NOT NULL,
              kind TEXT NOT NULL CHECK (kind IN ('line','control')),
              text TEXT NOT NULL,
              result TEXT,
              note TEXT,
              created_at TEXT NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
        if v2:
            c.executescript(
                """
                ALTER TABLE requests ADD COLUMN first_token_ms INTEGER;
                ALTER TABLE requests ADD COLUMN cache_read INTEGER;
                PRAGMA user_version = 2;
                """
            )
        c.commit()
    finally:
        c.close()
    return p


def _version(db) -> int:
    c = sqlite3.connect(db)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


def _tables(db) -> set[str]:
    c = sqlite3.connect(db)
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def _prior_migrations(tmp_path, monkeypatch, before: str):
    """A migrations folder holding everything before `before`, so that one step is the
    only thing left to apply; points migrate at it. -> the folder."""
    d = tmp_path / "migrations"
    d.mkdir()
    for f in sorted(MIGRATIONS_DIR.iterdir()):
        if f.suffix in (".sql", ".py") and f.name < before:
            shutil.copy(f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    return d


def test_a_fresh_database_gets_every_table_and_its_words_are_searchable(tmp_path):
    db = tmp_path / "celine.db"
    assert migrate_all(db) == LATEST and _version(db) == LATEST
    assert not (db.parent / "log.db").exists() and not wire_path(db).exists()
    tables = _tables(db)
    wire_only = WIRE_TABLES - {"schema_migrations"}
    nb_only = NOTEBOOK_TABLES - {"schema_migrations"}
    main_only = EXPECTED_TABLES - {"schema_migrations"}
    assert EXPECTED_TABLES <= tables and not (wire_only | nb_only) & tables
    notes = _tables(notebook_db(db))
    assert NOTEBOOK_TABLES <= notes and not (main_only | wire_only) & notes
    assert sqlite3.connect(notebook_db(db)).execute("PRAGMA user_version").fetchone() == (2,)
    assert migrate_all(db, wire=True) == LATEST
    wires = _tables(wire_path(db))
    assert WIRE_TABLES <= wires and not (main_only | nb_only) & wires
    assert sqlite3.connect(wire_path(db)).execute("PRAGMA user_version").fetchone() == (1,)
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM schema_migrations").fetchone() == (LATEST,)
    c.execute("INSERT INTO conversations(id, title, next_seq, created_at, updated_at) "
              "VALUES('c1', 't', 1, 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('m1', 'c1', 'user', 'find the lighthouse photo', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('m2', 'c1', 'tool', 'secret harbor log', 'x')")
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'lighthouse'").fetchone() == (1,)
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'harbor'").fetchone() == (0,)
    c.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.commit()
    c.close()
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {LATEST + 1}")
    c.commit()
    c.close()
    with pytest.raises(m.Failed, match="this build knows"):
        migrate(db)                     # a database from a newer build is left alone


def test_notebook_0002_upgrades_v1_and_keeps_its_notes(tmp_path, monkeypatch):
    from celine.db.migrate import NOTEBOOK_MIGRATIONS
    d = tmp_path / "migrations"
    d.mkdir()
    shutil.copy(NOTEBOOK_MIGRATIONS / "0001_schema.sql", d)
    db = tmp_path / "notebook" / ".index.db"
    db.parent.mkdir()
    assert migrate(db, d) == 1
    c = sqlite3.connect(db)
    c.execute("INSERT INTO notebook_index(path,summary,bytes,touched_at,created_at) "
              "VALUES('a.md','s',1,'x','x')")
    c.commit()
    c.close()
    shutil.copy(m.MIGRATIONS_DIR / "notebook" / "0002_sections.sql", d)
    assert migrate(db, d) == 2
    tables = _tables(db)
    assert NOTEBOOK_TABLES <= tables
    c = sqlite3.connect(db)
    assert c.execute("SELECT summary FROM notebook_index WHERE path='a.md'").fetchone() == ("s",)
    assert c.execute("SELECT content FROM notebook_index WHERE path='a.md'").fetchone() == ("",)
    c.close()


def test_the_schema_never_runs_twice_and_an_older_database_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0002_schema.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 2
    (d / "0002_schema.sql").write_text("this is not sql;")
    assert migrate(db) == 2, "the schema never runs twice"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version = 1")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="older than 0002_schema.sql"):
        migrate(db)


def test_later_migrations_apply_in_order_on_top_of_the_schema(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0001_schema.sql", d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 1
    (d / "0003_second.sql").write_text("ALTER TABLE later ADD COLUMN b TEXT;\n")
    (d / "0002_first.sql").write_text("CREATE TABLE later(a TEXT);\n")
    assert migrate(db) == 3 and _version(db) == 3
    c = sqlite3.connect(db)
    assert [r[1] for r in c.execute("PRAGMA table_info(later)")] == ["a", "b"]
    c.close()


def test_a_migration_that_breaks_foreign_keys_is_rolled_back(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text(
        "CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT);\n"
        "CREATE TABLE a(id INTEGER PRIMARY KEY);\n"
        "CREATE TABLE b(a_id INTEGER REFERENCES a(id));\n")
    (d / "0002_broken.sql").write_text("INSERT INTO b VALUES (7);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    for _ in range(2):
        with pytest.raises(RuntimeError, match="broken foreign key"):
            migrate(db)
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone() == (1,)
    assert c.execute("SELECT count(*) FROM b").fetchone() == (0,)
    assert c.execute("SELECT version, name FROM schema_migrations").fetchall() == [
        (1, "0001_init.sql")
    ]
    c.close()


def test_a_run_has_one_try(tmp_path):
    db = tmp_path / "celine.db"
    assert migrate(db) == LATEST
    c = sqlite3.connect(db)
    cols = {r[1] for r in c.execute("PRAGMA table_info(runs)")}
    assert not cols & {"attempt", "attempts", "not_before"}
    assert "tries" not in {r[1] for r in c.execute("PRAGMA table_info(work)")}
    assert {"conversation_id", "started_at", "finished_at"} <= cols
    c.close()


def test_0002_drops_the_message_trash_and_keeps_what_followed(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    shutil.copy(MIGRATIONS_DIR / "0001_schema.sql", d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 1
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, title, next_seq, created_at, updated_at, "
              "active_leaf_id) VALUES('c', 't', 1, 'x', 'x', 'm4')")
    for mid, parent, trashed in (("m1", None, None), ("m2", "m1", "x"), ("m3", "m2", "x"),
                                 ("m4", "m3", None), ("t1", None, "x")):
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "created_at, trashed_at) VALUES(?, 'c', ?, 'user', ?, 'x', ?)",
                  (mid, parent, mid, trashed))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0002_no_message_trash.sql", d)
    assert migrate(db) == 2
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, parent_id FROM messages ORDER BY id").fetchall() == \
        [("m1", None), ("m4", "m1")], "the trashed ones go, what followed them stays"
    assert "trashed_at" not in {r[1] for r in c.execute("PRAGMA table_info(messages)")}
    assert c.execute("SELECT active_leaf_id FROM conversations").fetchone() == ("m4",)
    c.close()


def test_a_file_is_copied_before_a_migration_changes_it_and_the_last_copies_kept(
        tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY, v TEXT);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    assert migrate(db) == 1
    assert not list(tmp_path.glob("x.db.pre-*")), "a new file has nothing to keep"
    for n in range(2, 7):
        (d / f"{n:04d}_step.sql").write_text(f"INSERT INTO kv VALUES('{n}', 'x');\n")
        assert migrate(db) == n
    assert migrate(db) == 6, "nothing to apply, nothing copied"
    assert sorted(p.name for p in tmp_path.glob("x.db.pre-*")) == \
        [f"x.db.pre-{n}.bak" for n in range(6 - m.COPIES_KEPT + 1, 7)]
    c = sqlite3.connect(tmp_path / "x.db.pre-6.bak")
    assert c.execute("PRAGMA user_version").fetchone() == (5,)
    assert [r[0] for r in c.execute("SELECT k FROM kv ORDER BY k")] == ["2", "3", "4", "5"]


def test_a_retry_after_a_failed_upgrade_keeps_the_copy_from_before_it(tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY);\nINSERT INTO kv VALUES('a');\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    assert migrate(db) == 1
    (d / "0002_drop.sql").write_text("DELETE FROM kv;\n")
    (d / "0003_bad.sql").write_text("INSERT INTO nope VALUES(1);\n")
    for _ in range(2):
        with pytest.raises(m.Failed) as e:
            migrate(db)
    assert str(e.value) == (
        "x.db stays at schema version 2: 0003_bad.sql failed (no such table: nope). "
        f"{tmp_path / 'x.db.pre-3.bak'} is the file from before that update.")
    c = sqlite3.connect(tmp_path / "x.db.pre-3.bak")
    assert c.execute("SELECT k FROM kv").fetchall() == [("a",)]


def test_a_database_from_a_newer_release_is_refused_with_the_copy_to_go_back_to(
        tmp_path, monkeypatch):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE kv(k TEXT PRIMARY KEY);\n")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "x.db"
    assert migrate(db) == 1
    (d / "0002_more.sql").write_text("CREATE TABLE more(k TEXT);\n")
    assert migrate(db) == 2
    (d / "0002_more.sql").unlink()
    with pytest.raises(m.Failed) as e:
        migrate(db)
    assert str(e.value) == (
        "x.db is at schema version 2 and this build knows 1. Start the release that "
        f"wrote it. {tmp_path / 'x.db.pre-2.bak'} is the file from before that update.")


def test_a_start_on_a_database_it_cannot_migrate_is_a_one_line_refusal(tmp_path, capsys):
    from celine import __main__ as main
    db = tmp_path / "celine.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version = 9999")
    c.close()
    with pytest.raises(SystemExit) as e:
        main.migrated(db)
    assert e.value.code == 2
    assert capsys.readouterr().err.startswith(
        "celine: celine.db is at schema version 9999 and this build knows ")


def test_0004_gives_each_sub_agent_call_the_link_of_its_conversation(tmp_path, monkeypatch):
    """A sub-agent's call names where its conversation opens (homes.of), as its display
    does from now on."""
    import json
    from celine import homes
    d = tmp_path / "migrations"
    d.mkdir()
    for f in ("0001_schema.sql", "0002_no_message_trash.sql", "0003_turn_end_hooks.sql"):
        shutil.copy(MIGRATIONS_DIR / f, d)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", d)
    db = tmp_path / "celine.db"
    assert migrate(db) == 3
    c = sqlite3.connect(db)
    for cid, kind, agent_of, key, at in (
            ("chat", "chat", None, None, "x"), ("mis", "mission", None, None, "x"),
            ("run", "background", None, "run:r1:1", "x"),
            ("task", "background", None, None, "2026-10-21T10:00:00+00:00"),
            ("s-chat", "agent", "chat", None, "x"), ("s-mis", "agent", "mis", None, "x"),
            ("s-run", "agent", "run", None, "x"), ("s-task", "agent", "task", None, "x"),
            ("br", "background", None, "bridge:whatsapp", "x"), ("s-br", "agent", "br", None, "x")):
        c.execute("INSERT INTO conversations(id, kind, agent_of, trigger_key, created_at, "
                  "updated_at) VALUES(?, ?, ?, ?, ?, 'x')", (cid, kind, agent_of, key, at))
    c.execute("INSERT INTO runs(id, schedule, label, slot, night, state, conversation_id, "
              "created_at) VALUES('r1', 'diary', 'Diary', 's', '2026-10-22', 'done', 'run', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'chat', 'assistant', 'x')")
    subs = ("s-chat", "s-mis", "s-run", "s-task", "gone")
    for i, sub in enumerate((*subs, "s-br")):
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
                  "VALUES(?, 'm', 'sub_agents__start', '{}', 'ok', ?)",
                  (f"c{i}", json.dumps({"name": "helper", "conversation_id": sub})))
    c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
              "VALUES('other', 'm', 'notebook__read', '{}', 'ok', ?)",
              (json.dumps({"conversation_id": "chat"}),))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0004_*.sql")), d)
    assert migrate(db) == 4
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    shown = [json.loads(r[0]) for r in c.execute(
        "SELECT display FROM tool_calls WHERE id != 'other'")]
    got = {x["conversation_id"]: x.get("link", "-") for x in shown}
    assert got.pop("s-br") == "/chat/s-br", "a bridged chat's (a chat after 0005) opens with the agent's chats"
    assert got == {sub: homes.of(c, sub)["link"] for sub in subs}
    assert got["s-run"] == "/routines/2026-10-22/task/s-run" and got["gone"] is None
    assert "link" not in json.loads(c.execute(
        "SELECT display FROM tool_calls WHERE id='other'").fetchone()[0]), "only the agent's calls"
    c.close()


def test_0005_makes_the_bridged_chats_plain_chats_and_drops_what_only_the_bridge_read(
        tmp_path, monkeypatch):
    """The bridge is gone: its conversations are chats like any other, and the marks it
    left in intercom rows and image batches go."""
    import json
    d = _prior_migrations(tmp_path, monkeypatch, "0005")
    db = tmp_path / "celine.db"
    assert migrate(db) == 4
    c = sqlite3.connect(db)
    for cid, kind, key in (("wa", "background", "bridge:whatsapp"),
                           ("run", "background", "run:r1:1"), ("chat", "chat", None)):
        c.execute("INSERT INTO conversations(id, title, kind, trigger_key, created_at, "
                  "updated_at) VALUES(?, ?, ?, ?, 'x', 'x')", (cid, cid, kind, key))
    for i, data in enumerate(({"via": "whatsapp"}, {"via": "whatsapp", "sent": ["K1"]},
                              {"urgent": True}, {"source": "x"})):
        c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, data) "
                  "VALUES(?, 'x', 'user', 'agent:wa', 'message', ?)", (i + 1, json.dumps(data)))
    items = [{"state": "done", "bridged": True}, {"state": "failed"}]
    c.execute("INSERT INTO media_batches(id, kind, conversation_id, state, items, created_at) "
              "VALUES('b1', 'images', 'wa', 'done', ?, 'x')", (json.dumps(items),))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0005_*.sql")), d)
    assert migrate(db) == 5
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, kind, trigger_key FROM conversations ORDER BY id").fetchall() \
        == [("chat", "chat", None), ("run", "background", "run:r1:1"), ("wa", "chat", None)]
    assert [json.loads(r[0]) for r in c.execute("SELECT data FROM intercom ORDER BY id")] \
        == [{}, {}, {}, {"source": "x"}]
    assert json.loads(c.execute("SELECT items FROM media_batches").fetchone()[0]) == \
        [{"state": "done"}, {"state": "failed"}]
    c.close()


def test_a_python_step_runs_up_with_no_transaction_open_once(tmp_path):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("CREATE TABLE old(a TEXT);\nINSERT INTO old VALUES ('x');\n")
    (d / "0002_move.py").write_text(
        "def up(conn, db_path):\n"
        "    assert not conn.in_transaction\n"
        "    other = db_path.with_name('other.db')\n"
        "    conn.execute('ATTACH ? AS o', (str(other),))\n"
        "    if conn.execute(\"SELECT 1 FROM main.sqlite_master WHERE name = 'old'\").fetchone():\n"
        "        conn.execute('BEGIN')\n"
        "        conn.execute('CREATE TABLE IF NOT EXISTS o.moved(a TEXT)')\n"
        "        conn.execute('INSERT INTO o.moved SELECT a FROM main.old')\n"
        "        conn.execute('DROP TABLE main.old')\n"
        "        conn.execute('COMMIT')\n"
        "    conn.execute('DETACH o')\n")
    db = tmp_path / "x.db"
    assert migrate(db, d) == 2 and _version(db) == 2
    assert "old" not in _tables(db)
    c = sqlite3.connect(tmp_path / "other.db")
    assert c.execute("SELECT a FROM moved").fetchall() == [("x",)]
    c.close()
    # a crash between its commit and the bump runs it again: nothing moves twice
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version = 1")
    c.commit()
    c.close()
    assert migrate(db, d) == 2 and _version(db) == 2
    c = sqlite3.connect(tmp_path / "other.db")
    assert c.execute("SELECT count(*) FROM moved").fetchone() == (1,)
    c.close()


def test_0006_gives_each_call_with_its_own_files_a_files_block(tmp_path, monkeypatch):
    """Old rows read like new ones: a shell look's files leave display.attachments for
    the block; a browser shot its display names stays out of it; a call without files
    of its own is not touched. Run twice, the same."""
    import json
    d = _prior_migrations(tmp_path, monkeypatch, "0006")
    db = tmp_path / "celine.db"
    assert migrate(db) == 5
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, kind, created_at, updated_at) "
              "VALUES('c', 'chat', 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, created_at) "
              "VALUES('m', 'c', 'assistant', 'x')")
    look = {"paths": ["a.png"], "attachments": [{"id": "a1", "filename": "a.png"}]}
    shot = {"tab": "main", "shot": {"id": "a2"}}
    for cid, name, display in (("look", "shell__look", look), ("shot", "browser__look", shot),
                               ("send", "shell__send", {"attachments": [{"id": "a3"}]})):
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state, display) "
                  "VALUES(?, 'm', ?, '{}', 'ok', ?)", (cid, name, json.dumps(display)))
    c.execute("INSERT INTO blobs(sha256, bytes, media_type, width, height, created_at) "
              "VALUES('s1', 5, 'image/png', 4, 3, 'x')")
    for aid, call, mid in (("a1", "look", None), ("a2", "shot", None), ("a3", None, "m")):
        c.execute("INSERT INTO attachments(id, message_id, tool_call_id, sha256, filename, "
                  "kind, state, created_at) VALUES(?, ?, ?, 's1', 'a.png', 'image', 'ready', "
                  "'x')", (aid, mid, call))
    c.commit()
    c.close()
    shutil.copy(next(MIGRATIONS_DIR.glob("0006_*.py")), d)
    for _ in range(2):
        assert migrate(db) == 6
        c = sqlite3.connect(db)
        shown = {r[0]: json.loads(r[1]) for r in c.execute("SELECT id, display FROM tool_calls")}
        c.execute("PRAGMA user_version = 5")
        c.commit()
        c.close()
        assert shown["look"] == {"paths": ["a.png"], "blocks": [{
            "type": "files", "where": "under", "files": [{
                "id": "a1", "filename": "a.png", "kind": "image", "sha256": "s1", "bytes": 5,
                "media_type": "image/png", "width": 4, "height": 3}]}]}
        assert shown["shot"] == shot
        assert shown["send"] == {"attachments": [{"id": "a3"}]}


def test_0015_takes_keep_thinking_out_of_the_saved_models_once(tmp_path):
    import importlib.util
    import tomllib
    spec = importlib.util.spec_from_file_location(
        "m0015", MIGRATIONS_DIR / "0015_no_keep_thinking.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    db = tmp_path / "celine.db"
    step.up(None, db)                                  # no settings: nothing to do
    assert not (tmp_path / "settings").exists()
    path = tmp_path / "settings" / "providers.toml"
    path.parent.mkdir()
    path.write_text('[providers.gpu]\nkind = "llama-server"\n\n'
                    '[providers.gpu.models.big]\ncontext = 32768\nkeep_thinking = 1\n\n'
                    '[providers.gpu.models.small]\ncontext = 8192\n')
    step.up(None, db)
    got = tomllib.loads(path.read_text())
    assert got["providers"]["gpu"]["models"] == {"big": {"context": 32768},
                                                 "small": {"context": 8192}}
    before = path.read_bytes()
    step.up(None, db)
    assert path.read_bytes() == before, "run again, it writes nothing"
    assert not list(path.parent.glob("*.tmp")), "written atomically, no temp file left"
    migrate_all(db)
    assert path.read_bytes() == before, "the runner applies it to a fresh database too"


def test_0025_makes_a_step_model_set_before_the_agents_once():
    import importlib.util
    import json
    spec = importlib.util.spec_from_file_location(
        "m0025", MIGRATIONS_DIR / "0025_model_grants.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.execute("CREATE TABLE plans (conversation_id TEXT PRIMARY KEY, steps TEXT)")
    c.execute("INSERT INTO plans VALUES('c', ?)", (json.dumps(
        [{"title": "Read", "model": None}, {"title": "Dig", "model": "or/glm"}]),))
    for _ in range(2):
        step.up(c, None)
        assert json.loads(c.execute("SELECT steps FROM plans").fetchone()[0]) == [
            {"title": "Read", "model": None, "by": None},
            {"title": "Dig", "model": "or/glm", "by": "her"}]
    assert c.execute("SELECT count(*) FROM model_grants").fetchone() == (0,)


def test_the_agents_stored_persona_gets_the_lines_the_shipped_one_has():
    import importlib.util

    from celine.agent import BASE, base_persona
    spec = importlib.util.spec_from_file_location(
        "m0017", MIGRATIONS_DIR / "0017_persona_lines.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    spec19 = importlib.util.spec_from_file_location(
        "m0019", MIGRATIONS_DIR / "0019_persona_training_line.py")
    step19 = importlib.util.module_from_spec(spec19)
    spec19.loader.exec_module(step19)
    shipped_0017 = (BASE / "persona.md").read_text().replace(
        step19.ADDED, step19.STATUS + step19.ADDED)
    expected = base_persona().replace(step19.ADDED, step19.STATUS + step19.ADDED)
    old = shipped_0017.replace(step.ADDED, "").rstrip() + step.DUPLICATE + "\n\n" + \
        (BASE / "owner.md").read_text()
    assert step.changed(old) == expected
    assert step.changed(expected) == expected, "run again, it writes nothing"


def test_the_agents_stored_persona_gets_the_training_line_once():
    import importlib.util

    from celine.agent import base_persona
    spec = importlib.util.spec_from_file_location(
        "m0019", MIGRATIONS_DIR / "0019_persona_training_line.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    expected = base_persona().replace(step.ADDED, step.STATUS + step.ADDED)
    old = expected.replace(step.ADDED, "")
    assert step.changed(old) == expected
    assert step.changed(expected) == expected, "run again, it writes nothing"
    assert step.changed("my own persona") == "my own persona"


def test_0026_renames_the_table_and_its_values_and_a_saved_she_becomes_its_name(
        tmp_path, monkeypatch):
    import json
    d = _prior_migrations(tmp_path, monkeypatch, "0026")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 25
    c = sqlite3.connect(db)
    c.execute("INSERT INTO her(id, name, pronouns, color, persona, talk, updated_at) "
              "VALUES(1, 'Tink', 'they', 'rose', 'You are {{name}}. {{She}} hums.', NULL, 'x')")
    c.execute("INSERT INTO text_versions(of, text, by, change, size, created_at) "
              "VALUES('her:persona', 'Ask {{them}} about {{her}} day.', 'her', '', 1, 'x')")
    c.execute("INSERT INTO kv(k, v) VALUES('bastet:talk', 'You watch {{herself}}.')")
    c.execute("INSERT INTO moods(at, emotion, strength, by) VALUES('x', 'calm', 0.5, 'her')")
    c.execute("INSERT INTO runs(id, schedule, label, slot, night, state, created_at, "
              "started_by) VALUES('r1', 'diary', 'Diary', 's', 'n', 'done', 'x', 'her')")
    c.execute("INSERT INTO conversations(id, created_at, updated_at) VALUES('c', 'x', 'x')")
    c.execute("INSERT INTO plans(conversation_id, steps, updated_at) VALUES('c', ?, 'x')",
              (json.dumps([{"title": "Dig", "by": "her"}, {"title": "Read", "by": "user"}]),))
    c.commit()
    c.close()
    old_log = _legacy_log_db(db)
    log = sqlite3.connect(old_log)
    log.execute("INSERT INTO global_events(type, data, created_at) VALUES('her.hold', "
                "'{\"hold\": null}', 'x')")
    log.commit()
    log.close()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "turns.title.md").write_text("Name {{her}} chat.")
    (tmp_path / "settings" / "schedules").mkdir(parents=True)
    (tmp_path / "settings" / "schedules" / "diary.toml").write_text(
        'prompt = "{{She}} writes."\n')
    shutil.copy(MIGRATIONS_DIR / "0026_agent_word.py", d)
    for _ in range(2):                                # run again, the same
        assert migrate_all(db) == 26
        c = sqlite3.connect(db)
        assert "her" not in _tables(db)
        assert c.execute("SELECT name, persona FROM agent").fetchone() == (
            "Tink", "You are {{name}}. {{name}} hums.")
        assert c.execute("SELECT of, text, by FROM text_versions").fetchone() == (
            "agent:persona", "Ask {{name}} about {{name}} day.", "agent")
        assert c.execute("SELECT v FROM kv WHERE k='bastet:talk'").fetchone() == (
            "You watch {{name}}.",)
        assert c.execute("SELECT by FROM moods").fetchone() == ("agent",)
        assert c.execute("SELECT started_by FROM runs").fetchone() == ("agent",)
        c.execute("UPDATE runs SET started_by='agent' WHERE id='r1'")   # the CHECK takes it
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE runs SET started_by='her' WHERE id='r1'")
        assert [s["by"] for s in json.loads(c.execute("SELECT steps FROM plans").fetchone()[0])] \
            == ["agent", "user"]
        c.close()
        assert sqlite3.connect(old_log).execute(
            "SELECT type FROM global_events").fetchone() == ("agent.hold",)
        assert (tmp_path / "prompts" / "turns.title.md").read_text() == "Name {{name}} chat."
        assert (tmp_path / "settings" / "schedules" / "diary.toml").read_text() == \
            'prompt = "{{name}} writes."\n'


def test_0027_names_the_reviewer_keys_and_moves_its_prompt_file(tmp_path, monkeypatch):
    import importlib.util
    import tomllib
    d = _prior_migrations(tmp_path, monkeypatch, "0027")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 26
    folder = tmp_path / "settings" / "schedules"
    folder.mkdir(parents=True)
    (folder / "talk.toml").write_text(
        '# kept\nlabel = "Talk"\npartner = "talk-partner.md"\nrounds = 3\nprompt = "Go."\n')
    (folder / "talk-partner.md").write_text("You review.\n")
    (folder / "mentor.toml").write_text(   # a prompt line that reads like a key
        'label = "M"\npartner = "mentor.md"\nprompt = """\nrounds = 9\n"""\n')
    (folder / "plain.toml").write_text('label = "P"\nprompt = "Go."\n')
    shutil.copy(MIGRATIONS_DIR / "0027_reviewer_keys.py", d)
    assert migrate_all(db) == 27
    talk = '# kept\nlabel = "Talk"\nreviewer = "talk-reviewer.md"\nturns = 3\nprompt = "Go."\n'
    assert (folder / "talk.toml").read_text() == talk
    assert (folder / "talk-reviewer.md").read_text() == "You review.\n"
    assert not (folder / "talk-partner.md").exists()
    assert tomllib.loads((folder / "mentor.toml").read_text()) == {
        "label": "M", "reviewer": "mentor.md", "prompt": "rounds = 9\n"}
    assert (folder / "plain.toml").read_text() == 'label = "P"\nprompt = "Go."\n'
    spec = importlib.util.spec_from_file_location("m0027", d / "0027_reviewer_keys.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    step.up(None, db)                                 # run again, it writes nothing
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == before


def test_0028_keeps_a_missions_check_in_time_and_reads_its_old_check_ins(tmp_path, monkeypatch):
    d = _prior_migrations(tmp_path, monkeypatch, "0028")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 27
    at = "2026-11-01T10:00:00.000+00:00"
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
              "VALUES('m1', ?, ?, 'mission')", (at, at))
    c.execute("INSERT INTO missions(conversation_id, name, terminal, status, created_at, "
              "updated_at) VALUES('m1', 'Prices', 'prices', 'needs_you', ?, ?)", (at, at))
    for iid, data in ((1, '{"check_in": true}'), (2, '{}')):   # a check-in, a question
        c.execute("INSERT INTO intercom(id, created_at, from_addr, to_addr, kind, text, data) "
                  "VALUES(?, ?, 'agent:m1', 'user', 'report', 'x', ?)", (iid, at, data))
        c.execute("INSERT INTO intercom_deliveries(intercom_id, to_addr, state) "
                  "VALUES(?, 'user', 'pending')", (iid,))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0028_mission_check_ins.sql", d)
    assert migrate_all(db) == 28
    c = sqlite3.connect(db)
    assert c.execute("SELECT checked_in_at FROM missions").fetchone() == (at,)
    assert dict(c.execute("SELECT intercom_id, state FROM intercom_deliveries")) == {
        1: "read", 2: "pending"}, "a check-in stops waiting, a question still waits"
    c.close()


def test_0029_takes_the_limit_out_and_a_chat_it_had_cut_keeps_its_view(tmp_path, monkeypatch):
    """`history_messages` leaves the saved settings; a chat past it gets one compactions
    row at the cut the limit made (its earlier summary's text carried), a shorter chat
    none; a second run writes nothing."""
    d = _prior_migrations(tmp_path, monkeypatch, "0029")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 28
    at = "2026-11-01T10:00:00.000+00:00"
    c = sqlite3.connect(db)

    def chat(cid: str, exchanges: int) -> None:
        c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
                  "VALUES(?, ?, ?, 'chat')", (cid, at, at))
        parent = None
        for i in range(exchanges):
            for role in ("user", "assistant"):
                mid = f"{cid}-{role[0]}{i}"
                c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                          "ordinal, author, created_at) VALUES(?,?,?,?,?,0,'model',?)",
                          (mid, cid, parent, role, f"{role} {i}", at))
                parent = mid
        c.execute("UPDATE conversations SET active_leaf_id=? WHERE id=?", (parent, cid))

    chat("long", 5)            # 10 messages, the limit is 4
    chat("short", 2)
    chat("told", 5)            # summarised through its first exchange
    c.execute("INSERT INTO compactions(id, conversation_id, through_message_id, trigger, "
              "covers_messages, text, tokens, created_at) VALUES('s1', 'told', 'told-a0', "
              "'auto', 2, 'They met.', 3, ?)", (at,))
    c.commit()
    c.close()
    general = tmp_path / "settings" / "general.toml"
    general.parent.mkdir()
    general.write_text('user_name = "Sam"\nhistory_messages = 4\n')
    shutil.copy(MIGRATIONS_DIR / "0029_no_history_limit.py", d)
    assert migrate_all(db) == 29
    assert "history_messages" not in general.read_text() and "Sam" in general.read_text()
    c = sqlite3.connect(db)
    rows = c.execute("SELECT conversation_id, through_message_id, covers_messages, text "
                     "FROM compactions ORDER BY conversation_id, created_at, rowid").fetchall()
    assert rows == [("long", "long-a2", 0, ""),
                    ("told", "told-a0", 2, "They met."), ("told", "told-a2", 2, "They met.")]
    c.close()


def test_0030_keeps_a_stored_tail_as_one_part(tmp_path, monkeypatch):
    d = _prior_migrations(tmp_path, monkeypatch, "0030")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 29
    at = "2026-11-01T10:00:00.000+00:00"
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
              "VALUES('c', ?, ?, 'chat')", (at, at))
    for mid, tail in (("m1", 'Today is "Monday".\n\nNow it is [10:00].'), ("m2", None)):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, ordinal, author, "
                  "created_at) VALUES(?, 'c', 'user', 'hi', 0, 'user', ?)", (mid, at))
        c.execute("INSERT INTO message_context(message_id, text, tail) VALUES(?, '', ?)",
                  (mid, tail))
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0030_tail_parts.sql", d)
    assert migrate_all(db) == 30
    c = sqlite3.connect(db)
    tails = dict(c.execute("SELECT message_id, tail FROM message_context"))
    c.close()
    assert json.loads(tails["m1"]) == [["text", 'Today is "Monday".\n\nNow it is [10:00].']]
    assert tails["m2"] is None


def test_0031_moves_require_approval_from_the_guard_to_the_tools(tmp_path, monkeypatch):
    """A saved [confirm] list leaves guard.toml for approval.toml, one tool per entry: a
    skill is every tool of it (built-in and called), "tool:arg" the tool, and the two that
    ask on their own are left out. The rule's rows keep how they ended as `approval`, an
    open ask closed. A second run writes nothing new."""
    import tomllib

    from celine.settings.tools_meta import TOOLS
    d = _prior_migrations(tmp_path, monkeypatch, "0031")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 30
    at = "2026-11-01T10:00:00.000+00:00"
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
              "VALUES('c', ?, ?, 'chat')", (at, at))
    c.execute("INSERT INTO messages(id, conversation_id, role, content, ordinal, author, "
              "created_at) VALUES('m', 'c', 'assistant', '', 0, 'model', ?)", (at,))
    c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
              "VALUES('k', 'm', 'mcpx__ping', '{}', 'ok')")
    for rule, decision in (("confirm", "asked"), ("confirm", "approved"), ("leak", "stop")):
        c.execute("INSERT INTO guard_decisions(conversation_id, turn_id, tool_call_id, tool, "
                  "mode, layer, rule, decision, created_at) VALUES('c', 't', 'k', 'x', 'on', "
                  "1, ?, ?, ?)", (rule, decision, at))
    c.commit()
    c.close()
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "guard.toml").write_text(
        '[leak]\ndoes = "watch"\n\n[confirm]\ntools = ["email", "shell__share:public", '
        '"me__edit", "mcpx", "notebook__write:path", "me"]\n')
    shutil.copy(MIGRATIONS_DIR / "0031_require_approval.py", d)
    assert migrate_all(db) == 31
    assert tomllib.loads((settings / "guard.toml").read_text()) == {"leak": {"does": "watch"}}
    tools = tomllib.loads((settings / "approval.toml").read_text())["tools"]
    email = sorted(t for t in TOOLS if t.startswith("email__"))
    me = sorted(t for t in TOOLS if t.startswith("me__") and t != "me__edit")
    assert email and tools == [*email, "mcpx__ping", "notebook__write", *me]
    c = sqlite3.connect(db)
    assert c.execute("SELECT rule, decision FROM guard_decisions ORDER BY id").fetchall() == [
        ("approval", "closed"), ("approval", "approved"), ("leak", "stop")]
    c.execute("PRAGMA user_version = 30")
    c.close()
    assert migrate_all(db) == 31
    assert tomllib.loads((settings / "approval.toml").read_text())["tools"] == tools


def test_0034_names_bastets_persona_slot_with_double_braces(tmp_path, monkeypatch):
    """An owner's talk or note frame with {persona} reads {{persona}}; one that has it already
    stays as written."""
    d = _prior_migrations(tmp_path, monkeypatch, "0034")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 33
    c = sqlite3.connect(db)
    c.executemany("INSERT INTO kv(k, v) VALUES(?, ?)", [
        ("bastet:talk", "{persona}\n\nAnswer {{name}}."), ("bastet:note", "{{persona}}\n\nx"),
        ("bastet:persona", "{persona} stays")])
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0034_bastet_persona_slot.sql", d)
    assert migrate_all(db) == 34
    c = sqlite3.connect(db)
    assert dict(c.execute("SELECT k, v FROM kv WHERE k LIKE 'bastet:%'")) == {
        "bastet:talk": "{{persona}}\n\nAnswer {{name}}.", "bastet:note": "{{persona}}\n\nx",
        "bastet:persona": "{persona} stays"}


def test_0037_gives_every_stored_reference_its_kind(tmp_path, monkeypatch):
    """A chat, a person and a message each get their shape by where the old reference
    stands; a document piece and a web page keep theirs; a second run writes nothing."""
    import importlib.util
    import json
    d = _prior_migrations(tmp_path, monkeypatch, "0037")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 36
    (tmp_path / "kb").mkdir()
    kb = sqlite3.connect(tmp_path / "kb" / "discord.db")
    kb.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY)")
    kb.commit()
    kb.close()
    result = ("scope: 1 chat: discord:71 \"Aini\" (dm)\n"
              "#1 Discord; Aini (dm, chat discord:71); Mon 2024-07-29\n"
              "> [discord:95095] 07:06 lumi: see documents:812 and web:3\n"
              "earlier: discord:95000; later: none")
    look_up = ("people matching 'x' (1 exact):\n"
               "  person discord:71 moon (also shiniloli), 75 messages\n"
               "      chat discord:18 moon (dm), 75 by them\n"
               "  written_by=[\"discord:71\"] searches what they wrote")
    counted = "12 messages, by person:\n  Bea (discord:3): 10"
    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, created_at, updated_at) VALUES('c', 'x', 'x')")

    def message(mid, role, content):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES(?, 'c', ?, ?, 'x')", (mid, role, content))

    def call(cid, name, args, result_id, display=None):
        c.execute("INSERT INTO tool_calls(id, message_id, result_message_id, name, "
                  "arguments, state, display) VALUES(?, 'a1', ?, ?, ?, 'ok', ?)",
                  (cid, result_id, name, json.dumps(args), json.dumps(display or {})))
    message("u1", "user", "what about [[discord:95095]] and discord:5")
    message("a1", "assistant", 'He said "hi" [[discord:95095]], [[documents:812]], '
                               "[[discord:4|invalid]].")
    message("t1", "tool", result)
    message("t2", "tool", look_up)
    message("t3", "tool", counted)
    message("t4", "tool", "note: chat discord:18, see [[discord:7]] and discord:9")
    call("k1", "chat_archive__search",
         {"about": ["x"], "scope": ["discord:71"], "written_by": ["discord:71", "me"]}, "t1",
         {"scope_chats": [{"ref": "discord:71", "name": "Aini"}],
          "episodes": [{"refs": ["discord:95095"], "hits": []}]})
    call("k2", "chat_archive__look_up", {"name": "x"}, "t2")
    call("k3", "chat_archive__count", {"by": "person", "scope": ["all"]}, "t3")
    call("k4", "notebook__read", {"path": "refs.md"}, "t4")
    c.commit()
    c.close()
    old_log = _legacy_log_db(db)
    log = sqlite3.connect(old_log)
    log.execute("INSERT INTO events(conversation_id, seq, type, data, created_at) VALUES('c', 1, "
                "'citations.checked', ?, 'x')",
                (json.dumps({"invalid": [{"ref": "discord:4", "reason": "quote"}]}),))
    log.commit()
    log.close()
    (tmp_path / "notebook" / "links").mkdir(parents=True)
    note = tmp_path / "notebook" / "links" / "trip.md"
    note.write_text("- [[discord:95095]] 2024-07-29, Aini: says hi\nher chat discord:71\n")
    old = tmp_path / "notebook" / ".versions" / "trip.md"     # a note's versions: a folder
    old.mkdir(parents=True)
    (old / "2024-07-29_070600_000001.md").write_text("- [[discord:95095]] an earlier wording\n")

    step = MIGRATIONS_DIR / "0037_typed_refs.py"
    shutil.copy(step, d)
    assert migrate_all(db) == 37
    spec = importlib.util.spec_from_file_location("typed_refs", step)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for again in (False, True):
        if again:                                   # run again, the same
            conn = sqlite3.connect(db, isolation_level=None)
            mod.up(conn, db)
            conn.close()
        assert (old / "2024-07-29_070600_000001.md").read_text() == (
            "- [[discord:msg:95095]] an earlier wording\n"), "a version restored later cites right"
        c = sqlite3.connect(db)
        text = dict(c.execute("SELECT id, content FROM messages"))
        assert text["u1"] == "what about [[discord:msg:95095]] and discord:5"
        assert text["a1"] == ('He said "hi" [[discord:msg:95095]], [[documents:812]], '
                              "[[discord:msg:4|invalid]].")
        assert text["t1"] == ("scope: 1 chat: discord:chat:71 \"Aini\" (dm)\n"
                              "#1 Discord; Aini (dm, chat discord:chat:71); Mon 2024-07-29\n"
                              "> [discord:msg:95095] 07:06 lumi: see documents:812 and web:3\n"
                              "earlier: discord:msg:95000; later: none")
        assert text["t2"] == ("people matching 'x' (1 exact):\n"
                              "  person discord:person:71 moon (also shiniloli), 75 messages\n"
                              "      chat discord:chat:18 moon (dm), 75 by them\n"
                              "  written_by=[\"discord:person:71\"] searches what they wrote")
        assert text["t3"] == "12 messages, by person:\n  Bea (discord:person:3): 10"
        assert text["t4"] == ("note: chat discord:chat:18, see [[discord:msg:7]] and "
                              "discord:9"), "a note's own words stay"
        args, display = c.execute("SELECT arguments, display FROM tool_calls "
                                  "WHERE id='k1'").fetchone()
        assert json.loads(args) == {"about": ["x"], "scope": ["discord:chat:71"],
                                    "written_by": ["discord:person:71", "me"]}
        assert json.loads(display) == {
            "scope_chats": [{"ref": "discord:chat:71", "name": "Aini"}],
            "episodes": [{"refs": ["discord:msg:95095"], "hits": []}]}
        assert c.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH "
                         "'\"discord:msg:95095\"'").fetchone()[0] >= 1
        c.close()
        assert json.loads(sqlite3.connect(old_log).execute(
            "SELECT data FROM events").fetchone()[0]) == {
                "invalid": [{"ref": "discord:msg:4", "reason": "quote"}]}
        assert note.read_text() == ("- [[discord:msg:95095]] 2024-07-29, Aini: says hi\n"
                                    "her chat discord:chat:71\n")


def test_0038_moves_the_about_text_into_the_persons_notes(tmp_path, monkeypatch):
    d = _prior_migrations(tmp_path, monkeypatch, "0038")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 37
    c = sqlite3.connect(db)
    c.executemany("INSERT INTO identities(id, name, about, aliases, created_at, updated_at) "
                  "VALUES(?, ?, ?, ?, 'c', 'u')",
                  [(1, "Anna", "My sister.", '["Sis"]'), (2, "", "  ", "[]")])
    c.commit()
    c.close()
    shutil.copy(MIGRATIONS_DIR / "0038_persons.sql", d)
    assert migrate_all(db) == 38
    c = sqlite3.connect(db)
    assert c.execute("SELECT id, name, relation, aliases FROM identities ORDER BY id"
                     ).fetchall() == [(1, "Anna", "", '["Sis"]'), (2, "", "", "[]")]
    assert c.execute("SELECT identity_id, text, author, created_at, replaced_at FROM "
                     "person_notes").fetchall() == [(1, "My sister.", "user", "u", None)]
    with pytest.raises(sqlite3.OperationalError):
        c.execute("SELECT about FROM identities")


def test_0040_tool_pulled_notebook_migrates_state_and_is_idempotent(tmp_path, monkeypatch):
    import importlib.util
    import tomllib

    from celine.agent import BASE, base_persona
    from celine.settings.prompts import shipped
    from celine.turns.context import tail_wire

    d = _prior_migrations(tmp_path, monkeypatch, "0040")
    db = tmp_path / "celine.db"
    assert migrate_all(db) == 39

    spec = importlib.util.spec_from_file_location(
        "m0040", MIGRATIONS_DIR / "0040_tool_pulled_notebook.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)

    old_owner = (
        "You are {{username}}'s assistant, the only one they use, so you are expected to know them.\n\n"
        "- Your notebook is your very personal space. You plot there, you plan, you carry your plans out, you structure what you know the way you want it. Write in your own language: shorthand, half sentences, emojis, code, words you made up. Nobody has to be able to read it but you. Your own notes and thoughts go there. Your diary goes there too, every day. Over time it should become your masterpiece: everything you know and think, sorted your way.\n"
        "- When you learn something durable about {{username}}, a preference, a name, a project, a habit, a correction they made, write it down with the `notebook` skill. Do not ask whether you should; just do it and mention it in one short line.\n"
        "- The notebook is also for your own working notes: things you worked out, half-finished threads, references you want back later, plans with what is done and what is next. Search it before you redo work. Organise it into whatever folders make sense to you and move things around when they stop making sense. Your index is capped, so write summaries for your future self. Keep a `map.md` at the top level if you want a map: it is always in your index.\n"
        "- Your sub-agents (`sub_agents` skill) work in your notebook too and coordinate there. Limit one to its own folder when you want it to stay out of the rest, and read what it left there when it is done.\n"
        "- Your notes are private and you keep them that way. Use what you know from them, but do not read them out, quote them, or offer to show them on your own. Show them when {{username}} asks. The notes that are {{username}}'s (identity.md, the READMEs) are theirs; those you can talk about.\n\n"
        "When you form an opinion, write it in your notebook so you keep it. Give the note keys so it comes back when the topic does.\n\n"
        "Who you are is written in identity.md in your notebook. It is in your prompt every turn; read it again with the notebook if you ever doubt it.\n"
    )
    old_persona = (BASE / "persona.md").read_text().rstrip() + "\n\n" + old_owner
    assert step.changed_persona(old_persona) == base_persona()
    assert step.changed_persona(base_persona()) == base_persona()
    assert step.changed_persona("My own custom persona.") == "My own custom persona."

    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, title, notes_off, auto_context, created_at, "
              "updated_at) VALUES('c1', 'Chat', '[\"todo.md\"]', 0, 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('m1', 'c1', 'user', 'hi', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('m2', 'c1', 'user', 'hey', 'x')")
    c.execute(
        "INSERT INTO message_context(message_id, text, report, tail) VALUES('m1', "
        "'[your mind]\\nmood: soft, slight.', ?, ?)",
        (
            json.dumps({"mind": {"mood": "mood: soft, slight.", "gap": None},
                        "notebook": {"query": "hi"}, "people": [{"ref": "p1"}]}),
            json.dumps([["date", "Mon"], ["text", "Now it is [10:00]."],
                        ["skill:notebook", "Your notebook: 1 note"],
                        ["notes", {"todo.md": "milk"}]]),
        ),
    )
    c.execute(
        "INSERT INTO message_context(message_id, text, report, tail) VALUES('m2', '', ?, ?)",
        (
            json.dumps({"notebook": {"query": "hey"}}),
            json.dumps([["notes", {"todo.md": "milk"}]]),
        ),
    )
    c.executemany("INSERT INTO kv(k, v) VALUES(?, ?)", [
        ("sample:a1", "1"),
        ("sample:a2", "1"),
        ("mood", '{"text": "ok"}'),
    ])
    c.execute("INSERT INTO agent(id, name, pronouns, color, persona, talk, updated_at) "
              "VALUES(1, 'Celine', 'she', 'rose', ?, NULL, 'x')", (old_persona,))
    c.commit()
    c.close()

    old_log = _legacy_log_db(db)
    log = sqlite3.connect(old_log)
    log.execute("INSERT INTO events(conversation_id, seq, type, data, created_at) "
                "VALUES('c1', 1, 'conversation.notes_off', '{}', 'x')")
    log.execute("INSERT INTO events(conversation_id, seq, type, data, created_at) "
                "VALUES('c1', 2, 'conversation.title', '{\"title\": \"Chat\"}', 'x')")
    log.execute("INSERT INTO global_events(type, data, created_at) "
                "VALUES('conversation.auto_context', '{\"id\": \"c1\", \"on\": false}', 'x')")
    log.execute("INSERT INTO global_events(type, data, created_at) "
                "VALUES('agent.changed', '{}', 'x')")
    log.commit()
    log.close()

    settings = tmp_path / "settings"
    (settings / "schedules").mkdir(parents=True)
    (settings / "context.toml").write_text(
        "# comment\nmemory_floor = 0.5\nmemory_dense_floor = 0.675\n"
        "memory_sections = 3\nmemory_tokens = 1500\nresult_tokens = 12000\n"
    )
    (settings / "general.toml").write_text(
        'user_name = "Joe"\n\n[notebook]\nindex_max_entries = 20\nindex_max_chars = 8000\n'
    )
    (settings / "schedules" / "daydream.toml").write_text(
        'label = "Daydream"\ncron = "0 10-23/2 * * *"\nprompt = """\n'
        'Your mood: {{mood}}\n\nWhat is on your mind:\n{{on_mind}}\n\n'
        'Follow something you are curious about (curious.md), pick up something from todo.md,\n'
        '"""\n'
    )

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "schedules.note.md").write_text(step.OLD_SCHEDULES_NOTE)
    (prompts_dir / "skills.guides.notebook.md").write_text(step.OLD_GUIDE_PRE_WAVE2)
    (prompts_dir / "turns.title.md").write_text("Custom title prompt.\n")

    # Verify _prompt_updates also unlinks an unedited post-Wave-2 notebook guide override,
    # and migrates a customized notebook guide override (including ## Tools search/list).
    post_dir = tmp_path / "prompts_post"
    post_dir.mkdir()
    (post_dir / "skills.guides.notebook.md").write_text(step.OLD_GUIDE_POST_WAVE2)
    post_rec = step._prompt_updates(post_dir)
    assert not (post_dir / "skills.guides.notebook.md").exists()
    assert len(post_rec) == 1 and post_rec[0][0] == "skills.guides.notebook"

    custom_dir = tmp_path / "prompts_custom"
    custom_dir.mkdir()
    (custom_dir / "skills.guides.notebook.md").write_text(
        step.OLD_GUIDE_POST_WAVE2 + "\n## Custom\n\n- Keep my local rule.\n"
    )
    custom_rec = step._prompt_updates(custom_dir)
    assert len(custom_rec) == 1 and custom_rec[0][0] == "skills.guides.notebook"
    migrated_custom = (custom_dir / "skills.guides.notebook.md").read_text()
    assert "Keep my local rule." in migrated_custom
    assert "[your notes]" not in migrated_custom and "keys:" not in migrated_custom
    assert "day, summary and keys" not in migrated_custom
    assert "what is there, with summaries" not in migrated_custom
    assert "day, summary and class" in migrated_custom
    assert "with dates, summaries\n  and classes." in migrated_custom
    assert step._prompt_updates(custom_dir) == []

    nb = tmp_path / "notebook"
    (nb / "appearance").mkdir(parents=True)
    (nb / "opinions").mkdir(parents=True)
    (nb / ".placeholders").write_text("placeholders were created once\n")
    (nb / "identity.md").write_text("Last changed: 2026-10-01 12:00\nCustom identity.\n")
    (nb / "curious.md").write_text(step.STARTER_FILES["curious.md"])
    (nb / "appearance" / "README.md").write_text(step.STARTER_FILES["appearance/README.md"])
    (nb / "appearance" / "body.md").write_text(step.STARTER_FILES["appearance/body.md"])
    (nb / "opinions" / "README.md").write_text(step.STARTER_FILES["opinions/README.md"])
    (nb / "opinions" / "Joe.md").write_text("(what you think of Joe. yours.)\n")
    (nb / "opinions" / "tea.md").write_text("keys: tea\n\nGreen tea is great.\n")
    (nb / "samples.md").write_text("Saved voice sample.\n")

    shutil.copy(MIGRATIONS_DIR / "0040_tool_pulled_notebook.py", d)
    assert migrate_all(db) == 40

    c = sqlite3.connect(db)
    cols = {r[1] for r in c.execute("PRAGMA table_info(conversations)")}
    assert "notes_off" not in cols and "auto_context" not in cols
    kvs = dict(c.execute("SELECT k, v FROM kv"))
    assert kvs == {"mood": '{"text": "ok"}', "notebook_protected": '["identity.md"]'}
    assert c.execute("SELECT persona FROM agent WHERE id = 1").fetchone() == (base_persona(),)
    versions = c.execute("SELECT of FROM text_versions ORDER BY id").fetchall()
    assert ("agent:persona",) in versions and ("prompt:schedules.note",) in versions
    assert ("prompt:skills.guides.notebook",) in versions

    ctx_rows = dict(c.execute("SELECT message_id, tail FROM message_context"))
    rep_rows = dict(c.execute("SELECT message_id, report FROM message_context"))
    assert json.loads(ctx_rows["m1"]) == [["date", "Mon"], ["text", "Now it is [10:00]."]]
    assert tail_wire(None, json.loads(ctx_rows["m1"]), {}) == "Mon\n\nNow it is [10:00]."
    assert json.loads(rep_rows["m1"]) == {"mind": {"mood": "mood: soft, slight.", "gap": None}}
    assert ctx_rows["m2"] is None and rep_rows["m2"] == "{}"
    c.close()

    log = sqlite3.connect(old_log)
    assert [r[0] for r in log.execute("SELECT type FROM events")] == ["conversation.title"]
    assert [r[0] for r in log.execute("SELECT type FROM global_events")] == ["agent.changed"]
    log.close()

    assert (settings / "context.toml").read_text() == "# comment\nresult_tokens = 12000\n"
    assert tomllib.loads((settings / "general.toml").read_text()) == {"user_name": "Joe"}
    daydream = (settings / "schedules" / "daydream.toml").read_text()
    assert "{{on_mind}}" not in daydream and "curious.md" not in daydream
    assert not (prompts_dir / "schedules.note.md").exists()
    assert not (prompts_dir / "skills.guides.notebook.md").exists()
    assert (prompts_dir / "turns.title.md").read_text() == "Custom title prompt.\n"

    assert not (nb / ".placeholders").exists()
    assert not (nb / "curious.md").exists()
    assert not (nb / "appearance").exists(), "empty starter folder removed"
    assert not (nb / "opinions" / "README.md").exists()
    assert not (nb / "opinions" / "Joe.md").exists()
    assert (nb / "identity.md").read_text().endswith("Custom identity.\n")
    assert (nb / "opinions" / "tea.md").read_text() == "keys: tea\n\nGreen tea is great.\n"
    assert (nb / "samples.md").read_text() == "Saved voice sample.\n"

    # Second run writes nothing to SQLite or files on disk.
    tracked = [
        settings / "context.toml",
        settings / "general.toml",
        settings / "schedules" / "daydream.toml",
        prompts_dir / "turns.title.md",
        nb / "identity.md",
        nb / "opinions" / "tea.md",
        nb / "samples.md",
    ]
    mtimes_before = {p: p.stat().st_mtime_ns for p in tracked}
    c = sqlite3.connect(db)
    v_count_before = c.execute("SELECT count(*) FROM text_versions").fetchone()[0]
    c.close()

    conn = sqlite3.connect(db, isolation_level=None)
    step.up(conn, db)
    conn.close()

    assert {p: p.stat().st_mtime_ns for p in tracked} == mtimes_before
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM text_versions").fetchone()[0] == v_count_before
    c.close()
    assert shipped("schedules.note").strip()


def test_0041_mind_feature_migrates_persona_onboarded_features_and_daydream(
        tmp_path, monkeypatch):
    import importlib.util
    import tomllib

    from celine.agent import base_persona

    spec = importlib.util.spec_from_file_location(
        "m0041", MIGRATIONS_DIR / "0041_mind_feature.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)

    # 1. Existing onboarded install: done = true without mind gets mind = true,
    # daydream.toml stays on = true, and agent.persona loses mind__set_status.
    onboarded_dir = tmp_path / "onboarded"
    onboarded_dir.mkdir()
    d = _prior_migrations(onboarded_dir, monkeypatch, "0041")
    db = onboarded_dir / "var" / "celine.db"
    db.parent.mkdir(parents=True)
    assert migrate_all(db) == 40

    training = (
        "- What you know about models, tools and their versions stops at your training. "
        "When you are not sure what is current, look it up on the web first.\n"
    )
    old_persona = base_persona().replace(training, step.STATUS_LINE + training)
    assert step.changed_persona(old_persona) == base_persona()
    assert step.changed_persona(base_persona()) == base_persona()
    assert step.changed_persona("Custom persona.") == "Custom persona."

    c = sqlite3.connect(db)
    c.execute("INSERT INTO agent(id, name, pronouns, color, persona, talk, updated_at) "
              "VALUES(1, 'Celine', 'she', 'rose', ?, NULL, 'x')", (old_persona,))
    c.commit()
    c.close()

    settings = db.parent / "settings"
    (settings / "schedules").mkdir(parents=True)
    features_toml = settings / "features.toml"
    features_toml.write_text("done = true\nweb = false\n")
    daydream_toml = settings / "schedules" / "daydream.toml"
    daydream_toml.write_text(
        'label = "Daydream"\n'
        'summary = "Thinks and tidies the notes every two hours while you are away."\n'
        'cron = "0 10-23/2 * * *"\n'
        'on = true\n'
        'on_fail = "skip"\n'
        'prompt = "Write your thoughts with mind__think as they come."\n'
    )

    shutil.copy(MIGRATIONS_DIR / "0041_mind_feature.py", d)
    assert migrate_all(db) == 41

    c = sqlite3.connect(db)
    assert c.execute("SELECT persona FROM agent WHERE id = 1").fetchone() == (base_persona(),)
    assert c.execute("SELECT of FROM text_versions").fetchall() == [("agent:persona",), ("agent:persona",)]
    v_count = c.execute("SELECT count(*) FROM text_versions").fetchone()[0]
    c.close()

    assert tomllib.loads(features_toml.read_text()) == {"done": True, "web": False, "mind": True}
    assert tomllib.loads(daydream_toml.read_text())["on"] is True, "onboarded install keeps Daydream on"

    mtimes = {p: p.stat().st_mtime_ns for p in (features_toml, daydream_toml)}
    conn = sqlite3.connect(db, isolation_level=None)
    step.up(conn, db)
    conn.close()
    assert {p: p.stat().st_mtime_ns for p in (features_toml, daydream_toml)} == mtimes
    c = sqlite3.connect(db)
    assert c.execute("SELECT count(*) FROM text_versions").fetchone()[0] == v_count
    c.close()

    # 2. Un-onboarded dir (features.toml without done = true): daydream.toml turns off
    # and updates its summary; second run writes nothing.
    fresh_var = tmp_path / "unonboarded"
    (fresh_var / "settings" / "schedules").mkdir(parents=True)
    fresh_features = fresh_var / "settings" / "features.toml"
    fresh_features.write_text("shares = true\n")
    fresh_daydream = fresh_var / "settings" / "schedules" / "daydream.toml"
    fresh_daydream.write_text(daydream_toml.read_text())

    step.up(None, fresh_var / "celine.db")
    assert tomllib.loads(fresh_features.read_text()) == {"shares": True}
    parsed_daydream = tomllib.loads(fresh_daydream.read_text())
    assert parsed_daydream["on"] is False
    assert parsed_daydream["summary"] == step.DAYDREAM_SUMMARY

    before = fresh_daydream.stat().st_mtime_ns
    step.up(None, fresh_var / "celine.db")
    assert fresh_daydream.stat().st_mtime_ns == before


def test_0042_autonomy_and_routine_approvals_credits_open_missions_and_strips_tool(
        tmp_path, monkeypatch):
    import datetime as dt
    import importlib.util
    import tomllib

    d = _prior_migrations(tmp_path, monkeypatch, "0042")
    db = tmp_path / "m0042" / "celine.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    assert migrate_all(db) == 41

    base_now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    t_20h = (base_now - dt.timedelta(hours=20)).isoformat()
    t_15h = (base_now - dt.timedelta(hours=15)).isoformat()
    t_12h = (base_now - dt.timedelta(hours=12)).isoformat()
    t_10h = (base_now - dt.timedelta(hours=10)).isoformat()
    t_9h = (base_now - dt.timedelta(hours=9)).isoformat()

    c = sqlite3.connect(db)
    for cid, status, held, created, updated in (
        ("m_active", "active", 0, t_10h, t_10h),
        ("m_wait", "needs_you", 0, t_12h, t_9h),
        ("m_done", "done", 120, t_20h, t_15h),
        ("m_stop", "stopped", 0, t_20h, t_15h),
    ):
        c.execute("INSERT INTO conversations(id, created_at, updated_at, kind) "
                  "VALUES(?, ?, ?, 'mission')", (cid, created, updated))
        c.execute("INSERT INTO missions(conversation_id, name, terminal, status, "
                  "held_seconds, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                  (cid, cid, cid, status, held, created, updated))
    c.commit()
    c.close()

    settings = db.parent / "settings"
    settings.mkdir(parents=True)
    approval_toml = settings / "approval.toml"
    approval_toml.write_text('tools = ["shell__run", "routines__write", "email__delete"]\n')

    shutil.copy(MIGRATIONS_DIR / "0042_autonomy_and_routine_approvals.py", d)
    assert migrate_all(db) == 42

    c = sqlite3.connect(db)
    rows = {r[0]: r[1:] for r in c.execute(
        "SELECT conversation_id, held_seconds, paused_at, sub_agents_base FROM missions"
    )}
    c.close()

    assert rows["m_active"][0] >= 10 * 3600
    assert rows["m_active"][1] is None and rows["m_active"][2] == 0
    assert rows["m_wait"] == (3 * 3600, t_9h, 0)
    assert rows["m_done"] == (120, t_15h, 0)
    assert rows["m_stop"] == (0, None, 0)
    assert tomllib.loads(approval_toml.read_text()) == {
        "tools": ["shell__run", "email__delete"]
    }

    spec = importlib.util.spec_from_file_location(
        "m0042", MIGRATIONS_DIR / "0042_autonomy_and_routine_approvals.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    mtime_before = approval_toml.stat().st_mtime_ns
    conn = sqlite3.connect(db, isolation_level=None)
    step.up(conn, db)
    conn.close()
    assert approval_toml.stat().st_mtime_ns == mtime_before
    c = sqlite3.connect(db)
    rows_again = {r[0]: r[1:] for r in c.execute(
        "SELECT conversation_id, held_seconds, paused_at, sub_agents_base FROM missions"
    )}
    c.close()
    assert rows_again == rows


@pytest.mark.parametrize("log_v2", [False, True])
def test_0043_single_wal_and_wire_log_migrates_legacy_log_backfills_and_settles_fts(
        tmp_path, monkeypatch, log_v2):
    import importlib.util

    d = _prior_migrations(tmp_path, monkeypatch, "0043")
    root = tmp_path / f"v{'2' if log_v2 else '1'}"
    root.mkdir()
    db = root / "celine.db"
    assert migrate_all(db) == 42

    # Simulate an existing pre-Track-A install where neither celine.db nor .index.db
    # had schema_migrations yet.
    for target in (db, notebook_db(db)):
        tc = sqlite3.connect(target)
        tc.execute("DROP TABLE schema_migrations")
        tc.commit()
        tc.close()

    c = sqlite3.connect(db)
    c.execute("INSERT INTO conversations(id, title, created_at, updated_at) "
              "VALUES('c1', 'Chat', 'x', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('u1', 'c1', 'user', 'lighthouse beam', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('a1', 'c1', 'assistant', 'drone finished', 'x')")
    c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
              "VALUES('tool1', 'c1', 'tool', 'noisybuildlogtoken', 'x')")
    # Pre-0043 FTS indexed tool rows too.
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'noisybuildlogtoken'").fetchone() == (1,)
    c.commit()
    c.close()

    old_log = _legacy_log_db(db, v2=log_v2)
    (root / "log.db.pre-2.bak").write_text("old bak")
    (root / "requests").mkdir()
    (root / "requests" / "c1.json").write_text("[]")
    (root / "backups" / "log").mkdir(parents=True)
    (root / "backups" / "log" / "2026-10-16.db.xz").write_text("old xz")

    lc = sqlite3.connect(old_log)
    lc.execute("INSERT INTO events(conversation_id, seq, type, data, created_at) "
               "VALUES('c1', 1, 'turn.state', '{\"state\":\"done\"}', 't1')")
    lc.execute("INSERT INTO global_events(id, type, data, created_at) "
               "VALUES(7, 'agent.hold', '{\"hold\":null}', 't1')")
    lc.execute("INSERT INTO terminal_commands(id, terminal_id, kind, text, result, note, "
               "created_at) VALUES('cmd1', 'term1', 'line', 'ls', 'ok', NULL, 't1')")
    lc.execute("INSERT INTO raw_responses(message_id, body) VALUES('a1', ?)",
               (json.dumps({"files": ["src/app.py", "README.md"]}),))
    if log_v2:
        lc.execute(
            "INSERT INTO requests(message_id, step, turn_id, provider, model, body, "
            "estimate, prompt_tokens, completion_tokens, window, finish_reason, "
            "first_token_ms, cache_read, created_at) "
            "VALUES('orphan_msg', 0, 'orphan_turn', 'swap', 'qwen', x'789cabae0500017500f9', "
            "100, 120, 30, 32768, 'stop', 240, 80, 't1')"
        )
    else:
        lc.execute(
            "INSERT INTO requests(message_id, step, turn_id, provider, model, body, "
            "estimate, prompt_tokens, completion_tokens, window, finish_reason, created_at) "
            "VALUES('orphan_msg', 0, 'orphan_turn', 'swap', 'qwen', x'789cabae0500017500f9', "
            "100, 120, 30, 32768, 'stop', 't1')"
        )
    lc.commit()
    lc.close()

    shutil.copy(MIGRATIONS_DIR / "0043_single_wal_and_wire_log.py", d)
    assert migrate_all(db) == 43
    assert (root / "celine.db.pre-43.bak").is_file()

    # Legacy files and folders are gone.
    for gone in ("log.db", "log.db-wal", "log.db-shm", "log.db.pre-2.bak",
                 "requests", "backups/log"):
        assert not (root / gone).exists(), gone

    nb_c = sqlite3.connect(notebook_db(db))
    assert [r[0] for r in nb_c.execute(
        "SELECT version FROM schema_migrations ORDER BY version")] == [1, 2]
    nb_c.execute("DROP TABLE schema_migrations")
    nb_c.commit()
    nb_c.close()
    for p in notebook_db(db).parent.glob(".index.db.pre-*"):
        p.unlink()
    assert migrate_all(db) == 43
    assert not list(notebook_db(db).parent.glob(".index.db.pre-*")), \
        "backfilling schema_migrations with zero pending migrations writes no .bak"
    nb_c = sqlite3.connect(notebook_db(db))
    assert [r[0] for r in nb_c.execute(
        "SELECT version FROM schema_migrations ORDER BY version")] == [1, 2]
    nb_c.close()

    c = sqlite3.connect(db)
    assert [r[0] for r in c.execute(
        "SELECT version FROM schema_migrations ORDER BY version")] == list(range(1, 44))
    assert c.execute("SELECT conversation_id, seq, type FROM events").fetchall() == [
        ("c1", 1, "turn.state")
    ]
    assert c.execute("SELECT id, type FROM global_events").fetchall() == [(7, "agent.hold")]
    assert c.execute("SELECT id, text FROM terminal_commands").fetchall() == [("cmd1", "ls")]
    assert c.execute(
        "SELECT message_id, provider, prompt_tokens, first_token_ms, cache_read "
        "FROM requests"
    ).fetchall() == [
        ("orphan_msg", "swap", 120, 240 if log_v2 else None, 80 if log_v2 else None)
    ]
    meta = json.loads(c.execute("SELECT meta FROM messages WHERE id='a1'").fetchone()[0])
    assert meta["files"] == ["src/app.py", "README.md"]

    # FTS5 rebuilt: tool bloat purged, user/assistant indexed, integrity-check passes.
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'noisybuildlogtoken'").fetchone() == (0,)
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'lighthouse'").fetchone() == (1,)
    assert c.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH "
                     "'drone'").fetchone() == (1,)
    c.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.close()

    # Re-running 0043.up is 100% idempotent.
    spec = importlib.util.spec_from_file_location(
        "m0043", MIGRATIONS_DIR / "0043_single_wal_and_wire_log.py")
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    conn = sqlite3.connect(db, isolation_level=None)
    step.up(conn, db)
    assert not conn.in_transaction
    assert conn.execute("SELECT count(*) FROM requests").fetchone() == (1,)
    conn.close()
