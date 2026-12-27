"""The turn loop's ends: every tool call returns its result to the next step, an empty
closing step after an earlier step spoke is dropped cleanly, a tool that fails the same
way stays usable, a step runs every call, no tool goes out as an empty stub, and Continue
on a capped turn gets a fresh budget."""
from __future__ import annotations

import json

import pytest

from chat_fixtures import until, user_says

from celine.backends.base import Done, TextDelta, ToolCallDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations
from celine.core.bus import EventBus
from celine.skills import Registry, ToolResult, tool
from celine.skills.meta import Skills
from celine.turns import store as turns
from celine.turns.cancel import Token
from celine.turns.runner import run_turn

pytestmark = pytest.mark.anyio


@pytest.fixture
def cfg():
    return load()


class Replies(FakeBackend):
    """Replies in order (the last one again when they run out); records the tools each
    request offered."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies
        self.offered: list[list[dict]] = []

    async def stream(self, messages, tools, body=None):
        self.calls.append(messages)
        self.offered.append(list(tools or []))
        for ev in self.replies[min(len(self.calls), len(self.replies)) - 1]:
            yield ev


def _calls(*calls) -> list:
    out = [ToolCallDelta(index=i, id=f"c{i}", name=n, arguments=json.dumps(a))
           for i, (n, a) in enumerate(calls)]
    return out + [Done(reason="tool_calls")]


class Notebook:
    name = "notebook"
    description = "Her notes."

    @tool(read_only=False)
    async def write(self, ctx, path: str, text: str) -> ToolResult:
        """Write a note."""
        return ToolResult(f"wrote {path}")


class Web:
    name = "web"
    description = "Searches the web."

    @tool()
    async def search(self, ctx, query: str) -> ToolResult:
        """Search."""
        return ToolResult("Search failed: the search server did not answer.", is_error=True)


class Browser:
    name = "browser"
    description = "A browser."
    status = "unset"
    error = "Not set up: see Settings, Tools."

    @tool()
    async def open(self, ctx, url: str) -> ToolResult:
        """Open a page."""
        return ToolResult("page")


def _registry(cfg, *skills) -> Registry:
    reg = Registry(cfg)
    for s in skills:
        reg.add(s)
    reg.add(Skills(reg, cfg))
    return reg


async def _run(store, cfg, reg, cid, backend) -> dict:
    await user_says(store, cid, "hello there")
    turn = await turns.claim(store, "w")
    await run_turn(turn, store, cfg, backend, EventBus(), Token(turn["id"]), reg)
    return turn


async def _results(store) -> list[tuple[str, str, str]]:
    return await store.read(lambda c: [tuple(r) for r in c.execute(
        "SELECT tc.name, tc.state, m.content FROM tool_calls tc JOIN messages m ON "
        "m.id = tc.result_message_id ORDER BY tc.rowid")])


async def test_an_answer_with_a_note_written_runs_the_next_step(store, cfg):
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("Saving that."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [TextDelta("Saved a.md for you."), Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert len(b.calls) == 2
    tools = [m for m in b.calls[1] if m["role"] == "tool"]
    assert [t["content"] for t in tools] == ["wrote a.md"]
    state, texts = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        [r[0] for r in c.execute("SELECT content FROM messages WHERE role='assistant' AND "
                                 "conversation_id=? ORDER BY rowid", (cid,))]))
    assert state == "done" and texts == ["Saving that.", "Saved a.md for you."]


async def test_an_empty_closing_step_after_an_earlier_step_spoke_drops_cleanly(store, cfg):
    from celine.conversations import tree, view
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("Sure, noted."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert len(b.calls) == 2
    state, texts, errs, line, final = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        [r[0] for r in c.execute("SELECT content FROM messages WHERE role='assistant' AND "
                                 "conversation_id=? ORDER BY rowid", (cid,))],
        c.execute("SELECT count(*) FROM events WHERE conversation_id=? AND type='error'",
                  (cid,)).fetchone()[0],
        conversations.last_line(c, tree.leaf(c, cid)),
        tree.final_words(c, turn["id"]),
    ))
    assert state == "done" and errs == 0
    assert texts == ["Sure, noted."]
    assert line == "Sure, noted." and final == "Sure, noted."
    assert (await view.snapshot(store, cid))["unanswered"] is None


async def test_a_reasoning_only_closing_step_after_an_earlier_step_spoke_keeps_the_answer(
        store, cfg):
    from celine.backends.base import ReasoningDelta
    from celine.conversations import tree, view
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("Sure, noted."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [ReasoningDelta("Already answered."), Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    assert len(b.calls) == 2
    state, rows, line, final = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        [(r[0], r[1]) for r in c.execute(
            "SELECT content, reasoning FROM messages WHERE role='assistant' AND "
            "conversation_id=? ORDER BY rowid", (cid,))],
        conversations.last_line(c, tree.leaf(c, cid)),
        tree.final_words(c, turn["id"]),
    ))
    assert state == "done"
    assert rows == [("Sure, noted.", None), ("", "Already answered.")]
    assert line == "Sure, noted." and final == "Sure, noted."
    assert (await view.snapshot(store, cid))["unanswered"] is None


async def test_a_mid_turn_user_message_still_requires_its_own_reply(store, cfg):
    from celine.conversations import tree, view

    class ArriveWhileWriting:
        name = "notebook"
        description = "Notes."

        @tool(read_only=False)
        async def write(self, ctx, path: str, text: str) -> ToolResult:
            """Write a note."""
            await user_says(ctx.store, ctx.conversation_id, "one more question")
            return ToolResult(f"wrote {path}")

    reg = _registry(cfg, ArriveWhileWriting())
    cid = await conversations.create(store)
    b = Replies([[TextDelta("First answer."), *_calls(
        ("notebook__write", {"path": "a.md", "text": "x"}))],
        [Done(reason="stop")]])
    turn = await _run(store, cfg, reg, cid, b)
    row = await store.read(lambda c: dict(c.execute(
        "SELECT state, reason_code FROM turns WHERE id=?", (turn["id"],)).fetchone()))
    assert row == {"state": "failed", "reason_code": "empty_reply"}
    assert await store.read(lambda c: tree.final_words(c, turn["id"])) == ""
    told = (await view.snapshot(store, cid))["unanswered"]
    assert told is not None and told["state"] == "failed" and told["turn_id"] == turn["id"]


async def test_a_tool_that_fails_the_same_way_stays_usable(store, cfg):
    reg = _registry(cfg, Web())
    cid = await conversations.create(store)
    b = Replies([_calls(("web__search", {"query": "cats"})),
                 _calls(("web__search", {"query": "dogs"})),
                 _calls(("web__search", {"query": "birds"})),
                 [TextDelta("I could not search."), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    assert len(rows) == 3
    assert not any(r[2].startswith("Not run") for r in rows)


async def test_a_step_runs_every_call(store, cfg):
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    many = [("notebook__write", {"path": f"n{i}.md", "text": "x"}) for i in range(30)]
    b = Replies([_calls(*many), [TextDelta("ok"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    rows = await _results(store)
    assert [r[1] for r in rows] == ["ok"] * 30


async def test_a_skill_that_is_down_right_now_keeps_its_tools_and_a_call_says_why(store, cfg):
    """A set-up skill whose server does not answer: its tools stay in the list (the
    same list when it is back), the tail says it is down, a call is refused with why."""
    gone = Browser()
    gone.status, gone.error = "down", "The server at 10.0.0.5 does not answer."
    reg = _registry(cfg, gone, Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("browser__open", {})), [TextDelta("ok"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    assert [t["function"]["name"] for t in b.offered[0]
            if t["function"]["name"].startswith("browser__")] == ["browser__open"]
    why = "browser is down: The server at 10.0.0.5 does not answer. Work without it."
    assert (await _results(store))[0][2] == why
    assert why in b.calls[0][-1]["content"]


async def test_a_skill_that_is_not_set_up_sends_no_tool_and_says_why(store, cfg):
    reg = _registry(cfg, Browser(), Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("browser__open", {})), [TextDelta("ok"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    sent = [t["function"] for t in b.offered[0]]
    assert not [t for t in sent if t["name"].startswith("browser__")]
    assert all(t["parameters"].get("properties") for t in sent)
    rows = await _results(store)
    assert rows[0][2] == "browser is down: Not set up: see Settings, Tools. Work without it."
    tail = b.calls[0][-1]["content"]
    assert "browser is down: Not set up: see Settings, Tools. Work without it." in tail, \
        "said in the tail, the system prompt stays as it was"
    assert "browser is down" not in b.calls[0][0]["content"]


async def test_load_refuses_a_down_skill(store, cfg):
    from celine.skills import ToolContext
    reg = _registry(cfg, Browser())
    cid = await conversations.create(store)
    ctx = ToolContext(conversation_id=cid, turn_id="t", tool_call_id="x", store=store,
                      config=cfg, emit=None)
    out = await reg.skills["skills"].load(ctx, names=["browser"])
    assert out.is_error and out.content == (
        "browser is down: Not set up: see Settings, Tools. Its tools stay out.")


async def test_continue_on_a_capped_turn_gets_a_fresh_step_budget(store, cfg):
    cfg.settings.general.update({"max_tool_iterations": 2})
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    # every reply writes a note without answering: the turn caps after two steps
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"}))])
    turn = await _run(store, cfg, reg, cid, b)
    state = await store.read(lambda c: c.execute(
        "SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0])
    assert state == "capped" and len(b.calls) == 2
    await turns.continue_turn(store, cid, turn["id"], reg)
    again = await turns.claim(store, "w")
    assert again["cap_base"] == 2
    await run_turn(again, store, cfg, b, EventBus(), Token(again["id"]), reg)
    assert len(b.calls) == 4               # two more steps, not none


async def test_tool_results_reach_the_agent_as_the_tool_made_them(store, cfg):
    cfg.agent.talk = "a chat.\n\n## how I sound\n\nshort and dry, a little formal\nmore\n"
    reg = _registry(cfg, Notebook())
    cid = await conversations.create(store)
    b = Replies([_calls(("notebook__write", {"path": "a.md", "text": "x"}),
                        ("notebook__write", {"path": "b.md", "text": "y"})),
                 [TextDelta("done"), Done(reason="stop")]])
    await _run(store, cfg, reg, cid, b)
    tools = [m for m in b.calls[1] if m["role"] == "tool"]
    assert [t["content"] for t in tools] == ["wrote a.md", "wrote b.md"]


async def test_a_stop_before_any_word_leaves_no_empty_reply(store, cfg):
    import anyio
    cid = await conversations.create(store)
    await user_says(store, cid, "hello there")
    turn = await turns.claim(store, "w")
    token = Token(turn["id"])
    slow = FakeBackend([TextDelta("late"), Done(reason="stop")], delay=3600)
    async with anyio.create_task_group() as tg:
        tg.start_soon(run_turn, turn, store, cfg, slow, EventBus(), token, None)
        await until(lambda: slow.calls)          # asked, no word yet
        token.cancel()
    state, replies, leaf, user = await store.read(lambda c: (
        c.execute("SELECT state FROM turns WHERE id=?", (turn["id"],)).fetchone()[0],
        c.execute("SELECT count(*) FROM messages WHERE role='assistant'").fetchone()[0],
        c.execute("SELECT active_leaf_id FROM conversations WHERE id=?", (cid,)).fetchone()[0],
        c.execute("SELECT id FROM messages WHERE role='user'").fetchone()[0]))
    assert (state, replies, leaf) == ("aborted", 0, user)


async def test_reasoning_deltas_batch_and_flush_before_text(store, cfg):
    from celine.backends.base import ReasoningDelta
    cid = await conversations.create(store)
    stream = [*([ReasoningDelta("t")] * 40), TextDelta("answer"), Done(reason="stop")]
    b = Replies([stream])
    await _run(store, cfg, _registry(cfg), cid, b)
    evs = await store.read(lambda c: [(r[0], json.loads(r[1])) for r in c.execute(
        "SELECT type, data FROM events WHERE conversation_id=? AND type IN "
        "('message.reasoning', 'message.delta') ORDER BY seq", (cid,))])
    kinds = [t for t, _ in evs]
    assert kinds[0] == "message.reasoning" and kinds[-1] == "message.delta"
    assert kinds.index("message.delta") == kinds.count("message.reasoning"), \
        "every reasoning chunk flushes before the first text delta"
    assert len([t for t in kinds if t == "message.reasoning"]) < 5, \
        "fast reasoning tokens are batched rather than committed one by one"
    joined = "".join(d["text"] for t, d in evs if t == "message.reasoning")
    assert joined == "t" * 40
