"""The agent's mind (skills/mind.py): the mood's decay, its own block stored once per message
and only where its mind runs, with no line of what comes to mind, its thoughts, the
appraisal after a chat turn, and index builds in the LLM queue."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from chat_fixtures import user_says

from celine.backends.base import Done, TextDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations, tree
from celine.skills import Registry, ToolContext
from celine.skills import mind
from celine.turns import context, message_context

pytestmark = pytest.mark.anyio
T0 = datetime(2026, 10, 16, 7, 12, tzinfo=timezone.utc)


def test_a_mood_fades_halfway_back_in_one_half_life_and_names_its_event():
    base = (0.0, 0.0, 0.0)
    rows = [{"at": T0.isoformat(), "emotion": "angry", "strength": 1.0}]
    at_once = mind.current_mood(rows, base, 6, T0)
    later = mind.current_mood(rows, base, 6, T0 + timedelta(hours=6))
    assert at_once == pytest.approx(mind.PAD["angry"])
    assert later == pytest.approx(tuple(x / 2 for x in mind.PAD["angry"]))
    # a weak event pulls only part of the way
    half = mind.current_mood([{**rows[0], "strength": 0.5}], base, 6, T0)
    assert half == pytest.approx(tuple(x / 2 for x in mind.PAD["angry"]))
    assert mind.mood_words(at_once, base) == ("hostile", "strong")
    assert mind.mood_words(base, base)[1] == "slight"
    rows = [{"at": T0.isoformat(), "emotion": "annoyed", "strength": 0.8,
             "why": "the build broke again"}]
    line = mind.describe_mood(rows, timezone.utc, T0 + timedelta(hours=1))
    assert line.startswith("mood: ") and "annoyed since 07:12: the build broke again" in line
    assert mind.describe_mood([], timezone.utc, T0) == ""


async def _agent(store, cfg):
    skill = mind.Mind(cfg)
    skill.app = SimpleNamespace(store=store, cfg=cfg, llm=None, registry=None)
    reg = Registry()
    reg.add_specs(skill, [])
    return skill, reg


async def test_the_block_has_its_mood_and_no_comes_to_mind_line(store):
    cfg = load()
    _, reg = await _agent(store, cfg)
    cid = await conversations.create(store)
    await mind.feel(store, "happy", 0.8, "a good morning", "agent")
    _, tid, _ = await user_says(store, cid, "hello")
    chain = await store.read(lambda c: tree.path(c, cid))
    await message_context.ensure(store, cfg, reg, cid, tid, message_context.unsent(chain))
    built = await context.build(store, cfg, FakeBackend(), cid, system="S", tools=[])
    user = [m["content"] for m in built.messages if m["role"] == "user"][0]
    assert "[your mind]\nmood: " in user and "\nnow: " not in user
    assert "comes to mind" not in user
    assert "\nyour status: none set" in user
    report = json.loads(await store.read(lambda c: c.execute(
        "SELECT report FROM message_context").fetchone()[0]))
    assert set(report["mind"]) == {"mood", "gap", "state"}


async def test_the_block_shows_the_agents_status_and_when_it_set_it(store):
    cfg = load()
    _, reg = await _agent(store, cfg)
    cid = await conversations.create(store)
    await mind.store_mood(store, "\U0001f50d\U0001f4da")
    await store.write(lambda c: c.execute("UPDATE kv SET v=json_set(v, '$.set_at', ?) "
                                          "WHERE k='mood'", ("2026-10-16T01:12:00+00:00",)))
    mid, tid, _ = await user_says(store, cid, "hello")
    await store.write(lambda c: c.execute(
        "UPDATE messages SET created_at=? WHERE id=?", (T0.isoformat(), mid)))
    chain = await store.read(lambda c: tree.path(c, cid))
    await message_context.ensure(store, cfg, reg, cid, tid, message_context.unsent(chain))
    built = await context.build(store, cfg, FakeBackend(), cid, system="S", tools=[])
    user = [m["content"] for m in built.messages if m["role"] == "user"][0]
    assert "\nyour status: \U0001f50d\U0001f4da, set 6 hours ago" in user


async def test_mind_switched_off_here_skips_block_and_appraisal(store):
    from celine.backends.llm import LLM
    from celine.skills.gating import set_override
    cfg = load()
    cfg.settings.features["mind"] = True
    skill = mind.Mind(cfg)
    reg = Registry(cfg)
    reg.add(skill)
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg), registry=reg)
    skill.app = app
    cid = await conversations.create(store)
    await set_override(store, cid, "mind", False, 1)
    await mind.feel(store, "happy", 0.8, "a good morning", "agent")
    await _chat_turn(store, cid)
    ctx = ToolContext(cid, "t1", "", store, cfg, None)  # type: ignore[arg-type]
    assert await reg.message_context(ctx, {"id": "u1", "role": "user", "content": "hi"}) is None
    answer = FakeBackend([TextDelta('{"emotion": "sad", "strength": 1}'), Done(reason="stop")])
    assert await mind.appraise(app, cid, "t1", backend=answer) is None
    assert answer.calls == []


async def test_the_gap_line_shows_after_an_hour(store):
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid = await conversations.create(store)
    early, later = (T0 - timedelta(hours=9)).isoformat(), T0.isoformat()

    def rows(c):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES('a', ?, 'user', 'night', ?)", (cid, early))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "created_at) VALUES('b', ?, 'a', 'user', 'morning', ?)", (cid, later))
    await store.write(rows)
    ctx = ToolContext(cid, "t", "", store, cfg, None)  # type: ignore[arg-type]
    text, report = await skill.message_context(
        ctx, {"id": "b", "role": "user", "content": "morning", "created_at": later})
    assert "last message here 9 hours ago; last talk with " in text
    assert report["gap"].endswith("anywhere 9 hours ago")


async def test_a_thought_goes_into_todays_thoughts_with_the_time(store):
    cfg = load()
    skill, _ = await _agent(store, cfg)
    cid = await conversations.create(store)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    first = await skill.think(ctx, "the build keeps failing on the same test")
    await skill.think(ctx, "maybe he forgot")
    rel = first.content.removeprefix("Saved ").removesuffix(".")
    assert rel.startswith("thoughts/") and rel.endswith(".md")
    text = (cfg.agent.notebook / rel).read_text()
    lines = text.splitlines()
    assert lines[0].startswith("Last changed:")
    assert lines[1].endswith(" the build keeps failing on the same test") and lines[1].startswith("- ")
    assert lines[2].endswith(" maybe he forgot") and len(lines) == 3
    assert (cfg.agent.notebook / ".versions" / rel).is_dir()


async def _chat_turn(store, cid, *, feel=False):
    def fn(c):
        c.execute("INSERT INTO messages(id, conversation_id, role, content, created_at) "
                  "VALUES('u1', ?, 'user', 'the build broke again tonight', ?)",
                  (cid, T0.isoformat()))
        c.execute("INSERT INTO turns(id, conversation_id, root_message_id, state, "
                  "created_at) VALUES('t1', ?, 'u1', 'done', ?)", (cid, T0.isoformat()))
        c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                  "turn_id, created_at) VALUES('a1', ?, 'u1', 'assistant', 'oh. fun.', "
                  "'t1', ?)", (cid, T0.isoformat()))
        if feel:
            c.execute("INSERT INTO tool_calls(id, message_id, name, arguments, state) "
                      "VALUES('tc', 'a1', 'mind__feel', '{}', 'ok')")
    await store.write(fn)


async def test_the_appraisal_after_a_chat_turn_sets_its_mood(store):
    from celine.backends.llm import LLM
    cfg = load()
    cfg.settings.features["mind"] = True
    cid = await conversations.create(store)
    await _chat_turn(store, cid)
    answer = FakeBackend([TextDelta('{"emotion": "annoyed", "strength": 0.6, '
                                    '"why": "the build again"}'), Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    got = await mind.appraise(app, cid, "t1", backend=answer)
    assert got == {"emotion": "annoyed", "strength": 0.6, "why": "the build again"}
    row = await store.read(lambda c: dict(c.execute(
        "SELECT emotion, strength, why, by, message_id FROM moods").fetchone()))
    assert row == {"emotion": "annoyed", "strength": 0.6, "why": "the build again",
                   "by": "appraisal", "message_id": "a1"}
    system = answer.calls[0][0]["content"]
    assert "jealous" in system and "—" not in system
    assert mind.parse_appraisal('ok {"emotion": "sad", "strength": 2, "why": "x"}') == \
        {"emotion": "sad", "strength": 1.0, "why": "x"}
    long = "because " * 100
    assert mind.parse_appraisal(json.dumps({"emotion": "sad", "strength": 0.5,
                                            "why": long}))["why"] == long, "taken whole"
    for bad in ('{"emotion": null}', '{"emotion": "meh", "strength": 0.5}', "no json"):
        assert mind.parse_appraisal(bad) is None, bad


async def test_the_agents_own_feeling_wins_over_the_appraisal(store):
    from celine.backends.llm import LLM
    cfg = load()
    cfg.settings.features["mind"] = True
    cid = await conversations.create(store)
    await _chat_turn(store, cid, feel=True)
    answer = FakeBackend([TextDelta('{"emotion": "happy", "strength": 1}'), Done(reason="stop")])
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg))
    assert await mind.appraise(app, cid, "t1", backend=answer) is None
    assert answer.calls == []


async def test_a_build_batch_takes_a_background_ticket(monkeypatch):
    import asyncio

    import anyio

    from celine.backends.queue import Priority, Scheduler
    from celine.kb import embed

    class Limits:
        def slots(self, endpoint, model):
            return 1

        def endpoint_max(self, endpoint):
            return 0

        def exclusive(self, endpoint):
            return False

    class Sched(Scheduler):
        def __init__(self):
            super().__init__(Limits())
            self.got, self.freed = [], []

        async def acquire(self, t, **kw):
            self.got.append(t)
            return await super().acquire(t, **kw)

        def release(self, t):
            self.freed.append(t)
            super().release(t)
    sched = Sched()
    monkeypatch.setattr(embed, "_queue", (sched, asyncio.get_running_loop()))
    sent = []
    pool = embed.Pool({"url": "http://gpu:8080/v1/embeddings", "model": "embed-a",
                       "workers": 1}, lambda s, t: sent.append(t) or [[1.0] for _ in t])
    await anyio.to_thread.run_sync(lambda: pool.run([["a"], ["b"]], lambda i, v: None,
                                                    lambda: None))
    assert sent == [["a"], ["b"]]
    t = sched.got[0]
    assert (t.endpoint, t.model, t.priority, t.label) == (
        "http://gpu:8080/v1", "embed-a", Priority.BACKGROUND, "Search index build")
    with anyio.fail_after(5):           # the releases come through the loop
        while len(sched.freed) < 2:
            await anyio.sleep(0)


async def test_a_status_set_in_a_run_goes_when_its_turn_ends_and_a_chats_stays(store):
    chat = await conversations.create(store)
    run = await conversations.for_trigger(store, "run:r1", "Radar")
    await mind.store_mood(store, "\U0001f440", run)
    assert not await mind.clear_after(store, chat)          # another conversation ended
    assert await mind.clear_after(store, run)
    assert await mind.get_mood(store) is None
    await mind.store_mood(store, "\U0001f440", run)
    await mind.store_mood(store, "☕", chat)             # newer, in the chat
    assert not await mind.clear_after(store, run)
    assert not await mind.clear_after(store, chat)          # a chat's stays
    assert (await mind.get_mood(store))["text"] == "☕"


async def test_a_status_set_in_a_running_run_stays_through_its_turns_until_it_ends(store):
    from celine.schedules import runs
    cfg = load()
    cid = await conversations.for_trigger(store, "run:r2", "Radar")
    agent = await conversations.create(store, agent_of=cid, kind="agent")
    at = T0.isoformat()
    await store.write(lambda c: c.execute(
        "INSERT INTO runs(id, schedule, label, slot, night, state, conversation_id, "
        "created_at, started_at) VALUES('r2', 'radar', 'Radar', ?, ?, 'running', ?, ?, ?)",
        (at, at[:10], cid, at, at)))
    await mind.store_mood(store, "\U0001f440", cid)
    assert not await mind.clear_after(store, cid)            # its turn, the reviewer's next
    await mind.store_mood(store, "\U0001f50d", agent)
    assert not await mind.clear_after(store, agent)          # a sub-agent of the run
    await store.write(lambda c: runs._set(c, store, cfg, "r2", state="stopped",
                                          finished_at=at))
    assert await mind.get_mood(store) is None


async def test_mind_feature_off_skips_appraisal_and_hot_enabling_starts_it(store):
    from datetime import date
    from celine import work
    from celine.backends.llm import LLM
    from celine.schedules import NONE, variables
    from celine.settings import features
    from celine.skills import build as build_skills

    cfg = load()
    assert not features.on(cfg, "mind")
    pool = work.Pool(store, clock=lambda: T0)
    hooks: list = []
    answer = FakeBackend([TextDelta('{"emotion": "curious", "strength": 0.7, '
                                    '"why": "new idea"}'), Done(reason="stop")])
    dispatcher = SimpleNamespace(on_end=hooks.append, work=pool,
                                 backend_factory=lambda: answer)
    app = SimpleNamespace(store=store, cfg=cfg, llm=LLM(cfg), registry=None,
                          dispatcher=dispatcher, kbs=None)
    app.registry = build_skills(app)
    assert "mind" not in app.registry.skills
    mind.start(app)
    assert "appraisal" in pool.handlers and len(hooks) == 2

    cid = await conversations.create(store)
    await _chat_turn(store, cid)
    await mind.feel(store, "happy", 0.8, "earlier", "agent")
    assert await variables.extras(app, "Mood: {{mood}}", date(2026, 10, 16)) == {"mood": NONE}
    for h in hooks:
        await h(cid, "t1")
    assert await work.claim(store, "w", ["appraisal"], now=T0) is None
    assert await mind.appraise(app, cid, "t1", backend=answer) is None
    assert answer.calls == []

    # Hot-enabling Mood and thoughts without calling mind.start again runs appraisals.
    cfg.settings.features["mind"] = True
    app.registry = build_skills(app)
    assert "mind" in app.registry.skills
    got_vars = await variables.extras(app, "Mood: {{mood}}", date(2026, 10, 16))
    assert got_vars["mood"].startswith("mood: ")
    for h in hooks:
        await h(cid, "t1")
    item = await work.claim(store, "w", ["appraisal"], now=T0)
    assert item is not None
    assert await pool.run_one(item, "w") == "done"
    assert len(answer.calls) == 1
