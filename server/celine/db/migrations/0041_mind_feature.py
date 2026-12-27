"""Mood and thoughts (`mind`) moves from core to a built-in feature that starts off:

- `- When you start on something and when it is done, set your status (mind__set_status).`
  leaves `agent.persona` (it lives in `skills/mind_places.md` now, sent while `mind` is
  on) and records in `text_versions`;
- an already-onboarded install (`settings/features.toml` with `done = true` and no `mind`
  key) gets `mind = true` so its active mood and Daydream schedule keep running;
- an un-onboarded data folder whose `settings/schedules/daydream.toml` still calls
  `mind__think` with `on = true` gets `on = false` and the updated summary.

Run again, it writes nothing."""
from __future__ import annotations

import tomllib
from pathlib import Path

STATUS_LINE = (
    "- When you start on something and when it is done, set your status "
    "(`mind__set_status`).\n"
)
DAYDREAM_SUMMARY = (
    "Thinks and tidies the notes every two hours while you are away. "
    "Turn on Mood and thoughts in Settings, Features first."
)


def changed_persona(persona: str) -> str:
    if STATUS_LINE in persona:
        return persona.replace(STATUS_LINE, "")
    tail = "\n" + STATUS_LINE.rstrip("\n")
    if persona.endswith(tail):
        return persona[:-len(tail)]
    return persona


def _update_daydream(path: Path) -> None:
    if not path.is_file():
        return
    try:
        data = tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, OSError):
        return
    if not isinstance(data, dict):
        return
    if "mind__think" in str(data.get("prompt") or "") and data.get("on", True) is True:
        from celine.settings.files import write_toml
        write_toml(path, {**data, "on": False, "summary": DAYDREAM_SUMMARY})


def up(conn, db_path) -> None:
    from celine import texts
    from celine.settings.files import write_toml

    if conn is not None:
        row = conn.execute("SELECT persona FROM agent WHERE id = 1").fetchone()
        if row is not None and (new := changed_persona(row[0])) != row[0]:
            conn.execute("BEGIN")
            try:
                conn.execute("UPDATE agent SET persona = ? WHERE id = 1", (new,))
                texts.keep(conn, "agent:persona", row[0], new, "")
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    if db_path is None:
        return
    root = Path(db_path).parent
    features_path = root / "settings" / "features.toml"
    onboarded = False
    if features_path.is_file():
        try:
            fdata = tomllib.loads(features_path.read_text())
        except (tomllib.TOMLDecodeError, OSError):
            fdata = None
        if isinstance(fdata, dict) and fdata.get("done") is True:
            onboarded = True
            if "mind" not in fdata:
                write_toml(features_path, {**fdata, "mind": True})

    if not onboarded:
        _update_daydream(root / "settings" / "schedules" / "daydream.toml")
