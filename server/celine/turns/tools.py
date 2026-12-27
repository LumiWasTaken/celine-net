"""The single chokepoint every tool call resolves through."""
from __future__ import annotations

import inspect
import difflib
import json
import re
import keyword
import logging
from dataclasses import replace

import anyio

from .. import guard, metrics
from ..errors import mask, mask_all
from ..guard import calls as bastet_calls, facts as guard_facts, mark
from ..guard import page as guard_page, passes as guard_passes, sources
from ..skills import CORE, META, ToolContext, ToolResult
from ..skills.gating import (down_sentence, is_enabled, off, read_mode_has,
                             read_only_refusal)
from .cancel import until_stop
from . import compact, store as turns

log = logging.getLogger("celine.tools")


async def run_tool_calls(turn, calls, store, cfg, registry, overrides,
                         token, jobs=None) -> None:
    """Runs a reply's calls and stores each result (the context builder sends them).

    The calls of one reply run concurrently when each is read-only and blocking, or
    hands work that only adds (not destructive) to a job, like several sub-agents
    started at once. Results are written in call order either way. Every call runs.
    Each call's arguments are parsed once, here (`args`: the object, or None when they
    are not one)."""
    tid, cid = turn["id"], turn["conversation_id"]
    calls = [{**c, "args": parsed(c["arguments"])} for c in calls]
    guarded = guard.enabled(cfg, cid)
    _guard_repeats(turn, calls, registry, cfg)

    async def write(call, out) -> None:
        state, result, withheld = out
        result = await checked(received(result, turn, call, guarded, registry), turn,
                               call, store, cfg, getattr(registry, "app", None))
        if state not in ("gated", "detached", "cancelled"):
            result = await _with_guide(result, turn, call, store, cfg, registry,
                                       marked(result, guarded))
        withheld = mask(withheld or "") or None
        await turns.finish_tool_call(store, cid, call["message_id"], call["id"],
                                     call["name"], result, state, withheld)
        _seen(registry, cid, call["name"])
        known = registry is not None and registry.get(call["name"]) is not None
        metrics.TOOL_CALLS.labels(call["name"] if known else "unknown", state).inc()
        why = {"reason": compact.one_line(result.content, 200)} \
            if result.is_error or state == "gated" else {}
        log.info("tool done", extra={"event": "tool.done", "turn": tid,
                                     "tool": call["name"], "state": state, **why})
    if _concurrent(calls, registry):
        done: dict[str, tuple] = {}

        async def one(call):
            done[call["id"]] = await _resolve(
                turn, call, store, cfg, registry, overrides, token, jobs)
        async with anyio.create_task_group() as tg:
            for call in calls:
                tg.start_soon(one, call)
        for call in calls:
            if done.get(call["id"]) is not None:     # None: shutdown before it started
                await write(call, done[call["id"]])
        return
    for call in calls:
        out = await _resolve(turn, call, store, cfg, registry, overrides, token, jobs)
        if out is None:                            # shutdown: left pending, settled interrupted
            break
        await write(call, out)


def parsed(arguments: str | None) -> dict | None:
    """A call's arguments as the object they must be; None when they are not one."""
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    return args if isinstance(args, dict) else None


# ---- archive exact-repeat guard ---------------------------------------------------
# A model that loops on one archive query is bounded here per turn, at the two tools
# whose repetition is pure waste: the same search or count, byte for byte after
# defaults, gets a note on its second call and is refused from its fourth. It is not a
# budget: varied arguments are never touched, and read/navigation tools stay repeatable.
_REPEAT_TOOLS = frozenset({"chat_archive__search", "chat_archive__count"})
_REPEAT_NOTE_AT = 2       # second identical call: runs, with a note
_REPEAT_REFUSE_AT = 4     # fourth and later: refused, nothing runs
REPEAT_NOTE = ("Note: this is the 2nd identical chat_archive call this turn. It ran "
               "again and cannot return anything new. To move on, change about, scope or "
               "period, read a result, or answer.")
REPEAT_REFUSAL = ("Refused: 4 or more identical chat_archive calls this turn. An "
                  "identical repeat cannot return anything new. Change about, scope or "
                  "period, read a result, or answer.")


def _repeat_counts(turn: dict) -> dict:
    """The turn's per-key archive repeat counts. They live in `turn["guides"]`, the one
    mutable dict the runner hands to every step of the turn by reference (runner makes a
    shallow copy per step), so a loop across steps counts against the same turn and never
    against another."""
    guides = turn.setdefault("guides", {})
    return guides.setdefault("_archive_repeats", {})


def _canonical_args(spec, args: dict) -> dict:
    """`args` with schema/function defaults filled in, so an omitted parameter and its
    explicit default canonicalize the same. List order is kept."""
    out = dict(args)
    for pname, param in inspect.signature(spec.fn).parameters.items():
        if pname in ("self", "ctx"):
            continue
        wire = pname[:-1] if pname.endswith("_") and keyword.iskeyword(pname[:-1]) else pname
        if wire not in out:
            if param.default is not inspect.Parameter.empty:
                out[wire] = param.default
        elif out[wire] is None and param.default is not inspect.Parameter.empty:
            out[wire] = param.default      # an explicit null is its default (mistyped)
    return out


def _repeat_key(spec, args: dict) -> str:
    """The identity of one archive call: canonical args, order kept, sorted by key."""
    return json.dumps(_canonical_args(spec, args), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def _guard_repeats(turn, calls, registry, cfg) -> None:
    """Marks repeated archive search/count calls of this turn, in call order, before any
    call is dispatched (so concurrent duplicates are counted deterministically). A call
    whose arguments are not a valid object for its schema is never counted. First call
    plain, second noted, third plain, fourth and later refused."""
    if registry is None:
        return
    counts = _repeat_counts(turn)
    for call in calls:
        if call["name"] not in _REPEAT_TOOLS:
            continue
        spec = registry.get(call["name"])
        if spec is None:
            continue
        args = _lenient(call["args"], spec.schema)
        if _invalid(args, call["arguments"], spec, cfg) is not None:
            continue                        # invalid or not an object: no count
        key = f"{call['name']}\0{_repeat_key(spec, args)}"
        n = counts.get(key, 0) + 1
        counts[key] = n
        if n >= _REPEAT_REFUSE_AT:
            call["repeat_refusal"] = REPEAT_REFUSAL
        elif n == _REPEAT_NOTE_AT:
            call["repeat_note"] = True


def _seen(registry, cid: str, name: str) -> None:
    """A result landed: the approvals name the last one that read from outside
    (celine/approvals.py)."""
    approvals = getattr(getattr(registry, "app", None), "approvals", None)
    if approvals is not None:
        approvals.seen(cid, name)


async def _with_guide(result: ToolResult, turn, call: dict, store, cfg, registry,
                      shown: str) -> ToolResult:
    """A call that reached its tool, of a skill whose guide is not in what it reads
    (skills/meta.py had): the skill's load comes with it (Skills.with_call), in display
    "guide", after the result as it reads it (mark.shown, outside any wrapper), in the
    room the result (`shown`) left of the cap, so one tool message stays inside it.
    `turn["guides"]` holds what it has for the whole turn ({"had": skills}), read once."""
    from . import tokens
    from ..skills.meta import had
    meta = registry.skills.get(META) if registry is not None else None
    spec = registry.get(call["name"]) if meta is not None else None
    if spec is None or not meta.comes_with_calls(spec.skill):
        return result
    cid = turn["conversation_id"]
    cache = turn["guides"]
    if "had" not in cache:
        cache["had"] = await store.read(lambda c: had(c, cid))
    if spec.skill in cache["had"]:
        return result
    cap = turn.get("max_output_tokens")
    room = int(cap) - tokens.estimate(shown + "\n\n", "tool") if cap else None

    async def quiet(note: str, **data) -> None:
        pass
    ctx = ToolContext(conversation_id=cid, turn_id=turn["id"], tool_call_id=call["id"],
                      store=store, config=cfg, emit=quiet, max_output_tokens=room)
    text = await meta.with_call(ctx, spec.skill)
    if text is None:
        return result
    cache["had"].add(spec.skill)
    return replace(result, display={**(result.display or {}),
                                    "guide": {"skill": spec.skill, "text": text}})


def received(result: ToolResult, turn, call: dict, guarded: bool,
             registry=None) -> ToolResult:
    """A result as the runner receives it, from its turn or a job: no known secret in
    it, its text or its row (errors.mask: a key, a vault password), then capped, its
    class written (display "class", guard/facts.py: who may see it), and, while the
    guard is on (`guarded`: Watch or On), labelled when someone else wrote it
    (guard/sources.py: display "outside"). With the guard off no result is labelled.
    `call["args"]`: its arguments as run_tool_calls parsed them."""
    result = _capped(replace(result, content=mask(result.content),
                             display=mask_all(result.display)), turn)
    cls = guard_facts.result_class(call["name"], result.display or {}, registry)
    if cls and not result.is_error:
        result = replace(result, display={**(result.display or {}), "class": cls})
    if not guarded:
        if "outside" in (result.display or {}):     # a skill's own flag (shellboxd's)
            result = replace(result, display={k: v for k, v in result.display.items()
                                              if k != "outside"})
        return result
    if (result.display or {}).get("raised"):
        return result
    label = sources.label(call["name"], call.get("args") or {}, result,
                          guard_facts.mcp_of(registry, call["name"]))
    if label is None:
        return result
    return replace(result, display={**(result.display or {}), "outside": label})


async def checked(result: ToolResult, turn, call: dict, store, cfg, app) -> ToolResult:
    """Bastet's page check on a received result (guard/page.py), while the guard is on
    (Watch or On); with it off the result as it is. In its turn or from a job (`app`:
    the running services, None in a bare runner: no judge, the patterns alone)."""
    gm = guard.mode(cfg, turn["conversation_id"])
    if gm == "off":
        return result
    return await guard_page.check(result, turn=turn, call=call, store=store, cfg=cfg,
                                  llm=getattr(app, "llm", None), mode=gm, app=app)


def marked(result: ToolResult, guarded: bool) -> str:
    """The result's text as it reads it (guard/mark.py shown)."""
    return mark.shown(result.content, result.display, guarded)


def _capped(result: ToolResult, turn) -> ToolResult:
    """The backstop for tools that ignore ctx.max_output_tokens (MCP, shell): one result
    never takes more than the cap (tokens.result_cap). Its start and its end are kept,
    the cut line between them says how much is left out and how to get it."""
    cap = turn.get("max_output_tokens")
    if not cap or not result.content:
        return result
    from . import tokens
    head, tail, shown, total = tokens.cut_middle(result.content, int(cap))
    if not tail:
        return result
    return replace(result, content=f"{head}\n\n[cut: {total - shown:,} of {total:,} tokens "
                                   f"left out here, between the start and the end. Page "
                                   f"through it, or read the part you need from its "
                                   f"file.]\n\n{tail}")


def _concurrent(calls, registry) -> bool:
    if len(calls) < 2 or registry is None:
        return False
    for call in calls:
        spec = registry.get(call["name"])
        if spec is None:
            continue                     # answered with an error, touches nothing
        if spec.mode == "blocking" and not spec.mutating:
            continue
        if spec.mode == "detach" and not spec.annotations.destructive:
            continue
        return False
    return True


BACKGROUND_AFTER = 5  # seconds a call it asked into the background runs before it
                      # detaches: a quick one, or one that fails at once, still answers
                      # directly. Nothing detaches unasked: a call runs in its turn to
                      # its end or its time.
TIME_UP = "Not run: the reply reached the Turn time limit."
# a call whose arguments end mid-way because the reply reached its length limit
CUT = ("your reply reached its length limit before this call's arguments ended. Send "
       "the call again with shorter arguments, or the content in several calls.")


# Every path returns a result: an unanswered tool_call makes the conversation
# unusable on the next request.
async def _resolve(turn, call, store, cfg, registry, overrides, token, jobs):
    """-> (state, ToolResult, withheld_output), or None when the server is shutting
    down and the step has not started (it stays pending until its turn ends
    interrupted). Never raises. The steps, in order: stopped, replayed, frozen (the
    house refuses), offered, valid, Bastet, then the call itself."""
    if token.cancelled:
        return None if token.shutdown else ("cancelled", ToolResult(content="cancelled"),
                                            None)
    if (done := await _replayed(store, turn, call)) is not None:
        return done
    if (refusal := call.get("repeat_refusal")):
        # an archive exact repeat, refused before anything runs (tools._guard_repeats)
        return "error", ToolResult(content=refusal, is_error=True), None
    if (shut := await bastet_calls.frozen(store, cfg, call["name"])) is not None:
        return (*shut, None)
    spec = registry.get(call["name"])
    offered = await _offered(turn, spec, registry, store)
    if (no := _not_offered(offered, turn, call["name"], spec, registry, overrides,
                           cfg)) is not None:
        return no
    args = _lenient(call["args"], spec.schema)
    if (wrong := _invalid(args, call["arguments"], spec, cfg)) is not None:
        # a tool sent by name: what it takes, in one line, with the error
        full = "" if spec.skill in CORE else f"\n{call['name']} takes {_takes(spec.schema)}."
        if args is None and turn.get("cut"):
            wrong = CUT
        return "error", ToolResult(content=f"invalid arguments: {wrong}{full}",
                                   is_error=True), None

    if call["name"] in getattr(getattr(cfg, "settings", None), "approval", ()):
        no = await _approval(turn, call, args, cfg, registry)
        if token.cancelled and token.shutdown:
            return None
        if no is not None:
            return "gated", ToolResult(content=no, display={"gated": True,
                                                            "tool": call["name"]}), None

    said: list[str] = []

    async def progress(note: str) -> None:
        said.append(note)
        await turns.tool_progress(store, turn["conversation_id"], call["id"], note)
    # Bastet (guard/calls.py), before the time check: its wait for the judge counts on
    # its clock
    gate = await bastet_calls.at_call(turn, call, spec, args, store=store, cfg=cfg,
                                      registry=registry, token=token, jobs=jobs,
                                      progress=progress)
    if said:                    # its "waiting for Bastet" is over: the row says no more
        await progress("")
    if gate.pending:
        return None
    if gate.refusal is not None:
        return (*gate.refusal, None)
    out = await _run_call(turn, call, spec, args, store, cfg, token, jobs)
    if out is None:
        await guard_passes.retell(store, gate.told)   # shutdown: its next result tells them
        return out
    if call.get("repeat_note") and out[0] == "ok" and not out[1].is_error:
        # the second identical archive call ran: its fresh result carries the note
        state, result, withheld = out
        out = state, replace(result, content=f"{result.content}\n\n{REPEAT_NOTE}"), withheld
    if not gate.lines:
        return out
    # after the result, outside any <outside> wrapper and the cap (marked())
    state, result, withheld = out
    return state, replace(result, display={**(result.display or {}),
                                           "bastet": gate.lines}), withheld


async def _approval(turn, call, args, cfg, registry) -> str | None:
    """A tool on Require approval (Settings, Tools): the user's answer before it runs
    (approvals.py, kind "tool"), the guard on or off. -> None on their yes, else the
    approvals' sentence for its result."""
    from ..settings.tools_meta import label
    approvals = getattr(getattr(registry, "app", None), "approvals", None)
    if approvals is None:
        return f"{cfg.user} did not answer; nothing was done."
    return await approvals.ask(
        "tool", turn["conversation_id"], f"run {label(call['name'])}",
        detail=("Arguments", json.dumps(args or {}, indent=2, ensure_ascii=False)),
        call=call["id"])


async def _replayed(store, turn, call):
    """Journal replay: the call id is deterministic, so a crash-repeated step reads its
    old result."""
    done = await turns.existing_tool_result(store, call["id"])
    if done is None:
        return None
    log.info("replayed from journal", extra={"event": "tool.replayed",
                                             "turn": turn["id"], "tool": call["name"]})
    # its display too: what came after its result (mark.shown) comes again
    return done["state"], ToolResult(content=done["content"], display=done["display"]), None


async def _offered(turn, spec, registry, store) -> frozenset[str]:
    """The tools this step has: the turn's, and those of `spec`'s skill when it is
    offered here now but was not at the turn's start (a feature switched on by an
    approval mid-turn): called by name at once, its parameters from skills__load. The
    tools array stays as the turn started (turns/prompt.py wire_tools)."""
    have = turn["offered"]
    if spec is None or spec.wire_name in have:
        return have
    from .loads import offered
    now = await offered(registry, store, turn["conversation_id"], turn["id"])
    return have | {s.wire_name for s in now.get(spec.skill, ())}


def _not_offered(offered, turn, name: str, spec, registry, overrides, cfg):
    """The refusal of a call to a tool this step does not have (`offered`, _offered):
    made up, not offered here, outside a read-only sub-agent's tools, of a skill that is
    down or off. None when it has it."""
    skill = name.split("__")[0]
    if spec is None:
        # a made-up tool of a real skill: name the ones it has
        real = sorted(t for t in offered if t.startswith(skill + "__"))
        return "error", ToolResult(content=(
            f"There is no tool {name}. The {skill} skill has {', '.join(real)}. "
            f"skills__read_guide(name=\"{skill}\") shows how to use them."
            if real else f"There is no tool {name}."), is_error=True), None
    if name not in offered:
        here = ", ".join(sorted(t for t in offered if t.startswith(skill + "__")))
        if turn.get("read_only") and not read_mode_has(spec):
            text = read_only_refusal(skill, here or "none")
        else:
            text = (f"{name} is not in this conversation; its {skill} tools are: {here}."
                    if here else f"{name} is not in this conversation; it has no {skill} "
                                 f"tools.")
        return "gated", ToolResult(content=text, display={"gated": True, "tool": name}), None
    if why := registry.down(spec.skill):
        return "gated", ToolResult(content=cfg.substitute(down_sentence(spec.skill, why)),
                                   display={"gated": True, "tool": name}), None
    if not is_enabled(spec, overrides, cfg):
        whole = not any(is_enabled(s, overrides, cfg) for s in registry.tools.values()
                        if s.skill == spec.skill)
        return "gated", ToolResult(content=off(spec.skill if whole else name),
                                   display={"gated": True, "tool": name}), None
    return None


def _invalid(args: dict | None, arguments: str | None, spec, cfg) -> str | None:
    """What is wrong with the arguments for `spec`'s schema; None when they fit (after
    _lenient). `arguments`: as it sent them, read again only to say why they are not an
    object."""
    if args is None:
        try:
            json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return str(e)
        return "arguments must be an object"
    props = spec.schema.get("properties", {})
    unknown = set(args) - set(props)
    missing = set(spec.schema.get("required", [])) - set(args)
    if unknown or missing:
        parts = []
        for m in sorted(missing):
            opts = (props.get(m) or {}).get("enum")
            desc = cfg.substitute((props.get(m) or {}).get("description", "")).strip().rstrip(".")
            hint = f" (one of {', '.join(map(str, opts))})" if opts else ""
            parts.append(f"missing {m}{hint}" + (f" ({desc})" if desc else ""))
        for u in sorted(unknown):
            near = _meant(u, sorted(missing), list(props))
            parts.append(f"{u} is not a parameter" + (f", did you mean {near}?" if near else ""))
        prefix = "received {}: " if not args else ""
        return prefix + "; ".join(parts)
    return mistyped(args, spec.schema) or _marked(args)


def _marked(args: dict) -> str | None:
    """An argument with a line that ends in the app's own shortening mark
    (compact.short_arguments): the model copied an aged call as the context showed it.
    The mark is never content."""
    if (hit := compact.marked(args)) is None:
        return None
    key, cid = hit
    return (f"{key} holds the app's shortening mark of call {cid} in place of its text, "
            f"and past_conversations__read_tool_call(id=\"{cid}\") reads the whole call back")


def _meant(name: str, missing: list[str], props: list[str]) -> str | None:
    """The parameter a wrong name most likely means: a missing one it abbreviates (cmd:
    command), else the closest name of all."""
    def abbreviates(full: str) -> bool:
        it = iter(full.lower())
        return name[:1].lower() == full[:1].lower() and all(c in it for c in name.lower())
    return next((m for m in missing if abbreviates(m)), None) or next(
        iter(difflib.get_close_matches(name, props, 1, 0.5)), None)


def _lenient(args: dict | None, schema: dict) -> dict | None:
    """The arguments with a plain value written as a string read as its type where the
    schema asks for one: "true"/"False" for a boolean, "10" for a number. Anything else
    as it came, for _invalid to name."""
    if not isinstance(args, dict):
        return args
    props, out = schema.get("properties", {}), dict(args)
    for key, v in args.items():
        kind = _kind(props.get(key) or {})
        if not isinstance(v, str) or kind not in ("boolean", "integer", "number"):
            continue
        t = v.strip()
        if kind == "boolean" and t.lower() in ("true", "false"):
            out[key] = t.lower() == "true"
        elif kind == "integer" and re.fullmatch(r"-?\d+", t):
            out[key] = int(t)
        elif kind == "number" and re.fullmatch(r"-?\d+(\.\d+)?", t):
            out[key] = float(t) if "." in t else int(t)
    return out


def _takes(schema: dict) -> str:
    """A tool's parameters in one line: each name, its type, required ones marked."""
    props, required = schema.get("properties", {}), set(schema.get("required", []))
    return ", ".join(f"{k} ({_says(p)}" + (", required)" if k in required else ")")
                     for k, p in props.items()) or "no parameters"


def _says(prop: dict) -> str:
    """A parameter's type in words: `one of best, first, last`, `a list of strings`."""
    one = next((x for x in [prop, *(prop.get("anyOf") or ())] if x.get("type") != "null"
                and ("enum" in x or x.get("type") == "array")), prop)
    if one.get("enum"):
        return "one of " + ", ".join(map(str, one["enum"]))
    if one.get("type") == "array":
        item = _WORD.get(_kind(one.get("items") or {}) or "", "a value")
        return "a list of " + {"a string": "strings", "a whole number": "whole numbers",
                               "a number": "numbers"}.get(item, "values")
    return _WORD.get(_kind(prop) or "", "a value")


# lists and objects are left to the tools: several read a string as one (a comma list,
# a JSON list in a string)
_FITS = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
_WORD = {"string": "a string", "integer": "a whole number", "number": "a number",
         "boolean": "true or false"}


def _kind(prop: dict) -> str | None:
    """A parameter's one JSON type: `type`, or the one not null of a type list or an
    anyOf (an MCP server's optional `str | None`); None when it is several."""
    kinds = prop.get("type") or [k.get("type") for k in prop.get("anyOf") or ()]
    kinds = [kinds] if isinstance(kinds, str) else [k for k in kinds if k != "null"]
    return kinds[0] if len(kinds) == 1 else None


def mistyped(args: dict, schema: dict) -> str | None:
    """The arguments whose value is not of their schema's plain type or not in its
    enum ("find is a string", "what is one of view, locate"), or None. Nothing is
    converted. A null for a parameter that is not required is its default."""
    props, required = schema.get("properties", {}), set(schema.get("required", ()))
    wrong = []
    for key, v in args.items():
        kind = _kind(props.get(key) or {})
        if kind not in _FITS or (v is None and key not in required):
            continue
        if not isinstance(v, _FITS[kind]) or (isinstance(v, bool) and kind != "boolean"):
            wrong.append(f"{key} is {_WORD[kind]}")
        elif (opts := (props.get(key) or {}).get("enum")) and v not in opts:
            wrong.append(f"{key} is one of {', '.join(map(str, opts))}")
    return "; ".join(wrong) or None


def _takes_any(fn) -> bool:
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in inspect.signature(fn).parameters.values())


async def _run_call(turn, call, spec, args, store, cfg, token, jobs):
    """The call itself, after every check: the turn's time, then the tool, in its turn
    or handed to a job."""
    cid, tid, name = turn["conversation_id"], turn["id"], call["name"]
    # the turn's time: nothing starts after it is up, and nothing runs past it
    left = turn["time_left"]() if turn.get("time_left") else None
    if left is not None and left <= 0:
        return "error", ToolResult(content=TIME_UP, is_error=True,
                                   display={"time_up": True}), None

    # a parameter named like a Python keyword is `in` on the wire and `in_` in the
    # coroutine (skills.derive_schema); the schema check above saw the
    # wire form, the call below gets the Python one. A tool that takes **args (MCP)
    # passes them on as they came.
    wire = args
    if not _takes_any(spec.fn):
        args = {k + "_" if keyword.iskeyword(k) else k: v for k, v in args.items()}

    async def emit(note: str, **data) -> None:
        await turns.tool_progress(store, cid, call["id"], note, **data)

    ctx = ToolContext(conversation_id=cid, turn_id=tid, tool_call_id=call["id"],
                      store=store, config=cfg, emit=emit,
                      max_output_tokens=turn.get("max_output_tokens"), time_left=left)

    asked = bool(spec.background and args.get(spec.background) is True)
    if not asked:
        ctx = replace(ctx, user_wrote=getattr(token, "user_wrote", None))
    timeout = float(spec.timeout or cfg.r("tool_timeout_seconds"))
    expired = f"timed out after {timeout:.0f}s"
    if left is not None and left < timeout:
        timeout, expired = left, "Stopped: the reply reached the Turn time limit."
    handoff = spec.mode if jobs is not None else "blocking"
    await turns.tool_started(store, cid, call["id"])

    if handoff == "blocking":
        with metrics.TOOL_SECONDS.labels(name).time():
            return await _bounded(spec, ctx, args, timeout, token, name, expired)

    # a detach tool starts once, in the job nursery, so that a call it asked into the
    # background can be handed over without running its side effect twice; unasked, it
    # runs in its turn to its end or its time, and is stopped then
    handle = jobs.begin(spec, ctx, args, call, turn)
    with anyio.move_on_after(min(BACKGROUND_AFTER, timeout) if asked else timeout):
        await handle.done.wait()

    if not handle.done.is_set() and not asked:
        await jobs.stop_handle(handle)
        await handle.done.wait()
        return "error", ToolResult(content=expired, is_error=True), None

    if handle.done.is_set():
        # no await between the done check and the claim
        if handle.owner is None:
            handle.owner = "turn"
        out = handle.result
        assert out is not None
        if handle.state == "cancelled" or token.cancelled:
            return "cancelled", ToolResult(content="cancelled"), out.content
        return ("error" if out.is_error else "ok"), out, None

    handle.owner = "job"
    try:
        job_id = await jobs.promote(handle)
    finally:
        handle.promoted.set()
    display = {"job_id": job_id, "tool": name, **(spec.detached_display or {})}
    placeholder = spec.detached or ("running in the background as job {job}. "
                                    "You'll get the result when it finishes.")
    return "detached", ToolResult(content=placeholder.format_map({**wire, "job": job_id[:8]}),
                                  display=display), None


async def _bounded(spec, ctx, args, limit, token, name, expired: str):
    """Run with a deadline; `expired` is the result when it passes. A Stop ends the
    step at once; a shutdown lets it finish (it is kept)."""
    from ..backends.llm import TOOL_CLOCKS
    stopped, out = False, None
    try:
        with anyio.move_on_after(limit) as scope:
            # a wait for a model inside the tool is not its time (backends/llm.credit)
            clocks = TOOL_CLOCKS.set((*TOOL_CLOCKS.get(), scope))
            try:
                stopped, out = await until_stop(lambda: spec.fn(ctx, **args), token,
                                                shutdown_stops=False)
            finally:
                TOOL_CLOCKS.reset(clocks)
        if stopped:
            return "cancelled", ToolResult(content="cancelled"), None
        if scope.cancelled_caught:
            return "error", ToolResult(content=expired, is_error=True), None
    except Exception as e:
        log.warning("tool raised", exc_info=True,
                    extra={"event": "tool.raised", "tool": name,
                           "error": type(e).__name__})
        # the app's own crash: its text is the app's, never outside text (received)
        return "error", ToolResult(content=f"failed: {type(e).__name__}: {e}",
                                   is_error=True, display={"raised": True}), None

    # a shutdown is not a Stop: work that finished is kept as it is
    if token.cancelled and not token.shutdown:
        return "cancelled", ToolResult(content="cancelled"), out.content

    return ("error" if out.is_error else "ok"), out, None
