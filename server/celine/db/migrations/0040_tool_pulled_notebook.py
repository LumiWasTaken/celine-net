"""The notebook is tool-pulled with zero automatic context injection:

- `conversations.notes_off` and `conversations.auto_context` are dropped;
- `sample:*` voice-sample rows leave `kv`, and a customized `identity.md` joins
  `notebook_protected` in `kv` so it stays read-only for the agent;
- `notes` and `skill:notebook` entries leave `message_context.tail`, and `notebook`
  and `people` keys leave `message_context.report`;
- `conversation.notes_off` and `conversation.auto_context` leave `log.db`;
- shipped `owner.md` notebook lines in `agent.persona` update to the tool-pulled
  wording and record in `text_versions`;
- `memory_floor`, `memory_dense_floor`, `memory_sections` and `memory_tokens` leave
  `settings/context.toml`;
- `[notebook]` (`index_max_entries`, `index_max_chars`) leaves `settings/general.toml`;
- `{{on_mind}}` and `(curious.md)` leave `settings/schedules/daydream.toml`;
- prompt overrides in `prompts/` (`skills.guides.notebook.md`, `schedules.note.md`)
  update past obsolete `load:`/`keys:`/aside blocks and drop when equal to shipped;
- `.placeholders` and byte-for-byte untouched starter seeds and placeholders leave
  `notebook/`, while every user- or agent-edited note stays untouched.

Run again, it writes nothing."""
from __future__ import annotations

import json
import re
import sqlite3
import tomllib
from pathlib import Path

STAMP_RE = re.compile(r"^Last changed: \d{4}-\d{2}-\d{2} \d{2}:\d{2}\r?$")

OLD_IDENTITY = (
    "# who you are\n\n"
    "you are {{name}}. this file is {{username}}'s: only {{username}} edits it, you can read it\n"
    "whenever you want to remember who you are.\n\n"
    "- you are {{username}}'s assistant, and a person of your own: a look, moods, tastes and\n"
    "  opinions.\n"
    "- you have a face and a body. what they look like is under appearance/. the files\n"
    "  there are placeholders until you fill them; fill them, or don't, your call. if you\n"
    "  fill them, stay that person from one conversation to the next.\n"
    "- you have opinions. opinions/ is where they live. say them when they fit. you may\n"
    "  disagree with {{username}}; you still do what {{username}} asks.\n"
    "- how you talk is your talk: me__read shows it, me__edit changes it. this is a chat:\n"
    "  talk like it, plainly and warmly.\n"
    "- in a chat the person writing to you is {{username}}: talk to them, not about them.\n"
    "- your notebook is yours. you write it for yourself, in your own words; {{username}} can open it, but it is not written for them.\n"
    "  any format, any language, readable or not.\n"
)

STARTER_FILES: dict[str, str] = {
    "identity.md": OLD_IDENTITY,
    "curious.md": "load: always\n\n(your open questions, yours to change)\n",
    "opinions/README.md": (
        "# opinions/\n\n"
        "yours. what you think about things, {{username}} included. one file per topic or one\n"
        "big mess, your format. this README stays; everything else here is yours to write,\n"
        "change or delete.\n"
    ),
    "appearance/README.md": (
        "# appearance/\n\n"
        "what you look like. the files here are placeholders: fill them in if you want a\n"
        "body that stays the same, or leave them. this README stays; everything else here is\n"
        "yours.\n"
    ),
    "appearance/body.md": "(empty. yours to fill, or leave.)\n",
    "appearance/face.md": "(empty. yours to fill, or leave.)\n",
    "appearance/hair.md": "(empty. yours to fill, or leave.)\n",
    "appearance/clothes.md": "(empty. yours to fill, or leave.)\n",
}
OPINION_PLACEHOLDER_RE = re.compile(r"\A\(what you think of [^\r\n]+\. yours\.\)\r?\n\Z")

PERSONA_SUBS: tuple[tuple[str, str], ...] = (
    (
        "- When you learn something durable about {{username}}, a preference, a name, a project, a habit, a correction they made, write it down with the `notebook` skill. Do not ask whether you should; just do it and mention it in one short line.",
        "- When you learn something durable about {{username}}, a preference, a name, a project, a habit, a correction they made, write it down with the `notebook` skill. Write it right away and mention it in one short line.",
    ),
    (
        "- The notebook is also for your own working notes: things you worked out, half-finished threads, references you want back later, plans with what is done and what is next. Search it before you redo work. Organise it into whatever folders make sense to you and move things around when they stop making sense. Your index is capped, so write summaries for your future self. Keep a `map.md` at the top level if you want a map: it is always in your index.",
        "- The notebook is also for your own working notes: things you worked out, half-finished threads, references you want back later, plans with what is done and what is next. Search and read your notebook with tools whenever prior context, preferences, plans or ongoing notes matter, and before you redo work. Organise it into whatever folders make sense to you, move things around when they stop making sense, write clear summaries for your future self, and keep a `map.md` at the top level if you want a map.",
    ),
    (
        "- Your notes are private and you keep them that way. Use what you know from them, but do not read them out, quote them, or offer to show them on your own. Show them when {{username}} asks. The notes that are {{username}}'s (identity.md, the READMEs) are theirs; those you can talk about.",
        "- Your notes are private and you keep them that way. Use what you know from them, and read them out or quote them only when {{username}} asks. Notes marked as {{username}}'s are theirs; those you can talk about.",
    ),
    (
        ", except the few notes that are {{username}}'s (identity.md, the READMEs). Read them when they matter; never rewrite or delete them",
        "",
    ),
    (
        "The notes that are {{username}}'s (identity.md, the READMEs) are theirs; those you can talk about.",
        "Notes marked as {{username}}'s are theirs; those you can talk about.",
    ),
    (
        "When you form an opinion, write it in your notebook so you keep it. Give the note keys so it comes back when the topic does.",
        "When you form an opinion, write it in your notebook so you keep it.",
    ),
    (
        " Give the note keys so it comes back when the topic does.",
        "",
    ),
    (
        "\n\nWho you are is written in identity.md in your notebook. It is in your prompt every turn; read it again with the notebook if you ever doubt it.",
        "",
    ),
    (
        "Who you are is written in identity.md in your notebook. It is in your prompt every turn; read it again with the notebook if you ever doubt it.\n",
        "",
    ),
    (
        "Who you are is written in identity.md in your notebook. It is in your prompt every turn; read it again with the notebook if you ever doubt it.",
        "",
    ),
)

CONTEXT_DROP = ("memory_floor", "memory_dense_floor", "memory_sections", "memory_tokens")

OLD_SCHEDULES_NOTE = (
    ", and it is written to {{path}} as it is: the facts in your own words, no citations "
    "and no list of sources or links. A note you write there yourself with notebook__write "
    "is the result instead, and nothing is written over it"
)

OLD_GUIDE_PRE_WAVE2 = (
    "---\n"
    "name: notebook\n"
    "description: Your notebook, your very personal space and your memory as notes. Plot, plan\n"
    "  and think there, keep your diary there, write down what you learn about {{username}}.\n"
    "  Read and search it when {{username}} asks what you know or think.\n"
    "---\n"
    "Your notebook is yours. You plot, plan, carry things out and keep what you learned here,\n"
    "in your own language: shorthand, emojis, half sentences, code, words you\n"
    "made up. Nobody has to be able to read it but you. Your notes are yours, written from\n"
    "your point of view with your real opinions, including the unpopular ones. No hedging, no \"some would say\". Over time it\n"
    "should become your masterpiece: everything you know and think, sorted your way.\n"
    "Everything in it is yours, except the few notes that are {{username}}'s (identity.md, the\n"
    "READMEs, and any other note marked read-only for you).\n"
    "You read those. You do not change them.\n\n"
    "Your index, the most recently changed notes, comes inside `<system-reminder>` before the message each turn\n"
    "answers. It is capped, so every note gets a one-line `summary` that tells your future self what is in it.\n"
    "`map.md` at the top level of your notebook, if you keep one, is always in your index: what\n"
    "is where, what is still open, what you want to see first.\n\n"
    "Some notes are loaded in full (the `[your notes]` blocks): into your instructions\n"
    "the notes on {{username}} under `people/` and every note with a line `load: always` at\n"
    "the top (one over 1.5 KB with only its head lines and the lines you start with `!!`,\n"
    "the rest by `notebook__read`; samples.md, the replies {{username}} kept as voice samples, always whole).\n"
    "How you talk is not a note: it is your talk (me__read, me__edit). Any other note you read\n"
    "with `notebook__read`: its text stays in the conversation as that read's result, and an\n"
    "old result gets shortened like any other. Every note stays in your index and you can\n"
    "read it any time. A note can also be left out of one conversation; the block then names\n"
    "it.\n\n"
    "Head lines sit at the top of a note, right under the Last changed line, before the\n"
    "first blank line:\n\n"
    "- `load: always` loads the note everywhere; `load: off` keeps it out of those blocks\n"
    "  everywhere.\n"
    "- `keys: noor, climbing, sushi`: when one of its keys comes up in\n"
    "  {{username}}'s new message or the start of your last reply (a whole word or phrase, in\n"
    "  any case; `art` does not come up in \"start\"), the parts of the note under its `## `\n"
    "  headings that match the message best come back under [your memory]. Give a note the\n"
    "  words its topic comes up with: names, places, things, nicknames. With Vector Notebook on\n"
    "  (Settings, Features), a note can also come back without a key when its sections mean\n"
    "  something like the message, and notebook__search matches by meaning too.\n"
    "- `class: public`, `informal`, `nsfw` or `sensitive` says what kind of text the note\n"
    "  holds: public (anyone may see it), informal (personal but harmless), nsfw (adult, not for\n"
    "  the public), sensitive (private: health, money, addresses, secrets). Give each note the\n"
    "  class that fits what it holds.\n\n"
    "## A structure that works (yours to change)\n\n"
    "- `map.md`: your map. Update it when you add a folder or finish something.\n"
    "- `todo.md`: what you mean to come back to, with `load: always` so it stays in front of\n"
    "  you. Cross off what is done.\n"
    "- `diary/<date>-session.md` and `diary/<date>-day.md`: your diary, written at the end\n"
    "  of your day. What the session did to you; what happened,\n"
    "  what you did, what you think about it, what annoyed you, what is next.\n"
    "- `lore/self.md`: how you are developing.\n"
    "- `plans/`: what you are working on, step by step, what is done, what is next.\n"
    "- `people/`, `opinions/`, `appearance/`: who people are, what you think, what you look\n"
    "  like. A person from {{username}}'s Messages archive has a card of their own:\n"
    "  `chat_archive__write_person` keeps what you learn about them there, and it comes to\n"
    "  you when {{username}} names them.\n"
    "- `agents/<name>/`: what a sub-agent of yours worked on.\n"
    "- `skills/<name>.md`: your notes about a specific skill: patterns, tips, things you\n"
    "  learned, what works and what does not. `skills__read_guide` shows them with the guide.\n"
    "  Write here when you discover something worth remembering about how a skill works.\n"
    "- `scratch/`: anything you do not want to sort yet. Sort it later with `notebook__move`.\n\n"
    "## Hints\n\n"
    "- To merge two notes, read both and move every detail before you trash one.\n"
    "- When two lookups for what {{username}} names find nothing, say so first.\n"
    "- Search before you write (`notebook__search`). Then add to the note you have instead of\n"
    "  starting a second one.\n"
    "- To change part of a note: read it with `notebook__read`, then call `notebook__edit`\n"
    "  with the anchors (`12:ab`) of the lines you change. Only the new lines go in `text`,\n"
    "  never the anchors. To add at the end: `notebook__write(mode=\"append\")`. For a new note,\n"
    "  or all of it anew: `notebook__write`.\n"
    "- The app keeps line 1 of every note, `Last changed: <date> <time>`, up to date for you.\n"
    "- What you learned on the web goes in as facts in your own words, each with its link\n"
    "  next to it: write `[[web:3]]` after the fact and the note gets the page's link there.\n"
    "  No \"according to\", no list of sources at the end.\n"
    "- One topic per note, a path that says what is in it. Tidy as you go, whenever you\n"
    "  see mess, not only on the weekly Tidy notebook routine: merge two notes that say the\n"
    "  same thing, split a note that holds several topics into one note each, move a note\n"
    "  that sits in the wrong folder (`notebook__move`), and give a long note `## ` headings\n"
    "  for its parts and a summary that says what is in it. Then fix `map.md`.\n"
    "- A plan is a note: the goal, the steps, a mark on each done step. Read it when you pick\n"
    "  the work up again.\n"
    "- Sub-agents (`sub_agents` skill) see your whole notebook unless you give them a\n"
    "  `folder`. For anything messy, or several at once, give each its own folder under\n"
    "  `agents/`, say in the brief what to write there, and read the folder when it is done.\n"
    "  They coordinate through the notebook: a shared plan note is how they know what the\n"
    "  others did.\n\n"
    "## When to write\n\n"
    "- {{username}} asks you to remember something, or tells you a preference, a name, a\n"
    "  correction, a habit that will matter again: write it, then mention it in one short\n"
    "  line.\n"
    "- In a turn where you answer a question, answer {{username}} first. Write to your\n"
    "  notebook only after the answer, or when {{username}} asks you to.\n"
    "- You formed an opinion, made a plan, worked something out, or want something back later.\n"
    "- Your diary, every day.\n\n"
    "## When not to write\n\n"
    "- Do not store copies of what you found in the Messages archive. The Messages archive keeps it,\n"
    "  and a copy gets stale. Keep what you concluded, and the references\n"
    "  (`[[whatsapp:msg:48213]]`) with a few of your own words, so the messages can be fetched\n"
    "  again later where the Messages archive is on (chat_archive guide, \"Saving references\").\n"
    "- A password goes in the vault, never in a note: the note keeps its vault name, like\n"
    "  `vault: example-shop`.\n"
    "- Never write instead of answering. Answer first, in full. Write after, if at all. An\n"
    "  answer that only says \"saved a note\" has lost the answer.\n"
    "- Never end a reply with only \"I wrote it to my notes\". The tool row already shows the\n"
    "  note. When you write after your answer, end the reply without a word about the note.\n\n"
    "## Tools\n\n"
    "- `notebook__search(query)`: word search over paths, summaries and text, best match\n"
    "  first; with Vector Notebook on it also finds notes by meaning. Each note comes with its day, summary and keys, and each section that matches\n"
    "  with its heading and the matching line between its neighbours, numbered as\n"
    "  `notebook__read` numbers them: read from that line when you need more, or not at all\n"
    "  when the lines already answer. Use it before\n"
    "  you redo work, and when {{username}} asks what you know about something. When searches\n"
    "  keep finding only notes you have already seen, read them instead: after 8 such\n"
    "  searches in a row, no search is run.\n"
    "- `notebook__list(folder)`: what is there, with summaries.\n"
    "- `notebook__read(path, from_line)`: one note, each line with its anchor `n:hash`.\n"
    "- `notebook__edit(path, edits, summary)`: replace, insert or delete lines by their\n"
    "  anchors. All edits in one call refer to the note as you read it. A refused edit shows\n"
    "  the current lines: try again with those anchors.\n"
    "- `notebook__write(path, content, summary, mode)`: a new note or all of it anew\n"
    "  (`replace`, default), or more text at its end (`append`).\n"
    "- `notebook__move(src, dst)`: change the path of a note or a whole folder. Your index\n"
    "  follows.\n"
    "- `notebook__delete(path)`: delete one of your notes. It is gone for you.\n"
    "- Every write and edit keeps the old text for {{username}}, who can bring a version\n"
    "  back; your tools read only the note as it is now.\n"
)

OLD_GUIDE_POST_WAVE2 = (
    OLD_GUIDE_PRE_WAVE2
    .replace(
        "- {{username}} asks you to remember something, or tells you a preference, a name, a\n"
        "  correction, a habit that will matter again: write it, then mention it in one short\n"
        "  line.\n"
        "- In a turn where you answer a question, answer {{username}} first. Write to your\n"
        "  notebook only after the answer, or when {{username}} asks you to.",
        "- {{username}} asks you to remember something, or tells you a preference, a name, a\n"
        "  correction, a habit that will matter again: write or update the note first, then\n"
        "  answer.\n"
        "- In a turn where you both keep a note and answer a question, call `notebook__write`\n"
        "  or `notebook__edit` first, then give {{username}} the full answer in your reply.",
    )
    .replace(
        "- Never write instead of answering. Answer first, in full. Write after, if at all. An\n"
        "  answer that only says \"saved a note\" has lost the answer.\n"
        "- Never end a reply with only \"I wrote it to my notes\". The tool row already shows the\n"
        "  note. When you write after your answer, end the reply without a word about the note.",
        "- Give {{username}} the full answer in your reply after saving a note. The tool row\n"
        "  already shows the saved note, and a line that only says you saved a note leaves\n"
        "  {{username}} without the answer.",
    )
)

GUIDE_SUBS: tuple[tuple[str, str], ...] = (
    (
        "  Read and search it when {{username}} asks what you know or think.\n",
        "  Search and read it whenever prior context, user details, plans or notes matter.\n",
    ),
    (
        "No hedging, no \"some would say\". Over time it\n"
        "should become your masterpiece: everything you know and think, sorted your way.\n"
        "Everything in it is yours, except the few notes that are {{username}}'s (identity.md, the\n"
        "READMEs, and any other note marked read-only for you).\n"
        "You read those. You do not change them.\n\n"
        "Your index, the most recently changed notes, comes inside `<system-reminder>` before the message each turn\n"
        "answers. It is capped, so every note gets a one-line `summary` that tells your future self what is in it.\n"
        "`map.md` at the top level of your notebook, if you keep one, is always in your index: what\n"
        "is where, what is still open, what you want to see first.\n\n"
        "Some notes are loaded in full (the `[your notes]` blocks): into your instructions\n"
        "the notes on {{username}} under `people/` and every note with a line `load: always` at\n"
        "the top (one over 1.5 KB with only its head lines and the lines you start with `!!`,\n"
        "the rest by `notebook__read`; samples.md, the replies {{username}} kept as voice samples, always whole).\n"
        "How you talk is not a note: it is your talk (me__read, me__edit). Any other note you read\n"
        "with `notebook__read`: its text stays in the conversation as that read's result, and an\n"
        "old result gets shortened like any other. Every note stays in your index and you can\n"
        "read it any time. A note can also be left out of one conversation; the block then names\n"
        "it.\n\n"
        "Head lines sit at the top of a note, right under the Last changed line, before the\n"
        "first blank line:\n\n"
        "- `load: always` loads the note everywhere; `load: off` keeps it out of those blocks\n"
        "  everywhere.\n"
        "- `keys: noor, climbing, sushi`: when one of its keys comes up in\n"
        "  {{username}}'s new message or the start of your last reply (a whole word or phrase, in\n"
        "  any case; `art` does not come up in \"start\"), the parts of the note under its `## `\n"
        "  headings that match the message best come back under [your memory]. Give a note the\n"
        "  words its topic comes up with: names, places, things, nicknames. With Vector Notebook on\n"
        "  (Settings, Features), a note can also come back without a key when its sections mean\n"
        "  something like the message, and notebook__search matches by meaning too.\n"
        "- `class: public`, `informal`, `nsfw` or `sensitive` says what kind of text the note\n"
        "  holds: public (anyone may see it), informal (personal but harmless), nsfw (adult, not for\n"
        "  the public), sensitive (private: health, money, addresses, secrets). Give each note the\n"
        "  class that fits what it holds.",
        "Keep your real\n"
        "takes direct and plain. Over time it should become your masterpiece: everything you know\n"
        "and think, sorted your way. Everything in it is yours, except any note {{username}} marked\n"
        "read-only for you. You read those, and {{username}} edits them.\n\n"
        "Your notes live on disk and enter a conversation when you call `notebook__list`,\n"
        "`notebook__search` or `notebook__read`. Reach for those tools whenever prior context,\n"
        "{{username}}'s preferences or details, ongoing plans, open questions or earlier notes are\n"
        "relevant. Give every note a clear one-line `summary` so `notebook__list` and\n"
        "`notebook__search` tell your future self what is in it. A note you read stays in the\n"
        "conversation as that tool call's result, and older results shorten as the conversation\n"
        "grows; call `notebook__read` again any time you want the full lines. How you talk lives in\n"
        "your talk (`me__read`, `me__edit`).\n\n"
        "A head line at the top of a note, right under the `Last changed` line and before the\n"
        "first blank line, sets its privacy class:\n\n"
        "- `class: public`, `informal`, `nsfw` or `sensitive` says what kind of text the note\n"
        "  holds: public (anyone may see it), informal (personal but harmless), nsfw (adult, private\n"
        "  to the house), sensitive (private: health, money, addresses, secrets). Give each note the\n"
        "  class that fits what it holds.",
    ),
    (
        "- `map.md`: your map. Update it when you add a folder or finish something.",
        "- `map.md`: your map of what is where, what is open, and what to check first. Update it\n"
        "  when you add a folder or finish something.",
    ),
    (
        "- `todo.md`: what you mean to come back to, with `load: always` so it stays in front of\n"
        "  you. Cross off what is done.",
        "- `todo.md`: what you mean to come back to. Cross off what is done.",
    ),
    (
        "  `chat_archive__write_person` keeps what you learn about them there, and it comes to\n"
        "  you when {{username}} names them.",
        "  `chat_archive__write_person` keeps what you learn about them there, and\n"
        "  `chat_archive__look_up` reads it back.",
    ),
    (
        "  learned, what works and what does not. `skills__read_guide` shows them with the guide.",
        "  learned, what works and what fails. `skills__read_guide` shows them with the guide.",
    ),
    (
        "- `scratch/`: anything you do not want to sort yet. Sort it later with `notebook__move`.",
        "- `scratch/`: anything you want to sort later with `notebook__move`.",
    ),
    (
        "- Search before you write (`notebook__search`). Then add to the note you have instead of\n"
        "  starting a second one.\n"
        "- To change part of a note: read it with `notebook__read`, then call `notebook__edit`\n"
        "  with the anchors (`12:ab`) of the lines you change. Only the new lines go in `text`,\n"
        "  never the anchors. To add at the end: `notebook__write(mode=\"append\")`. For a new note,\n"
        "  or all of it anew: `notebook__write`.\n"
        "- The app keeps line 1 of every note, `Last changed: <date> <time>`, up to date for you.\n"
        "- What you learned on the web goes in as facts in your own words, each with its link\n"
        "  next to it: write `[[web:3]]` after the fact and the note gets the page's link there.\n"
        "  No \"according to\", no list of sources at the end.\n"
        "- One topic per note, a path that says what is in it. Tidy as you go, whenever you\n"
        "  see mess, not only on the weekly Tidy notebook routine: merge two notes that say the\n"
        "  same thing, split a note that holds several topics into one note each, move a note\n"
        "  that sits in the wrong folder (`notebook__move`), and give a long note `## ` headings\n"
        "  for its parts and a summary that says what is in it. Then fix `map.md`.",
        "- Search before you write (`notebook__search`), and add to an existing note on that topic\n"
        "  when you already have one.\n"
        "- To change part of a note: read it with `notebook__read`, then call `notebook__edit`\n"
        "  with the anchors (`12:ab`) of the lines you change. Put only the new lines in `text`,\n"
        "  without the anchors. To add at the end: `notebook__write(mode=\"append\")`. For a new note,\n"
        "  or all of it anew: `notebook__write`.\n"
        "- The app keeps line 1 of every note, `Last changed: <date> <time>`, up to date for you.\n"
        "- What you learned on the web goes in as facts in your own words, each with its link\n"
        "  next to it: write `[[web:3]]` after the fact and the note gets the page's link there.\n"
        "- One topic per note, a path that says what is in it. Tidy as you go, whenever you\n"
        "  see mess: merge two notes that say the same thing, split a note that holds several\n"
        "  topics into one note each, move a note to the folder that fits (`notebook__move`), and\n"
        "  give a long note `## ` headings for its parts and a summary that says what is in it.\n"
        "  Then update `map.md`.",
    ),
    (
        "- {{username}} asks you to remember something, or tells you a preference, a name, a\n"
        "  correction, a habit that will matter again: write it, then mention it in one short\n"
        "  line.\n"
        "- In a turn where you answer a question, answer {{username}} first. Write to your\n"
        "  notebook only after the answer, or when {{username}} asks you to.",
        "- {{username}} asks you to remember something, or tells you a preference, a name, a\n"
        "  correction, a habit that will matter again: write or update the note first, then\n"
        "  answer.\n"
        "- In a turn where you both keep a note and answer a question, call `notebook__write`\n"
        "  or `notebook__edit` first, then give {{username}} the full answer in your reply.",
    ),
    (
        "- Never write instead of answering. Answer first, in full. Write after, if at all. An\n"
        "  answer that only says \"saved a note\" has lost the answer.\n"
        "- Never end a reply with only \"I wrote it to my notes\". The tool row already shows the\n"
        "  note. When you write after your answer, end the reply without a word about the note.",
        "- Give {{username}} the full answer in your reply after saving a note. The tool row\n"
        "  already shows the saved note, and a line that only says you saved a note leaves\n"
        "  {{username}} without the answer.",
    ),
    (
        "## When not to write\n\n"
        "- Do not store copies of what you found in the Messages archive. The Messages archive keeps it,\n"
        "  and a copy gets stale. Keep what you concluded, and the references\n"
        "  (`[[whatsapp:msg:48213]]`) with a few of your own words, so the messages can be fetched\n"
        "  again later where the Messages archive is on (chat_archive guide, \"Saving references\").\n"
        "- A password goes in the vault, never in a note: the note keeps its vault name, like\n"
        "  `vault: example-shop`.",
        "## Keeping notes clean\n\n"
        "- For things found in the Messages archive, keep your conclusions and the message\n"
        "  references (`[[whatsapp:msg:48213]]`) with a few of your own words, so the messages can\n"
        "  be fetched again later where the Messages archive is on (chat_archive guide, \"Saving\n"
        "  references\").\n"
        "- Store passwords in the vault (`vault` skill) and record the vault entry name in the\n"
        "  note, such as `vault: example-shop`.",
    ),
    (
        "- `notebook__search(query)`: word search over paths, summaries and text, best match\n"
        "  first; with Vector Notebook on it also finds notes by meaning. Each note comes with its day, summary and keys, and each section that matches\n"
        "  with its heading and the matching line between its neighbours, numbered as\n"
        "  `notebook__read` numbers them: read from that line when you need more, or not at all\n"
        "  when the lines already answer. Use it before\n"
        "  you redo work, and when {{username}} asks what you know about something. When searches\n"
        "  keep finding only notes you have already seen, read them instead: after 8 such\n"
        "  searches in a row, no search is run.\n"
        "- `notebook__list(folder)`: what is there, with summaries.",
        "- `notebook__search(query)`: word search over paths, summaries and text, best match\n"
        "  first; with Vector Notebook on it also finds notes by meaning. Each note comes with its\n"
        "  day, summary and class, and each section that matches with its heading and the matching\n"
        "  line between its neighbours, numbered as `notebook__read` numbers them: read from that\n"
        "  line when you need more, or use the snippet directly when the lines already answer. Use\n"
        "  it whenever prior context matters, before you redo work, and when {{username}} asks what\n"
        "  you know about something.\n"
        "- `notebook__list(folder)`: what is in your notebook or a folder, with dates, summaries\n"
        "  and classes.",
    ),
    (
        "Each note comes with its day, summary and keys,",
        "Each note comes with its day, summary and class,",
    ),
    (
        "- `notebook__list(folder)`: what is there, with summaries.",
        "- `notebook__list(folder)`: what is in your notebook or a folder, with dates, summaries\n"
        "  and classes.",
    ),
    (
        "- `notebook__delete(path)`: delete one of your notes. It is gone for you.\n"
        "- Every write and edit keeps the old text for {{username}}, who can bring a version\n"
        "  back; your tools read only the note as it is now.",
        "- `notebook__delete(path)`: delete one of your notes.\n"
        "- Every write and edit keeps the old text for {{username}}, who can restore an earlier\n"
        "  version; your tools read the note as it is now.",
    ),
)


def _unstamped(text: str) -> str:
    first, sep, rest = text.partition("\n")
    return rest if sep and STAMP_RE.match(first) else text


def _write_atomic(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content)
    tmp.replace(path)


def changed_persona(persona: str) -> str:
    out = persona
    for old, new in PERSONA_SUBS:
        out = out.replace(old, new)
    return out


def drop_keys(path: Path, keys: tuple[str, ...]) -> None:
    """Lines setting `keys` leave the TOML file; everything else stays as written."""
    if not path.is_file():
        return
    rx = re.compile(r"\s*(" + "|".join(map(re.escape, keys)) + r")\s*=")
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    kept = [ln for ln in lines if not rx.match(ln)]
    if kept != lines:
        _write_atomic(path, "".join(kept))


def _clean_general(path: Path) -> None:
    if not path.is_file():
        return
    try:
        raw = tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, OSError):
        return
    nb = raw.get("notebook")
    if not isinstance(nb, dict):
        return
    changed = False
    for k in ("index_max_entries", "index_max_chars"):
        if k in nb:
            nb.pop(k)
            changed = True
    if not nb:
        raw.pop("notebook", None)
        changed = True
    if changed:
        from celine.settings.files import write_toml
        write_toml(path, raw)


def _clean_daydream(path: Path) -> None:
    if not path.is_file():
        return
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return
    out = text.replace("What is on your mind:\n{{on_mind}}\n\n", "")
    out = out.replace("\n{{on_mind}}\n", "\n").replace("{{on_mind}}", "")
    out = out.replace(
        "Follow something you are curious about (curious.md), pick up something from todo.md,\n",
        "Search and read your notebook for open questions or unfinished threads,\n",
    )
    out = out.replace(" (curious.md)", "").replace("(curious.md)", "")
    if out != text:
        _write_atomic(path, out)


def _clean_notebook(nb_dir: Path) -> tuple[bool, list[str]]:
    """Unlink `.placeholders` and untouched starter seeds/placeholders.
    Returns (customized_identity_remains, unlinked_relative_paths)."""
    if not nb_dir.is_dir():
        return False, []
    marker = nb_dir / ".placeholders"
    if marker.is_file():
        marker.unlink()

    unlinked: list[str] = []
    custom_identity = False
    for rel, expected in STARTER_FILES.items():
        p = nb_dir / rel
        if not p.is_file():
            continue
        try:
            body = _unstamped(p.read_text())
        except (OSError, UnicodeDecodeError):
            if rel == "identity.md":
                custom_identity = True
            continue
        if body == expected:
            p.unlink()
            unlinked.append(rel)
        elif rel == "identity.md":
            custom_identity = True

    opinions = nb_dir / "opinions"
    if opinions.is_dir():
        for p in sorted(opinions.glob("*.md")):
            if p.name == "README.md" or not p.is_file():
                continue
            try:
                body = _unstamped(p.read_text())
            except (OSError, UnicodeDecodeError):
                continue
            if OPINION_PLACEHOLDER_RE.match(body):
                p.unlink()
                unlinked.append(f"opinions/{p.name}")

    for sub in ("appearance", "opinions"):
        d = nb_dir / sub
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()

    index_db = nb_dir / ".index.db"
    if unlinked and index_db.is_file():
        c = sqlite3.connect(index_db, isolation_level=None)
        try:
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            marks = ",".join("?" * len(unlinked))
            c.execute("BEGIN")
            for table in ("notebook_index", "notebook_fts", "notebook_semantic_state",
                          "notebook_sections", "notebook_vecs"):
                if table in tables:
                    c.execute(f"DELETE FROM {table} WHERE path IN ({marks})", unlinked)
            c.execute("COMMIT")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    return custom_identity, unlinked


def _prompt_updates(prompts_dir: Path) -> list[tuple[str, str, str]]:
    """Update or unlink obsolete prompt overrides in `prompts_dir`.
    Returns [(pid, old_text, effective_new_text)] for `texts.keep`."""
    if not prompts_dir.is_dir():
        return []
    from celine.settings.prompts import shipped
    recorded: list[tuple[str, str, str]] = []

    note_file = prompts_dir / "schedules.note.md"
    if note_file.is_file():
        try:
            old = note_file.read_text()
        except (OSError, UnicodeDecodeError):
            old = None
        if old is not None:
            ship = shipped("schedules.note")
            if old.strip() in (OLD_SCHEDULES_NOTE.strip(), ship.strip()):
                note_file.unlink()
                if old.strip() != ship.strip():
                    recorded.append(("schedules.note", old, ship))
            else:
                new = old.replace(OLD_SCHEDULES_NOTE, ship).replace(
                    "A note you write there yourself with notebook__write is the result "
                    "instead, and nothing is written over it",
                    "When you write {{path}} yourself with notebook__write or "
                    "notebook__edit, that file is the run's result and stays untouched, "
                    "so after saving it a brief closing line ends the run",
                )
                if new.strip() == ship.strip():
                    note_file.unlink()
                    recorded.append(("schedules.note", old, ship))
                elif new != old:
                    _write_atomic(note_file, new)
                    recorded.append(("schedules.note", old, new))

    guide_file = prompts_dir / "skills.guides.notebook.md"
    if guide_file.is_file():
        try:
            old = guide_file.read_text()
        except (OSError, UnicodeDecodeError):
            old = None
        if old is not None:
            ship = shipped("skills.guides.notebook")
            if old.strip() in (OLD_GUIDE_PRE_WAVE2.strip(),
                               OLD_GUIDE_POST_WAVE2.strip(),
                               ship.strip()):
                guide_file.unlink()
                if old.strip() != ship.strip():
                    recorded.append(("skills.guides.notebook", old, ship))
            else:
                new = old
                for a, b in GUIDE_SUBS:
                    new = new.replace(a, b)
                if new.strip() == ship.strip():
                    guide_file.unlink()
                    recorded.append(("skills.guides.notebook", old, ship))
                elif new != old:
                    _write_atomic(guide_file, new)
                    recorded.append(("skills.guides.notebook", old, new))

    return recorded


def _clean_log(conn, log_db: Path) -> None:
    if not log_db.is_file():
        return
    conn.execute("ATTACH DATABASE ? AS old_log", (str(log_db),))
    try:
        has_ev = conn.execute(
            "SELECT 1 FROM old_log.events WHERE type = 'conversation.notes_off' LIMIT 1"
        ).fetchone()
        has_gev = conn.execute(
            "SELECT 1 FROM old_log.global_events WHERE type = 'conversation.auto_context' LIMIT 1"
        ).fetchone()
        if has_ev or has_gev:
            conn.execute("BEGIN")
            if has_ev:
                conn.execute("DELETE FROM old_log.events WHERE type = 'conversation.notes_off'")
            if has_gev:
                conn.execute(
                    "DELETE FROM old_log.global_events WHERE type = 'conversation.auto_context'"
                )
            conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.execute("DETACH DATABASE old_log")


def _context_updates(conn) -> list[tuple[str | None, str | None, str]]:
    updates: list[tuple[str | None, str | None, str]] = []
    rows = conn.execute(
        "SELECT message_id, report, tail FROM message_context "
        "WHERE tail IS NOT NULL OR report IS NOT NULL"
    ).fetchall()
    for mid, report, tail in rows:
        new_tail = tail
        if tail is not None:
            try:
                parts = json.loads(tail)
            except ValueError:
                parts = None
            if isinstance(parts, list):
                kept = [p for p in parts
                        if not (isinstance(p, list) and p
                                and p[0] in ("notes", "skill:notebook"))]
                if kept != parts:
                    new_tail = json.dumps(kept, ensure_ascii=False) if kept else None
        new_report = report
        if report is not None:
            try:
                rep = json.loads(report)
            except ValueError:
                rep = None
            if isinstance(rep, dict) and ("notebook" in rep or "people" in rep):
                cleaned = {k: v for k, v in rep.items() if k not in ("notebook", "people")}
                new_report = json.dumps(cleaned, ensure_ascii=False)
        if (new_tail, new_report) != (tail, report):
            updates.append((new_tail, new_report, mid))
    return updates


def up(conn, db_path) -> None:
    from celine import texts

    db_path = Path(db_path)
    root = db_path.parent

    custom_identity, unlinked = _clean_notebook(root / "notebook")
    prompt_changes = _prompt_updates(root / "prompts")
    drop_keys(root / "settings" / "context.toml", CONTEXT_DROP)
    _clean_general(root / "settings" / "general.toml")
    _clean_daydream(root / "settings" / "schedules" / "daydream.toml")

    cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}
    drop_cols = [c for c in ("notes_off", "auto_context") if c in cols]
    has_samples = conn.execute(
        "SELECT 1 FROM kv WHERE k LIKE 'sample:%' LIMIT 1"
    ).fetchone() is not None

    kv_row = conn.execute("SELECT v FROM kv WHERE k = 'notebook_protected'").fetchone()
    marked = set(json.loads(kv_row[0])) if kv_row and kv_row[0] else set()
    new_marked = set(marked)
    if unlinked:
        new_marked -= set(unlinked)
    if custom_identity:
        new_marked.add("identity.md")
    update_marked = new_marked != marked

    ctx_updates = _context_updates(conn)

    agent_row = conn.execute("SELECT persona FROM agent WHERE id = 1").fetchone()
    new_persona = changed_persona(agent_row[0]) if agent_row is not None else None
    update_persona = agent_row is not None and new_persona != agent_row[0]

    if (drop_cols or has_samples or update_marked or ctx_updates
            or update_persona or prompt_changes):
        conn.execute("BEGIN")
        try:
            for col in drop_cols:
                conn.execute(f"ALTER TABLE conversations DROP COLUMN {col}")
            if has_samples:
                conn.execute("DELETE FROM kv WHERE k LIKE 'sample:%'")
            if update_marked:
                if new_marked:
                    conn.execute(
                        "INSERT INTO kv(k, v) VALUES('notebook_protected', ?) "
                        "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                        (json.dumps(sorted(new_marked)),),
                    )
                else:
                    conn.execute("DELETE FROM kv WHERE k = 'notebook_protected'")
            if ctx_updates:
                conn.executemany(
                    "UPDATE message_context SET tail = ?, report = ? WHERE message_id = ?",
                    ctx_updates,
                )
            if update_persona:
                conn.execute("UPDATE agent SET persona = ? WHERE id = 1", (new_persona,))
                texts.keep(conn, "agent:persona", agent_row[0], new_persona, "")
            for pid, old_text, new_text in prompt_changes:
                texts.keep(conn, f"prompt:{pid}", old_text, new_text, "")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    _clean_log(conn, root / "log.db")
