"""The Context tab: persona, tools and history blocks, with unpulled notes on disk
left out until a tool reads them."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from celine import boot
from celine.conversations import store as conversations
from celine.skills import notebook_index
from compaction_fixtures import Model
from settings_fixtures import client, make_app, scratch

pytestmark = pytest.mark.anyio


async def test_the_context_tab_counts_persona_tools_and_history(tmp_path, monkeypatch, store):
    scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    note = cfg.agent.notebook / "lore" / "sea.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    text = "The sea by the house is grey. " * 40
    note.write_text(text)
    await notebook_index.upsert(store, "lore/sea.md", "a note", len(text), text)
    cid = await conversations.create(store)
    app = make_app(cfg, store)
    app.state.services.dispatcher = SimpleNamespace(
        notify=lambda: None, backend_factory=lambda: Model(window=65_536),
        bound=lambda cid, **_: Model(window=65_536), llm=None, _tg=None)
    async with client(app) as api:
        ctx = (await api.get(f"/api/conversations/{cid}/context")).json()
    assert [b["name"] for b in ctx["blocks"]] == ["persona", "talk", "about", "tools", "history"]
    assert "notes" not in ctx and "auto_context" not in ctx
    blocks = {b["name"]: b["tokens"] for b in ctx["blocks"]}
    assert blocks["history"] < 100, "an unpulled note on disk is not in the conversation"
