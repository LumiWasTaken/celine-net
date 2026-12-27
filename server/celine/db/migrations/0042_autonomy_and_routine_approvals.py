"""Autonomy defaults and routine write approvals:

- `missions` gains `paused_at` (when a mission entered `needs_you` or `done`, so the time
  spent waiting on the user is credited to `held_seconds` when it returns to `active`) and
  `sub_agents_base` (the subtree sub-agent count when an ended mission was last resumed by
  the user);
- pre-existing `active` and `needs_you` missions started before `mission_max_hours`
  defaulted to 8 hours get `held_seconds` credited up to migration time (or `paused_at`
  for `needs_you`), so upgrading leaves their 8-hour window ahead of them;
- `routines__write` leaves `settings/approval.toml` `tools`, since `routines__write` asks
  on its own (`kind="routine"`).

Run again, it writes nothing."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tomllib


def _seconds(start: str | None, end: datetime) -> int:
    if not start:
        return 0
    try:
        return max(0, int((end - datetime.fromisoformat(start)).total_seconds()))
    except ValueError:
        return 0


def up(conn, db_path) -> None:
    if conn is not None:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(missions)")}
        if cols and ("paused_at" not in cols or "sub_agents_base" not in cols):
            had_paused = "paused_at" in cols
            now_dt = datetime.now(timezone.utc)
            conn.execute("BEGIN")
            try:
                if not had_paused:
                    conn.execute("ALTER TABLE missions ADD COLUMN paused_at TEXT")
                if "sub_agents_base" not in cols:
                    conn.execute(
                        "ALTER TABLE missions ADD COLUMN sub_agents_base "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                if not had_paused:
                    conn.execute(
                        "UPDATE missions SET paused_at = updated_at "
                        "WHERE status IN ('needs_you', 'done') AND paused_at IS NULL"
                    )
                    rows = conn.execute(
                        "SELECT m.conversation_id, m.status, m.held_seconds, m.created_at, "
                        "c.created_at, m.paused_at FROM missions m "
                        "LEFT JOIN conversations c ON c.id = m.conversation_id "
                        "WHERE m.status IN ('active', 'needs_you')"
                    ).fetchall()
                    for cid, status, held, m_created, c_created, paused_at in rows:
                        end = now_dt
                        if status == "needs_you" and paused_at:
                            try:
                                end = datetime.fromisoformat(paused_at)
                            except ValueError:
                                end = now_dt
                        credited = max(
                            int(held or 0),
                            _seconds(m_created, end),
                            _seconds(c_created, end),
                        )
                        if credited != int(held or 0):
                            conn.execute(
                                "UPDATE missions SET held_seconds = ? WHERE conversation_id = ?",
                                (credited, cid),
                            )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    if db_path is None:
        return
    approval_path = Path(db_path).parent / "settings" / "approval.toml"
    if not approval_path.is_file():
        return
    try:
        data = tomllib.loads(approval_path.read_text())
    except (tomllib.TOMLDecodeError, OSError):
        return
    tools = data.get("tools") if isinstance(data, dict) else None
    if isinstance(tools, list) and "routines__write" in tools:
        from celine.settings.files import write_toml
        write_toml(approval_path, {**data, "tools": [t for t in tools if t != "routines__write"]})
