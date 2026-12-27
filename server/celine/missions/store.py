"""Mission rows: plain functions over the store (docs/ARCHITECTURE.md)."""
from __future__ import annotations

import builtins
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from celine import homes
from celine.core.ids import iso, now
from celine.terminals.store import free_name
from ..core.event_types import MISSION_STATE

# its plan is the conversation's (plans/store.py): a row reads it as `plan` (its text),
# `steps` and `step` (the number of the step it is on, None when none is)
FIELDS = ("name", "terminal", "brief", "artifact", "report_to", "until", "min_until", "wake_id",
          "check_in", "status", "note", "held_seconds", "paused_at", "sub_agents_base",
          "started_by")
# what a row reads of its conversation: an unnamed mission is named as a chat is (the
# title role, after its first reply)
_SELECT = ("SELECT m.*, c.title, c.title_auto, c.created_at, c.updated_at, "
           "c.trashed_at, c.archived_at, p.text AS plan, p.steps AS steps "
           "FROM missions m JOIN conversations c ON c.id = m.conversation_id "
           "LEFT JOIN plans p ON p.conversation_id = m.conversation_id ")


async def terminal_name(store, base: str) -> str:
    """The first free name for a mission's terminal (terminals.store.free_name) among
    the open terminal rows and the terminals of missions that are active or need the
    user."""
    def fn(c: sqlite3.Connection) -> str:
        held = {r[0] for r in c.execute("SELECT name FROM terminals WHERE ended_at IS NULL")}
        held |= {r[0] for r in c.execute(
            "SELECT terminal FROM missions WHERE status IN ('active', 'needs_you')")}
        return free_name(base, held)

    return await store.read(fn)


async def get(store, cid: str) -> dict | None:
    return await store.read(lambda c: _row(c, cid))


async def list(store, status: str | None = None,  # noqa: A001
               trashed: bool = False, archived: bool = False) -> list[dict]:
    """Every mission, newest first; `status` narrows (active, needs_you, done, stopped);
    `trashed`: only the ones in the trash, `archived`: only the archived ones, else only
    the others."""
    def fn(c: sqlite3.Connection) -> list[dict]:
        where = ("WHERE c.trashed_at IS NOT NULL " if trashed else
                 "WHERE c.trashed_at IS NULL AND c.archived_at IS " +
                 ("NOT NULL " if archived else "NULL "))
        where += "AND m.status=? " if status else ""
        return [_view(r) for r in c.execute(
            f"{_SELECT}{where}ORDER BY c.created_at DESC", (status,) if status else ())]
    return await store.read(fn)


async def counts(store) -> dict:
    """The numbers the Missions page shows: each status of the list (not archived, not in
    the trash), all of them, and the Archive and the Trash."""
    def fn(c: sqlite3.Connection) -> dict:
        out = {"all": 0, "active": 0, "needs_you": 0, "done": 0, "stopped": 0,
               "archived": 0, "trashed": 0}
        for r in c.execute(
                "SELECT m.status, c.trashed_at IS NOT NULL AS t, c.archived_at IS NOT NULL AS a, "
                "COUNT(*) AS n FROM missions m JOIN conversations c ON c.id = m.conversation_id "
                "GROUP BY 1, 2, 3"):
            if r["t"]:
                out["trashed"] += r["n"]
            elif r["a"]:
                out["archived"] += r["n"]
            else:
                out["all"] += r["n"]
                out[r["status"]] = out.get(r["status"], 0) + r["n"]
        return out
    return await store.read(fn)


def state_event(row: dict) -> dict:
    """`mission.state` on the global feed: a client keeps its list without a refetch."""
    return {"type": MISSION_STATE, "conversation_id": row["conversation_id"],
            "name": row.get("name"), "status": row.get("status"), "note": row.get("note"),
            "until": row.get("until"), "min_until": row.get("min_until"),
            "check_in": row.get("check_in"), "artifact": row.get("artifact"),
            "steps": row.get("steps") or [], "step": row.get("step")}


def _seconds_between(start: str | None, end: str) -> int:
    if not start:
        return 0
    try:
        return max(0, int((datetime.fromisoformat(end) -
                           datetime.fromisoformat(start)).total_seconds()))
    except ValueError:
        return 0


async def create(store, cid: str, fields: dict) -> None:
    """The row of a new mission: name, terminal and brief at least; status
    active unless given."""
    cols = _known(fields)
    ts = now()
    cols.setdefault("status", "active")
    if cols["status"] in ("needs_you", "done") and "paused_at" not in cols:
        cols["paused_at"] = ts
    cols.update(conversation_id=cid, created_at=ts, updated_at=ts)
    names = ", ".join(cols)
    marks = ", ".join("?" * len(cols))
    await store.write(lambda c: c.execute(
        f"INSERT INTO missions({names}) VALUES({marks})", tuple(cols.values())))


async def update(store, cid: str, fields: dict) -> None:
    """The given fields only; updated_at follows."""
    cols = _known(fields)
    if not cols:
        return
    ts = now()
    cols["updated_at"] = ts

    def fn(c: sqlite3.Connection) -> None:
        row_cols = dict(cols)
        if "status" in row_cols and "paused_at" not in row_cols:
            if row_cols["status"] in ("needs_you", "done"):
                cur = c.execute("SELECT paused_at FROM missions WHERE conversation_id=?",
                                (cid,)).fetchone()
                row_cols["paused_at"] = (cur["paused_at"] if cur and cur["paused_at"] else ts)
            else:
                row_cols["paused_at"] = None
        sets = ", ".join(f"{k}=?" for k in row_cols)
        c.execute(f"UPDATE missions SET {sets} WHERE conversation_id=?",
                  (*row_cols.values(), cid))

    await store.write(fn)


def set_status_sync(c: sqlite3.Connection, store, cid: str, status: str, note: str | None,
                    only_from: str | None = None) -> dict | None:
    """Inside a write: the one place a mission's status changes (missions/skill.record
    adds what follows a change), the open pages told. `only_from`: only a mission in that
    status changes. Entering `needs_you` or `done` records `paused_at`; returning from
    either to `active` adds that pause to `held_seconds`. -> its row, None when nothing
    changed."""
    cur = c.execute("SELECT status, held_seconds, paused_at FROM missions WHERE "
                    "conversation_id=? AND status = coalesce(?, status)",
                    (cid, only_from)).fetchone()
    if cur is None:
        return None
    ts = now()
    held = int(cur["held_seconds"] or 0)
    paused_at = cur["paused_at"]
    if status in ("needs_you", "done"):
        if cur["status"] not in ("needs_you", "done") or not paused_at:
            paused_at = ts
    else:
        if status == "active" and cur["status"] in ("needs_you", "done") and paused_at:
            held += _seconds_between(paused_at, ts)
        paused_at = None
    c.execute("UPDATE missions SET status=?, note=?, held_seconds=?, paused_at=?, "
              "updated_at=? WHERE conversation_id=?",
              (status, note, held, paused_at, ts, cid))
    row = _row(c, cid)
    event = state_event(row)
    store.global_event(c, event.pop("type"), event)
    # the user hears of it: it waits for them, it is done, or the app stopped it (its
    # time limit, the note why); their own Stop has no note
    if status in ("needs_you", "done") or (status == "stopped" and note):
        from ..events import notice
        notice(store, c, "mission", row.get("name"),
               note or ("Waiting for you" if status == "needs_you" else "Done"),
               homes.of(c, cid)["link"], f"mission:{cid}")
    return row


def reset_stretch_sync(c: sqlite3.Connection, cid: str) -> None:
    """Inside a write: the user resumes an ended mission (stopped or done), so its
    ceiling and sub-agent budget count from now."""
    r = c.execute("SELECT status, created_at FROM missions WHERE conversation_id=?",
                  (cid,)).fetchone()
    if r is None:
        return
    from ..conversations.store import family
    ts = now()
    held = _seconds_between(r["created_at"], ts)
    paused_at = ts if r["status"] in ("needs_you", "done") else None
    base = len(family(c, cid)) - 1
    c.execute("UPDATE missions SET held_seconds=?, paused_at=?, sub_agents_base=? "
              "WHERE conversation_id=?", (held, paused_at, base, cid))


def _known(fields: dict) -> dict:
    bad = set(fields) - set(FIELDS)
    if bad:
        raise ValueError(f"no such mission field: {', '.join(sorted(bad))}")
    return dict(fields)


def _view(r) -> dict:
    row = dict(r)
    row["plan"] = row["plan"] or ""
    row["steps"] = json.loads(row["steps"] or "[]")
    row["step"] = next((n for n, s in enumerate(row["steps"], 1) if s["state"] == "doing"),
                       None)
    if row.pop("title_auto") and row["title"]:
        row["name"] = row["title"]
    return row


def row_sync(c: sqlite3.Connection, cid: str) -> dict | None:
    """Inside a read or a write: the mission of conversation `cid`, None."""
    return _row(c, cid)


def _row(c: sqlite3.Connection, cid: str) -> dict | None:
    r = c.execute(f"{_SELECT}WHERE m.conversation_id=?", (cid,)).fetchone()
    return _view(r) if r else None


def find_sync(c: sqlite3.Connection, key: str) -> builtins.list[dict]:
    """The missions not in the trash called `key` (case folded: the name missions__list
    shows, or the one it was started with), else those whose conversation id starts
    with it."""
    k = " ".join((key or "").split())
    if not k:
        return []
    named = [_view(r) for r in c.execute(
        f"{_SELECT}WHERE c.trashed_at IS NULL AND (lower(m.name) = lower(?) OR "
        "lower(c.title) = lower(?))", (k, k))]
    return named or [_view(r) for r in c.execute(
        f"{_SELECT}WHERE c.trashed_at IS NULL AND m.conversation_id LIKE ? || '%' "
        "LIMIT 2", (k,))]


# the time limit's notice lands WRAP_UP before it, or a fifth of the time left when that
# is shorter
WRAP_UP = timedelta(minutes=15)
WAKE_TEXT = ("The time limit is in {n} min. Wrap up now: deliver what you have and close "
             "the mission with missions__update(status=\"Done\") and a note on what is "
             "still open.")


async def book_time_limit(intercom, cid: str, until: datetime) -> int:
    """The notice that tells it to wrap up, WRAP_UP before the time limit (a fifth of
    the time left when that is shorter). -> its id."""
    lead = min(WRAP_UP, max(until - datetime.now(timezone.utc), timedelta(0)) / 5)
    text = WAKE_TEXT.format(n=max(1, round(lead.total_seconds() / 60)))
    out = await intercom.send(
        "system:app", f"agent:{cid}", text, kind="notice", due_at=iso(until - lead), data={"time_limit": True, "mission": cid})
    return out["intercom_id"]
