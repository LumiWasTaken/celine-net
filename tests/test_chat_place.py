"""The agent's place, the chats: the list's groups, row state and source come from the
server, search finds titles then messages with marks, Branch from here copies the path,
and its mood next to its name is its own to set (mind__set_status, GET /api/agent/mood, event `mood`)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from chat_fixtures import user_says
from celine.backends.base import Done, TextDelta
from celine.api import agent as agent_api
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import api as conversations_api, store as conversations, tree, view
from celine.core.bus import EventBus
from celine.core.services import Services
from celine.errors import install_error_handler
from celine.turns import store as turns
from celine.turns.cancel import Token
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 1, 16, 2, 52, tzinfo=BERLIN)


@pytest.fixture
async def c(store):
    app = FastAPI()
    app.state.services = Services()
    install_error_handler(app)
    app.include_router(conversations_api.router)
    app.include_router(agent_api.router)
    app.state.services.store, app.state.services.cfg = store, load()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as client:
        client.cfg = app.state.services.cfg
        yield client


async def say(store, reply: str) -> None:
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, load(), FakeBackend([TextDelta(reply), Done(reason="stop")]),
                   EventBus(), Token(turn["id"]))


async def at(store, cid: str, when: str) -> None:
    await store.write(lambda db: db.execute(
        "UPDATE conversations SET updated_at=? WHERE id=?", (when, cid)))


def test_the_group_of_a_row_is_running_pinned_or_when_it_was_active_in_the_app_zone():
    g = lambda rank, iso: conversations.group_of(rank, iso, BERLIN, NOW)  # noqa: E731
    assert g(2, "2026-01-01T00:00:00+00:00") == "Running"
    assert g(1, "2026-01-01T00:00:00+00:00") == "Pinned"
    # 23:30 UTC on the 15th is 01:30 on the 16th in Berlin
    assert g(0, "2026-01-15T23:30:00+00:00") == "Today"
    assert g(0, "2026-01-15T12:00:00+00:00") == "Yesterday"
    assert g(0, "2026-01-09T12:00:00+00:00") == "Previous 7 days"
    assert g(0, "2026-01-08T12:00:00+00:00") == "Previous 30 days"
    assert g(0, "2025-12-17T12:00:00+00:00") == "Previous 30 days"
    assert g(0, "2025-12-16T12:00:00+00:00") == "2025"
    assert g(0, "2024-10-09T12:00:00+00:00") == "2024"
    # a month of this year
    assert conversations.group_of(0, "2026-03-02T12:00:00+00:00", BERLIN,
                                  datetime(2026, 10, 31, 12, tzinfo=BERLIN)) == "March"


async def test_the_list_runs_first_then_pinned_and_every_row_says_its_state(c, store):
    old = await conversations.create(store, "old")
    pinned = await conversations.create(store, "pinned")
    await conversations.update(store, pinned, pinned=True)
    failed = await conversations.create(store, "failed")
    await user_says(store, failed, "hi")
    t = await turns.claim(store, "w")
    await turns.transition(store, t["id"], failed, "failed")
    running = await conversations.create(store, "running")
    await user_says(store, running, "are you there")      # queued: live
    mission = await conversations.create(store, "mission", kind="mission")
    await at(store, old, "2025-10-09T12:00:00+00:00")

    body = (await c.get("/api/conversations", params={"place": "celine"})).json()
    rows = {r["id"]: r for r in body["conversations"]}
    order = [r["id"] for r in body["conversations"]]
    assert order[:2] == [running, pinned]
    assert mission not in rows and body["count"] == len(rows) == 4
    assert rows[running]["group"] == "Running"
    assert rows[running]["state"] == {"tone": "running", "words": ""}
    assert rows[pinned]["group"] == "Pinned" and rows[pinned]["state"] is None
    assert rows[failed]["state"] == {"tone": "error", "words": "The reply failed."}
    assert rows[old]["group"] == "2025" and rows[old]["dated"]
    assert not rows[pinned]["dated"] and not rows[running]["dated"]
    assert rows[old]["folded"] and not rows[failed]["folded"], \
        "a date group before Previous 7 days starts folded"
    assert "rank" not in rows[old]

    # frozen (guard/freeze.py): the queued turn waits, nothing runs
    await store.write(lambda c: c.execute("INSERT INTO kv(k, v) VALUES('frozen', '1')"))
    rows = {r["id"]: r for r in (await c.get("/api/conversations",
                                             params={"place": "celine"})).json()["conversations"]}
    assert rows[running]["group"] != "Running" and rows[running]["state"] is None


async def test_a_running_row_says_loading_while_its_model_loads(c, store):
    """The row says what its chat says (Status.tsx): "Loading <model>." from the live
    turn's newest llm.queue event, then Thinking once the model runs."""
    cid = await conversations.create(store, "running")
    await user_says(store, cid, "are you there")
    tid = (await turns.claim(store, "w"))["id"]

    async def state():
        rows = (await c.get("/api/conversations", params={"place": "celine"})).json()
        return next(r for r in rows["conversations"] if r["id"] == cid)["state"]
    assert await state() == {"tone": "running", "words": "Thinking"}
    await store.append_event(cid, "llm.queue", {"turn_id": tid, "state": "loading",
                                                "model": "big-model"})
    assert await state() == {"tone": "running", "words": "Loading big-model."}
    await store.append_event(cid, "llm.queue", {"turn_id": tid, "state": "running"})
    assert await state() == {"tone": "running", "words": "Thinking"}
    # the runner says streaming before each request; the model may load only then
    await turns.transition(store, tid, cid, "streaming")
    await store.append_event(cid, "llm.queue", {"turn_id": tid, "state": "loading",
                                                "model": "big-model"})
    assert await state() == {"tone": "running", "words": "Loading big-model."}


async def test_a_sub_agent_working_three_levels_down_runs_its_chat_first(c, store):
    top = await conversations.create(store, "top")
    await conversations.create(store, "quiet")
    deep = top
    for n in ("one", "two", "three"):
        deep = await conversations.create(store, n, agent_of=deep, agent_name=n)
    await user_says(store, deep, "work")                   # queued: live
    body = (await c.get("/api/conversations", params={"place": "celine"})).json()
    assert body["conversations"][0]["id"] == top
    assert body["conversations"][0]["group"] == "Running"


async def test_the_list_pages_by_rank_and_counts_each_shelf(c, store):
    ids = [await conversations.create(store, f"c{i}") for i in range(5)]
    await conversations.update(store, ids[2], pinned=True)
    await conversations.archive(store, ids[4])
    paged, cursor = [], None
    while True:
        body = (await c.get("/api/conversations", params={
            "limit": 2, **({"cursor": cursor} if cursor else {})})).json()
        paged += [r["id"] for r in body["conversations"]]
        if (cursor := body["next"]) is None:
            break
    assert paged[0] == ids[2] and sorted(paged) == sorted(ids[:4])
    assert (await c.get("/api/conversations?archived=true")).json()["count"] == 1


async def test_search_finds_titles_first_then_messages_with_their_marks(c, store):
    tides = await conversations.create(store, "How tides work")
    other = await conversations.create(store, "Something else")
    await user_says(store, other, "the tides were high at the lake today")
    await say(store, "two bulges, so two high tides a day")
    body = (await c.get("/api/messages", params={"q": "tides", "place": "celine"})).json()
    assert body["titles"] == [tides]
    hit = body["hits"][0]
    assert hit["conversation_id"] == other and hit["message_id"]
    a, b = hit["marks"][0]
    assert hit["snippet"][a:b].lower() == "tides" and "\x02" not in hit["snippet"]
    empty = (await c.get("/api/messages", params={"q": "tides", "archived": True})).json()
    assert empty == {"hits": [], "titles": []}


async def test_branch_from_here_copies_the_path_up_to_the_message(c, store):
    cid = await conversations.create(store, "Hedy")
    first, _, _ = await user_says(store, cid, "who invented frequency hopping")
    await say(store, "hedy lamarr and george antheil")
    reply = (await view.snapshot(store, cid))["messages"][-1]["id"]
    await user_says(store, cid, "and today?")
    await say(store, "every phone does it")

    r = await c.post(f"/api/conversations/{cid}/branch", json={"message_id": reply})
    out = r.json()
    assert out["title"] == "Branch of Hedy" and out["id"] != cid
    msgs = (await view.snapshot(store, out["id"]))["messages"]
    assert [m["content"] for m in msgs] == ["who invented frequency hopping",
                                            "hedy lamarr and george antheil"]
    assert (await c.post(f"/api/conversations/{cid}/branch",
                         json={"message_id": "nope"})).status_code == 404
    assert first not in [m["id"] for m in msgs], "copies, not the same rows"


async def test_branch_joins_its_steps_and_leaves_tool_rows_out(store):
    from celine.skills import ToolResult
    cid = await conversations.create(store)
    umid, tid, _ = await user_says(store, cid, "look it up")
    await turns.claim(store, "w")
    step = await tree.start_assistant_message(store, cid, umid, tid)
    await tree.finish_assistant_message(store, cid, step, "Let me look.")
    await turns.record_tool_calls(store, cid, step, [{
        "id": f"{tid}:0:0", "name": "arch__find", "arguments": "{}"}])
    await turns.finish_tool_call(store, cid, step, f"{tid}:0:0", "arch__find",
                                 ToolResult(content="found it"), "ok")
    final = await tree.start_assistant_message(store, cid, await tree.active_leaf(store, cid),
                                               tid)
    await tree.finish_assistant_message(store, cid, final, "It is 42.")
    await turns.transition(store, tid, cid, "done")
    out = await tree.branch(store, cid, final)
    msgs = (await view.snapshot(store, out["id"]))["messages"]
    assert out["title"] == "Branch"
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "look it up"), ("assistant", "Let me look.\n\nIt is 42.")]


async def test_export_is_the_path_as_markdown(c, store):
    cid = await conversations.create(store, "Tides & moon")
    await user_says(store, cid, "why two tides")
    await say(store, "two bulges")
    r = await c.get(f"/api/conversations/{cid}/export")
    assert r.status_code == 200 and "Tides---moon.md" in r.headers["content-disposition"]
    body = r.text
    assert body.startswith("# Tides & moon") and "why two tides" in body and "two bulges" in body
    assert (await c.get("/api/conversations/nope/export")).status_code == 404


async def test_the_agent_sets_its_mood_and_it_is_stored_sent_and_served(c, store):
    from types import SimpleNamespace
    from celine.skills import ToolContext
    from celine.skills import mind
    cid = await conversations.create(store)
    store.bus = EventBus()
    _, feed = store.bus.subscribe("global")
    assert (await c.get("/api/agent/mood")).json() == {"mood": None}
    cfg = load()
    skill = mind.Mind(cfg)
    skill.app = SimpleNamespace(store=store, cfg=cfg, llm=None, registry=None)
    ctx = ToolContext(cid, "t", "x", store, cfg, None)  # type: ignore[arg-type]
    assert not (await skill.set_status(ctx, "feeling great")).is_error, "its words stand"
    feed.receive_nowait()
    assert not (await skill.set_status(ctx, " \U0001f319✨ " * 30)).is_error
    assert (await c.get("/api/agent/mood")).json() == {"mood": None}, "mind is off by default"
    c.cfg.settings.features["mind"] = True
    got = (await c.get("/api/agent/mood")).json()["mood"]
    assert got["text"] == " \U0001f319✨ " * 30 and got["set_at"]
    ev = feed.receive_nowait()
    assert ev["type"] == "mood" and ev["mood"] == got
    c.cfg.settings.features["mind"] = False
    assert (await c.get("/api/agent/mood")).json() == {"mood": None}
