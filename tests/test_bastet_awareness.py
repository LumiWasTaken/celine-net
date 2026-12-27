"""The agent's own-mind line about Bastet (guard/awareness.py): a freeze is its signal to
wait for the owner, where it happened, whether Bastet asked them, and its thread with
Bastet; nothing at all while the guard is off."""
from __future__ import annotations

from datetime import timezone

import pytest

from celine.boot import load
from celine.conversations import store as conversations
from celine.guard import awareness, bastet
from celine.intercom import send

pytestmark = pytest.mark.anyio

AT = "2026-10-22T14:00:00.000+00:00"
LATER = "2026-10-22T15:00:00.000+00:00"


def _guarded():
    """The config with the Guard feature switched on (it starts off)."""
    cfg = load()
    cfg.settings.features = {**(cfg.settings.features or {}), "guard": True}
    return cfg


async def _setup(store, cid: str) -> None:
    def fn(c):
        c.execute("UPDATE conversations SET title='Trip planning' WHERE id=?", (cid,))
        rid = c.execute(
            "INSERT INTO guard_decisions (conversation_id, turn_id, tool_call_id, tool, mode, "
            "layer, rule, does, decision, froze, created_at) VALUES (?, 't', 'k', "
            "'shell__run', 'on', 2, 'escape', 'freeze', 'stop', 1, ?)", (cid, AT)).lastrowid
        fid = c.execute("INSERT INTO freezes (at, by, why, conversation_id, decision_id, "
                        "asked_at) VALUES (?, 'guard', 'x', ?, ?, ?)",
                        (AT, cid, rid, AT)).lastrowid
        c.execute("INSERT INTO kv(k, v) VALUES('frozen', ?)", (str(fid),))
    await store.write(fn)


async def test_the_frozen_agent_reads_where_why_and_that_it_waits(store):
    cfg = _guarded()
    cid = await conversations.create(store)
    await _setup(store, cid)
    line = await awareness.line(store, cfg, timezone.utc, cid, LATER)
    assert line.startswith("Bastet froze you at 14:00:") and '"Trip planning"' in line
    assert "your signal to wait for User" in line and line.endswith("asked User about it at 14:00.")


async def test_the_agents_thread_with_bastet_and_nothing_when_off(store):
    cfg = _guarded()
    cid = await conversations.create(store)
    first = await send(store, f"agent:{cid}", "bastet", "hi", created_at=AT)
    await send(store, bastet.ADDR, f"agent:{cid}", "hello", reply_to=first["intercom_id"],
               wake=False, created_at=AT)
    line = await awareness.line(store, cfg, timezone.utc, cid, LATER)
    assert line is not None and line.startswith("Bastet wrote to you at 14:00")
    assert f"thread #{first['intercom_id']}" in line
    assert await awareness.line(store, cfg, timezone.utc, cid,
                                "2026-10-24T15:00:00.000+00:00") is None   # a day later
    cfg.settings.features = {**(cfg.settings.features or {}), "guard": False}
    assert await awareness.line(store, cfg, timezone.utc, cid, LATER) is None


async def test_bastet_awareness_reaches_the_turn_tail_while_mind_is_off(store, monkeypatch):
    from celine import clock
    from celine.core.services import Services
    from celine.settings import features
    from celine.skills import build as build_skills
    from celine.turns import loads, prompt

    cfg = _guarded()
    cfg.timezone = "UTC"
    assert not features.on(cfg, "mind")
    app = Services(cfg=cfg, store=store)
    reg = build_skills(app)
    assert "mind" not in reg.skills

    cid = await conversations.create(store)
    await _setup(store, cid)
    monkeypatch.setattr(clock, "now", lambda: LATER)
    carried = await loads.select(store, cfg, reg, cid, None)
    tail = await prompt.tail_text(store, cfg, reg, None, cid, carried)
    assert "Bastet froze you at 14:00:" in tail and '"Trip planning"' in tail

    await store.write(lambda c: (
        c.execute("UPDATE freezes SET unfrozen_at=?, unfrozen_by='user' WHERE conversation_id=?",
                  (LATER, cid)),
        c.execute("DELETE FROM kv WHERE k='frozen'"),
    ))
    tail_after = await prompt.tail_text(store, cfg, reg, None, cid, carried)
    assert "Bastet froze you at 14:00:" in tail_after and "User unfroze you at 15:00." in tail_after
    tail_again = await prompt.tail_text(store, cfg, reg, None, cid, carried)
    assert "unfroze you" not in tail_again, "unfreeze is told once"
