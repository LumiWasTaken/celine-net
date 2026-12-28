"""Config reload in place, event pruning."""
from __future__ import annotations

import zlib

import time

import pytest

from celine.conversations import store as conversations, view
from celine import reload
from celine.config import Problem
from celine.boot import load
from celine.core.services import Services
from celine.skills import build as build_registry

pytestmark = pytest.mark.anyio


async def test_a_skill_rebuilt_by_a_reload_reaches_the_running_dispatcher(store, monkeypatch):
    cfg = load()
    cfg.skills = {**cfg.skills, "sub_agents": {"enabled": True}}
    app = Services(cfg=cfg, store=store)
    app.registry = build_registry(app)
    old = app.registry.skills["sub_agents"]

    fresh = load()
    fresh.settings.general.update({"max_tool_iterations": 3})
    fresh.skills = {**fresh.skills, "sub_agents": {"enabled": True},
                    "web": {"enabled": False}}
    monkeypatch.setattr(reload.boot, "load", lambda: fresh)
    assert reload.apply(app)
    assert cfg.r("max_tool_iterations") == 3, "the same object, changed in place"
    assert "web__search" not in app.registry.tools
    assert "notebook__write" in app.registry.tools
    rebuilt = app.registry.skills["sub_agents"]
    assert rebuilt is not old
    app.dispatcher = object()           # started after the reload, handed to no one
    assert rebuilt.dispatcher is app.dispatcher

    broken = load()
    broken.problems.append(Problem("config/celine.toml", "boom", fatal=True))
    broken.settings.general.update({"max_tool_iterations": 99})
    monkeypatch.setattr(reload.boot, "load", lambda: broken)
    assert not reload.apply(app)
    assert cfg.r("max_tool_iterations") == 3, "a broken file keeps the last good values"


async def test_prune_keeps_the_tail_and_forces_a_resync_below_it(store):
    cid = await conversations.create(store)
    for i in range(30):
        await store.append_event(cid, "note", {"i": i})
    assert await conversations.prune_events(store, keep=10) == 20
    assert (await view.snapshot(store, cid))["seq"] == 30
    assert (await view.resume(store, cid, after_seq=5)).get("resync") == "history_trimmed"
    assert len((await view.resume(store, cid, after_seq=25))["events"]) == 5


async def test_the_logs_are_pruned_on_a_timer_not_at_a_turns_end(store, monkeypatch):
    """A turn's end writes no prune (a big one would hold up the writes behind it); the
    app's loop prunes every so often, with events_keep as it is then."""
    import anyio
    from chat_fixtures import Scripted, until, user_says
    from celine.core.bus import EventBus
    from celine.skills import Registry
    from celine.turns.dispatcher import Dispatcher
    cfg = load()
    cfg.settings.general.update({"events_keep": 10})
    cid = await conversations.create(store)
    for i in range(30):
        await store.append_event(cid, "note", {"i": i})

    pruned = []
    real = conversations.prune_events

    async def counted(*a, **kw):
        pruned.append(1)
        return await real(*a, **kw)
    monkeypatch.setattr(conversations, "prune_events", counted)
    await user_says(store, cid, "hi")
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: Scripted([]), Registry())
        await d.start(tg)
        d.notify()
        await until(lambda: store.read(lambda c: c.execute(
            "SELECT ended_hooks FROM turns WHERE conversation_id=?", (cid,)).fetchone()[0]), 5)
        await d.stop()
        tg.cancel_scope.cancel()
    assert not pruned, "a turn's end pruned the log"

    async def trimmed() -> bool:
        return await store.read(lambda c: c.execute(
            "SELECT trim_below FROM conversations WHERE id=?", (cid,)).fetchone()[0]) > 1
    async with anyio.create_task_group() as tg:
        tg.start_soon(conversations.keep_pruned, store, cfg, 0.01)
        await until(trimmed, 5)
        tg.cancel_scope.cancel()
    assert (await view.resume(store, cid, after_seq=5)).get("resync") == "history_trimmed"


async def test_a_reload_keeps_what_the_shell_told_the_agent_and_moves_the_clock(store, monkeypatch):
    cfg = load()
    app = Services(cfg=cfg, store=store)
    app.registry = build_registry(app)
    app.registry.skills["shell"].told.add(("c", "job"))
    fresh = load()
    fresh.timezone = "Asia/Tokyo"
    monkeypatch.setattr(reload.boot, "load", lambda: fresh)
    assert reload.apply(app)
    assert ("c", "job") in app.registry.skills["shell"].told
    assert cfg.timezone == "Asia/Tokyo", "the reloaded config's zone"
    # the process clock (SQLite's 'localtime' for the archive) tells the same offset as
    # the app's zone, whatever the host's tzdata names the abbreviation
    from datetime import datetime
    from celine.clock import zone
    assert time.strftime("%z") == datetime.now(zone(cfg)).strftime("%z")


async def test_turns_at_once_follows_a_save(store):
    """Settings, Advanced: more workers when it is raised; lowered, the extra ones stay
    and claim nothing (the worker loop checks its place against the number)."""
    import anyio
    from celine.core.bus import EventBus
    from celine.skills import Registry
    from celine.turns.dispatcher import Dispatcher
    cfg = load()
    cfg.settings.general["max_concurrent_turns"] = 1
    d = Dispatcher(store, cfg, EventBus(), lambda: None, Registry())
    async with anyio.create_task_group() as tg:
        await d.start(tg)
        assert len(d._workers) == 1
        cfg.settings.general["max_concurrent_turns"] = 3
        d.resize()
        assert len(d._workers) == 3
        cfg.settings.general["max_concurrent_turns"] = 2
        d.resize()
        assert len(d._workers) == 3 and d._cap() == 2
        tg.cancel_scope.cancel()


async def test_a_reload_keeps_what_the_shell_was_told(store, monkeypatch):
    cfg = load()
    app = Services(cfg=cfg, store=store)
    app.registry = build_registry(app)
    app.registry.skills["shell"].told.add(("c1", "k3x9ab"))
    fresh = load()
    fresh.settings.general.update({"max_tool_iterations": 4})
    monkeypatch.setattr(reload.boot, "load", lambda: fresh)
    assert reload.apply(app)
    assert app.registry.skills["shell"].told == {("c1", "k3x9ab")}


async def test_a_hand_edit_of_the_features_file_stops_the_runner(store, monkeypatch):
    from celine.core.runners import Runner, Runners
    import anyio
    cfg = load()
    app = Services(cfg=cfg, store=store)
    app.registry = build_registry(app)
    async with anyio.create_task_group() as tg:
        app.runners = Runners()
        app.runners["shellbox"] = Runner(tg, anyio.sleep_forever)
        await app.runners["shellbox"].start()
        fresh = load()
        fresh.settings.features = {**fresh.settings.features, "shellbox": False}
        monkeypatch.setattr(reload.boot, "load", lambda: fresh)
        await reload.file_changed(app)
        assert not app.runners["shellbox"].running


async def test_request_bodies_past_requests_keep_days_go_with_the_prune(store, clock,
                                                                         monkeypatch):
    """The body in wire.request_bodies goes, the row with its numbers in requests stays,
    and the request view reads {}."""
    from celine.settings import general
    from celine.turns import store as turns
    assert general.value({}, "requests_keep") == 30
    monkeypatch.setattr(conversations, "now", clock.iso)
    store.set_wire(True)

    def add(c):
        for mid, days in (("old", 8), ("new", 6)):
            c.execute("INSERT INTO requests(message_id, step, turn_id, provider, model, "
                      "prompt_tokens, created_at) VALUES(?, 0, 't', 'p', 'm', 7, ?)",
                      (mid, clock.iso(-days * 86400)))
            c.execute("INSERT INTO wire.request_bodies(message_id, step, body) "
                      "VALUES(?, 0, ?)", (mid, zlib.compress(b'{"messages": []}')))
    await store.write(add)

    def left():
        return store.read(lambda c: [tuple(r) for r in c.execute(
            "SELECT r.message_id, b.body IS NOT NULL, r.prompt_tokens FROM requests r "
            "LEFT JOIN wire.request_bodies b ON b.message_id = r.message_id "
            "AND b.step = r.step ORDER BY r.message_id")])
    await conversations.prune_events(store, keep=500)
    assert await left() == [("new", 1, 7), ("old", 1, 7)]
    await conversations.prune_events(store, keep=500, requests_days=7)
    assert await left() == [("new", 1, 7), ("old", 0, 7)]
    [old] = await turns.requests_of(store, "old")
    assert (old["body"], old["prompt_tokens"]) == ({}, 7)
    assert (await turns.requests_of(store, "new"))[0]["body"] == {"messages": []}
