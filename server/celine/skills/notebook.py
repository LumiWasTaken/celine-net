"""The notebook: its own space, as files, `var/notebook/` (agent.notebook).

A sub-agent's conversation may be limited to one folder (`conversations.notebook_folder`,
set by sub_agents/skill.py). The limit is enforced here in every tool,
never left to the prompt."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from ..turns.compact import one_line
from . import ToolContext, ToolResult, guide, tool, described
from . import notebook_index
from .anchors import Edit, EditRefused, apply, is_stamp, lines_of, numbered, plan
from ..clock import zone
from ..errors import ToolRefused


class Notebook:
    name = "notebook"
    app = None          # the running app (core/services.py), from skills.build
    guide = guide("notebook")
    description = described()

    def __init__(self, cfg):
        self.cfg = cfg
        # the notes the user marked as theirs, toggled from the browser (kv)
        self.marked: set[str] = set()
        if getattr(cfg, "agent", None) is not None and getattr(cfg.agent, "notebook", None) is not None:
            self.root.mkdir(parents=True, exist_ok=True)

    def carry(self, old) -> None:
        """A reload's rebuild keeps the marks (reload.py)."""
        self.marked = set(old.marked)

    @property
    def root(self) -> Path:
        """The agent's notebook, the one notebook."""
        return self.cfg.agent.notebook

    async def load_marks(self, store) -> None:
        raw = await store.kv_get("notebook_protected")
        self.marked = set(json.loads(raw)) if raw else set()

    async def mark(self, store, path: str, protected: bool) -> None:
        rel = str(Path(path))
        if protected:
            self.marked.add(rel)
        else:
            self.marked.discard(rel)
        await store.kv_set("notebook_protected", json.dumps(sorted(self.marked)))

    def tag(self, path: str) -> str:
        """What to tell it after a path: nothing when it is its own."""
        owner = self.owner(path)
        if owner == "generated":
            return "  [generated, read-only]"
        if owner:
            return self.cfg.substitute("  [{{username}}'s, you can read it, not change it]")
        return ""

    def owner(self, path: str) -> str | None:
        """'marked', 'generated', or None when the file is its own."""
        rel = str(Path(path))
        if rel == "tools" or rel.startswith("tools/"):
            return "generated"
        if rel in self.marked:
            return "marked"
        return None

    def virtual(self) -> dict[str, str]:
        """The tools/ folder of the notebook browser (for {{username}}, not it): every
        skill's reference."""
        from .toolsdoc import render
        registry = getattr(self.app, "registry", None)      # the running app's
        return render(registry, self.cfg) if registry is not None else {}

    async def reconcile(self, store) -> dict[str, int]:
        """The files and the index agree at startup. A
        text file the index does not know (restored from a backup, written outside the
        app) is indexed with a stand-in summary; a file whose content changed outside the
        app is re-indexed; an entry whose file is gone is dropped. tools/ is generated
        and skipped."""
        return await self._reconcile_one(store)

    async def _reconcile_one(self, store) -> dict[str, int]:
        self.root.mkdir(parents=True, exist_ok=True)
        return await notebook_index.reconcile(
            store, self.root, self.cfg, lambda rel: self.owner(rel) == "generated")

    def _owned_by_user(self, path: str) -> bool:
        return self.owner(path) is not None

    async def _semantic(self, store, folder: str | None, query: str,
                        hits: list[dict], limit: int) -> list[dict]:
        """`hits` (the word search's) fused with the notes whose sections mean
        something like the query (skills/notebook_semantic.py): reciprocal rank fusion,
        so bm25 and cosine need no calibrating. The feature, readiness and the model
        fingerprint are checked before the query is embedded; an embedding failure leaves
        the word hits as they came. A semantic-only hit carries its best section and a
        real excerpt so the block is never empty."""
        from ..kb.embed import SemanticError
        from ..kb.retrieve.fusion import rrf
        from ..settings import features
        from . import notebook_semantic
        if not features.on(self.cfg, "vector_notebook") or \
                not await store.read(notebook_semantic.ready_of):
            return hits
        try:
            qv = await asyncio.to_thread(notebook_semantic.query_vector, self.cfg, query)
        except SemanticError:
            return hits
        rows = await store.read(lambda c: notebook_semantic.dense(c, qv, folder,
                                                                 k=limit * 4))
        rows = [r for r in rows if not folder or _inside(r["path"], folder)]
        if not rows:
            return hits
        known = {h["path"]: h for h in hits}
        fused = rrf([[h["path"] for h in hits], [r["path"] for r in rows]])
        best: dict[str, dict] = {}
        for r in rows:
            if r["path"] not in best or r["score"] > best[r["path"]]["score"]:
                best[r["path"]] = r
        out = []
        for path, _ in fused[:limit]:
            if (h := known.get(path)) is not None:
                out.append(h)
            else:
                out.append(await self._semantic_hit(store, best[path]))
        return out

    async def _semantic_hit(self, store, row: dict) -> dict:
        """One meaning-only hit: its path, day and summary, and its best section with a
        real excerpt, so the result is not an empty body."""
        excerpt, section = "", row["heading"]
        for keep in notebook_index.cut(read_note(self.root, row["path"]) or "",
                                       row["path"], row["summary"] or "",
                                       self.cfg.substitute):
            if keep["nth"] == row["nth"] and keep["chunk"] == row["chunk"] \
                    and keep["hash"] == row["hash"]:
                excerpt = keep["text"][:240]
                break
        return {"path": row["path"], "summary": row["summary"],
                "touched_at": row["touched_at"], "terms": [],
                "snippet": excerpt, "section": section, "excerpt": excerpt}

    def _resolve(self, path: str, folder: str | None = None) -> Path:
        """Confine to the notebook root, symlinks included, and to `folder` when the
        conversation is limited to one. ToolRefused, the tool's answer, when not."""
        p = (self.root / path).resolve()
        if not p.is_relative_to(self.root.resolve()):
            raise ToolRefused(f"{path} is outside your notebook.")
        # the app's own files (.index.db, .versions, .trash: deleted notes are the
        # user's to bring back) are not notes
        if any(part.startswith(".") for part in p.relative_to(self.root.resolve()).parts):
            raise ToolRefused(f"{path} is not in your notebook: notebook__list shows your "
                              f"notes.")
        if folder and not p.is_relative_to((self.root / folder).resolve()):
            raise ToolRefused(f"{path} is outside your folder {folder}.")
        return p

    def _place(self, path: str, folder: str | None) -> tuple[Path, str]:
        """`_resolve`, and the path relative to the notebook as the index keeps it."""
        p = self._resolve(path, folder)
        return p, p.relative_to(self.root.resolve()).as_posix()

    @tool(read_only=False, destructive=True)
    async def write(
        self,
        ctx: ToolContext,
        path: Annotated[str, "A relative path, such as people/noor.md. Missing folders are "
                             "created."],
        content: Annotated[str, "The text: the whole note (replace) or the text to add "
                                "(append)."],
        summary: Annotated[str, "One line for your index."],
        mode: Annotated[Literal["replace", "append"], "replace or append."] = "replace",
    ) -> ToolResult:
        """Write one note. `replace` creates the note or replaces all its text. `append`
        adds text to its end. To change some lines, use notebook__edit. Write what
        {{username}} asks you to remember, their preferences and corrections, your plans,
        your diary. Do not copy chat messages: keep references. Write or update the note
        first, then give {{username}} the full answer in your reply. You cannot write
        {{username}}'s notes. A head line right under the first line sets a note's class:
        `class: public, informal, nsfw or sensitive`."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s, not yours to change. You can read it. "
                f"Write your own version somewhere else if you want one."), is_error=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        body = stamped(p.read_text() + content if mode == "append" and p.exists()
                       else content, self.cfg)
        keep_version(self.root, p, path)
        p.write_text(body)
        await notebook_index.upsert(ctx.store, path, summary, len(body), body, self.cfg)
        return ToolResult(content=f"Saved {path}.",
                          display={"path": path, "bytes": len(body), "mode": mode})

    @tool()
    async def read(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path, from notebook__list or notebook__search."],
        from_line: Annotated[int, "Start at this line, for the next part."] = 1,
    ) -> ToolResult:
        """Read one note. Each line comes as `<n>:<hash>| <text>`. `n:hash` is the anchor
        for notebook__edit. Line 1, Last changed, comes plain: the app keeps it. A long
        note comes in parts. You can read {{username}}'s notes too."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="Skill guides are not notes in your notebook. "
                                      "skills__read_guide(name=\"<skill>\") shows a skill's "
                                      "guide.", is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist.{_near_names(p, path)} "
                                      f"notebook__list shows your notes. notebook__search "
                                      f"finds one by its words.", is_error=True)
        text = p.read_text(newline="")       # reading leaves the index's order alone
        head = ""
        if self._owned_by_user(path):
            text = self.cfg.substitute(text)
            head = self.cfg.substitute(f"({path} is {{{{username}}}}'s. You can read it, "
                                       f"not change it.)\n\n")
        lines = lines_of(text)[0]
        first = max(1, from_line)
        if lines and first > len(lines):
            return ToolResult(content=f"{path} has {len(lines)} lines.", is_error=True)
        body = "\n".join(numbered(lines, first, len(lines)))
        if ctx.max_output_tokens:
            from ..turns import tokens
            cut, shown, total = tokens.cut_to(body, max(500, int(ctx.max_output_tokens) - 200))
            if shown < total:
                last = first + cut.count("\n")
                body = (cut + f"\n\n[lines {first} to {last} of {len(lines)}. Next part: "
                        f"notebook__read(path=\"{path}\", from_line={last + 1})]")
        if not lines:
            body = "(empty)"
        content = head + body
        return ToolResult(content=content, display={"path": path, "bytes": len(text),
                                                    "owner": self.owner(path),
                                                    "class": class_line(text)})

    @tool(read_only=False, destructive=True)
    async def edit(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path of an existing note."],
        edits: Annotated[list[Edit], "The changes: replace, insert or delete, each with "
                                     "anchors."],
        summary: Annotated[str, "A new index line. Leave it empty to keep the old "
                                "one."] = "",
    ) -> ToolResult:
        """Change lines of one note by their anchors from notebook__read. Read the note
        first. All edits in one call refer to the note as you read it. If an anchor does
        not match, nothing changes and you get the current lines."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s, not yours to change. You can read it. "
                f"Write your own version somewhere else if you want one."), is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist. notebook__write makes a new "
                                      f"note.", is_error=True)
        text = p.read_text(newline="")
        lines, newline, trailing = lines_of(text)
        has_stamp = bool(lines) and is_stamp(lines[0])
        edits = [{**e, "text": _joined(e["text"])}
                 if isinstance(e, dict) and e.get("text") else e for e in edits]
        try:
            planned = plan(edits, lines, has_stamp)
        except EditRefused as e:
            return ToolResult(content=f"Nothing changed in {path}. {e}", is_error=True)
        new, regions = apply(lines, planned)
        if has_stamp:
            new[0] = stamp_line(self.cfg)
        else:
            new.insert(0, stamp_line(self.cfg))
            regions = [(a + 1, b + 1) for a, b in regions]
        body = newline.join(new) + (newline if new and (trailing or not lines) else "")
        keep_version(self.root, p, path)
        p.write_text(body, newline="")
        if not summary:
            summary = await notebook_index.summary(ctx.store, path) or ""
        await notebook_index.upsert(ctx.store, path, summary, len(body), body, self.cfg)
        n = len(planned)
        shown = "\n...\n".join("\n".join(numbered(new, a, b)) or "(the note is empty now)"
                                for a, b in regions)
        return ToolResult(content=f"Saved {path}. {n} {'change' if n == 1 else 'changes'}, "
                                  f"{len(new)} lines now. The changed part, with its new "
                                  f"anchors:\n\n{shown}",
                          display={"path": path, "bytes": len(body), "changes": n})

    @tool()
    async def search(
        self,
        ctx: ToolContext,
        query: Annotated[str, 'The words to search for. A note matches when it holds '
                              'any of them; "quoted words" match as a phrase.'],
        limit: Annotated[int, "The most notes."] = 10,
    ) -> ToolResult:
        """Search your notes by word and, with Vector Notebook on, by meaning over paths,
        summaries and text: a note matches when it holds any word of the query or means
        something like it, the notes with the most and rarest of them first; "quoted words"
        match only as that phrase. Search before you write a fact. Search when prior
        context, preferences, plans or notes matter, and when {{username}} asks what you
        know. Returns: per note its path, day, summary and class, then per section that
        matches its heading and its matching line with the lines around it, numbered
        as notebook__read numbers them (`12:` the match, `11-` around it), so you read
        from there or not at all."""
        folder = await folder_of(ctx)
        pool = max(limit * 4, limit)             # oversample both sources before the fuse
        if folder:
            hits = [h for h in await notebook_index.search(ctx.store, query, pool)
                    if _inside(h["path"], folder)]
        else:
            hits = await notebook_index.search(ctx.store, query, pool)
        hits = (await self._semantic(ctx.store, folder, query, hits, limit))[:limit]
        display = {"hits": len(hits)}
        if hits:                                 # who may see these notes (Bastet)
            from ..guard.facts import strictest
            files = [self.root / h["path"] for h in hits]
            display["class"] = strictest(class_line(f.read_text()) if f.is_file()
                                         else UNCLASSED for f in files)
        if hits:
            tz = zone(self.cfg)
            content = "\n\n".join(
                f"{h['path']} ({_day(h['touched_at'], tz)}) - {one_line(h['summary'])}"
                f"{self.tag(h['path'])}{self._heads(h['path'])}"
                + "".join(f"\n{x}" for x in self._lines(h))
                for h in hits)
        else:
            content = f"No note contains {query!r}."
        return ToolResult(content=content, display=display)

    def _lines(self, hit: dict) -> list[str]:
        """What one search hit shows: its matching sections (the word search), or, for a
        meaning-only hit, its best section heading and a real excerpt."""
        out = self._found(hit["path"], hit.get("terms") or [])
        if not out and hit.get("excerpt"):
            out = [f"  ## {hit['section']}" if hit.get("section")
                   else "  (top of the note)", f"  {hit['excerpt']}"]
        return out

    @tool()
    async def list(
        self,
        ctx: ToolContext,
        folder: Annotated[str | None, "Only notes under this folder, such as "
                                      "people."] = None,
    ) -> ToolResult:
        """List your notes, each with the day it last changed, its summary and its class
        ([class]), all or one folder. A note without a tag is yours."""
        limit = await folder_of(ctx)
        if limit:
            if folder:
                try:
                    self._resolve(folder, limit)
                except ToolRefused as e:
                    return ToolResult(content=str(e), is_error=True)
            else:
                folder = limit
        rows = await notebook_index.list(ctx.store, folder)
        tz = zone(self.cfg)
        lines = [f"{r['path']} ({_day(r['touched_at'], tz)}) - {r['summary']}"
                 f"{self.tag(r['path'])}{self._heads(r['path'])}" for r in rows]
        if not lines:
            if limit or folder:
                return ToolResult(content=f"{folder} is empty. Write whatever you want in it.")
            return ToolResult(content="Your notebook is empty. Write whatever you want in it.")
        return ToolResult(content="\n".join(lines), display={"count": len(lines)})

    @tool(read_only=False, destructive=True)
    async def delete(
        self,
        ctx: ToolContext,
        path: Annotated[str, "The path of the note."],
    ) -> ToolResult:
        """Delete one of your notes. {{username}}'s notes cannot be deleted."""
        try:
            p, path = self._place(path, await folder_of(ctx))
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        if self.owner(path) == "generated":
            return ToolResult(content="tools/ is not part of your notebook.", is_error=True)
        if self._owned_by_user(path):
            return ToolResult(content=self.cfg.substitute(
                f"{path} is {{{{username}}}}'s. It stays."), is_error=True)
        if p.is_dir():
            return _folder(path)
        if not p.exists():
            return ToolResult(content=f"{path} does not exist. notebook__list shows your "
                                      f"notes.", is_error=True)
        trash(self.root, p, path)
        await notebook_index.delete(ctx.store, path)
        return ToolResult(content=f"Deleted {path}.", display={"path": path})

    @tool(read_only=False, destructive=True)
    async def move(
        self,
        ctx: ToolContext,
        src: Annotated[str, "The note or folder to move."],
        dst: Annotated[str, "The full new path. Missing folders are created."],
    ) -> ToolResult:
        """Change the path of a note or a folder. Your index follows. {{username}}'s notes
        do not move."""
        folder = await folder_of(ctx)
        try:
            (a, src), (b, dst) = self._place(src, folder), self._place(dst, folder)
        except ToolRefused as e:
            return ToolResult(content=str(e), is_error=True)
        for rel in (src, dst):
            if rel == "tools" or rel.startswith("tools/"):
                return ToolResult(content="tools/ is not part of your notebook.",
                                  is_error=True)
        users = [p for p in sorted(self.marked) if _inside(p, src)]
        if users:
            return ToolResult(content=self.cfg.substitute(
                f"{users[0]} is {{{{username}}}}'s. It stays where it is."), is_error=True)
        if a == self.root.resolve() or (folder and a == (self.root / folder).resolve()):
            return ToolResult(content="That is the whole folder you work in. Move what is "
                                      "inside it instead.", is_error=True)
        if not a.exists():
            return ToolResult(content=f"{src} does not exist. notebook__list shows your "
                                      f"notes.", is_error=True)
        if b.exists():
            return ToolResult(content=f"{dst} already exists. Pick another path, or move "
                                      f"that one away first.", is_error=True)
        if a.is_dir() and b.is_relative_to(a):
            return ToolResult(content="A folder cannot move into itself.", is_error=True)
        move_note(self.root, a, b, src, dst)
        n = await notebook_index.move(ctx.store, src, dst)
        return ToolResult(content=f"Moved {src} to {dst} ({n} index "
                                  f"{'entry' if n == 1 else 'entries'} followed)",
                          display={"src": src, "dst": dst, "entries": n})

    def _found(self, rel: str, terms: list[str]) -> list[str]:
        """The sections of a note where search terms stand, as the search shows them:
        heading, then the first matching line with up to SEARCH_CONTEXT lines of that
        section around it (blank ones left out), at most SEARCH_SECTIONS sections, then
        the headings of the others. Line 1 (the stamp) and contiguous head lines at the
        top are skipped."""
        p = self.root / rel
        if not terms or not p.is_file():
            return []
        text = p.read_text(newline="")
        if self._owned_by_user(rel):
            text = self.cfg.substitute(text)
        lines = lines_of(text)[0]
        body = _body_start(lines)
        word = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)", re.I)
        # section start -> (heading, its first line, its first matching line)
        found: dict[int, tuple[str, int, int]] = {}
        start, heading = body, ""
        for n in range(body, len(lines) + 1):
            line = lines[n - 1]
            if m := _HEADING.match(line):
                start, heading = n, m[1]
            elif start not in found and word.search(line):
                found[start] = (heading, start + 1 if heading else body, n)
        out = []
        shown = list(found.values())
        for heading, first, n in shown[:SEARCH_SECTIONS]:
            out.append(f"  ## {heading}" if heading else "  (top of the note)")
            for k in range(max(first, n - SEARCH_CONTEXT), min(len(lines), n + SEARCH_CONTEXT) + 1):
                line = lines[k - 1]
                if k != n and (not line.strip() or _HEADING.match(line)):
                    continue
                out.append(f"  {k}{':' if k == n else '-'} {_around(line, word)}")
        rest = [h or "(top of the note)" for h, _, _ in shown[SEARCH_SECTIONS:]]
        if rest:
            out.append(f"  also in: {', '.join(rest)}")
        return out

    def _heads(self, rel: str) -> str:
        """` [class]` of one note when classed, else ""."""
        cls = class_line(head_of(self.root, rel) or "")
        return f" [{cls}]" if cls != UNCLASSED else ""


SEARCH_SECTIONS = 3     # sections of one note a search shows
SEARCH_CONTEXT = 1      # lines before and after a matching line (ripgrep -C)
SEARCH_WIDTH = 160      # characters of one shown line
_HEADING = re.compile(r"^## +(.+?)\s*$")
_HEAD_LINE = re.compile(r"^\s*class\s*:", re.I)


def _body_start(lines: list[str]) -> int:
    """1-based first body line after line 1's stamp and any contiguous head lines."""
    i = 1 if lines and is_stamp(lines[0]) else 0
    j = i
    if j < len(lines) and lines[j].strip() == "---":
        j += 1
    saw = False
    while j < len(lines) and _HEAD_LINE.match(lines[j]):
        saw = True
        j += 1
    if saw and j < len(lines) and lines[j].strip() == "---":
        j += 1
    if saw:
        i = j
    while i < len(lines) and not lines[i].strip():
        i += 1
    return i + 1


def _around(line: str, word) -> str:
    """One line as a search shows it: whole when short, else SEARCH_WIDTH characters
    around its first match, cut ends marked."""
    line = line.rstrip()
    if len(line) <= SEARCH_WIDTH:
        return line
    m = word.search(line)
    a = max(0, (m.start() if m else 0) - SEARCH_WIDTH // 3)
    b = a + SEARCH_WIDTH
    return ("..." if a else "") + line[a:b] + ("..." if b < len(line) else "")


def _day(at: str | None, tz) -> str:
    """"16 Oct": the day a stored time falls on in the app zone."""
    if not at:
        return "?"
    return f"{datetime.fromisoformat(at).astimezone(tz):%-d %b}"


async def folder_of(ctx: ToolContext) -> str | None:
    """The notebook folder this conversation is limited to (a sub-agent's), or None
    for the whole notebook."""
    def fn(c):
        r = c.execute("SELECT notebook_folder FROM conversations WHERE id=?",
                      (ctx.conversation_id,)).fetchone()
        return r["notebook_folder"] if r else None
    return await ctx.store.read(fn)


def _joined(text) -> str:
    """An edit's `text` as one string: a list of lines, as it sometimes sends it, is
    joined."""
    return "\n".join(map(str, text)) if isinstance(text, list) else text


def _near_names(p: Path, path: str) -> str:
    """For a note that does not exist: up to 5 notes in its folder whose names share its
    first word or its month, as " radar/ has: radar/a.md, radar/b.md."."""
    folder = p.parent
    if not folder.is_dir():
        return ""
    date = re.search(r"\d{4}-\d{2}", p.stem)
    start = re.split(r"[-_. ]", p.stem)[0]
    names = sorted((f.name for f in folder.iterdir() if f.is_file()
                    and not f.name.startswith(".")
                    and ((start and f.name.startswith(start))
                         or (date and date[0] in f.name))), reverse=True)[:5]
    if not names:
        return ""
    where = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
    return f" {where or 'Your notebook'} has: {', '.join(where + n for n in names)}."


def _folder(path: str) -> ToolResult:
    return ToolResult(content=f"{path} is a folder. notebook__list(folder=\"{path}\") "
                              f"shows its notes.", is_error=True)


def _inside(path: str, folder: str) -> bool:
    folder = folder.rstrip("/")
    return path == folder or path.startswith(folder + "/")


# Line 1 of every note: when it last changed, in the app's time zone. The code writes it
# on every change (its tools and the notebook browser); its edits cannot touch it, and a
# stamp inside what it writes is replaced. A note without one gets it on its next change.
def _now() -> datetime:
    return datetime.now(timezone.utc)


def keep_version(root: Path, p: Path, rel: str) -> None:
    """Copy the current text to .versions/<path>/<time>.md before it changes."""
    if p.is_file():
        dest = root / ".versions" / rel / f"{_now():%Y-%m-%d_%H%M%S_%f}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(p.read_bytes())


def move_note(root: Path, a: Path, b: Path, src: str, dst: str) -> None:
    """A note or folder to its new path; its .versions history follows."""
    b.parent.mkdir(parents=True, exist_ok=True)
    a.rename(b)
    old = root / ".versions" / src
    if old.exists():
        new = root / ".versions" / dst
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)


def trash(root: Path, p: Path, rel: str) -> None:
    """A note or folder into .trash/<time>/<path>, never deleted."""
    dest = root / ".trash" / f"{_now():%Y-%m-%d_%H%M%S_%f}" / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)


def stamp_line(cfg) -> str:
    return f"Last changed: {_now().astimezone(zone(cfg)):%Y-%m-%d %H:%M}"


def unstamped(text: str) -> str:
    """`text` without its Last changed line."""
    first, _, rest = text.partition("\n")
    return rest if is_stamp(first) else text


def stamped(text: str, cfg) -> str:
    """`text` with a fresh stamp as its first line, in place of one it already has."""
    newline = "\r\n" if "\r\n" in text else "\n"
    return stamp_line(cfg) + newline + unstamped(text)


CLASSES = ("public", "informal", "nsfw", "sensitive")   # who may see a note (gates)
UNCLASSED = "unclassed"     # a note without a class line: the leak rule judges its text


def head_line(text: str, key: str) -> list[str] | None:
    """What a note's `key:` head line says, lowercased and split at commas; None without
    one. Head lines are those before its first blank line, after the Last changed line
    (a `---` line around them is fine): `class:`."""
    pat = re.compile(rf"^\s*{re.escape(key)}\s*:\s*(.*?)\s*$", re.I)
    for line in unstamped(text).lstrip("\r\n").splitlines():
        if not line.strip():
            break
        if m := pat.match(line):
            return [w.strip().lower() for w in m[1].split(",") if w.strip()]
    return None


def class_line(text: str) -> str:
    """A note's class (CLASSES) from its `class:` line; UNCLASSED without a valid one."""
    v = head_line(text, "class") or []
    return v[0] if len(v) == 1 and v[0] in CLASSES else UNCLASSED


def inside(path: str, folder: str | None) -> bool:
    """Whether note `path` is in `folder` (a sub-agent's); every note is without one."""
    if not folder:
        return True
    folder = folder.rstrip("/")
    return path == folder or path.startswith(folder + "/")


def read_note(root: Path, rel: str, head: bool = False) -> str | None:
    """A note's text (its first 2,000 characters with `head`), None when it is gone or
    outside the notebook."""
    p = (root / rel).resolve()
    if not p.is_file() or not p.is_relative_to(root.resolve()):
        return None
    with p.open(encoding="utf-8", errors="replace") as f:
        return (f.read(2000) if head else f.read()).strip()


def head_of(root: Path, rel: str) -> str | None:
    """A note's first 2,000 characters, read again only when its mtime changes."""
    p = root / rel
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return None
    return _head_at(root, rel, mtime)


@lru_cache(maxsize=4096)
def _head_at(root: Path, rel: str, mtime: int) -> str | None:
    return read_note(root, rel, head=True)


NO_SUMMARY = "(no summary yet)"


async def write_note(cfg, store, ch, p: Path, rel: str, text: str) -> str:
    """A note in its notebook (`ch` is its row) written by you: the text it had is kept
    in .versions first (its notebook's history), the new one stamped and indexed."""
    keep_version(ch.notebook.resolve(), p, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    content = stamped(text, cfg)
    p.write_text(content)
    summary = await notebook_index.summary(store, rel) or NO_SUMMARY
    await notebook_index.upsert(store, rel, summary, len(content), content, cfg)
    return content
