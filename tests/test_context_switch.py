"""Reply context route (`api/context.py`): inspecting what a reply's user message brought
up (`report.mind`)."""
from __future__ import annotations

import json

import pytest

from settings_fixtures import client, make_app, scratch

from celine import boot
from celine.api import context as context_api
from celine.conversations import store as conversations

pytestmark = pytest.mark.anyio


async def test_a_reply_shows_its_own_block_for_the_message_it_answers(
        tmp_path, monkeypatch, store):
    scratch(tmp_path, monkeypatch)
    app = make_app(boot.load(), store)
    app.include_router(context_api.router)
    chat = await conversations.create(store)
    report = {"mind": {"mood": "mood: soft, slight.", "gap": None}}

    def seed(c):
        for mid, parent, role in (("u1", None, "user"), ("a1", "u1", "assistant"),
                                  ("t1", "a1", "tool"), ("a2", "t1", "assistant")):
            c.execute("INSERT INTO messages(id, conversation_id, parent_id, role, content, "
                      "created_at) VALUES (?,?,?,?,'',datetime('now'))",
                      (mid, chat, parent, role))
        c.execute("INSERT INTO message_context(message_id, text, report) VALUES "
                  "('u1', 'mood: soft, slight.', ?)", (json.dumps(report),))
    await store.write(seed)
    async with client(app) as c:
        for mid in ("a1", "a2"):
            r = await c.get(f"/api/conversations/{chat}/messages/{mid}/context")
            assert r.json() == {"text": "mood: soft, slight.", "report": report}
        assert (await c.get(f"/api/conversations/{chat}/messages/nope/context")
                ).status_code == 404
