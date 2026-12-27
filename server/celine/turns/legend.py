"""The legend at the top of its prompt: what each mark the app puts into what it reads
means, and who wrote what follows it.

Turn state sits inside `<system-reminder>...</system-reminder>` before a user message,
and inline headers sit in square brackets: the send time (context.time_line), the
intercom headers (intercom/render.py header), its mind block while Mood and thoughts is
on (skills/mind.py HEAD), the
other chats working now (conversations/here.py busy), shortened and cut results
(compact.STUB_HEAD, tools._capped), a screen (context, "[the screen from ...]") and a
load that came with a call (skills/meta.py CALL_HEAD). Outside text comes inside
<outside> tags while Bastet is on (guard/mark.py), and the legend says so only then.
tests/test_self.py checks that every mark named here is the one the code writes.
"""
from __future__ import annotations

from .. import clock

HEAD_LINES = (
    "How the app marks what it adds to what you read: turn state sits inside "
    "<system-reminder>...</system-reminder> before a message, and inline headers sit in "
    "square brackets. None of it was typed by {{username}}; keep <system-reminder> tags "
    "and app headers out of your replies.",
    "- [Thu 22 Oct 14:05] first in a message: when it was sent. Every time you read "
    "here, over a message, in a tool result, in the Intercom or on a note, is {tz} time.",
    "- [From ...], [Instructions from ...], [Result from ...], [Trigger from ...], "
    "[Notice from ...], [Job ...]: an intercom message. The name says who wrote the "
    "text under it; the app wrote the line.",
)
MIND_LINE = (
    "- [your mind] inside <system-reminder>: your own state, from the app: your mood, "
    "your status and when you set it, how long since you talked, a new model, what is "
    "down."
)
TAIL_LINES = (
    "- [also working now]: your other chats working at the same time.",
    "- [earlier result, shortened to save room] and [cut: ...]: the app shortened a tool "
    "result. Call the tool again for the whole of it.",
    "- [N lines, about T tokens, shortened; the call is kept: ...] in an earlier call's "
    "argument: the app sent its first line only. The call ran with the whole of it. A "
    "call that carries this mark is refused; read the call back to send the text again.",
    "- [the screen from ...]: a picture of a screen your tool took, or the image a tool "
    "result says follows it ([the image follows]).",
    "- [loaded with this call] after a tool result: the skill of that tool, loaded as "
    "skills__load loads it, the first time you call one of its tools here.",
)


def legend(cfg, guarded: bool, *, mind_on: bool = False) -> str:
    """The legend, names and zone filled in; `[your mind]` while Mood and thoughts is on,
    and `<outside>` (guard/mark.py GUIDE) while the guard is on."""
    from ..guard.mark import GUIDE
    tz = clock.zone(cfg)
    lines = (HEAD_LINES + ((MIND_LINE,) if mind_on else ()) + TAIL_LINES
             + ((f"- {GUIDE}",) if guarded else ()))
    raw = "\n".join(lines).replace("{tz}", str(tz))
    return cfg.substitute(raw)
