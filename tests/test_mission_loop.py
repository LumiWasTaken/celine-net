"""The mission loop (missions/watch.py, missions__wait, the time limit, check-ins): a night
mission neither ends early nor burns time."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_plans import Replies, _calls
from chat_fixtures import user_says

from celine.backends.base import Done, TextDelta
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.core.bus import EventBus
from celine.core.ids import iso
from celine.intercom import Intercom
from celine.missions import store as missions, watch
from celine.missions.store import book_time_limit
from celine.missions.skill import Missions, stop
from celine.plans import store as plans
from celine.skills import Registry, ToolContext
from celine.turns import store as turns
from celine.turns.cancel import Token
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio
LATER = "2999-01-01T00:00:00.000+00:00"
PAST = "2000-01-01T00:00:00.000+00:00"


async def _mission(store, intercom, until=None, report_to=None, check_in=None) -> str:
    cid = await conversations.create(store, "Night", kind="mission")
    await missions.create(store, cid, {"name": "Night", "terminal": "night", "brief": "b",
                                       "until": until, "report_to": report_to,
                                       "check_in": check_in})
    if until:
        wake = await book_time_limit(intercom, cid, datetime.fromisoformat(until))
        await missions.update(store, cid, {"wake_id": wake})
    return cid


async def _ended_turn(store, intercom, cid: str, tool: bool = False) -> str:
    """A turn of `cid` started by a message and ended done; with `tool` it called one."""
    tid = (await intercom.send("user", f"agent:{cid}", "go", kind="brief"))["turn_id"]
    await _end(store, tid, tool)
    return tid


async def _end(store, tid: str, tool: bool = False) -> None:
    def fn(c):
        c.execute("UPDATE turns SET state='done' WHERE id=?", (tid,))
        if tool:
            cid = c.execute("SELECT conversation_id FROM turns WHERE id=?",
                            (tid,)).fetchone()[0]
            c.execute("INSERT INTO messages(id, conversation_id, role, content, turn_id, "
                      "created_at) VALUES(?, ?, 'assistant', '', ?, ?)",
                      (f"a-{tid}", cid, tid, PAST))
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                      "VALUES(?, ?, 'shell__run', '{}', 'ok')", (f"tc-{tid}", f"a-{tid}"))
    await store.write(fn)


async def _sent(store, cid: str) -> list[tuple[str, dict]]:
    """What the app said to mission `cid`, oldest first, the time limit aside."""
    return await store.read(lambda c: [(r[0], json.loads(r[1])) for r in c.execute(
        "SELECT text, data FROM intercom WHERE to_addr=? AND from_addr='system:app' AND "
        "json_extract(data, '$.time_limit') IS NULL ORDER BY id", (f"agent:{cid}",))])


async def test_a_mission_with_a_time_limit_still_goes_on_when_the_agent_stops(store):
    """The time limit's notice waits hours away: it is no wake that keeps it quiet."""
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    cid = await _mission(store, intercom, until=LATER)
    await plans.save(store, cid, "", plans.clean(["Read", "Write"]))
    tid = await _ended_turn(store, intercom, cid)
    assert await watch.check(app, cid, tid) == "line"
    assert [t for t, _ in await _sent(store, cid)] == [watch.KEEP_GOING]
    assert (await missions.get(store, cid))["status"] == "active"


async def test_the_time_limit_tells_the_agent_to_wrap_up_before_it(store):
    intercom = Intercom(store)
    until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    cid = await _mission(store, intercom, until=iso(until))
    row = await missions.get(store, cid)
    due, text = await store.read(lambda c: tuple(c.execute(
        "SELECT due_at, text FROM intercom WHERE id=?", (int(row["wake_id"]),)).fetchone()))
    assert due == iso(until - timedelta(minutes=15))
    assert text.startswith("The time limit is in 15 min. Wrap up now")

    short = await _mission(store, intercom, until=iso(datetime.now(timezone.utc)
                                                       + timedelta(minutes=5)))
    row = await missions.get(store, short)
    text = await store.read(lambda c: c.execute(
        "SELECT text FROM intercom WHERE id=?", (int(row["wake_id"]),)).fetchone()[0])
    assert text.startswith("The time limit is in 1 min."), "a fifth of a short limit"


async def test_past_the_time_limit_one_line_says_close_it_then_it_needs_you(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    cid = await _mission(store, intercom)
    await missions.update(store, cid, {"until": PAST})
    await plans.save(store, cid, "", plans.clean([{"title": "Read", "state": "done"}]))
    tid = await _ended_turn(store, intercom, cid, tool=True)
    assert await watch.check(app, cid, tid) == "line", "even with every step done"
    (text, data), = await _sent(store, cid)
    assert text == watch.OVER and data["over"] and data["keep_going"]

    nxt = await store.read(lambda c: c.execute(
        "SELECT turn_id FROM intercom_deliveries d JOIN intercom i ON i.id = d.intercom_id "
        "WHERE i.text=?", (watch.OVER,)).fetchone()[0])
    await _end(store, nxt, tool=True)              # it worked on instead of closing it
    assert await watch.check(app, cid, nxt) == "needs_you"
    row = await missions.get(store, cid)
    assert (row["status"], row["note"]) == ("needs_you", watch.PAST)
    assert len(await _sent(store, cid)) == 1, "no second line past the limit"


async def test_the_agent_waits_until_a_time_and_nothing_wakes_it_before(store):
    cfg = load()
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    cid = await _mission(store, intercom, until=LATER)
    await plans.save(store, cid, "", plans.clean(["Download", "Train"]))
    skill = Missions(cfg)
    skill.app = app
    ctx = ToolContext(cid, "t", "k", store, cfg, None)
    assert (await skill.wait(ctx, why="the download")).is_error, "in or at"
    before = datetime.now(timezone.utc)
    out = await skill.wait(ctx, why="the download ends, start the training", in_="20 min")
    after = datetime.now(timezone.utc)
    assert not out.is_error and out.content.startswith("You wake ")
    assert "time limit" not in out.content, "the limit is later"
    first = out.display["due_at"]
    assert iso(before + timedelta(minutes=20)) <= first <= iso(after + timedelta(minutes=20))
    out = await skill.wait(ctx, why="the download, again", in_="40 min")
    rows = await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT from_addr, text, cancelled_at IS NOT NULL FROM intercom WHERE "
        "json_extract(data, '$.wait') ORDER BY id")])
    assert rows == [(f"agent:{cid}", "the download ends, start the training", 1),
                    (f"agent:{cid}", "the download, again", 0)], "a new wait replaces it"

    tid = await _ended_turn(store, intercom, cid)
    assert await watch.check(app, cid, tid) is None, "its wake is set: no line"
    assert await _sent(store, cid) == []

    soon = await _mission(store, intercom)
    await missions.update(store, soon, {"until": iso(datetime.now(timezone.utc)
                                                     + timedelta(hours=1))})
    row = await missions.get(store, soon)
    wake = await book_time_limit(intercom, soon, datetime.fromisoformat(row["until"]))
    await missions.update(store, soon, {"wake_id": wake})
    out = await skill.wait(ToolContext(soon, "t", "k", store, cfg, None), why="x",
                           in_="3 h")
    assert "The time limit's notice wakes you first" in out.content


async def test_a_wait_ends_its_turn(store):
    cfg = load()
    intercom = Intercom(store)
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean(["Download", "Train"]))
    skill = Missions(cfg)
    skill.app = SimpleNamespace(store=store, intercom=intercom)
    reg = Registry(cfg)
    reg.add(skill)
    b = Replies([[TextDelta("The download takes a while."),
                  *_calls(("missions__wait", {"why": "the download", "in": "30 min"}))],
                 [TextDelta("never reached"), Done(reason="stop")]])
    await user_says(store, cid, "go")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, b, EventBus(), Token(turn["id"]), reg)
    assert len(b.calls) == 1, "the wait ended the turn though a step is open"
    assert await store.read(lambda c: c.execute(
        "SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0]) == "done"


async def test_done_with_an_open_step_needs_a_note(store):
    cfg = load()
    intercom = Intercom(store)
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean(["Read", "Write", "Check"]))
    skill = Missions(cfg)
    skill.app = SimpleNamespace(store=store, intercom=intercom)
    ctx = ToolContext(cid, "t", "k", store, cfg, None)
    out = await skill.update(ctx, status="Done")
    assert out.is_error and out.content.startswith("Step 1, 2, 3 of your plan is still open")
    assert (await missions.get(store, cid))["status"] == "active"
    out = await skill.update(ctx, status="Done", note="the brief changed, only Read counts")
    assert not out.is_error and (await missions.get(store, cid))["status"] == "done"


async def test_check_ins_go_where_it_reports_on_its_cadence(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    chat = await conversations.create(store, "Her chat")
    cid = await _mission(store, intercom, report_to=chat, check_in=30)
    quiet = await _mission(store, intercom)                    # no check-in: none
    await plans.save(store, cid, "", plans.clean(["Read the docs", "Build"]))
    await missions.update(store, cid, {"note": "Two docs left."})
    start = datetime.fromisoformat((await missions.get(store, cid))["created_at"])

    assert await watch.check_ins(app, start + timedelta(minutes=29)) == []
    assert await watch.check_ins(app, start + timedelta(minutes=30)) == [cid]
    assert await watch.check_ins(app, start + timedelta(minutes=45)) == []
    await plans.save(store, cid, "", plans.clean([{"title": "Read the docs",
                                                    "state": "done"}, "Build"]))
    assert await watch.check_ins(app, start + timedelta(minutes=61)) == [cid]
    said = await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT from_addr, to_addr, kind, wake, text FROM intercom WHERE "
        "json_extract(data, '$.check_in') ORDER BY id")])
    assert said == [
        (f"agent:{cid}", f"agent:{chat}", "report", 0,
         "Mission Night: step 1 of 2, Read the docs. Two docs left."),
        (f"agent:{cid}", f"agent:{chat}", "report", 0,
         "Mission Night: step 2 of 2, Build. Two docs left.")]
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM turns WHERE conversation_id=?", (chat,)).fetchone()[0]) == 0

    await store.write(lambda c: missions.set_status_sync(c, store, cid, "needs_you", "x"))
    assert await watch.check_ins(app, start + timedelta(hours=5)) == [], "active only"
    assert quiet not in await watch.check_ins(app, start + timedelta(hours=5))


async def test_a_check_in_to_the_user_is_a_notice_that_opens_the_mission(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    cid = await _mission(store, intercom, check_in=30)
    await plans.save(store, cid, "", plans.clean(["Read the docs", "Build"]))
    start = datetime.fromisoformat((await missions.get(store, cid))["created_at"])
    updated = (await missions.get(store, cid))["updated_at"]

    assert await watch.check_ins(app, start + timedelta(minutes=30)) == [cid]
    assert await watch.check_ins(app, start + timedelta(minutes=45)) == [], "its cadence"
    assert await watch.check_ins(app, start + timedelta(minutes=60)) == [cid]
    notices = await store.read(lambda c: [json.loads(r[0]) for r in c.execute(
        "SELECT data FROM global_events WHERE type='notice' ORDER BY id")])
    assert [(n["kind"], n["title"], n["body"], n["link"]) for n in notices] == [
        ("mission", "Night", "Mission Night: step 1 of 2, Read the docs.", f"/mission/{cid}")] * 2
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM intercom WHERE from_addr=?", (f"agent:{cid}",)).fetchone()[0]) == 0, \
        "no Intercom thread"
    assert (await missions.get(store, cid))["updated_at"] == updated, "the app's, not the mission's"

    # done: the user is told too, with its note
    await store.write(lambda c: missions.set_status_sync(c, store, cid, "done", "The page is up."))
    last = await store.read(lambda c: json.loads(c.execute(
        "SELECT data FROM global_events WHERE type='notice' ORDER BY id DESC").fetchone()[0]))
    assert (last["kind"], last["body"], last["link"]) == ("mission", "The page is up.", f"/mission/{cid}")


async def test_past_the_mission_time_limit_of_advanced_it_stops_with_the_reason(store):
    intercom = Intercom(store)
    cfg = load()
    cfg.settings.general["mission_max_hours"] = 2
    aborted = []

    async def abort(cid):
        aborted.append(cid)
    app = SimpleNamespace(store=store, intercom=intercom, cfg=cfg, terminals=None,
                          dispatcher=SimpleNamespace(abort_conversation=abort))
    cid = await _mission(store, intercom)
    start = datetime.fromisoformat((await missions.get(store, cid))["created_at"])
    assert await watch.ceilings(app, start + timedelta(hours=2)) == []
    assert await watch.ceilings(app, start + timedelta(hours=2, seconds=1)) == [cid]
    row = await missions.get(store, cid)
    assert (row["status"], row["note"]) == ("stopped", "Stopped at the Mission time limit of 2 hours.")
    assert aborted == [cid], "its turn and its sub-agents are stopped"
    assert await watch.ceilings(app, start + timedelta(hours=3)) == [], "once"

    cfg.settings.general["mission_max_hours"] = 0
    await _mission(store, intercom)
    assert await watch.ceilings(app, start + timedelta(days=999)) == [], "0: no ceiling"


async def test_a_mission_a_freeze_cut_goes_on_after_the_unfreeze(store):
    from celine.core.services import Services
    from celine.guard import freeze
    from test_bastet import OWNER
    intercom = Intercom(store)
    cfg = load()
    woke = []
    app = SimpleNamespace(store=store, intercom=intercom, cfg=cfg, registry=None,
                          dispatcher=SimpleNamespace(notify=lambda: woke.append(1)))
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean(["Read", "Write"]))
    tid = await _ended_turn(store, intercom, cid, tool=True)
    await store.write(lambda c: c.execute(
        "UPDATE turns SET state='aborted', reason='frozen', reason_code='frozen' WHERE id=?",
        (tid,)))
    await freeze.freeze(Services(cfg=cfg, store=store), by="user", why="a test")
    assert await watch.check(app, cid, tid) is None, "left active, not Needs you"
    assert (await missions.get(store, cid))["status"] == "active"
    assert await watch.go_on(app) == [], "still frozen"
    await freeze.unfreeze(Services(cfg=cfg, store=store), by=OWNER)
    assert await watch.go_on(app) == [cid]
    assert await store.read(lambda c: c.execute(
        "SELECT state FROM turns WHERE id=?", (tid,)).fetchone()[0]) == "queued", \
        "the cut turn goes on"
    assert woke and await watch.go_on(app) == [], "once"

    cfg.settings.general["missions_resume_after_unfreeze"] = False
    other = await _mission(store, intercom)
    tid = await _ended_turn(store, intercom, other, tool=True)
    await store.write(lambda c: c.execute(
        "UPDATE turns SET state='aborted', reason='frozen', reason_code='frozen' WHERE id=?",
        (tid,)))
    assert await watch.check(app, other, tid) == "needs_you", "switched off: as a Stop"
    assert await watch.go_on(app) == []


async def test_the_users_message_makes_a_waiting_mission_active_at_once(store):
    """The user answered: Active from their message on, while the turn that reads it runs."""
    intercom = Intercom(store)
    cid = await _mission(store, intercom)
    await store.write(lambda c: missions.set_status_sync(c, store, cid, "needs_you", "x"))
    await store.write(lambda c: tree.queue_turn(c, store, cid, None))
    row = await missions.get(store, cid)
    assert (row["status"], row["note"]) == ("active", None)
    other = await _mission(store, intercom)
    await store.write(lambda c: missions.set_status_sync(c, store, other, "needs_you", "x"))
    later = iso(datetime.now(timezone.utc) + timedelta(hours=3))
    await intercom.send("user", f"agent:{other}", "Ping me then.", due_at=later)
    assert (await missions.get(store, other))["status"] == "needs_you", \
        "a message for later: they speak when it lands"
    await intercom.send("user", f"agent:{other}", "The meetup is on the 20th.")
    assert (await missions.get(store, other))["status"] == "active", "an intercom reply too"


async def test_a_stopped_sub_agent_lets_the_watch_move_its_mission_on(store):
    """The mission's own turn ended while its sub-agent still ran (not stuck). When the
    sub-agent's turn ends, the watch looks at the mission again."""
    intercom = Intercom(store)
    hooks = []
    app = SimpleNamespace(cfg=None, store=store, intercom=intercom,
                          dispatcher=SimpleNamespace(on_end=hooks.append))
    watch.start(app)
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean([{"title": "Read", "state": "done"}]))
    sub = await conversations.create(store, "Helper", agent_of=cid)
    stid = (await intercom.send("user", f"agent:{sub}", "go", kind="brief"))["turn_id"]
    await _ended_turn(store, intercom, cid, tool=True)
    assert (await missions.get(store, cid))["status"] == "active"
    await store.write(lambda c: c.execute("UPDATE turns SET state='aborted' WHERE id=?",
                                          (stid,)))
    await hooks[0](sub, stid)                       # the Stop's turn end
    row = await missions.get(store, cid)
    assert (row["status"], row["note"]) == ("needs_you", watch.NOTE)


async def test_a_mission_a_restart_cut_goes_on_in_that_turn(store):
    intercom = Intercom(store)
    cfg = load()
    cfg.settings.general["missions_resume_after_unfreeze"] = False     # not for a restart
    woke = []
    app = SimpleNamespace(store=store, intercom=intercom, cfg=cfg, registry=None,
                          dispatcher=SimpleNamespace(notify=lambda: woke.append(1)))
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean(["Read", "Write"]))
    tid = await _ended_turn(store, intercom, cid, tool=True)
    await store.write(lambda c: c.execute(
        "UPDATE turns SET state='interrupted', reason_code='restart' WHERE id=?", (tid,)))
    assert await watch.check(app, cid, tid) is None, "left active, not Needs you"
    assert await watch.go_on(app) == [cid]
    assert await store.read(lambda c: c.execute(
        "SELECT state FROM turns WHERE id=?", (tid,)).fetchone()[0]) == "queued"
    assert woke and await watch.go_on(app) == [], "once"


async def test_the_time_the_house_held_a_mission_moves_its_limits_later(store):
    from celine.core.services import Services
    from celine.guard import freeze
    from test_bastet import OWNER
    intercom = Intercom(store)
    cfg = load()
    cfg.settings.general["mission_max_hours"] = 2

    async def abort(_cid):
        pass
    app = SimpleNamespace(store=store, intercom=intercom, cfg=cfg, llm=None, terminals=None,
                          dispatcher=SimpleNamespace(abort_conversation=abort))
    t0 = datetime.now(timezone.utc).replace(microsecond=0)    # the notice is due later
    until = t0 + timedelta(hours=3)
    cid = await _mission(store, intercom, until=iso(until))
    await missions.update(store, cid, {"min_until": iso(t0 + timedelta(hours=1))})
    done = await _mission(store, intercom)
    await missions.update(store, done, {"status": "done"})
    old_wake = (await missions.get(store, cid))["wake_id"]

    assert await watch.held(app, t0, None) is None, "no hold"
    await freeze.freeze(Services(cfg=cfg, store=store), by="user", why="a test")
    since = await watch.held(app, t0, None)
    assert since == t0
    assert await watch.held(app, t0 + timedelta(minutes=10), since) == since
    await freeze.unfreeze(Services(cfg=cfg, store=store), by=OWNER)
    assert await watch.held(app, t0 + timedelta(minutes=30), since) is None

    row = await missions.get(store, cid)
    assert row["held_seconds"] == 1800
    assert row["until"] == iso(until + timedelta(minutes=30))
    assert row["min_until"] == iso(t0 + timedelta(hours=1, minutes=30))
    assert (await missions.get(store, done))["held_seconds"] == 0, "only open missions"
    due, gone = await store.read(lambda c: tuple(c.execute(
        "SELECT due_at, (SELECT cancelled_at FROM intercom WHERE id=?) FROM intercom "
        "WHERE id=?", (int(old_wake), int(row["wake_id"]))).fetchone()))
    assert gone and due == iso(until + timedelta(minutes=15)), "the notice moved with it"

    start = datetime.fromisoformat(row["created_at"])
    assert await watch.ceilings(app, start + timedelta(hours=2, minutes=29)) == [], \
        "the ceiling counts the hold off"
    assert await watch.ceilings(app, start + timedelta(hours=2, minutes=31)) == [cid]


async def test_a_held_mission_whose_notice_landed_gets_a_new_one(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom, cfg=load())
    until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=3)
    cid = await _mission(store, intercom, until=iso(until))
    old = (await missions.get(store, cid))["wake_id"]
    await store.write(lambda c: c.execute(
        "UPDATE intercom_deliveries SET state='delivered' WHERE intercom_id=?", (int(old),)))
    assert await watch.credit(app, 600) == [cid]
    row = await missions.get(store, cid)
    assert row["wake_id"] and int(row["wake_id"]) != int(old), "a landed notice: a new one"
    due = await store.read(lambda c: c.execute(
        "SELECT due_at FROM intercom WHERE id=?", (int(row["wake_id"]),)).fetchone()[0])
    assert due == iso(until + timedelta(minutes=10) - timedelta(minutes=15))


async def test_a_mission_whose_turn_failed_names_the_reason_in_its_note(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom)
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean([{"title": "Read", "state": "done"}]))
    tid = await _ended_turn(store, intercom, cid, tool=True)
    await store.write(lambda c: c.execute(
        "UPDATE turns SET state='failed', reason=? WHERE id=?",
        ("gpu-1 returned 503: The model server is paused.\nmore", tid)))
    assert await watch.check(app, cid, tid) == "needs_you"
    assert (await missions.get(store, cid))["note"] == \
        "The mission's last turn failed: gpu-1 returned 503: The model server is paused."


async def test_a_request_that_waits_in_a_mission_moves_its_limit_and_holds_its_ceiling(store):
    intercom = Intercom(store)
    cfg = load()
    cfg.settings.general["mission_max_hours"] = 1

    async def abort(_cid):
        pass
    roots = {"now": frozenset()}
    app = SimpleNamespace(store=store, intercom=intercom, cfg=cfg,
                          approvals=SimpleNamespace(roots=lambda: roots["now"]), llm=None,
                          terminals=None,
                          dispatcher=SimpleNamespace(abort_conversation=abort))
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    until = t0 + timedelta(hours=3)
    cid = await _mission(store, intercom, until=iso(until))
    other = await _mission(store, intercom)
    roots["now"] = frozenset({cid})
    asked = await watch.asking(app, t0, {})
    assert asked == {cid: t0}
    start = datetime.fromisoformat((await missions.get(store, cid))["created_at"])
    assert await watch.ceilings(app, start + timedelta(hours=2), frozenset(asked)) == [other], \
        "the one a request waits in waits for the answer"
    roots["now"] = frozenset()
    assert await watch.asking(app, t0 + timedelta(seconds=3600), asked) == {}
    row = await missions.get(store, cid)
    assert (row["held_seconds"], row["until"]) == (3600, iso(until + timedelta(hours=1)))


def _stopping(store, intercom, cfg) -> tuple[SimpleNamespace, list[str]]:
    """An app whose dispatcher records what it was told to stop."""
    aborted: list[str] = []

    async def abort(cid):
        aborted.append(cid)
    return SimpleNamespace(store=store, intercom=intercom, cfg=cfg, terminals=None,
                           dispatcher=SimpleNamespace(abort_conversation=abort)), aborted


async def _started(store, name: str, by: str | None) -> str:
    cid = await conversations.create(store, name, kind="mission")
    await missions.create(store, cid, {"name": name, "terminal": name, "brief": "b",
                                       "started_by": by})
    return cid


async def _statuses(store, *cids: str) -> list[str]:
    return [(await missions.get(store, c))["status"] for c in cids]


async def test_a_stop_reaches_the_missions_started_under_it_with_one_notice(store):
    """A mission its time limit stops: the missions it, a sub-agent of it and those
    missions started stop too, and the user gets the one notice."""
    intercom = Intercom(store)
    app, aborted = _stopping(store, intercom, load())
    top = await _started(store, "top", None)
    sub = await conversations.create(store, "s", agent_of=top, agent_name="s")
    child, by_sub = await _started(store, "child", top), await _started(store, "bysub", sub)
    grandchild = await _started(store, "grandchild", child)
    done = await _started(store, "done", top)
    await store.write(lambda c: missions.set_status_sync(c, store, done, "done", None))
    other = await _started(store, "other", None)
    before = await store.read(lambda c: c.execute(
        "SELECT count(*) FROM global_events WHERE type='notice'").fetchone()[0])
    await stop(app, top, "Stopped at the Mission time limit of 2 hours.")
    assert await _statuses(store, top, child, by_sub, grandchild, done, other) == [
        "stopped", "stopped", "stopped", "stopped", "done", "active"]
    assert sorted(aborted) == sorted([top, child, by_sub, grandchild])
    after = await store.read(lambda c: c.execute(
        "SELECT count(*) FROM global_events WHERE type='notice'").fetchone()[0])
    assert after - before == 1


async def test_a_mission_that_is_done_ends_what_runs_under_it(store):
    intercom = Intercom(store)
    cfg = load()
    app, aborted = _stopping(store, intercom, cfg)
    top = await _started(store, "top", None)
    sub = await conversations.create(store, "s", agent_of=top, agent_name="s")
    child = await _started(store, "child", sub)
    skill = Missions(cfg)
    skill.app = app
    out = await skill.update(ToolContext(top, "t", "k", store, cfg, None), status="Done",
                             note="all in")
    assert not out.is_error
    assert await _statuses(store, top, child) == ["done", "stopped"]
    assert aborted == [sub, child], "its sub-agent's turn and the mission that one started"


async def test_an_archived_mission_stops_under_lock_archived_chats(store):
    intercom = Intercom(store)
    app, aborted = _stopping(store, intercom, load())
    kept, gone = await _started(store, "kept", None), await _started(store, "gone", None)
    await conversations.archive(store, gone, True)
    await store.write(lambda c: conversations.set_lock_archived(c, False))
    assert await watch.archived(app) == [], "a plain Archive stops nothing"
    await store.write(lambda c: conversations.set_lock_archived(c, True))
    assert await watch.archived(app) == [gone]
    assert await _statuses(store, kept, gone) == ["active", "stopped"]
    assert await watch.archived(app) == [], "once"


async def test_mark_as_done_ends_the_mission_and_nothing_of_it_waits(store):
    from celine import waits
    intercom = Intercom(store)
    app, aborted = _stopping(store, intercom, load())
    cid = await _started(store, "feed", None)
    await intercom.send(f"agent:{cid}", "user", "Which branch?")
    await store.write(lambda c: missions.set_status_sync(c, store, cid, "needs_you", "A question."))
    services = SimpleNamespace(store=store, approvals=None, connectors=None)
    assert len(await waits.items(services)) == 1
    await stop(app, cid, None, "done")
    assert await _statuses(store, cid) == ["done"] and aborted == [cid]
    assert await waits.items(services) == []


async def test_autonomy_defaults_and_overnight_pauses_credit_held_seconds_without_double_count(
        store, monkeypatch):
    from celine.core import ids
    from celine.intercom import deliver, service as intercom_service, store as intercom_store
    cfg = load()
    assert cfg.r("mission_max_hours") == 8
    assert cfg.r("mission_max_sub_agents") == 16

    intercom = Intercom(store)
    app, aborted = _stopping(store, intercom, cfg)
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    now_ref = [t0]
    for mod in (ids, conversations, tree, deliver, intercom_service, intercom_store,
                missions, plans):
        monkeypatch.setattr(mod, "now", lambda: iso(now_ref[0]))

    until = t0 + timedelta(hours=24)
    cid = await _mission(store, intercom, until=iso(until))

    # After 2 hours active, the mission enters needs_you for 10 hours overnight.
    now_ref[0] = t0 + timedelta(hours=2)
    await store.write(lambda c: missions.set_status_sync(
        c, store, cid, "needs_you", "Which branch?"))
    row = await missions.get(store, cid)
    assert row["paused_at"] == iso(t0 + timedelta(hours=2)) and row["held_seconds"] == 0

    # A 30-minute house hold while in needs_you shifts until, without double-counting
    # held_seconds (the whole needs_you pause is credited when returning to active).
    await watch.credit(app, 1800)
    row = await missions.get(store, cid)
    assert row["held_seconds"] == 0
    assert row["until"] == iso(until + timedelta(minutes=30))

    # User replies 10 hours later (12h since start, 2h active so far).
    now_ref[0] = t0 + timedelta(hours=12)
    await intercom.send("user", f"agent:{cid}", "Use main.")
    row = await missions.get(store, cid)
    assert (row["status"], row["paused_at"], row["held_seconds"]) == ("active", None, 10 * 3600)

    # 5h59m more active work (7h59m total active): under the 8h ceiling.
    assert await watch.ceilings(app, t0 + timedelta(hours=17, minutes=59)) == []
    # 6h01m more active work (8h01m total active): stopped at the 8h ceiling.
    assert await watch.ceilings(app, t0 + timedelta(hours=18, minutes=1)) == [cid]
    assert aborted == [cid]

    # A mission marked done and later set active again also credits its done pause.
    now_ref[0] = t0
    done_cid = await _mission(store, intercom)
    now_ref[0] = t0 + timedelta(hours=1)
    await store.write(lambda c: missions.set_status_sync(c, store, done_cid, "done", "Done."))
    assert (await missions.get(store, done_cid))["paused_at"] == iso(t0 + timedelta(hours=1))
    now_ref[0] = t0 + timedelta(hours=11)
    await store.write(lambda c: missions.set_status_sync(c, store, done_cid, "active", None))
    drow = await missions.get(store, done_cid)
    assert (drow["paused_at"], drow["held_seconds"]) == (None, 10 * 3600)
    assert await watch.ceilings(app, t0 + timedelta(hours=17, minutes=59)) == []
    assert await watch.ceilings(app, t0 + timedelta(hours=18, minutes=1)) == [done_cid]


async def test_consecutive_keep_going_turns_cap_at_three_unless_woken_or_step_finishes(store):
    intercom = Intercom(store)
    app = SimpleNamespace(store=store, intercom=intercom, cfg=load())
    cid = await _mission(store, intercom)
    await plans.save(store, cid, "", plans.clean(["Step 1", "Step 2", "Step 3"]))

    async def finish_with_call(tid: str, name: str = "shell__run", args: str = "{}") -> None:
        def fn(c):
            c.execute("UPDATE turns SET state='done' WHERE id=?", (tid,))
            c.execute("INSERT INTO messages(id, conversation_id, role, content, turn_id, "
                      "created_at) VALUES(?, ?, 'assistant', '', ?, ?)",
                      (f"a-{tid}", cid, tid, PAST))
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                      "VALUES(?, ?, ?, ?, 'ok')", (f"tc-{tid}", f"a-{tid}", name, args))
        await store.write(fn)

    async def newest_keep_going_turn() -> str:
        return await store.read(lambda c: c.execute(
            "SELECT d.turn_id FROM intercom_deliveries d JOIN intercom i ON i.id = d.intercom_id "
            "WHERE i.to_addr=? AND json_extract(i.data, '$.keep_going') ORDER BY i.id DESC LIMIT 1",
            (f"agent:{cid}",)).fetchone()[0])

    # Initial brief turn + 3 KEEP_GOING turns that call tools (even rewriting plan__set
    # after the first plan turn) without completing a step -> stops at Needs you on the 3rd.
    t0 = await _ended_turn(store, intercom, cid)
    await finish_with_call(t0, "plan__set", '{"steps": ["Step 1", "Step 2", "Step 3"]}')
    assert await watch.check(app, cid, t0) == "line"          # KEEP_GOING #1
    t1 = await newest_keep_going_turn()
    await finish_with_call(t1, "shell__run")
    assert await watch.check(app, cid, t1) == "line"          # KEEP_GOING #2
    t2 = await newest_keep_going_turn()
    await finish_with_call(t2, "plan__set", '{"steps": ["Step 1b", "Step 2"]}')
    assert await watch.check(app, cid, t2) == "line"          # KEEP_GOING #3
    t3 = await newest_keep_going_turn()
    await finish_with_call(t3, "shell__run")
    assert await watch.check(app, cid, t3) == "needs_you"     # capped after 3!
    assert (await missions.get(store, cid))["status"] == "needs_you"

    # User reply wakes it and resets the streak; completing a step on KEEP_GOING #3 resets
    # the streak again so step 2 gets its own 3 nudges.
    t_user = (await intercom.send("user", f"agent:{cid}", "try the other host"))["turn_id"]
    await finish_with_call(t_user, "shell__run")
    assert await watch.check(app, cid, t_user) == "line"      # KEEP_GOING #1
    k1 = await newest_keep_going_turn()
    await finish_with_call(k1, "shell__run")
    assert await watch.check(app, cid, k1) == "line"          # KEEP_GOING #2
    k2 = await newest_keep_going_turn()
    await finish_with_call(k2, "shell__run")
    assert await watch.check(app, cid, k2) == "line"          # KEEP_GOING #3
    k3 = await newest_keep_going_turn()
    await finish_with_call(k3, "plan__step", '{"step": 1, "state": "done"}')
    assert await watch.check(app, cid, k3) == "line", "completing a step resets the streak"
    s1 = await newest_keep_going_turn()
    await finish_with_call(s1, "shell__run")
    assert await watch.check(app, cid, s1) == "line"
    s2 = await newest_keep_going_turn()
    await finish_with_call(s2, "shell__run")
    assert await watch.check(app, cid, s2) == "line"
    s3 = await newest_keep_going_turn()
    await finish_with_call(s3, "shell__run")
    assert await watch.check(app, cid, s3) == "needs_you"


