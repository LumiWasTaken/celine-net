"""The agent's sub-agents: a brief handed to a new conversation of its own, so its context stays
small.

A sub-agent is a conversation of kind `agent` (it works in its notebook) on the tasks
role (settings/roles.py), carrying what any conversation carries (turns/loads.py: the
always notes, every tool offered at its place), with four extra columns: `agent_of`
(the conversation that started it), `agent_name` (the name it gave it, unique among
the sub-agents of that conversation, its handle for it), `notebook_folder` (the
notebook folder it is limited to; NULL is the whole notebook, enforced in
skills/notebook.py) and `access` ("read": only read-only tools and the intercom,
enforced in turns/runner.py and turns/tools.py; "work": every tool it carries).
Its brief is an intercom `brief` from its conversation; a follow-up is any intercom
message to it, and `start` with the name of one that is done sends the new brief to it.
Its turns run at agent priority on their own dispatcher worker. It gets its persona,
not the parent conversation. When it is done, its report comes back as an intercom
`report` (report.py). `start` returns at once; `read` looks at one, and waits for it
when asked. `model` picks its model among its own (settings/agent_models.py), kept as its
conversation's model; a cloud model the user did not pick waits for their approval at
every start and resume (agent_models.ask_cloud). `cli` hands its briefs to an agent CLI in
its shellbox instead (`agent_cli`, cli.py); `device` to opencode on one of its devices,
a drone (`agent_device`, drone.py).

A sub-agent starts sub-agents of its own, down to MAX_DEPTH levels below the top of
the chain (conversations/store.depth reads the agent_of chain); each reports to the one
that started it.
"""
from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Annotated, Literal

import anyio

from .. import homes, metrics, prompts
from ..conversations import store as conversations, tree
from ..core.ids import now
from ..core.states import TREE, said, table
from ..skills import ToolContext, ToolResult, guide, knob, tool, described
from ..settings import agent_models
from ..skills import words
from ..skills.gating import overrides_for
from . import report, templates
from ..guard.sources import agent_read_outside
from ..turns.cancel import until_set
from .cli import CLIS
from ..devices import devices as all_devices
from ..core.event_types import (
    AGENT_STATE,
    CONVERSATION_ARCHIVED,
    CONVERSATION_DELETED,
    INTERCOM_STATE,
    JOB_STATE,
    TURN_STATE,
)

_READ_EVENTS = frozenset({
    TURN_STATE,
    JOB_STATE,
    AGENT_STATE,
    INTERCOM_STATE,
    CONVERSATION_DELETED,
    CONVERSATION_ARCHIVED,
})

MIN_NAME = 5
MAX_NAME = 60
MAX_WAIT = 600      # seconds `read` waits for a sub-agent at most
MAX_DEPTH = 3       # levels of sub-agents below the top conversation
CLOUD_ASK = "start a sub-agent on a cloud model"
# Settings, Advanced, read at use (cfg.r)
KNOBS = (
    knob("sub_agents.max_running", "Sub-agents at once", None, 1, 1000, 4,
         "How many sub-agents of one chat work at once; a start over it waits "
         "its turn."),
    knob("sub_agents.cli_minutes", "Agent CLI time limit", "minutes", 1, 100_000, 120,
         "The longest one sub-agent may work through an agent CLI in the shellbox."),
)


def read_parent() -> str:
    """The refusal when a sub-agent with read access asks for one with more access, a
    CLI or a device (read_parent.md)."""
    return prompts.text(__file__, "read_parent.md").strip()


async def model_for_sub_agent(store, parent_cid: str) -> dict:
    """The model settings a new sub-agent's conversation starts with ({"model"}, as in
    settings/conversations): the parent conversation's own model when it has one
    (a sub-agent runs on the mode it was started with). Its role and
    thinking are its mode's."""
    from ..settings import conversations as conv
    own = await conv.get(store, parent_cid) or {}
    return {"model": own.get("model")}


async def reads_only(store, cid: str) -> bool:
    """A sub-agent started in read mode: only read-only tools are in its list, and a
    call to any other is refused."""
    row = await store.read(lambda c: c.execute(
        "SELECT agent_of, access FROM conversations WHERE id=?", (cid,)).fetchone())
    return row is not None and bool(row["agent_of"]) and row["access"] == "read"


def plain_folder(folder: str) -> str | None:
    """A notebook folder as it is stored: relative, no `.` or `..` part, no slash at its
    ends. None for one that is absolute or climbs with `..`."""
    p = Path(folder.strip())
    if p.is_absolute() or ".." in p.parts:
        return None
    return p.as_posix()


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


class SubAgents:
    name = "sub_agents"
    guide = guide("sub_agents")
    description = described()

    app = None      # the running app (core/services.py), from skills.build

    def __init__(self, cfg):
        self.cfg = cfg
        # checking the limit and names, then queueing a turn, is one step: several
        # calls of one step run at once (turns/tools.py)
        self._queueing = anyio.Lock()

    @property
    def dispatcher(self):
        return self.app.dispatcher if self.app is not None else None

    async def offered_in(self, store, cid: str) -> bool:
        """Above MAX_DEPTH: the deepest starts, reads and stops none."""
        return store is None or await store.read(
            lambda c: conversations.depth(c, cid)) < MAX_DEPTH

    @tool(read_only=False, destructive=False)
    async def start(
        self,
        ctx: ToolContext,
        brief: Annotated[str, "Everything it needs: what to do, where to look, and the "
                              "exact form of the report. It does not see this "
                              "conversation."],
        name: Annotated[str, "A name of at least 5 characters, unique in this "
                             "conversation. The name of one that is done gives it this "
                             "brief."],
        access: Annotated[Literal["read", "work"] | None,
                          "read: it changes nothing (in a browser it looks and "
                          "scrolls, and cannot open or act). work: it may write and act. Default: read, "
                          "or work when you give a folder."] = None,
        folder: Annotated[str | None, "A notebook folder, such as agents/scout. It sees "
                                      "and writes only that folder."] = None,
        model: Annotated[str | None, "One of your models (models__list). Default: the "
                                     "model this conversation runs on."] = None,
        cli: Annotated[Literal[*CLIS] | None,
                       "An agent CLI in your shellbox that works on the brief instead, "
                       "in ~/agents/<its terminal>."] = None,
        device: Annotated[str | None,
                          "A device of yours, such as mac: opencode works on the brief "
                          "there instead, close to the machine, on your model (a drone). "
                          "The same name carries on in the same session."] = None,
        template: Annotated[str | None,
                            "One of your agent templates (templates/ in your notebook): "
                            "its prompt, tools, access, model and device; the arguments "
                            "you give win."] = None,
    ) -> ToolResult:
        """Start a sub-agent: a new conversation with your notebook, its own short prompt
        (your agent template's, when you give one), and one brief. For work that would fill your context: many searches, many notes,
        long files, a website to go through. Not for one lookup that one call does.
        Example: sub_agents__start(brief="Which of my notes mention the beach trip?
        Only the paths, one per line.", name="trip finder")
        Returns at once. End your turn to wait, or sub_agents__read with wait."""
        store = ctx.store
        sub, refusal, resumed, brief_id = await self.begin(
            store, ctx.conversation_id, brief, name, access, folder, model, cli, device,
            asker=ctx, template=template)
        if refusal:
            return _error(refusal)
        [row] = await store.read(lambda c: agents_of(c, agent=sub, own=store.tool_words))
        said = (f"resumed {row['name']} (brief #{brief_id})." if resumed else
                f"{row['name']} started (brief #{brief_id}).")
        if row["queued"]:
            said = (f"{row['name']} is queued (brief #{brief_id}): {max_running(self.cfg)} of yours "
                    f"are working, and it starts when one of them is done.")
        return ToolResult(content=f"{said} Its report comes here as a message.",
                          display={"name": row["name"], "conversation_id": sub,
                                   "link": row["link"], "access": row["access"], "folder": row["folder"],
                                   "model": row["model"], "cli": row["cli"],
                                   "device": row["device"], "resumed": resumed})

    @tool(timeout=MAX_WAIT + 30)
    async def read(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The name of the sub-agent."],
        wait: Annotated[int, "Seconds to wait for it to be done, at most 600. 0 looks "
                             "at once."] = 0,
    ) -> ToolResult:
        """Look at one of your sub-agents: working or done, the step it is on, and its
        latest report (or, before one, its last words). With wait, first wait until it
        is done, the seconds run out or {{username}} writes."""
        sub, refusal = await _find(ctx, name)
        if refusal:
            return refusal
        limit = min(max(int(wait or 0), 0), MAX_WAIT)
        if ctx.time_left is not None:
            limit = min(limit, max(int(ctx.time_left), 0))
        dispatcher = self.dispatcher

        async def is_done() -> tuple[bool, dict | None]:
            def snap(c: sqlite3.Connection) -> tuple[sqlite3.Row | None, list[str], dict | None]:
                row = c.execute(
                    "SELECT id, trashed_at FROM conversations WHERE id=?",
                    (sub["id"],)).fetchone()
                if row is None or row["trashed_at"] is not None:
                    return None, [], None
                return row, conversations.family(c, sub["id"]), _look(c, sub["id"],
                                                                      ctx.store.tool_words)
            row, tree_ids, look_dict = await ctx.store.read(snap)
            if row is None or look_dict is None:
                return True, None
            busy = (dispatcher.busy_conversations()
                    if hasattr(dispatcher, "busy_conversations") else set())
            return not (busy & set(tree_ids)) and not look_dict["working"], look_dict

        waited = 0
        wrote = False
        if limit > 0:
            done, first = await is_done()
            if first is None:
                return _error(f"No sub-agent called {sub['name']!r} here.")
            if not done:
                t0 = time.monotonic()
                park = (dispatcher.parked(ctx.turn_id)
                        if hasattr(dispatcher, "parked") else contextlib.nullcontext())

                async def wait_until_done() -> None:
                    while True:
                        settled = (dispatcher.settled_event()
                                   if hasattr(dispatcher, "settled_event") else None)
                        tx, rx = ctx.store.bus.subscribe("global")
                        try:
                            done_now, snap_now = await is_done()
                            if done_now or snap_now is None:
                                return
                            async with rx:
                                async with anyio.create_task_group() as wtg:
                                    if settled is not None:
                                        async def on_settled() -> None:
                                            await settled.wait()
                                            wtg.cancel_scope.cancel()
                                        wtg.start_soon(on_settled)

                                    async def on_bus() -> None:
                                        try:
                                            async for ev in rx:
                                                if ev.get("type") in _READ_EVENTS:
                                                    d, s = await is_done()
                                                    if d or s is None:
                                                        wtg.cancel_scope.cancel()
                                                        return
                                        except anyio.EndOfStream:
                                            pass
                                        wtg.cancel_scope.cancel()
                                    wtg.start_soon(on_bus)
                        finally:
                            ctx.store.bus.unsubscribe("global", tx)
                            tx.close()

                with park:
                    with anyio.move_on_after(limit):
                        wrote, _ = await until_set(wait_until_done, ctx.user_wrote)
                waited = max(0, round(time.monotonic() - t0))

        done, f = await is_done()
        if f is None:
            return _error(f"No sub-agent called {sub['name']!r} here.")
        outside = await ctx.store.read(lambda c: agent_read_outside(c, sub["id"]))
        working = not done
        state = "queued" if f["queued"] else "working" if working else "done"
        lines = [f"{sub['name']}: {state}."]
        if limit:
            lines.append(f"It finished after {waited} s of waiting." if not working else
                         f"The wait ended after {waited} s: {self.cfg.user} wrote."
                         if wrote else f"The wait of {limit} s ran out.")
        if working and f["step"]:
            lines.append(f"Now: {f['step']}.")
        if f["report"] is not None:
            lines.append(f"Its latest report (#{f['report']['id']}):\n\n"
                         f"{f['report']['text']}")
        elif f["last"]:
            lines.append(f"No report yet. Its last words:\n\n{f['last']}")
        else:
            lines.append("No report yet.")
        display = {
            "name": sub["name"], "conversation_id": sub["id"], "link": sub["link"],
            "state": state, "working": working,
            # it read text others wrote: so does it now (guard/sources.py)
            **({"outside": True} if outside else {}),
        }
        if limit and working and not wrote:
            display["timed_out"] = True
        return ToolResult(content="\n".join(lines), display=display)

    @tool(read_only=False, destructive=True)
    async def stop(
        self,
        ctx: ToolContext,
        name: Annotated[str, "The name of the sub-agent."],
    ) -> ToolResult:
        """Stop one of your sub-agents: its turn, its jobs, and the messages it
        scheduled that have not landed. Its report then says what it did until then."""
        sub, refusal = await _find(ctx, name)
        if refusal:
            return refusal
        await self.stop_agent(sub["id"])
        return ToolResult(content=f"Stopped {sub['name']}.",
                          display={"name": sub["name"], "conversation_id": sub["id"],
                                   "link": sub["link"]})

    async def _model(self, store, parent: str, model: str | None,
                     known: dict | None) -> str | None:
        """The one model it runs on, kept as its conversation's model: a resumed one's
        own, else the one given, else the parent conversation's (model_for_sub_agent),
        else the first of its role's chain (settings/roles.py: tasks, an empty one
        chat's). None: there is no model at all."""
        from ..settings.roles import role_of
        s = self.cfg.settings
        if known is not None and known["model"]:
            return known["model"]
        model = model or (await model_for_sub_agent(store, parent))["model"]
        return model or next(iter(s.chain(role_of("agent")) or s.chain("chat")), None)

    def _folder(self, folder: str, create: bool) -> tuple[str | None, str | None]:
        """A relative notebook folder; one that does not exist only for a sub-agent that
        writes (`create`), made by begin. (folder, refusal)."""
        root = self.cfg.agent.notebook.resolve()
        rel = plain_folder(folder) or ""
        p = (root / rel).resolve()
        if rel in ("", ".") or not p.is_relative_to(root) or p == root:
            return None, (f"{folder!r} is not a folder inside your notebook. Leave "
                          f"`folder` out for the whole notebook.")
        if rel == "tools" or rel.startswith("tools/"):
            return None, "tools/ is not part of your notebook."
        if p.exists() and not p.is_dir():
            return None, f"{rel} is a file. `folder` is a folder."
        if not p.exists() and not create:
            return None, (f"There is no folder {rel} in your notebook to read. "
                          f"Give it access work to let it write there.")
        return rel, None

    async def _check(self, store, parent: str, name: str, given: dict, access: str,
                     folder: str | None) -> tuple[list, dict | None, str | None, str | None]:
        """What begin refuses once it knows the parent's sub-agents, reading only:
        -> (them, the one called `name` or None, the folder, None) or the refusal last."""
        mine = await store.read(lambda c: agents_of(c, parent, own=store.tool_words))
        known = next((a for a in mine if _same(a["name"], name)), None)
        if known is not None and known["working"]:
            return mine, known, None, (
                f"{known['name']} is still working. Write to it with "
                f"intercom__send(to={known['name']!r}), or pick another name.")
        if known is not None and any(v is not None and v != known[k]
                                     for k, v in given.items()):
            where = f" and the folder {known['folder']}" if known["folder"] else ""
            where += f", the model {known['model']}" if known["model"] else ""
            where += f", the CLI {known['cli']}" if known["cli"] else ""
            where += f" on {known['device']}" if known["device"] else ""
            return mine, known, None, (
                f"{known['name']} exists with {known['access']} access{where}; start it "
                f"under another name or leave access, folder, model, cli, device and "
                f"template out.")
        if known is not None:
            return mine, known, None, None
        if (refusal := await self._over_cap(store, parent, mine)):
            return mine, None, None, refusal
        if folder is None:
            return mine, None, None, None
        folder, refusal = self._folder(folder, create=access == "work")
        return mine, None, folder, refusal

    async def begin(self, store, parent: str, brief: str, name: str,
                    access: str | None = None, folder: str | None = None,
                    model: str | None = None, cli: str | None = None,
                    device: str | None = None, asker: ToolContext | None = None,
                    template: str | None = None
                    ) -> tuple[str | None, str | None, bool]:
        """Start a sub-agent of `parent`, in the parent's mode: its conversation,
        settings and brief; the name of one that is done gives that one the brief,
        refused when a given access or folder is not its own. The agent's tool and the API
        share it; the tool's call (`asker`) asks the user first for a cloud model they
        did not pick, a resume too (agent_models.ask_cloud). `template`: one of its agent
        templates (templates.py), whose access, model and device count where none is
        given. -> (its conversation id,
        None, resumed, its brief's number) or (None, the refusal, False, None)."""
        name = " ".join(name.split())
        if template is not None:
            got, problems = templates.scan(self.cfg)
            t = templates.pick(got, template)
            if t is None:
                have = ", ".join(x.name for x in got.values())
                return None, "\n".join([f"There is no agent template {template!r} in "
                                        f"{templates.FOLDER}/. Yours: {have or 'none'}.",
                                        *problems]), False, None
            if unknown := [x for x in t.tools if x not in self._skill_names()]:
                return None, (f"{t.name}'s tools name {', '.join(unknown)}, which "
                              f"{'is no skill' if len(unknown) == 1 else 'are no skills'}. "
                              f"Skills: {', '.join(sorted(self._skill_names()))}."), False, None
            template = t.name
            # the template's settings make a new agent; a resumed one keeps its own
            mine = await store.read(lambda c: agents_of(c, parent, own=store.tool_words))
            if not any(_same(a["name"], name) for a in mine):
                access, model, device = (access or t.access, model or t.model,
                                         device or t.device)
        if device is not None:          # a drone: opencode on the device
            cli = cli or "opencode"
        if folder is not None:
            if (plain := plain_folder(folder)) is None:
                return None, (f"{folder!r} is not a folder inside your notebook. Leave "
                              f"`folder` out for the whole notebook."), False, None
            folder = plain
        asked_folder = folder          # the default access follows the folder given
        # a parent limited to a notebook folder limits its children to it
        own = await store.read(lambda c: c.execute(
            "SELECT notebook_folder FROM conversations WHERE id=?", (parent,)).fetchone())
        if own is not None and own["notebook_folder"]:
            mine = Path(own["notebook_folder"])
            if folder is None:
                folder = str(mine)
            elif not Path(folder).is_relative_to(mine):
                return None, (f"You see only {mine} of the notebook, so a sub-agent of "
                              f"yours works in it or a folder under it."), False, None
        given = {"access": access, "folder": folder, "model": model, "cli": cli,
                 "device": device, "template": template}
        if len(name) < MIN_NAME:
            return None, (f"Give it a name of at least {MIN_NAME} characters, so you "
                          f"can keep your sub-agents apart."), False, None
        if len(name) > MAX_NAME:
            return None, f"Keep the name under {MAX_NAME} characters.", False, None
        if not brief.strip():
            return None, "The brief is empty. Say what it must do.", False, None
        # capabilities pass down: a read parent starts read children only
        reading = await reads_only(store, parent)
        access = access or ("work" if asked_folder is not None and not reading else "read")
        if access not in ("read", "work"):
            return None, "access is read or work.", False, None
        if reading and (access == "work" or cli is not None or device is not None):
            return None, read_parent(), False, None
        if model is not None and model not in agent_models.allowed(self.cfg.settings):
            yours = ", ".join(agent_models.allowed(self.cfg.settings)) or "none"
            return None, f"{model} is not one of your models. Yours: {yours}.", False, None
        if cli is not None and cli not in CLIS:
            return None, f"cli is one of {', '.join(CLIS)}.", False, None
        if device is not None:
            devices = all_devices(self.cfg)
            if device not in devices:
                return None, (f"{device} is not one of your devices. Yours: "
                              f"{', '.join(devices) or 'none'}."), False, None
            if devices[device].why:
                return None, devices[device].why, False, None
        if (deep := await store.read(lambda c: conversations.depth(c, parent))) >= MAX_DEPTH:
            return None, self.cfg.substitute(
                f"Sub-agents go at most {MAX_DEPTH} levels below {{{{name}}}}, and this "
                f"conversation is {deep} below: it starts none."), False, None
        if self.dispatcher is None:         # tests run turns without one
            return None, ("Sub-agents cannot run here: nothing is there to run their "
                          "turns."), False, None
        _, known, _, refusal = await self._check(store, parent, name, given, access, folder)
        if refusal:
            return None, refusal, False, None
        if reading and known is not None and (known["access"] == "work" or known["cli"]
                                              or known["device"]):
            return None, read_parent(), False, None     # a resume gives no more either
        # the user's answer may take minutes: asked outside the lock, checked again in it
        model = await self._model(store, parent, model, known)
        if asker is not None and (no := await agent_models.ask_cloud(
                self.cfg, self.app, asker, model, action=CLOUD_ASK,
                facts=[("Sub-agent", name)], detail=("Instructions", brief))):
            return None, no, False, None
        async with self._queueing:
            mine, known, folder, refusal = await self._check(
                store, parent, name, given, access, folder)
            if refusal:
                return None, refusal, False, None
            if known is not None:
                sub = known["id"]
                if not known["model"] and model:
                    from ..settings import conversations as conv
                    await conv.apply(store, sub, {"model": model})
            else:
                if folder is not None and access == "work":
                    (self.cfg.agent.notebook.resolve() / folder).mkdir(parents=True,
                                                                     exist_ok=True)
                sub = await conversations.create(
                    store, title=name, agent_of=parent, agent_name=name,
                    notebook_folder=folder, access=access, agent_cli=cli,
                    agent_device=device, agent_template=template)
                await self._settings(store, parent, sub, model)
            # the brief lands without waking it; release starts it now, or, over
            # max_running, when one of the parent's sub-agents is done
            sent = await self.app.intercom.send(f"agent:{parent}", f"agent:{sub}", brief,
                                                kind="brief", wake=False)
            await release(self.app, parent)
        await announce(self.app, sub)
        kind = "drone" if (device or (known or {}).get("device")) else \
            "cli" if (cli or (known or {}).get("cli")) else "model"
        metrics.SUB_AGENTS_STARTED.labels(kind).inc()
        return sub, None, known is not None, int(sent["intercom_id"]) if sent else None

    def _skill_names(self) -> set[str]:
        """Every skill a template's `tools` may name: the built-in and plugin ones, those
        the running app has (its MCP servers) and `skills`."""
        from .. import skills
        reg = getattr(self.app, "registry", None)
        have = set(reg.skills) if reg is not None else set()
        return {*skills.names(), skills.META, *have}

    async def _over_cap(self, store, parent: str, mine: list[dict]) -> str | None:
        """The refusal when `parent` is in a mission whose subtree started its
        Sub-agents per mission (Settings, Advanced; 0 none) already, else None."""
        cap = self.cfg.r("mission_max_sub_agents")
        if not cap:
            return None

        def fn(c: sqlite3.Connection) -> int | None:
            top = homes.root(c, parent)
            if top is None or top["kind"] != "mission":
                return None
            r = c.execute("SELECT sub_agents_base FROM missions WHERE conversation_id=?",
                          (top["id"],)).fetchone()
            base = int(r[0] or 0) if r else 0
            return len(conversations.family(c, top["id"])) - 1 - base

        started = await store.read(fn)
        if started is None or started < cap:
            return None
        said = (f"This mission has started its {cap} sub-agent{'' if cap == 1 else 's'}, "
                f"the most it may.")
        if any(not a["working"] for a in mine):
            said += " Give one that is done a new brief under its name."
        return said

    async def stop_agent(self, sub: str) -> None:
        """Its turn, its jobs, the messages it scheduled that have not landed, and the
        queued briefs of it and every sub-agent under it (the dispatcher's
        abort_conversation, drop_queued)."""
        await self.app.intercom.cancel_scheduled(sub)
        await self.dispatcher.abort_conversation(sub)
        await announce(self.app, sub)

    async def _settings(self, store, parent: str, sub: str, model: str | None = None) -> None:
        """Its model (begin's one, _model) and the parent's tool switches, so a tool
        that is off in the parent conversation is off for its sub-agents too."""
        from ..settings import conversations as conv
        clean = {"model": model} if model else {}
        tools = await overrides_for(store, parent)
        if tools:
            clean["tools"] = tools
        if clean:
            await conv.apply(store, sub, clean)

    async def prompt_fragment(self, ctx: ToolContext) -> str | None:
        """Only in a sub-agent's own conversation: who it is, who started it, what it is
        for, that its last message is its report (fragment.md; drone.md for a CLI or a
        drone, which has none of its tools). How much of it goes up depends on the
        parent's window now: tail_part."""
        row = await ctx.store.read(lambda c: c.execute(
            "SELECT s.agent_of, s.agent_name, s.notebook_folder, s.access, s.agent_cli, "
            "s.agent_device, p.agent_name AS parent FROM conversations s LEFT JOIN "
            "conversations p ON p.id = s.agent_of WHERE s.id=?",
            (ctx.conversation_id,)).fetchone())
        if row is None or not row["agent_of"]:
            return None
        parent = row["parent"] or "{{name}}"
        if row["agent_cli"]:            # a CLI or a drone: none of its tools, its own report
            dev = all_devices(self.cfg).get(row["agent_device"] or "")
            return prompts.fill(self.cfg, __file__, "drone.md",
                                agent_name=row["agent_name"], parent=parent,
                                device=dev.label if dev else "a Linux box")
        folder = row["notebook_folder"]
        access = "read" if row["access"] == "read" else "work"
        can = prompts.text(__file__, f"can_{access}.md").strip()
        where = prompts.text(__file__, f"where_{access}_folder.md" if folder else
                             f"where_{access}.md").strip().replace("{{folder}}", folder or "")
        return prompts.fill(self.cfg, __file__, "fragment.md", agent_name=row["agent_name"],
                            parent=parent, can=can, where=where)

    async def tail_part(self, ctx: ToolContext) -> str | None:
        """Its agent templates (templates.listing) where it may start sub-agents; in a
        sub-agent's own conversation also how much of its report reaches its parent
        (report.cap, from the parent's window now). Both change between turns."""
        row = await ctx.store.read(lambda c: c.execute(
            "SELECT s.agent_of, s.agent_cli, p.agent_name AS parent FROM conversations s "
            "LEFT JOIN conversations p ON p.id = s.agent_of WHERE s.id=?",
            (ctx.conversation_id,)).fetchone())
        if row is None or row["agent_cli"]:
            return None
        out = [templates.listing(self.cfg)
               if await self.offered_in(ctx.store, ctx.conversation_id) else None]
        if row["agent_of"]:
            cap = await ctx.store.read(lambda c: report.cap(c, row["agent_of"]))
            out.append(self.cfg.substitute(
                f"Your report reaches {row['parent'] or '{{name}}'} cut at about {cap:,} "
                f"tokens; the rest stays in this conversation."))
        return "\n\n".join(x for x in out if x) or None


def max_running(cfg) -> int:
    """How many sub-agents of one parent run at once; the others wait queued."""
    return int(cfg.r("sub_agents.max_running"))


def agents_of(c: sqlite3.Connection, parent: str | None = None, *,
              agent: str | None = None, own: dict) -> list[dict]:
    """Sub-agents, newest first, as the overview shows them: who, where, its `home` and
    `link` (homes.of: where it opens), working (report.quiet says), its state with its
    `words` and `tone` (core/states TREE), the step at work,
    the latest report, its last words. Those of `parent`, the one `agent`, or (neither
    given) every one not in the archive. `own`: the MCP servers' row words (store.tool_words)."""
    if agent:
        where, args = "WHERE s.id = ? AND s.agent_of IS NOT NULL", (agent,)
    elif parent:
        where, args = "WHERE s.agent_of = ?", (parent,)
    else:
        where, args = "WHERE s.agent_of IS NOT NULL AND s.archived_at IS NULL", ()
    rows = c.execute(
        f"SELECT s.id, s.agent_of AS parent, s.agent_name AS name, s.access, "
        f"s.notebook_folder AS folder, s.model_id AS model, s.agent_cli AS cli, "
        f"s.agent_device AS device, s.agent_template AS template, "
        f"s.created_at, s.updated_at FROM conversations s "
        f"{where} ORDER BY s.created_at DESC, s.id DESC", args).fetchall()
    out = [{**dict(r), **_look(c, r["id"], own), **homes.of(c, r["id"])} for r in rows]
    return [{**a, **said(TREE, a["state"])} for a in out]


def labelled(settings, agents: list[dict]) -> list[dict]:
    """`agents` as a client gets them: each `model` its label (attachments.label), never
    its ref. Every route, snapshot and event that sends agents_of or tree_of rows."""
    from ..attachments import label
    return [{**a, "model": label(settings, a["model"]) or None} for a in agents]


ENDED = {"aborted": "stopped", "failed": "failed", "interrupted": "failed",
         "capped": "paused"}     # how a done one's last turn ended, in the tree's words
# a turn's reason code as its row says it
REASONS = {"max_tool_iterations": "Stopped at the tool round limit.",
           "wall_clock": "Stopped at the turn time limit.", "frozen": "Stopped by a freeze."}


def tree_of(c: sqlite3.Connection, cid: str, own: dict) -> dict | None:
    """Everything under the top of `cid`'s chain, each before its own and siblings
    oldest first: `agents`, its sub-agents, and `missions`, the missions it or they
    started (their sub-agents in `agents`, under them). Each: id, kind (agent, mission),
    parent, depth, name, state (queued, working, done, stopped, failed, paused; a
    mission's status: active, needs_you, done, stopped), reason (why it failed, stopped
    or paused; a mission's note), step_words, `line` (the first line of a sub-agent's
    latest report), model (the newest that answered, else its
    own), `words` and `tone` (its state as the pages say it, core/states TREE), what
    all its turns took (report.work) and link. `states`: every state so. `origin`: where the top came
    from (homes.path above it: the run that started a mission); `total`: tokens and
    seconds of the top and everything under it. None: no such conversation."""
    top = homes.root(c, cid)
    if top is None:
        return None
    out: list[dict] = []
    seen = {top["id"]}
    total = {"prompt_tokens": 0, "completion_tokens": 0, "seconds": 0}

    def add(w: dict) -> None:
        for k in total:
            total[k] += w[k]

    def node(r, parent: str, depth: int, kind: str, name: str, state: str,
             reason: str | None, step: str | None, line: str | None = None) -> None:
        w = report.work(c, r["id"], whole=True)
        add(w)
        out.append({"id": r["id"], "kind": kind, "parent": parent, "depth": depth,
                    "name": name, "state": state, **said(TREE, state), "reason": reason,
                    "step_words": step, "line": line,
                    "model": (w["models"] or [r["model_id"]])[-1],
                    "prompt_tokens": w["prompt_tokens"],
                    "completion_tokens": w["completion_tokens"],
                    "seconds": w["seconds"], "link": homes.of(c, r["id"])["link"]})
        walk(r["id"], depth + 1)

    def walk(parent: str, depth: int) -> None:
        for r in c.execute("SELECT id, agent_name, model_id FROM conversations WHERE "
                           "agent_of=? ORDER BY created_at, id", (parent,)).fetchall():
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            f = _look(c, r["id"], own)
            node(r, parent, depth, "agent", r["agent_name"], f["state"], f["reason"],
                 f["step_words"] if f["working"] else None,
                 _first_line(report.answer_of(f["report"]["text"])) if f["report"] else None)
        for r in c.execute("SELECT cv.id, cv.model_id, m.name, m.status, m.note FROM "
                           "missions m JOIN conversations cv ON cv.id = m.conversation_id "
                           "WHERE m.started_by=? ORDER BY cv.created_at, cv.id",
                           (parent,)).fetchall():
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            node(r, parent, depth, "mission", r["name"], r["status"],
                 _first_line(r["note"]) if r["status"] in ("needs_you", "stopped") else None,
                 None)
    add(report.work(c, top["id"], whole=True))
    walk(top["id"], 1)
    return {"top": top["id"], "origin": homes.path(c, top["id"])[:-1],
            "agents": [n for n in out if n["kind"] == "agent"],
            "missions": [n for n in out if n["kind"] == "mission"], "total": total,
            "states": table(TREE)}


def queued_sql(conversation: str = "?") -> str:
    """A queued brief, over intercom i and intercom_deliveries d: landed in
    `conversation` (a placeholder or a column) without waking its sub-agent, and no turn
    answers it yet."""
    return (f"d.conversation_id = {conversation} AND i.kind='brief' AND i.wake=0 AND "
            "i.cancelled_at IS NULL AND d.state <> 'cancelled' AND d.turn_id IS NULL AND "
            "d.message_id IS NOT NULL")


def drop_queued(c: sqlite3.Connection, cid: str) -> None:
    """Cancel the queued briefs of `cid` and every sub-agent under it, so no release
    starts one."""
    for one in conversations.family(c, cid):
        c.execute("UPDATE intercom SET cancelled_at=? WHERE id IN (SELECT i.id FROM "
                  "intercom i JOIN intercom_deliveries d ON d.intercom_id = i.id "
                  f"WHERE {queued_sql()})", (now(), one))


def waiting(c: sqlite3.Connection, sub: str) -> tuple[int, str] | None:
    """`sub`'s queued brief: (its intercom id, its message id), or None."""
    r = c.execute(f"SELECT i.id, d.message_id FROM intercom i JOIN intercom_deliveries d "
                  f"ON d.intercom_id = i.id WHERE {queued_sql()} ORDER BY i.id LIMIT 1",
                  (sub,)).fetchone()
    return (r["id"], r["message_id"]) if r else None


async def release(app, parent: str) -> None:
    """Start the queued sub-agents of `parent`, oldest brief first, while fewer than
    max_running of them run. One write: two releases never start one twice."""
    limit = max_running(app.cfg)

    def fn(c: sqlite3.Connection) -> list[str]:
        mine = agents_of(c, parent, own=app.store.tool_words)
        free = limit - sum(1 for a in mine if a["working"] and not a["queued"])
        queued = sorted((waiting(c, a["id"]), a["id"]) for a in mine if a["queued"])
        started = []
        for (iid, mid), sub in queued[:max(free, 0)]:
            tid, _ = tree.queue_turn(c, app.store, sub, mid, origin="intercom")
            c.execute("UPDATE intercom_deliveries SET turn_id=? WHERE intercom_id=? AND "
                      "conversation_id=?", (tid, iid, sub))
            started.append(sub)
        return started
    started = await app.store.write(fn)
    if started:
        app.dispatcher.notify()
    for sub in started:
        await announce(app, sub)


async def release_all(app) -> None:
    """At start: every parent with a queued sub-agent gets its free places filled."""
    parents = await app.store.read(lambda c: [r[0] for r in c.execute(
        f"SELECT DISTINCT o.agent_of FROM conversations o JOIN intercom_deliveries d ON "
        f"d.conversation_id = o.id JOIN intercom i ON i.id = d.intercom_id WHERE "
        f"o.agent_of IS NOT NULL AND {queued_sql('o.id')}")])
    for parent in parents:
        await release(app, parent)


async def announce(app, sub: str) -> None:
    """`agent.state` on the global feed: a client keeps its overview without a refetch.
    Sent when a sub-agent starts, stops, and whenever one of its turns or jobs ends."""
    rows = await app.store.read(lambda c: agents_of(c, agent=sub, own=app.store.tool_words))
    if rows:
        [row] = labelled(getattr(app.cfg, "settings", None), rows)
        app.store.emit_global({"type": AGENT_STATE, **row})


def _look(c: sqlite3.Connection, sub: str, own: dict) -> dict:
    """What `read` shows of sub-agent `sub`: whether it is quiet (report.quiet), the
    tool its live turn runs (a drone's: the one opencode runs, drone.py), its latest
    report and its last words."""
    step = c.execute(
        "SELECT tc.name FROM tool_calls tc JOIN messages m ON m.id = tc.message_id "
        "WHERE m.conversation_id=? AND tc.state IN ('pending', 'running', 'detached') "
        "ORDER BY tc.started_at DESC LIMIT 1", (sub,)).fetchone()
    flown = c.execute("SELECT agent_step FROM conversations WHERE id=?", (sub,)).fetchone()
    rep = c.execute("SELECT id, text FROM intercom WHERE from_addr=? AND kind='report' "
                    "ORDER BY id DESC LIMIT 1", (f"agent:{sub}",)).fetchone()
    quiet = report.quiet(c, sub)
    queued = waiting(c, sub) is not None
    # a queued one is working too: it has a brief to do (release)
    flown = flown[0] if flown else None
    last = c.execute("SELECT state, reason FROM turns WHERE conversation_id=? ORDER BY "
                     "created_at DESC LIMIT 1", (sub,)).fetchone()
    state = "queued" if queued else "working" if not quiet else \
        ENDED.get(last["state"] if last else "", "done")
    top = homes.root(c, sub)
    return {"quiet": quiet, "queued": queued, "working": queued or not quiet,
            "state": state,
            "reason": REASONS.get(last["reason"], _first_line(last["reason"]))
            if last and state in ("failed", "stopped", "paused") else None,
            "root": top["id"] if top is not None else None,
            "step": step["name"] if step else flown,
            "step_words": words.step(step["name"], own) if step else flown,
            "report": dict(rep) if rep else None,
            "last": report.last_answer(c, sub)}


def _first_line(text: str | None) -> str | None:
    s = (text or "").strip().split("\n")[0].strip()
    return s or None


def _error(text: str) -> ToolResult:
    return ToolResult(content=text, is_error=True)


async def _find(ctx: ToolContext, name: str) -> tuple[dict | None, ToolResult | None]:
    """The sub-agent of this conversation called `name`, or the error that names its own."""
    name = " ".join(name.split())
    mine = await ctx.store.read(lambda c: agents_of(c, ctx.conversation_id, own=ctx.store.tool_words))
    sub = next((a for a in mine if _same(a["name"], name)), None)
    if sub is None:
        return None, _error(f"No sub-agent called {name!r} here." + (
            f" Yours: {', '.join(a['name'] for a in mine)}." if mine else ""))
    return sub, None
