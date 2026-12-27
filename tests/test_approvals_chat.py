"""An approval in its chat (celine/approvals.py): the request lands in its conversation's
feed and snapshot after the message that made the call, Approve runs it, Deny gives the
tool its denial, a Stop or an answer takes it away everywhere, a restart closes what the
last run left open. In a turn the user waits on it waits for them and holds the turn's
clock; anywhere else it keeps its time. A public share always waits for the user."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import anyio
import pytest
from chat_fixtures import until

from celine import approvals as ap, shares
from celine.boot import load
from celine.conversations import store as conversations, tree, view
from celine.core.services import Services
from celine.guard.owner import _SEAL, Owner
from celine.skills import ToolContext
from celine.skills.shell import Shell
from celine.turns import waiting
from celine.turns.cancel import Token, until_stop

pytestmark = pytest.mark.anyio
OWNER = Owner("test", _SEAL)


async def _chat(store):
    """A conversation with one reply that made call k1; -> (cid, the reply's id)."""
    cid = await conversations.create(store)

    def fn(c):
        m = tree.append(c, store, cid, None, "assistant", "on it", "model", None, "t1")
        c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                  "VALUES('k1', ?, 'me__edit', '{}', 'running')", (m["id"],))
        return m["id"]
    return cid, await store.write(fn)


async def _events(store, cid):
    return await store.read(lambda c: [(r[0], json.loads(r[1])) for r in c.execute(
        "SELECT type, data FROM events WHERE conversation_id=? AND type LIKE 'approval.%' "
        "ORDER BY seq", (cid,))])


def _approvals(store, monkeypatch, ask_for=5):
    monkeypatch.setattr(ap, "ASK_FOR", ask_for)
    return ap.Approvals(SimpleNamespace(user="sam", name="Celine"), store=store)


async def _open(store, cid):
    return (await view.snapshot(store, cid))["approvals"]


async def test_an_ask_lands_in_its_chat_and_approve_takes_it_away(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, mid = await _chat(store)
    task = asyncio.create_task(a.ask("agent", cid, "change the Persona",
                                     detail=("Persona", "New\nI garden."), call="k1"))
    await until(lambda: a.waiting)
    [ask] = await _open(store, cid)
    [aid] = a.waiting
    assert ask == {"id": aid, "kind": "agent", "title": "Celine asks to change the Persona.",
                   "facts": [], "detail": {"title": "Persona", "text": "New\nI garden."},
                   "help": ap.HELP["agent"], "where": "Chat Untitled", "home": "agent",
                   "link": f"/chat/{cid}", "tool_call_id": "k1", "message_id": mid}
    assert await _events(store, cid) == [("approval.asked", {"approval": ask})]
    assert a.decide(aid, True, OWNER)
    assert await task is None
    assert await _open(store, cid) == []
    assert (await _events(store, cid))[-1] == ("approval.closed", {"id": aid})


async def test_deny_is_the_tools_plain_denial_and_takes_it_away(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    task = asyncio.create_task(a.ask("agent", cid, "change the Persona", call="k1"))
    await until(lambda: a.waiting)
    [aid] = a.waiting
    assert a.decide(aid, False, OWNER)
    assert await task == "sam denied it; nothing was done."
    assert await _open(store, cid) == []


async def test_a_stop_ends_the_wait_and_takes_it_away(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    token = Token("t1")
    clock = anyio.CancelScope(deadline=anyio.current_time() + 600)
    waits = waiting.TURN.set(waiting.Turn(interactive=True, clock=clock, token=token))
    try:
        stop = asyncio.create_task(until_stop(
            lambda: a.ask("agent", cid, "change the Persona", call="k1"), token))
        await until(lambda: a.waiting)
        token.cancel()
        stopped, out = await stop
    finally:
        waiting.TURN.reset(waits)
    assert stopped and out is None and not a.waiting
    assert await _open(store, cid) == []


async def test_in_a_turn_the_user_waits_on_it_has_no_time_and_holds_the_clock(store,
                                                                            monkeypatch):
    """ASK_FOR 0 would end it at once; the user's own turn waits for them, and the
    turn's wall clock does not run while it does."""
    a = _approvals(store, monkeypatch, ask_for=0)
    cid, _ = await _chat(store)
    clock = anyio.CancelScope(deadline=anyio.current_time() + 600)
    before = clock.deadline
    waits = waiting.TURN.set(waiting.Turn(interactive=True, clock=clock, token=Token("t1")))
    try:
        task = asyncio.create_task(a.ask("agent", cid, "change the Persona"))
        await until(lambda: a.waiting)
        await until(lambda: clock.deadline == float("inf"))
        [aid] = a.waiting
        assert a.decide(aid, True, OWNER)
        assert await task is None
    finally:
        waiting.TURN.reset(waits)
    assert before <= clock.deadline < float("inf")


async def test_a_background_turn_waits_past_ask_for_and_holds_its_clock(store, monkeypatch):
    """ASK_FOR 0 would end a request outside a turn at once; a mission's or a routine's
    turn waits for the user as theirs does, its wall clock held."""
    a = _approvals(store, monkeypatch, ask_for=0)
    cid, _ = await _chat(store)
    clock = anyio.CancelScope(deadline=anyio.current_time() + 600)
    waits = waiting.TURN.set(waiting.Turn(interactive=False, clock=clock, token=Token("t1")))
    try:
        task = asyncio.create_task(a.ask("agent", cid, "change the Persona"))
        await until(lambda: clock.deadline == float("inf"))
        assert not task.done() and a.roots() == {cid} and a.in_turns() == 1
        [aid] = a.waiting
        assert a.decide(aid, True, OWNER)
        assert await task is None
    finally:
        waiting.TURN.reset(waits)
    assert clock.deadline < float("inf")


async def test_outside_a_turn_silence_ends_it_after_ask_for(store, monkeypatch):
    a = _approvals(store, monkeypatch, ask_for=0)
    cid, _ = await _chat(store)
    got = await a.ask("agent", cid, "change the Persona")
    assert got == "sam did not answer in 1 minute; nothing was done."
    assert await _open(store, cid) == []


async def _notices(store):
    return await store.read(lambda c: [json.loads(r[0]) for r in c.execute(
        "SELECT data FROM global_events WHERE type='notice' ORDER BY id")])


async def test_the_notice_says_who_asks_and_where_and_its_close_replaces_it(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    task = asyncio.create_task(a.ask("agent", cid, "change the Persona", call="k1"))
    await until(lambda: a.waiting)
    [aid] = a.waiting
    assert a.decide(aid, False, OWNER)
    await task
    asked, closed = await _notices(store)
    assert asked == {"kind": "approval", "title": "Celine asks to change the Persona.",
                     "body": "Chat Untitled", "link": f"/chat/{cid}", "tag": f"ask:{aid}"}
    assert closed == {**asked, "body": "Denied.", "closed": True}


async def test_a_stop_closes_the_notice_with_no_answer(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    token = Token("t1")
    clock = anyio.CancelScope(deadline=anyio.current_time() + 600)
    waits = waiting.TURN.set(waiting.Turn(interactive=False, clock=clock, token=token))
    try:
        stop = asyncio.create_task(until_stop(
            lambda: a.ask("agent", cid, "change the Persona", call="k1"), token))
        await until(lambda: a.waiting)
        token.cancel()
        await stop
    finally:
        waiting.TURN.reset(waits)
    assert [(n["body"], n.get("closed")) for n in await _notices(store)] == [
        ("Chat Untitled", None), ("No answer.", True)]


async def test_a_run_whose_time_ran_out_names_the_request_that_waited(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    top = await conversations.for_trigger(store, "run:r1", "Radar")
    task = asyncio.create_task(a.ask("agent", top, "change the Persona"))
    await until(lambda: a.waiting)
    assert a.lapsed(top) == ("The time limit ran out before your answer. "
                             "Celine asks to change the Persona.")
    assert a.lapsed("other") is None
    [aid] = a.waiting
    a.decide(aid, True, OWNER)
    await task


async def test_a_tool_on_require_approval_is_asked_in_its_chat_and_not_twice(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    task = asyncio.create_task(a.ask("tool", cid, "run Persona: edit", call="k1"))
    await until(lambda: a.waiting)
    [card] = await _open(store, cid)
    assert card["kind"] == "tool" and "Settings, Tools" in card["help"]
    [aid] = a.waiting
    a.decide(aid, True, OWNER)
    assert await task is None
    assert await a.ask("agent", cid, "change the Persona", call="k1") is None


async def test_asks_in_two_chats_wait_side_by_side(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    one, _ = await _chat(store)
    two = await conversations.create(store)
    first = asyncio.create_task(a.ask("agent", one, "a"))
    await until(lambda: a.waiting)
    second = asyncio.create_task(a.ask("agent", two, "b"))
    await until(lambda: len(a.waiting) == 2)
    assert (await a.ask("agent", one, "c")).startswith("Another request waits")
    for aid in list(a.waiting):
        a.decide(aid, True, OWNER)
    assert await first is None and await second is None


async def test_a_restart_closes_what_the_last_run_left_open(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    task = asyncio.create_task(a.ask("agent", cid, "change the Persona", call="k1"))
    await until(lambda: a.waiting)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # a crash: the closing event never landed
    await store.write(lambda c: c.execute(
        "DELETE FROM events WHERE type='approval.closed'"))
    assert len(await _open(store, cid)) == 1
    assert await ap.close_left(store) == 1
    assert await _open(store, cid) == []
    assert (await _notices(store))[-1]["body"] == "No answer."


# ---- a public share waits for the user, guard or no guard ------------------------------

class Answers:
    """The approvals of a user who answers `ok` to everything, every request kept."""

    def __init__(self, ok: bool):
        self.ok, self.asked = ok, []

    async def ask(self, kind, conversation, action, *, facts=(), detail=None, why="",
                  ref=None, call=None):
        self.asked.append((kind, action, list(facts), call))
        return None if self.ok else "sam denied it; nothing was done."


@pytest.fixture
def shared(monkeypatch):
    made: list[dict] = []

    async def create(cfg, store, title, *, port=None, path=None, conversation_id=None,
                     public=False, hours=None, device=None):
        row = {"token": "tok", "title": title, "port": port, "path": path,
               "public": public, "ends_at": "2026-10-24T15:00:00.000+00:00"}
        made.append(row)
        return row

    async def state(cfg, store, row):
        return "live"
    monkeypatch.setattr(shares, "create", create)
    monkeypatch.setattr(shares, "state", state)
    monkeypatch.setattr(shares, "link", lambda cfg, row: "http://x/share/tok/")
    return made


def _shell(approvals):
    cfg = load()
    cfg.user = "sam"
    shell = Shell(cfg)
    shell.app = Services(cfg=cfg, approvals=approvals)
    ctx = ToolContext("c1", "t1", "k1", None, cfg, None)  # type: ignore[arg-type]
    return shell, ctx


async def test_a_public_share_waits_for_the_user_and_runs_on_approve(shared):
    yes = Answers(True)
    shell, ctx = _shell(yes)
    out = await shell.share(ctx, title="Snake", port=8000, public=True)
    assert not out.is_error and shared and shared[0]["public"]
    [(kind, action, facts, call)] = yes.asked
    assert (kind, call) == ("share", "k1")
    assert action == 'make "Snake" a public share anyone with the link opens'
    assert facts == [("What", "port 8000"), ("For", "2 hours")]


async def test_a_denied_public_share_is_not_made_and_says_so(shared):
    shell, ctx = _shell(Answers(False))
    out = await shell.share(ctx, title="Snake", port=8000, public=True)
    assert out.is_error and out.content == "sam denied it; nothing was done."
    assert shared == []


async def test_a_private_share_asks_nothing(shared):
    yes = Answers(True)
    shell, ctx = _shell(yes)
    out = await shell.share(ctx, title="Snake", port=8000)
    assert not out.is_error and yes.asked == []


async def test_a_public_share_with_nobody_to_ask_is_not_made(shared):
    shell, ctx = _shell(None)
    out = await shell.share(ctx, title="Snake", port=8000, public=True)
    assert out.is_error and "nobody" in out.content and shared == []


async def test_an_ask_marks_its_place_and_its_row_until_answered(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    task = asyncio.create_task(a.ask("agent", cid, "change the Persona", call="k1"))
    await until(lambda: a.waiting)
    [view] = a.view()
    assert (view["home"], view["link"]) == ("agent", f"/chat/{cid}")
    [row] = await conversations.list(store, asked=a.conversations())
    assert row["state"] == {"tone": "warn", "words": "Waiting for you"}
    [aid] = a.waiting
    assert a.decide(aid, True, OWNER)
    await task
    assert a.view() == [] and a.conversations() == frozenset()
    [row] = await conversations.list(store, asked=a.conversations())
    assert row["state"] != {"tone": "warn", "words": "Waiting for you"}


async def test_two_asks_at_once_in_one_conversation_make_one_card(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    cid, _ = await _chat(store)
    first = asyncio.create_task(a.ask("agent", cid, "change the Persona"))
    second = asyncio.create_task(a.ask("agent", cid, "change the Persona"))
    await until(lambda: a.waiting and (first.done() or second.done()))
    assert len(a.waiting) == 1
    assert (first.result() if first.done() else second.result()).startswith(
        "Another request waits for sam")
    [aid] = a.waiting
    assert a.decide(aid, False, OWNER)
    await asyncio.gather(first, second)
    assert len(await _open(store, cid)) == 0


async def test_an_ask_in_a_sub_agent_marks_its_root_too(store, monkeypatch):
    a = _approvals(store, monkeypatch)
    top = await conversations.for_trigger(store, "run:r1", "Radar")
    sub = await conversations.create(store, agent_of=top, kind="agent")
    task = asyncio.create_task(a.ask("tool", sub, "run Terminals: run a command"))
    await until(lambda: a.waiting)
    assert a.conversations() == {sub, top} and ap.asked(SimpleNamespace(approvals=a)) == {sub, top}
    assert ap.asked(SimpleNamespace()) == frozenset()
    [aid] = a.waiting
    assert a.decide(aid, False, OWNER)
    await task


async def test_routines_write_asks_in_chat_mission_and_routine_run(
        tmp_path, monkeypatch, store):
    from celine.missions import store as missions
    from celine.schedules.runs import Scheduler
    from celine.schedules.skill import Routines
    from settings_fixtures import make_app, scratch

    scratch(tmp_path, monkeypatch)
    cfg = load()
    cfg.user = "sam"
    app = make_app(cfg, store)
    services = app.state.services
    a = ap.Approvals(cfg, store=store)
    services.approvals = a
    services.schedules = Scheduler(services)
    skill = Routines(cfg)
    skill.app = services

    # 1. Interactive chat: tool-level approval does NOT skip the routine diff card,
    # Approve saves the routine, and Deny leaves it untouched.
    cid, mid = await _chat(store)
    a.approved["k1"] = None
    clock = anyio.CancelScope(deadline=anyio.current_time() + 600)
    tok = waiting.TURN.set(waiting.Turn(interactive=True, clock=clock, token=Token("t1")))
    try:
        ctx = ToolContext(cid, "t1", "k1", store, cfg, None)
        task = asyncio.create_task(
            skill.write(ctx, name="digest", label="Digest", prompt="Summarise {{date}}.",
                        time="07:00")
        )
        await until(lambda: a.waiting)
        [card] = await _open(store, cid)
        assert card["kind"] == "routine" and card["message_id"] == mid
        assert card["title"] == f"{cfg.name} asks to create the routine Digest."
        assert card["detail"] == {"title": "Prompt", "text": "Summarise {{date}}."}
        assert {"label": "Schedule", "value": "Daily at 07:00"} in card["facts"]
        [aid] = a.waiting
        assert a.decide(aid, True, OWNER)
        out = await task
        assert not out.is_error and "digest" in services.cfg.schedules

        deny_task = asyncio.create_task(
            skill.write(ctx, name="digest", on=False)
        )
        await until(lambda: a.waiting)
        [card] = await _open(store, cid)
        assert card["facts"] == [{"label": "On", "value": "On \u2192 Off"}]
        assert card["detail"] is None
        [aid] = a.waiting
        assert a.decide(aid, False, OWNER)
        denied = await deny_task
        assert denied.is_error and services.cfg.schedules["digest"].on is True
    finally:
        waiting.TURN.reset(tok)

    # 2. Inside a mission's sub-agent: roots() holds the mission's ceiling while waiting.
    mcid = await conversations.create(store, "Night", kind="mission")
    await missions.create(store, mcid, {"name": "Night", "terminal": "night", "brief": "b"})
    sub = await conversations.create(store, agent_of=mcid, kind="agent")
    tok = waiting.TURN.set(waiting.Turn(interactive=False, clock=clock, token=Token("t2")))
    try:
        m_task = asyncio.create_task(
            skill.write(ToolContext(sub, "t2", "k2", store, cfg, None),
                        name="digest", time="08:30")
        )
        await until(lambda: a.waiting)
        assert a.roots() == {mcid}
        [aid] = a.waiting
        assert a.decide(aid, False, OWNER)
        await m_task
    finally:
        waiting.TURN.reset(tok)

    # 3. Inside a background routine run: lapsed() names the routine write request.
    run_top = await conversations.for_trigger(store, "run:r9", "Growth")
    tok = waiting.TURN.set(waiting.Turn(interactive=False, clock=clock, token=Token("t3")))
    try:
        r_task = asyncio.create_task(
            skill.write(ToolContext(run_top, "t3", "k3", store, cfg, None),
                        name="digest", time="09:00")
        )
        await until(lambda: a.waiting)
        assert a.lapsed(run_top) == (
            f"The time limit ran out before your answer. "
            f"{cfg.name} asks to change the routine Digest."
        )
        [aid] = a.waiting
        assert a.decide(aid, False, OWNER)
        await r_task
    finally:
        waiting.TURN.reset(tok)
