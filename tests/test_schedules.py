"""Schedules and runs (schedules/): the variables come from the run's night, missed slots
are caught up, a run waits for the runs it follows, for a model of its role and for the
user's chat, a run has one try (it waits for its model, fails once, resumes after a
restart), a reviewer and it alternate, the answer is written to the note and read by the
next run of the night."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from celine import boot
from celine.backends.base import BackendError, Done, TextDelta, ToolCallDelta
from fake_backend import FakeBackend
from celine.boot import load
from celine.conversations import store as conversations, view
from celine.missions import store as missions
from celine.core.bus import EventBus
from celine.core.ids import iso
from celine.core.services import Services
from celine.intercom import Intercom
from celine.intercom.skill import IntercomSkill
from celine.plans.skill import Plan
from celine.schedules import Schedule, fill, runs as runs_mod
from celine.schedules.runs import CHECKED, MISSED, Scheduler
from celine.skills import Registry
from celine.skills.conversations import PastConversations
from celine.skills.mind import Mind
from celine.skills.notebook import Notebook
from celine.turns.dispatcher import Dispatcher
from chat_fixtures import until, user_says

pytestmark = pytest.mark.anyio
UTC = timezone.utc


@pytest.fixture
def cfg():
    c = load()
    c.timezone = "UTC"
    c.settings.general.update({"max_concurrent_turns": 2})
    c.settings.features["done"] = True       # the onboarding is done: routines run
    c.user = "Joe"
    return c


def _s(name, cron="0 2 * * *", prompt="Go.", **kw) -> Schedule:
    return Schedule(name, kw.pop("label", name.title()), cron, prompt, **kw)


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def _app(store, cfg, backend=None, llm=None):
    reg = Registry()
    reg.add(Notebook(cfg))
    reg.add(PastConversations(cfg))
    reg.add(IntercomSkill(cfg))
    reg.add(Plan(cfg))
    reg.add(Mind(cfg))
    app = Services(cfg=cfg, store=store, registry=reg, llm=llm)
    app.dispatcher = SimpleNamespace(backend_factory=lambda: backend)
    app.intercom = Intercom(store)
    for s in reg.skills.values():
        s.app = app
    return app


@asynccontextmanager
async def _scheduler(store, cfg, app, backend, clock, routed=False):
    """A dispatcher and a scheduler on `clock`; `routed`: the run's backend comes from the
    router, not from the dispatcher's factory."""
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        await d.start(tg)
        app.dispatcher = SimpleNamespace(backend_factory=None, notify=d.notify,
                                         on_end=d.on_end) if routed else d
        app.intercom = Intercom(store, d.notify)
        sched = Scheduler(app, clock)
        sched._tg = tg
        yield sched
        await d.stop()
        tg.cancel_scope.cancel()


async def _runs(store) -> list[dict]:
    return await store.read(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM runs ORDER BY night, slot")])


async def test_the_variables_come_from_the_night_not_the_clock(cfg):
    text = ("{{date}} {{day_before}} {{weekday}} {{username}} {{name}} {{pronouns}} "
            "[{{result:world}}] [{{result:nope}}]")
    assert fill(cfg, text, date(2026, 10, 10), {"world": "Rain."}) == (
        f"2026-10-10 2026-10-09 Saturday Joe {cfg.name} she/her [Rain.] [(none)]")


async def test_missed_slots_are_made_oldest_first_and_older_than_a_week_skipped(
        store, cfg):
    cfg.schedules = {"world": _s("world"), "off": _s("off", on=False)}
    clock = Clock(datetime(2026, 10, 10, 11, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await sched.make_due()
    assert await _runs(store) == [], "the first look makes nothing that passed"
    await store.kv_set(CHECKED, iso(clock.at - timedelta(days=9)))
    await sched.make_due()
    got = [(r["night"], r["state"], r["reason"]) for r in await _runs(store)]
    assert got == [("2026-10-02", "skipped", MISSED), ("2026-10-03", "skipped", MISSED)] + [
        (f"2026-10-{d:02d}", "waiting", "") for d in range(4, 11)]
    assert all(r["finished_at"] for r in await _runs(store) if r["state"] == "skipped"), \
        "a missed slot is finished"
    await sched.make_due()
    assert len(await _runs(store)) == 9, "a slot has one run"


async def test_no_routine_runs_before_the_onboarding_is_done(store, cfg):
    """A fresh install at 18:58 with Radar at 09:00 and 17:00: switching Routines on
    during the onboarding makes no run, not the 17:00 that passed nor a slot that comes
    while it goes on; a run made by hand waits. Once done, the next slot runs."""
    cfg.settings.features.pop("done")
    cfg.schedules = {"radar": _s("radar", "0 9,17 * * *")}
    clock = Clock(datetime(2026, 10, 10, 18, 58, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    started: list[str] = []
    sched._start = lambda r: started.append(r["schedule"])
    await sched.tick()
    assert await _runs(store) == []
    clock.at = datetime(2026, 10, 11, 9, 1, tzinfo=UTC)
    await sched.run_now("radar")
    await sched.tick()
    assert [r["slot"] for r in await _runs(store)] == [iso(clock.at.replace(microsecond=0))], \
        "the 09:00 slot during the onboarding is not made"
    assert started == [], "nothing starts before the onboarding is done"
    cfg.settings.features["done"] = True
    clock.at = datetime(2026, 10, 11, 17, 0, 30, tzinfo=UTC)
    await sched.tick()
    assert [r["slot"][11:16] for r in await _runs(store)] == ["09:01", "17:00"]
    assert started, "once it is done, the waiting runs start"


async def test_a_slot_that_passed_while_routines_were_off_is_never_caught_up(store, cfg):
    """Routines on until 08:00, off over the 09:00 slot, on again at 10:00: nothing is
    made for 09:00; the 17:00 slot is."""
    cfg.schedules = {"radar": _s("radar", "0 9,17 * * *")}
    clock = Clock(datetime(2026, 10, 10, 8, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await sched.make_due()
    await sched.forget()                  # Routines switched off (core/runners.py)
    clock.at = datetime(2026, 10, 10, 10, tzinfo=UTC)
    await sched.make_due()
    assert await _runs(store) == []
    clock.at = datetime(2026, 10, 10, 17, 1, tzinfo=UTC)
    await sched.make_due()
    assert [r["slot"][11:16] for r in await _runs(store)] == ["17:00"]


def test_a_cron_line_reads_in_words_and_any_other_shape_as_itself():
    from celine.schedules import words
    assert [words(c) for c in (
        "0 10-23/2 * * *", "0 9,17 * * *", "0 3 * * 0", "30 4 * * *", "0 8 * * 6,0",
        "0 9-17 * * 1-5", "0 1,13,20 * * *", "0 */2 * * *", "0 3 1 * *", "*/5 * * * *",
        "0 3/5 * * *", "0 5/2 * * *", "0 */5 * * *", "0 */7 * * *", "0 */9 * * *",
        "0 */6 * * *", "0 1-23/2 * * *",
    )] == [
        "Every 2 hours from 10:00 to 22:00", "Daily at 09:00 and 17:00", "Sundays at 03:00",
        "Daily at 04:30", "Weekends at 08:00", "Weekdays, every hour from 09:00 to 17:00",
        "Daily at 01:00, 13:00 and 20:00", "Every 2 hours", "0 3 1 * *", "*/5 * * * *",
        "Daily at 03:00, 08:00, 13:00, 18:00 and 23:00", "Every 2 hours from 05:00 to 23:00",
        "Daily at 00:00, 05:00, 10:00, 15:00 and 20:00", "Daily at 00:00, 07:00, 14:00 and 21:00",
        "Daily at 00:00, 09:00 and 18:00", "Every 6 hours", "Every 2 hours from 01:00 to 23:00"]
    for path in (Path(__file__).parents[1] / "config" / "schedules").glob("*.toml"):
        cron = tomllib.loads(path.read_text())["cron"]
        assert words(cron) != cron, f"{path.name}: {cron} in words"


async def test_slots_past_max_slots_are_made_by_the_next_look(store, cfg, monkeypatch):
    monkeypatch.setattr(runs_mod, "MAX_SLOTS", 3)
    cfg.schedules = {"tick": _s("tick", "0 * * * *")}
    clock = Clock(datetime(2026, 10, 10, 11, 30, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    await store.kv_set(CHECKED, iso(clock.at - timedelta(hours=5)))
    await sched.make_due()
    assert len(await _runs(store)) == 3
    await sched.make_due()
    assert len(await _runs(store)) == 5, "no slot is dropped"


async def test_the_night_the_clocks_go_back_runs_two_am_once(store, cfg):
    cfg.timezone = "Europe/Berlin"
    cfg.schedules = {"tidy": _s("tidy", "0 2 * * *")}
    clock = Clock(datetime(2026, 10, 25, 3, tzinfo=UTC))
    await store.kv_set(CHECKED, iso(datetime(2026, 10, 24, 12, tzinfo=UTC)))
    await Scheduler(_app(store, cfg), clock).make_due()
    assert len(await _runs(store)) == 1


class Router:
    def __init__(self):
        self.why: str | None = "llama-swap does not answer"

    async def can_answer(self, role, probe=True):
        return self.why

    async def wait_change(self, timeout):
        await anyio.sleep(timeout)


async def test_a_run_waits_for_a_model_and_for_what_it_follows_then_runs_its_own_night(
        store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?"),
                     "day": _s("day", "0 3 * * *", "Day after [{{result:world}}]",
                               after=("world",))}
    router = Router()
    clock = Clock(datetime(2026, 10, 9, 1, tzinfo=UTC))
    backend = FakeBackend(echo=True)
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, clock, routed=True) as sched:
        await sched.make_due()
        clock.at = datetime(2026, 10, 10, 1, tzinfo=UTC)   # the host was off all night
        await sched.tick()
        rows = await _runs(store)
        assert [(r["night"], r["schedule"], r["state"]) for r in rows] == [
            ("2026-10-09", "world", "waiting"), ("2026-10-09", "day", "waiting")]
        assert rows[0]["reason"] == "Waiting for a model. llama-swap does not answer"
        assert rows[1]["reason"] == "Runs after World"
        assert await _notices(store) == 1, "the night's first wait for its model is told"
        router.why = "llama-swap is loading"
        await sched.tick()
        assert (await _runs(store))[0]["reason"] == "Waiting for a model. llama-swap is loading"
        assert await _notices(store) == 1, "once a night"

        router.why = None                                 # the next day, Nix is on
        await sched.tick()
        assert sched.current == rows[0]["id"]
        await until(lambda: _state(store, rows[0]["id"], "done"))
        await sched.tick()
        await until(lambda: _state(store, rows[1]["id"], "done"))
    world, day = await _runs(store)
    assert "News of 2026-10-08?" in world["result"], "its own night, not today"
    assert f"[{world['result']}]" in day["result"], "the result of the same night"
    cid = world["conversation_id"]
    assert cid not in [r["id"] for r in await conversations.background(
        store)], "a run is in Nights, not under Background tasks"
    title = await store.read(lambda c: c.execute("SELECT title FROM conversations WHERE id = ?",
                                                 (cid,)).fetchone()[0])
    assert title == "World, Fri 9 Oct", "the night in words"
    assert cid not in [c["id"] for c in await conversations.list(store)]


async def _state(store, rid, state) -> bool:
    r = await store.read(lambda c: c.execute("SELECT state FROM runs WHERE id = ?",
                                             (rid,)).fetchone())
    return r["state"] == state


async def test_a_moment_before_noon_is_that_dates_night_from_noon_the_next(store, cfg):
    from zoneinfo import ZoneInfo

    from celine.schedules import night_of, night_start, run_date
    berlin = ZoneInfo("Europe/Berlin")
    at17 = datetime(2026, 10, 10, 17, tzinfo=berlin)
    assert run_date(_s("radar", daytime=True), at17, berlin) == date(2026, 10, 10), \
        "a daytime job writes under today"
    assert run_date(_s("watch"), at17, berlin) == date(2026, 10, 11), "a night job its night"
    assert night_of(datetime(2026, 10, 10, 11, 59, tzinfo=berlin), berlin) == date(2026, 10, 10)
    assert night_of(datetime(2026, 10, 10, 12, 0, tzinfo=berlin), berlin) == date(2026, 10, 11)
    assert night_of(datetime(2026, 10, 10, 10, 30, tzinfo=UTC), berlin) == date(2026, 10, 11)
    assert night_start(date(2026, 10, 11), berlin) == datetime(2026, 10, 10, 12, tzinfo=berlin)
    cfg.schedules = {"world": _s("world", "0 23 * * *")}
    sched = Scheduler(_app(store, cfg), Clock(datetime(2026, 10, 10, 14, tzinfo=UTC)))
    assert (await sched.run_now("world"))["night"] == "2026-10-11", "Run now: tonight"
    await store.kv_set(CHECKED, iso(datetime(2026, 10, 10, 14, tzinfo=UTC)))
    sched.now = Clock(datetime(2026, 10, 10, 23, 30, tzinfo=UTC))
    await sched.make_due()
    assert {r["night"] for r in await _runs(store)} == {"2026-10-11"}, "23:00 too"
    sched.now = Clock(datetime(2026, 10, 10, 22, 59, 30, tzinfo=UTC))
    assert sched.until_next() == 30, "it wakes at the next slot"


class Hanging(FakeBackend):
    async def stream(self, messages, tools, body=None):
        await anyio.sleep_forever()
        yield  # unreachable: makes this a generator


async def test_stop_ends_a_waiting_run_and_aborts_a_running_one(
        store, cfg):
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    backend = Hanging()
    app = _app(store, cfg, backend)
    await store.kv_set(CHECKED, iso(clock.at))
    async with _scheduler(store, cfg, app, backend, clock) as sched:
        waiting = await sched.run_now("world")
        stopped = await sched.end(waiting["id"], "stopped", cfg.substitute(runs_mod.STOPPED))
        assert (stopped["state"], stopped["reason"]) == ("stopped", "Stopped by Joe")
        assert await sched.end(waiting["id"], "stopped", "again") is None, "it has finished"

        clock.at += timedelta(minutes=1)
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _live(store, run["id"]))
        [at] = [r["conversation_id"] for r in await _runs(store) if r["id"] == run["id"]]
        started = await conversations.create(store, "feed", kind="mission")
        await missions.create(store, started, {"name": "feed", "terminal": "feed",
                                               "brief": "b", "started_by": at})
        out = await sched.end(run["id"], "stopped", "Stopped by Joe")
        assert (out["state"], out["reason"]) == ("stopped", "Stopped by Joe")
        cid = out["conversation_id"]
        assert (await missions.get(store, started))["status"] == "stopped", \
            "the mission the run started"
        await until(lambda: _quiet(store, cid))
        assert (await store.read(lambda c: runs_mod.outcome(c, cid)))[0] == "aborted"
        await until(lambda: _idle(sched))
        [row] = [r for r in await _runs(store) if r["id"] == run["id"]]
        assert row["state"] == "stopped", "the cancelled try writes nothing after"


async def _live(store, rid) -> bool:
    r = await store.read(lambda c: c.execute(
        "SELECT state, conversation_id FROM runs WHERE id = ?", (rid,)).fetchone())
    return r["state"] == "running" and bool(r["conversation_id"]) and \
        not await _quiet(store, r["conversation_id"])


async def _quiet(store, cid) -> bool:
    from celine.sub_agents.report import quiet
    return await store.read(lambda c: quiet(c, cid))


async def _idle(sched) -> bool:
    return sched.current is None


class Failing(FakeBackend):
    async def stream(self, messages, tools, body=None):
        raise BackendError("the model broke")
        yield  # unreachable: makes this a generator


async def test_a_model_error_fails_the_run_then_three_runs_again_then_one_notice(
        store, cfg):
    cfg.schedules = {"world": _s("world")}
    backend = Failing()
    app = _app(store, cfg, backend)
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    async with _scheduler(store, cfg, app, backend, clock) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "failed"))
        await until(lambda: _idle(sched))
        first, again = await _runs(store)
        assert first["state"] == "failed" and "the model broke" in first["error"]
        assert await _turns(store, first["conversation_id"]) == 1, "no second turn in it"
        assert (again["state"], again["again_of"], again["night"]) == (
            "waiting", first["id"], first["night"])
        assert again["reason"] == "Retry of the 02:00 run"
        await sched.tick()
        assert sched.current is None, "it waits for its time"

        for wait in runs_mod.RUN_AGAIN:
            assert again["slot"] == iso(clock.at + wait)
            assert await _notices(store) == 0, "a failure with a run again tells nothing yet"
            clock.at += wait
            await sched.tick()
            await until(lambda: _state(store, again["id"], "failed"))
            await until(lambda: _idle(sched))
            again = (await _runs(store))[-1]
        await sched.tick()
    rows = await _runs(store)
    assert [r["state"] for r in rows] == ["failed"] * 4, "it runs again three times"
    assert [r["again_of"] for r in rows[1:]] == [r["id"] for r in rows[:-1]]
    assert len({r["conversation_id"] for r in rows}) == 4, "each a fresh run"
    assert await _notices(store) == 1


async def _notices(store) -> int:
    return await store.read(lambda c: c.execute(
        "SELECT count(*) FROM global_events WHERE type = 'notice'").fetchone()[0])


async def _turns(store, cid) -> int:
    return await store.read(lambda c: c.execute(
        "SELECT count(*) FROM turns WHERE conversation_id = ?", (cid,)).fetchone()[0])


class Unreachable(FakeBackend):
    """The model server is down for the first call (the Router notes it), up after."""

    def __init__(self, router):
        super().__init__(echo=True)
        self.router, self.down = router, True

    async def stream(self, messages, tools, body=None):
        if self.down:
            self.down = False
            self.router.why = "llama-swap does not answer"
            e = BackendError("llama-swap refused the connection")
            e.unreachable = True
            raise e
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_an_unreachable_model_leaves_the_run_waiting_and_its_turn_goes_on_once_it_answers(
        store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    router = Router()
    router.why = None
    backend = Unreachable(router)
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        [row] = await _runs(store)
        assert row["reason"] == "Waiting for a model. llama-swap does not answer"
        cid = row["conversation_id"]
        assert cid and await _turns(store, cid) == 1
        await sched.tick()
        [row] = await _runs(store)
        assert row["state"] == "waiting" and sched.current is None, "still down"
        router.why = None                        # the Router sees it answer
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert row["conversation_id"] == cid, "the same conversation"
    assert await _turns(store, cid) == 1, "the failed turn was continued, not asked again"
    assert "News of 2026-10-09?" in row["result"]


class NoModel(FakeBackend):
    """The turn gets no model (the Router finds none that answers), though the Router's
    state reads up by the time the run looks."""

    def __init__(self):
        super().__init__(echo=True)
        self.first = True

    async def stream(self, messages, tools, body=None):
        if self.first:
            self.first = False
            from celine.backends.router import NoModel as Gone
            raise Gone("gpu-box does not answer.")
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_a_turn_that_got_no_model_leaves_the_run_waiting_not_failed(store, cfg):
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    router = Router()
    router.why = None
    backend = NoModel()
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        [row] = await _runs(store)
        assert row["reason"] == "Waiting for a model. gpu-box does not answer."
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert await _turns(store, row["conversation_id"]) == 1, "continued, not asked again"


class Cut(FakeBackend):
    """Every stream is cut: an error the model may answer again."""

    async def stream(self, messages, tools, body=None):
        raise BackendError("the stream was cut", retryable=True)
        yield  # unreachable: makes this a generator


class Asked(Router):
    """Answers until its server is asked (`probe`), which finds it gone."""

    def __init__(self):
        self.why, self.asked = None, []
        self.s = SimpleNamespace(split=lambda ref: ref.split("/"), providers={},
                                 model=lambda ref: None)

    def chain(self, role):
        return ["gpu-box/heretic"]

    async def probe(self, pid, max_age=0, strict=False):
        self.asked.append((pid, max_age, strict))
        self.why = "gpu-box does not answer."


async def test_a_cut_stream_asks_the_server_and_a_gone_model_leaves_the_run_waiting(
        store, cfg):
    cfg.schedules = {"world": _s("world")}
    router, backend = Asked(), Cut()
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: router.asked)
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
    [row] = await _runs(store)
    assert router.asked == [("gpu-box", 0, True)]
    assert row["reason"] == "Waiting for heretic on gpu-box. gpu-box does not answer."


class Tries(Asked):
    """Its server answers the probe; one token's try finds the model does not serve."""

    async def probe(self, pid, max_age=0, strict=False):
        self.asked.append((pid, max_age, strict))

    async def serves(self, ref):
        self.asked.append(ref)
        self.why = "server answered 503: Chat completion aborted."


async def test_a_model_that_aborts_a_try_leaves_the_run_waiting(store, cfg):
    """The server is up and lists the model, which aborts: the run waits for it in the
    server's words instead of failing."""
    cfg.schedules = {"world": _s("world")}
    router, backend = Tries(), Cut()
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
    [row] = await _runs(store)
    assert router.asked == [("gpu-box", 0, True), "gpu-box/heretic"], "the server, then its model"
    assert row["reason"] == \
        "Waiting for heretic on gpu-box. server answered 503: Chat completion aborted."


async def test_a_model_reported_unavailable_by_probe_waits_without_serves(store, cfg):
    """When the probe itself reports the model unavailable (e.g. a paused machine),
    the run waits with that reason without needing a completion probe."""
    class Paused(Asked):
        async def probe(self, pid, max_age=0, strict=False):
            self.asked.append((pid, max_age, strict))
            self.why = "heretic: unavailable: machine paused."

        async def serves(self, ref):
            # mimics Router.serves skipping a model already reported unavailable
            if self.why is None:
                self.asked.append(ref)

    cfg.schedules = {"world": _s("world")}
    router, backend = Paused(), Cut()
    app = _app(store, cfg, backend, llm=SimpleNamespace(router=router))
    async with _scheduler(store, cfg, app, backend, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)),
                          routed=True) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
    [row] = await _runs(store)
    assert router.asked == [("gpu-box", 0, True)], "probe alone answered it; no serves call"
    assert row["reason"] == \
        "Waiting for heretic on gpu-box. heretic: unavailable: machine paused."


async def test_time_waiting_for_a_model_does_not_count_against_the_ceiling(store, cfg):
    """A run whose calls wait for a model (a slot, a busy server, a GPU lease) past its
    limit is still running: the limit counts work. Past it with no wait, it fails."""
    from celine.backends.llm import HeldClock, paused
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg, FakeBackend(echo=True)), clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: c.execute(
        "INSERT INTO runs (id, schedule, label, slot, night, state, conversation_id, "
        "created_at) VALUES ('r1', 'world', 'World news', ?, '2026-10-09', 'running', ?, ?)",
        (iso(clock.at), cid, iso(clock.at))))
    sched.current = "r1"
    sched._clock, sched._over = HeldClock(timedelta(minutes=30), clock), "Ran over 30 minutes"
    with paused(None, sched._clock):            # its sub-agent waits for a slot
        clock.at += timedelta(minutes=50)
        await sched._watch()
        assert sched._clock.left() is None, "no ceiling to wake for while held"
    await sched._watch()
    assert sched.current == "r1", "50 minutes waiting for a model are not work"
    assert sched._clock.left() == timedelta(minutes=30)
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == "Ran over 30 minutes"


async def test_a_run_whose_turn_waits_for_the_pause_does_not_reach_its_ceiling(store, cfg):
    """Its model went away mid-run: its next turn stays queued while the agent is paused.
    That time is no work of the run's; after the pause its limit counts on."""
    from celine.backends.llm import HeldClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    router = SimpleNamespace(paused=True, answering=lambda: [])
    sched = Scheduler(_app(store, cfg, FakeBackend(echo=True),
                           llm=SimpleNamespace(router=router)), clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: c.execute(
        "INSERT INTO runs (id, schedule, label, slot, night, state, conversation_id, "
        "created_at) VALUES ('r1', 'world', 'World news', ?, '2026-10-09', 'running', ?, ?)",
        (iso(clock.at), cid, iso(clock.at))))
    assert (await Intercom(store).send("system:schedules", f"agent:{cid}", "Go.",
                                       kind="trigger"))["turn_id"], "its turn is queued"
    sched.current = "r1"
    sched._clock, sched._over = HeldClock(timedelta(minutes=30), clock), "Ran over 30 minutes"
    await sched._watch()
    clock.at += timedelta(minutes=50)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "running", "50 minutes paused are not work"
    router.paused = False
    await sched._watch()
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == "Ran over 30 minutes"


async def test_a_run_whose_limit_ends_while_a_request_waits_names_the_request(store, cfg):
    from celine import approvals as ap
    from celine.backends.llm import HeldClock
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))
    app = _app(store, cfg, FakeBackend(echo=True))
    sched = Scheduler(app, clock)
    cid = await conversations.for_trigger(store, "run:r1", "World news")
    await store.write(lambda c: c.execute(
        "INSERT INTO runs (id, schedule, label, slot, night, state, conversation_id, "
        "created_at) VALUES ('r1', 'world', 'World news', ?, '2026-10-09', 'running', ?, ?)",
        (iso(clock.at), cid, iso(clock.at))))
    app.approvals = SimpleNamespace(lapsed=lambda root: ap.ASK_LAPSED.format(
        title="Tink asks to open the vault.") if root == cid else None)
    sched.current = "r1"
    sched._clock, sched._over = HeldClock(timedelta(minutes=30), clock), "Ran over 30 minutes"
    clock.at += timedelta(minutes=31)
    await sched._watch()
    [row] = await _runs(store)
    assert row["state"] == "failed" and row["error"] == \
        "The time limit ran out before your answer. Tink asks to open the vault."


def test_two_overlapping_waits_move_a_run_clock_by_their_union():
    from celine.backends.llm import HeldClock, paused
    now = [0.0]
    run = HeldClock(100.0, lambda: now[0])
    with paused(None, run):                 # a turn waits from 0 to 30
        now[0] = 10.0
        with paused(None, run):             # its sub-agent from 10 to 50
            now[0] = 30.0
        assert run.left() is None, "held while one still waits"
        now[0] = 50.0
    assert run.deadline == 150.0, "50 seconds of waiting, counted once"
    assert run.left() == 100.0


async def test_a_run_waits_on_its_own_model_when_only_a_later_one_answers(
        tmp_path, monkeypatch):
    """The role's chain is [a server that is down, one that answers]: the run runs on
    the first alone, so it waits for it, in the server's words."""
    import httpx
    from celine.backends.router import Router
    from settings_fixtures import scratch
    scratch(tmp_path, monkeypatch, providers={
        "gpu": {"kind": "llama-swap", "label": "gpu-1", "base_url": "http://gpu:1/v1",
                "models": {"big": {"label": "model-x", "caps": ["chat", "tools"]}}},
        "lan": {"kind": "ollama", "label": "lan", "base_url": "http://lan:2/v1",
                "models": {"small": {"caps": ["chat", "tools"]}}}},
        roles={"chat": {"chain": ["gpu/big", "lan/small"]}})
    cfg = load()

    def reply(request):
        if request.url.host == "gpu":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"models": []})
    router = Router(cfg, None, transport=httpx.MockTransport(reply))
    await router.check_all()
    app = SimpleNamespace(cfg=cfg, llm=SimpleNamespace(router=router),
                          dispatcher=SimpleNamespace(backend_factory=None))
    sched = Scheduler(app, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)))
    assert await sched._model_why("chat") == \
        "Waiting for model-x on gpu-1. gpu-1 at gpu:1 refused the connection."


async def test_a_run_is_over_only_once_its_sub_agents_have_reported(store):
    """The agent may hand conversations to sub-agents and end its turn: the run waits for
    their reports (each wakes it) before it takes its answer."""
    from celine.intercom import send
    from celine.turns import store as turns
    run = await conversations.for_trigger(store, "run:r:1", "Self-review")
    sub = await conversations.create(store, "scout", agent_of=run, agent_name="scout")
    assert await store.read(lambda c: runs_mod.finished(c, run))
    out = await send(store, f"agent:{run}", f"agent:{sub}", "Review the groceries chat.",
                     kind="brief")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "it works"
    await turns.claim(store, "w")
    await turns.transition(store, out["turn_id"], sub, "done")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "not reported yet"
    rep = await send(store, f"agent:{sub}", f"agent:{run}", "It went fine.", kind="report")
    assert not await store.read(lambda c: runs_mod.finished(c, run)), "the report wakes the agent"
    await turns.claim(store, "w")
    await turns.transition(store, rep["turn_id"], run, "done")
    assert await store.read(lambda c: runs_mod.finished(c, run))


async def test_a_run_that_was_running_at_the_stop_runs_on_in_its_conversation(store, cfg):
    """A graceful stop ends its turn `interrupted`; the next start's scheduler picks the
    run up where it was and continues that turn: the same conversation, the same turn."""
    class Hang(FakeBackend):
        """Hangs until the restart; answers after it."""
        def __init__(self):
            super().__init__(echo=True)
            self.hang = True
            self.asked = anyio.Event()

        async def stream(self, messages, tools, body=None):
            if self.hang:
                self.asked.set()
                await anyio.sleep_forever()
            async for ev in super().stream(messages, tools, body):
                yield ev

    from celine.turns import store as turns
    cfg.schedules = {"world": _s("world", prompt="News of {{day_before}}?")}
    clock = Clock(datetime(2026, 10, 10, 2, 30, tzinfo=UTC))
    backend = Hang()
    app = _app(store, cfg, backend)
    await store.kv_set(CHECKED, iso(clock.at))
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        app.dispatcher = d
        app.intercom = d.intercom = Intercom(store, d.notify)
        await d.start(tg)
        sched = Scheduler(app, clock)
        sched._tg = tg
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: _live(store, run["id"]))
        await backend.asked.wait()                  # its turn runs
        await d.stop(grace=0.2)
        tg.cancel_scope.cancel()
    [row] = await _runs(store)
    cid = row["conversation_id"]
    assert row["state"] == "running" and cid
    assert (await store.read(lambda c: runs_mod.outcome(c, cid)))[0] == "interrupted"

    backend.hang = False                            # the next start
    await turns.sweep(store, app.registry)
    assert await store.write(sched._interrupted) == [row], "the run runs on"
    async with anyio.create_task_group() as tg:
        d = Dispatcher(store, cfg, EventBus(), lambda: backend, app.registry)
        app.dispatcher = d
        app.intercom = d.intercom = Intercom(store, d.notify)
        await d.start(tg)
        sched = Scheduler(app, clock)
        await sched.run(tg)
        assert sched.current == run["id"]
        await until(lambda: _state(store, run["id"], "done"))
        await d.stop()
        tg.cancel_scope.cancel()
    [row] = await _runs(store)
    assert row["conversation_id"] == cid, "the same conversation, no new one"
    assert await _turns(store, cid) == 1, "the same turn, continued"
    assert "News of 2026-10-09?" in row["result"]
    assert await store.read(lambda c: c.execute(
        "SELECT count(*) FROM conversations WHERE trigger_key LIKE 'run:%'").fetchone()[0]) == 1


def _calls(*calls):
    return [ToolCallDelta(index=i, id=f"c{i}", name=n, arguments=json.dumps(a))
            for i, (n, a) in enumerate(calls)] + [Done(reason="stop")]


class Session(FakeBackend):
    """The reviewer reads the day first, then asks "Question <n>."; it answers each
    line, and its final answer is two lines: The entry. The end."""

    def __init__(self):
        super().__init__()
        self.reviewer: list[tuple[str, list[str]]] = []

    async def stream(self, messages, tools, body=None):
        system = messages[0]["content"] if messages[0]["role"] == "system" else ""
        if system.startswith("You are the mentor"):
            self.reviewer.append((system, [t["function"]["name"] for t in tools]))
            lines = [m for m in messages if m["role"] == "assistant"
                     and not m.get("tool_calls")]
            out = _calls(("past_conversations__list_day", {"date": "2026-10-09"})) \
                if len(self.reviewer) == 1 else \
                [TextDelta(f"Question {len(lines) + 1}."), Done(reason="stop")]
        else:
            last = str([m for m in messages if m["role"] == "user"][-1]["content"])
            out = [TextDelta("The entry.\nThe end." if "The talk with mentor is over" in last
                             else f"Answer to {last.strip().splitlines()[-1]}"),
                   Done(reason="stop")]
        for ev in out:
            yield ev


async def test_a_reviewer_and_the_agent_alternate_up_to_the_turns_then_its_answer_is_the_note(
        store, cfg):
    cfg.schedules = {
        "review": _s("review", "0 4 * * *"),
        "reflection": _s("reflection", "0 5 * * *", "Session about {{day_before}}.",
                      label="Reflection", after=("review",), reviewer="mentor.md",
                      reviewer_prompt="You are the mentor. Review: {{result:review}}",
                      turns=3, note="diary/{{day_before}}-session.md")}
    night = "2026-10-10"
    await store.write(lambda c: c.execute(
        "INSERT INTO runs(id, schedule, label, slot, night, state, result, created_at) VALUES "
        "('r', 'review', 'Review', '2026-10-10T04:00:00.000+00:00', ?, 'done', 'A good day.', "
        "'2026-10-10T04:00:00.000+00:00')", (night,)))
    backend = Session()
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend,
                          Clock(datetime(2026, 10, 10, 5, tzinfo=UTC))) as sched:
        run = await sched.run_now("reflection")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    row = next(r for r in await _runs(store) if r["schedule"] == "reflection")
    assert row["result"] == "The entry.\nThe end."
    cid = row["conversation_id"]
    said = [((m["intercom"] or {}).get("from") or m["role"], m["content"])
            for m in (await view.snapshot(store, cid))["messages"]
            if m["role"] in ("user", "assistant") and m["content"]]
    assert said[0][0] == "system:schedules" and said[0][1].startswith(
        "Session about 2026-10-09.")
    assert [w for w, _ in said[1:]] == ["assistant"] + [
        "system:mentor", "assistant"] * 3 + ["system:schedules", "assistant"]
    assert [t for w, t in said if w == "system:mentor"] == [
        "Question 1.", "Question 2.", "Question 3."]
    first, tools = backend.reviewer[0]
    assert "Review: A good day." in first and "This is line 1 of at most 3." in first
    assert "past_conversations__list_day" in tools and "notebook__write" not in tools
    assert runs_mod._say(cfg, "last_line.md") in backend.reviewer[-1][0]
    note = cfg.agent.notebook / "diary" / "2026-10-09-session.md"
    assert note.read_text().endswith("The entry.\nThe end.")


async def test_the_api_ships_four_schedules_and_edits_previews_runs_and_deletes(
        tmp_path, monkeypatch, store):
    import tomllib

    from celine.schedules import api as schedules_api
    from settings_fixtures import client, make_app, scratch
    var = scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    app = make_app(cfg, store)
    app.include_router(schedules_api.router)
    services = app.state.services
    services.schedules = Scheduler(services)
    async with client(app) as api:
        got = (await api.get("/api/schedules")).json()
        by_name = {s["name"]: s for s in got["schedules"]}
        reflection = by_name["reflection"]
        assert (reflection["time"], reflection["after"]) == ("05:00", ["self-review"])
        assert reflection["every"] == "Daily at 05:00" and reflection["turns"] == 8
        assert reflection["next_at"] == "05:00" and reflection["next_night"] >= got["tonight"]
        assert reflection["reviewer"] == "mentor.md" and "neutral and direct" in \
            reflection["reviewer_prompt"]
        day = by_name["user-day"]
        assert (day["label"], day["title"]) == ("{{username}}'s day", f"{cfg.user}'s day"), \
            "the label as written, the title filled"
        assert "result:self-review" in got["variables"]
        assert [r["name"] for r in got["roles"]] == ["chat", "tasks", "small"], \
            "the roles a schedule may run on"
        for s in got["schedules"]:
            for text in (s["prompt"], s["reviewer_prompt"]):
                assert "—" not in text and " · " not in text

        body = {"label": "Morning", "time": "07:30", "prompt": "Plan {{date}}.",
                "after": [], "reviewer_prompt": "", "turns": 3, "note": "", "role": "chat",
                "on": True}
        r = await api.put("/api/schedules/morning", json=body)
        assert r.status_code == 200 and r.json()["cron"] == "30 7 * * *"
        saved = tomllib.loads((var / "settings" / "schedules" / "morning.toml").read_text())
        assert saved["prompt"] == "Plan {{date}}." and saved["reviewer"] == ""
        assert await store.read(lambda c: c.execute(
            "SELECT by FROM text_versions WHERE of='routine:morning:prompt'").fetchone()[0]) \
            == "user", "the prompt goes into its history"
        for bad, field in (({"time": "25:00"}, "time"), ({"after": ["nope"]}, "after"),
                           ({"note": "../x.md"}, "note"), ({"turns": 0}, "turns"),
                           ({"role": "roleplay"}, "role")):
            r = await api.put("/api/schedules/morning", json={**body, **bad})
            assert r.status_code == 400 and r.json()["error"]["detail"]["field"] == field
        r = await api.put("/api/schedules/user-day", json={**body, "label": day["label"],
                                                          "after": ["world"]})
        assert (r.json()["label"], r.json()["title"]) == (day["label"], day["title"])
        assert tomllib.loads((var / "settings" / "schedules" / "user-day.toml").read_text()
                             )["label"] == "{{username}}'s day", "the placeholder is kept"
        weekly = {k: v for k, v in body.items() if k != "time"} | {"cron": "30 9 * * 1"}
        r = await api.put("/api/schedules/morning", json=weekly)
        assert r.json()["every"] == "Mondays at 09:30", "in words, not the cron line"
        r = await api.put("/api/schedules/world", json={**body, "after": ["reflection"]})
        assert r.status_code == 400 and r.json()["error"]["message"] == \
            "Reflection already runs after Morning.", "the circle in words"

        r = await api.post("/api/schedules/preview", json={
            "night": "2026-10-10", "text": "{{day_before}} [{{result:world}}]"})
        assert r.json() == {"text": "2026-10-09 [(none)]"}

        run = (await api.post("/api/schedules/morning/run")).json()["run"]
        assert run["state"] == "waiting" and run["label"] == "Morning"
        listed = (await api.get(f"/api/runs?night={run['night']}")).json()
        assert [x["id"] for x in listed["runs"]] == [run["id"]]
        assert len(listed["nights"]) == 14
        earlier = (await api.get("/api/runs?until=2026-01-20")).json()["nights"]
        assert [earlier[0]["night"], earlier[-1]["night"]] == ["2026-01-20", "2026-01-07"]
        one = (await api.get(f"/api/runs/{run['id']}")).json()
        assert one["prompt"] == f"Plan {run['night']}."

        r = await api.delete("/api/schedules/world")
        assert r.status_code == 400 and "runs after" in r.json()["error"]["message"]
        assert (await api.delete("/api/schedules/morning")).json()["deleted"] == "morning"
        assert "morning" not in [s["name"] for s in (await api.get(
            "/api/schedules")).json()["schedules"]]
        gone = (await api.get(f"/api/runs/{run['id']}")).json()["run"]
        assert (gone["label"], gone["state"], gone["reason"]) == (
            "Morning", "skipped", runs_mod.DELETED), "deleting stops its runs, the label stays"
        r = await api.post(f"/api/runs/{run['id']}/stop")
        assert r.status_code == 400, "it has finished"
        assert (await api.post("/api/runs/nope/stop")).status_code == 404


class Writer(FakeBackend):
    """A run scripted by substring match on the newest message: `script` maps words of
    the newest message to its step, a list of events or a callable that makes it."""

    def __init__(self, script: dict):
        super().__init__()
        self.script = script

    async def stream(self, messages, tools, body=None):
        self.calls.append(messages)
        last = json.dumps(messages[-1]["content"])
        step = next(v for k, v in self.script.items() if k in last)
        if callable(step):
            step = step()
        if isinstance(step, Exception):
            raise step
        for ev in step:
            yield ev


def _write(note: str, content: str) -> list:
    return [ToolCallDelta(index=0, id="w", name="notebook__write", arguments=json.dumps(
        {"path": note, "content": content, "summary": "The review."})),
        Done(reason="tool_calls")]


NOTE = "diary/2026-10-10-review.md"     # {{date}} on _one_run's clock


async def _one_run(store, cfg, backend, clock=None) -> dict:
    """One run of a self-review with a note."""
    cfg.schedules = {"review": _s("review", "0 4 * * *", "Review the night.",
                                  label="Self-review", note="diary/{{date}}-review.md")}
    async with _scheduler(store, cfg, _app(store, cfg, backend), backend,
                          clock or Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))) as sched:
        run = await sched.run_now("review")
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    return row


async def test_a_note_the_agent_wrote_is_the_result_not_the_line_beside_the_write(store, cfg):
    review = "# Self-review\n\nWent well: the search.\nDid not: the mail."
    backend = Writer({"Review the night": [TextDelta("Writing the review now."),
                                           *_write(NOTE, review)],
                      "Saved": [TextDelta("Done."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    note = (cfg.agent.notebook / NOTE).read_text()
    assert note.endswith(review), "nothing is written over the note it wrote"
    assert "Writing the review now" not in note and "Done." not in note
    assert row["result"] == review, "the note is the result the next run reads"
    assert len(backend.calls) == 2, "the write returns its result, then the closing step ends"


async def test_a_run_page_shows_the_prompt_the_agent_got_and_its_times(store, cfg):
    from celine.schedules.api import asked, facts
    backend = Writer({"Review the night": [TextDelta("Writing the review now."),
                                           *_write(NOTE, "# Self-review")],
                      "Saved": [TextDelta("Done."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    got = await store.read(lambda c: asked(c, row["conversation_id"]))
    assert got.startswith("Review the night.") and len(got) > len("Review the night."), \
        "the prompt as sent, with what the app added"
    said = await store.read(lambda c: facts(c, row, cfg))
    assert [f["label"] for f in said] == ["Started", "Ended", "Duration", "Started by"]
    assert await store.read(lambda c: asked(c, None)) is None


async def test_a_turn_that_ends_with_another_write_leaves_the_note_unwritten(store, cfg):
    """Its lead-in beside a tool call that ends the turn without writing the note is no
    final answer: the note is not written, the run says so, the lead-in stays its result."""
    backend = Writer({"Review the night": [
        TextDelta("Merged the notes:"),
        ToolCallDelta(index=0, id="p", name="plan__set", arguments=json.dumps(
            {"steps": [{"title": "Ask", "checkpoint": "ask"}]})),
        ToolCallDelta(index=1, id="s", name="plan__step", arguments=json.dumps(
            {"step": 1, "state": "done"})),
        Done(reason="tool_calls")]})
    row = await _one_run(store, cfg, backend)
    assert not (cfg.agent.notebook / NOTE).exists()
    assert row["state"] == "done" and row["result"] == "Merged the notes:"
    assert row["error"] == (f"The note {NOTE} was not written: the run ended with a tool "
                            "call and no reply after it.")


@pytest.mark.parametrize("later, args, says", [
    ("notebook__read", {"path": NOTE}, ""),
    ("mind__set_status", {"text": "done"}, ""),
    ("mind__feel", {"emotion": "curious", "strength": 0.5, "why": "reviewed"}, ""),
    ("notebook__write", {"path": "thoughts/x.md", "content": "x", "summary": "x"},
     f"The note {NOTE} may miss what the run did after it last wrote it."),
])
async def test_a_note_the_agent_wrote_then_went_on_past_is_the_result_and_the_run_says_so(
        store, cfg, monkeypatch, later, args, says):
    """The agent writes the note, makes one more call, then answers with a correction: the
    note is the result, untouched; a call that changes something after the write leaves the
    run's quiet reason saying the note may miss it, a read or mood call leaves none."""
    from celine.skills.notebook import unstamped
    from celine.turns import store as turns
    cfg.settings.features["mind"] = True
    clock = Clock(datetime(2026, 10, 10, 4, tzinfo=UTC))
    monkeypatch.setattr(turns, "now", lambda: iso(clock.at))
    draft = "# Self-review\n\nDiagnosis: the mail."
    note = cfg.agent.notebook / NOTE

    def call_it():
        os.utime(note, (clock.at.timestamp(), clock.at.timestamp()))
        clock.at += timedelta(minutes=1)
        return [ToolCallDelta(index=0, id="r", name=later, arguments=json.dumps(args)),
                Done(reason="tool_calls")]
    steps = iter([call_it, lambda: [TextDelta("corrected diagnosis"), Done(reason="stop")]])
    backend = Writer({"Review the night": _write(NOTE, draft),
                      "Saved": lambda: next(steps)(), "Diagnosis": lambda: next(steps)(),
                      "Shown:": lambda: next(steps)(), "Noted.": lambda: next(steps)()})
    row = await _one_run(store, cfg, backend, clock)
    assert (row["state"], row["result"], row["error"]) == ("done", draft, None)
    assert row["reason"] == says
    assert unstamped(note.read_text()).strip() == draft, "its note stays as it wrote it"


async def test_a_new_note_gets_its_answer_whole(store, cfg):
    backend = Writer({"Review the night": [TextDelta("Went well: the search.\nDid not: the mail."),
                                           Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    from celine.skills.notebook import unstamped
    note = unstamped((cfg.agent.notebook / NOTE).read_text())
    assert note.strip() == "Went well: the search.\nDid not: the mail." == row["result"]
    assert len(backend.calls) == 1, "its first final answer is the result: no second ask"


async def test_a_note_the_agent_wrote_again_keeps_its_text_not_the_closing_line(store, cfg):
    """The note was there with the same text the agent writes: its write still makes it its
    own, its closing line is not appended."""
    review = "# Self-review\n\nWent well: the search."
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(review)
    backend = Writer({"Review the night": [TextDelta("Got the whole picture now."),
                                           *_write(NOTE, review)],
                      "Saved": [TextDelta("Done."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    from celine.skills.notebook import unstamped
    assert unstamped(note.read_text()) == review, "the note the agent wrote stays as it wrote it"
    assert row["result"] == review


async def test_a_note_the_agent_did_not_write_gets_its_answer_appended(store, cfg):
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Reviews\n")
    backend = Writer({"Review the night": [TextDelta("Went well: the search."),
                                           Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert note.read_text().endswith("Went well: the search.\n")
    assert row["result"] == "Went well: the search."


async def test_a_log_note_the_agent_adds_to_gives_only_what_it_added(store, cfg):
    note = cfg.agent.notebook / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Reviews\n\nThe night before.\n")
    added = "\n## Tonight\n\nWent well: the search.\n"
    backend = Writer({"Review the night": [TextDelta("Adding tonight."), *[
        ToolCallDelta(index=0, id="w", name="notebook__write", arguments=json.dumps(
            {"path": NOTE, "content": added, "mode": "append",
             "summary": "Reviews."})), Done(reason="tool_calls")]],
        "Saved": [TextDelta("Done."), Done(reason="stop")]})
    row = await _one_run(store, cfg, backend)
    assert note.read_text().endswith("The night before.\n" + added), "nothing more appended"
    assert row["result"] == added.strip(), "the result is tonight's part"


async def test_a_stop_of_a_turn_that_never_ran_still_tells_its_end(store, cfg):
    """A run is over when its conversation is quiet, looked at after every turn end: a
    queued turn a Stop ends at once tells its end too, no worker would."""
    d = Dispatcher(store, cfg, EventBus())
    heard = []

    async def listen(cid, turn):
        heard.append((cid, turn))
    d.on_end(listen)
    cid = await conversations.create(store, "Run")
    _, tid, _ = await user_says(store, cid, "go")
    assert await d.abort_conversation(cid) == tid
    assert heard == [(cid, tid)]


async def test_a_run_stopped_before_it_begins_stays_stopped_and_nothing_takes_the_app_down(
        store, cfg):
    """The scheduler's `running` write only takes a run still waiting or running: a Stop
    that landed between the run's start and that write leaves no zombie row, and a
    second running run fails instead of raising into the lifespan."""
    cfg.schedules = {"world": _s("world"), "other": _s("other")}
    app = _app(store, cfg, FakeBackend(echo=True))
    sched = Scheduler(app, Clock(datetime(2026, 10, 10, 2, tzinfo=UTC)))
    run = await sched.run_now("world")
    stale = await store.read(lambda c: dict(c.execute(
        "SELECT * FROM runs WHERE id = ?", (run["id"],)).fetchone()))
    await sched.end(run["id"], "stopped", "Stopped by Joe")
    with anyio.move_on_after(3):          # a run taken anyway waits for a turn forever
        await sched._run_as(run["id"], stale)
    [row] = await _runs(store)
    assert row["state"] == "stopped", "no running row without a task"

    other = await sched.run_now("other")
    await store.write(lambda c: c.execute(
        "UPDATE runs SET state = 'running' WHERE id = ?", (run["id"],)))
    taken = await store.read(lambda c: dict(c.execute(
        "SELECT * FROM runs WHERE id = ?", (other["id"],)).fetchone()))
    with anyio.fail_after(3):
        await sched._run_as(other["id"], taken)
    got = await store.read(lambda c: c.execute(
        "SELECT state FROM runs WHERE id = ?", (other["id"],)).fetchone()[0])
    assert got == "failed", "one running run at most, and no exception"


class HangsOnce(FakeBackend):
    """The first call waits until it is stopped; every later one answers."""

    def __init__(self):
        super().__init__(echo=True)
        self.hung = False

    async def stream(self, messages, tools, body=None):
        if not self.hung:
            self.hung = True
            await anyio.sleep_forever()
        async for ev in super().stream(messages, tools, body):
            yield ev


async def test_a_freeze_leaves_the_run_in_flight_waiting_and_the_unfreeze_runs_it_on(
        store, cfg):
    from celine.guard import freeze
    from test_bastet import OWNER
    cfg.schedules = {"world": _s("world")}
    backend = HangsOnce()
    app = _app(store, cfg, backend)
    async with _scheduler(store, cfg, app, backend,
                          Clock(datetime(2026, 10, 10, 2, tzinfo=UTC))) as sched:
        run = await sched.run_now("world")
        await sched.tick()
        await until(lambda: backend.hung)          # its turn streams
        await freeze.freeze(app, by="user", why="a test")
        await until(lambda: _state(store, run["id"], "waiting"))
        await until(lambda: _idle(sched))
        await sched.tick()
        [row] = await _runs(store)
        assert (row["state"], row["reason"]) == ("waiting", runs_mod.FROZEN), \
            "it waits, not failed, and does not start while frozen"
        await freeze.unfreeze(app, by=OWNER)
        await sched.tick()
        await until(lambda: _state(store, run["id"], "done"))
    [row] = await _runs(store)
    assert await _turns(store, row["conversation_id"]) == 1, "the cut turn went on"


async def test_routines_list_and_read_tell_a_run_in_the_app_zone(store, cfg):
    from celine.schedules.skill import Routines
    from celine.skills import ToolContext
    cfg.timezone = "Europe/Berlin"
    cfg.schedules = {"world": _s("world")}
    run_cid = await conversations.create(store, "run")
    await store.write(lambda c: c.execute(
        "INSERT INTO runs(id, schedule, label, slot, night, state, conversation_id, "
        "created_at) VALUES('r', 'world', 'World', '2026-10-30T01:00:00.000+00:00', "
        "'2026-10-30', 'waiting', ?, 'x')", (run_cid,)))
    skill = Routines(cfg)
    skill.app = SimpleNamespace(cfg=cfg)
    ctx = ToolContext(conversation_id="c", turn_id="t", tool_call_id="x", store=store,
                      config=cfg, emit=None)  # type: ignore[arg-type]
    listed = (await skill.list(ctx)).content
    assert listed.endswith(", last run Fri 30 Oct 02:00 waiting"), listed
    assert "- run:r Fri 30 Oct 02:00 waiting" in (await skill.read(ctx, "world")).content


async def test_a_run_no_model_answered_names_the_model_it_was_sent_to(store, cfg):
    from celine.attachments import label
    from celine.schedules.api import facts

    def fn(c):
        c.execute("INSERT INTO conversations(id, title, kind, model_id, created_at, "
                  "updated_at) VALUES ('cv1', 'Run', 'background', 'main/qwen', ?, ?)",
                  ("2026-10-10T04:00:00+00:00",) * 2)
        return facts(c, {"conversation_id": "cv1", "started_at": None, "finished_at": None,
                         "started_by": "clock", "state": "failed"}, cfg)
    assert await store.write(fn) == [{"label": "Model",
                                      "value": label(cfg.settings, "main/qwen")}]


async def test_a_skipped_runs_time_says_skipped(store, cfg):
    from celine.schedules.api import facts
    said = await store.read(lambda c: facts(c, {
        "conversation_id": None, "started_at": None, "finished_at": "2026-10-10T04:00:00+00:00",
        "started_by": "clock", "state": "skipped"}, cfg))
    assert [f["label"] for f in said] == ["Skipped"]


async def test_scheduler_wake_during_tick_is_not_lost(store, cfg):
    """A wake() arriving while tick() is running advances _gen so _sleep(seen) returns at
    once."""
    cfg.schedules = {"world": _s("world")}
    clock = Clock(datetime(2026, 10, 10, 1, tzinfo=UTC))
    sched = Scheduler(_app(store, cfg), clock)
    in_tick = anyio.Event()
    finish_tick = anyio.Event()
    ticks = 0
    real_tick = sched.tick

    async def hooked_tick() -> None:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            in_tick.set()
            await finish_tick.wait()
        await real_tick()

    sched.tick = hooked_tick  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(sched._loop)
        await in_tick.wait()
        sched.wake()
        finish_tick.set()
        with anyio.fail_after(1.0):
            await until(lambda: ticks >= 2)
        tg.cancel_scope.cancel()
