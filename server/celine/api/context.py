"""What a reply's user message brought up (`message_context`, skills/mind.py).

Route: GET /conversations/{cid}/messages/{mid}/context."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Request

from ..errors import NotFound
from .deps import services_of

router = APIRouter(prefix="/api")


@router.get("/conversations/{cid}/messages/{mid}/context")
async def reply_context(request: Request, cid: str, mid: str) -> dict:
    """The context block of the user message the reply `mid` (its first step) answers:
    {text, report} (turns/message_context.py; report.mind is On its mind,
    skills/mind.py). 404: no such reply, or that message has no block."""
    def fn(c: sqlite3.Connection):
        return c.execute(
            "WITH RECURSIVE up(id, parent_id, role) AS ("
            " SELECT id, parent_id, role FROM messages WHERE id=? AND conversation_id=?"
            " UNION ALL SELECT m.id, m.parent_id, m.role FROM messages m"
            " JOIN up ON m.id = up.parent_id WHERE up.role != 'user')"
            " SELECT x.text, x.report FROM up JOIN message_context x ON x.message_id = up.id"
            " WHERE up.role = 'user' AND x.text IS NOT NULL", (mid, cid)).fetchone()
    r = await services_of(request).store.read(fn)
    if r is None:
        raise NotFound("context")
    return {"text": r[0], "report": json.loads(r[1] or "{}")}
