"""What a turn carries besides the conversation: the skills offered here, decided at
every turn start by one policy (`var/settings/context.toml`, copied once from
`config/context.toml`, holds `result_tokens`, the most one tool result takes,
tokens.result_cap).

Skills, only where skills/places.PLACES offers them: every skill with a tool on. The
tools array carries the core skills' tools (skills.CORE) with their parameters and every
other tool by name and one line (ToolSpec.as_name); it changes only with the switches,
never with a load. skills__load answers with the parameters and the skill's part of the
prompt as its result (skills/meta.py), and that result ages like any other.
"""
from __future__ import annotations

import sqlite3
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ..core.states import LIVE_SQL

DEFAULTS = {"result_tokens": 10_000}
WHOLE = ("result_tokens",)


def shares(cfg) -> dict:
    """The context numbers: context.toml over DEFAULTS."""
    return {**DEFAULTS, **(getattr(cfg, "context", None) or {})}


def read_shares(path: Path, problems: list) -> dict:
    """context.toml, checked: a bad value is one Problem and keeps its default."""
    from ..config import ConfigError, Problem, shown_path
    try:
        raw = tomllib.loads(path.read_text()) if path.is_file() else {}
    except tomllib.TOMLDecodeError as e:          # celine exits 2 naming the file
        raise ConfigError(f"{shown_path(path)}: {e}") from None
    except OSError as e:
        problems.append(Problem(shown_path(path), f"not read, the defaults count: {e}"))
        return dict(DEFAULTS)
    out = dict(DEFAULTS)
    for key, value in raw.items():
        if (why := share_problem(key, value)) is None:
            out[key] = int(value) if key in WHOLE else float(value)
        else:
            problems.append(Problem(shown_path(path), why))
    return out


def share_problem(key: str, value) -> str | None:
    """Why `value` cannot be the number `key`, or None when it can."""
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if key not in DEFAULTS:
        return f"unknown key {key}, ignored."
    if key == "result_tokens" and not (number and value == int(value)
                                       and 1000 <= value <= 200_000):
        return "result_tokens is a whole number of tokens from 1000 to 200000, such as 10000."
    return None


@dataclass
class Carried:
    """One selection. `skills`: the skills offered here with a tool on, in registry
    order; `others`: the skills offered here with every tool off, with why (`off`,
    `off here`)."""
    skills: list[str] = field(default_factory=list)
    others: dict[str, str] = field(default_factory=dict)


# ---- skills --------------------------------------------------------------------------

def place(c: sqlite3.Connection, cid: str, turn_id: str | None = None) -> str:
    """Where a turn of `cid` runs (skills/places.place_of): turn `turn_id`'s place, else
    the newest live turn's there."""
    from ..skills.places import place_of
    if turn_id is None:
        r = c.execute("SELECT id FROM turns WHERE conversation_id=? AND state IN "
                      f"{LIVE_SQL} ORDER BY rowid DESC LIMIT 1", (cid,)).fetchone()
        turn_id = r[0] if r else None
    return place_of(c, cid, turn_id)


async def offered(registry, store, cid: str, turn_id: str | None = None
                  ) -> dict[str, list]:
    """The tools each skill offers in this conversation: only in the places
    skills/places.PLACES puts it (an MCP connector: chat, mission, background), and only
    what its offered_in allows (no sub_agents at sub_agents.skill.MAX_DEPTH, the intercom's
    start_chat away from the user), and to a sub-agent with read access only its
    read-only tools (skills/gating.read_mode_has), to one started from an agent template
    with `tools` only those skills (sub_agents/templates.py); skills offering none left out. The
    skill index, a load, a guide and the request's tools all read it, so what it is
    offered by name is what it may call."""
    from ..skills.gating import read_mode_has
    from ..skills.places import offered as offered_at
    from ..sub_agents.skill import reads_only
    at = "chat" if store is None else await store.read(lambda c: place(c, cid, turn_id))
    out: dict[str, list] = {}
    for spec in registry.tools.values():
        if offered_at(spec.skill, at):
            out.setdefault(spec.skill, []).append(spec)
    for name, skill in registry.skills.items():
        if name not in out or not hasattr(skill, "offered_in"):
            continue
        o = await skill.offered_in(store, cid)
        if isinstance(o, (set, frozenset)):
            out[name] = [s for s in out[name] if s.name in o]
        elif not o:
            out[name] = []
    if store is not None and await reads_only(store, cid):
        out = {n: [s for s in specs if read_mode_has(s)] for n, specs in out.items()}
    if store is not None and registry.cfg is not None:
        from ..sub_agents import templates
        mine = templates.skills_of(await store.read(
            lambda c: templates.of(c, cid, registry.cfg)))
        if mine is not None:
            out = {n: specs for n, specs in out.items() if n in mine}
    return {n: specs for n, specs in out.items() if specs}


async def _skills(store, cfg, registry, cid: str) -> tuple[list[str], dict[str, str]]:
    """(the skills offered here with a tool on, in registry order; the ones with every
    tool off, with why)."""
    from ..skills.gating import is_enabled, overrides_for, reason
    if not registry:
        return [], {}
    overrides = await overrides_for(store, cid)
    here = await offered(registry, store, cid)
    others: dict[str, str] = {}
    for name, specs in here.items():
        if not any(is_enabled(s, overrides, cfg) for s in specs):
            here_off = any(reason(s, overrides, cfg) == "here" for s in specs)
            others[name] = "off here" if here_off else "off"
    return [n for n in registry.skills if n in here and n not in others], others


# ---- one selection -------------------------------------------------------------------

async def select(store, cfg, registry, cid: str, backend) -> Carried:
    """What it carries now."""
    exists = await store.read(lambda c: c.execute(
        "SELECT 1 FROM conversations WHERE id=?", (cid,)).fetchone())
    if exists is None:
        return Carried()
    skills, others = await _skills(store, cfg, registry, cid)
    return Carried(skills, others)
