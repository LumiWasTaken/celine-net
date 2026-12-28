"""Settings, Features: defaults, PUT then GET, a feature off takes its skill and its
archive with it, the config status carries the switches, bad writes are 400."""
from __future__ import annotations

import pytest

from celine import boot
from celine import reload
from celine.settings import features, files
from celine.settings.services import url as services_url
from settings_fixtures import client, make_app, scratch

pytestmark = pytest.mark.anyio


@pytest.fixture
async def api(tmp_path, monkeypatch, store):
    var = scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    app = make_app(cfg, store)
    from celine.api import skills as skills_api
    app.include_router(skills_api.router)
    from celine.api import kb as kb_api
    app.include_router(kb_api.router)
    async with client(app) as c:
        c.var, c.cfg, c.services = var, cfg, app.state.services
        yield c


def _skills(c) -> set[str]:
    return set(c.services.registry.skills)


def _fresh(api) -> None:
    """A fresh install: no features.toml yet."""
    (api.var / "settings" / "features.toml").unlink()
    reload.apply(api.services)


async def test_defaults_then_put_then_get(api):
    _fresh(api)
    r = (await api.get("/api/features")).json()
    assert r["saved"] is False and r["done"] is False and "restart" not in r
    assert {f["id"] for f in r["catalog"]} == set(r["features"])
    assert [f["id"] for f in r["catalog"]][:3] == ["shellbox", "mac", "shares"]
    # nothing that needs a service runs before Setup saved it: no connector starts at boot
    off = {i for i, on in r["features"].items() if not on}
    assert off == {"shellbox", "shares", "browser", "images", "music", "web", "discord",
                   "whatsapp", "email", "vault", "guard", "speech_input", "speech_output", "mac",
                   "vector_notebook", "mind", "wire_log"}
    assert "shell" not in _skills(api) and "discord" not in _skills(api)
    assert not features.allows_connector(api.cfg, "discord")
    assert api.cfg.settings.features == features.seed()
    put = await api.put("/api/features", json={"features": {"web": False}})
    assert put.status_code == 200 and "applied" in put.json()
    again = (await api.get("/api/features")).json()
    assert again["saved"] is True and again["features"]["web"] is False
    assert again["features"]["email"] is True, "an id left out is on"
    assert again["features"]["shares"] is False, "but shares, on only once saved on"
    assert again["features"]["guard"] is False, "and the guard"
    assert again["features"]["vector_notebook"] is False, "and the vector notebook"
    assert again["features"]["mind"] is False, "and mood and thoughts"
    assert again["features"]["wire_log"] is False, "and the interaction log"
    assert again["version"] == put.json()["version"] != r["version"]
    assert not (api.var / "settings" / "features.toml").read_text().count("email")
    assert "shell" in _skills(api)
    stale = await api.put("/api/features", json={"features": {}},
                          headers={"If-Match": f'"{r["version"]}"'})
    assert stale.status_code == 412


async def test_a_feature_off_takes_its_skill_away_until_it_is_on_again(api):
    assert "web" in _skills(api) and api.cfg.skill_enabled("web")
    await api.put("/api/features", json={"features": {"web": False}})
    assert api.cfg.skill_enabled("web") is False, "whatever skills.toml says"
    assert "web" not in _skills(api)
    names = {s["name"] for s in (await api.get("/api/skills")).json()["skills"]}
    assert "web" not in names and "notebook" in names
    status = (await api.get("/api/status")).json()
    assert status["features"]["web"] is False and status["setup"] is False
    box = next(f for f in status["catalog"] if f["id"] == "shellbox")
    assert box == {"id": "shellbox", "label": "Shellbox", "form": "",
                   "about": api.cfg.substitute(features.get("shellbox").about),
                   "off_when": features.get("shellbox").off_when,
                   "places": ["terminals"], "pages": []}
    await api.put("/api/features", json={"features": {}})
    assert "web" in _skills(api)


async def test_the_catalog_has_every_field_and_the_plain_ones_have_no_probe(api):
    catalog = (await api.get("/api/features")).json()["catalog"]
    keys = {"id", "label", "needs", "about", "off_when", "help", "places", "pages", "setup", "form", "kbs", "archive", "warn", "after",
            "state", "detail", "blocks", "group", "choice", "group_label", "tier", "step"}
    assert all(set(f) == keys for f in catalog)
    by = {f["id"]: f for f in catalog}
    assert by["documents"]["state"] == "none" and by["documents"]["detail"] == ""
    assert by["mind"]["state"] == "none" and by["mind"]["blocks"] is False
    # a plugin whose servers wait for its empty form is not set up, with what is empty
    assert (by["mac"]["state"], by["mac"]["detail"], by["mac"]["blocks"]) == (
        "unset", "The Mac is not connected yet.", False), "never a lock"
    assert by["email"]["blocks"] is True
    assert {f["id"] for f in catalog if f["warn"]} == {"shares", "vector_notebook"}
    # the onboarding's setup steps: a form, or a connection
    assert {f["id"] for f in catalog if f["step"]} == {
        "shellbox", "browser", "images", "music", "speech_input", "speech_output", "web", "discord",
        "whatsapp", "email", "vault", "guard", "messages", "routines", "mac"}


async def test_the_tiers_come_in_order_with_the_core_and_a_group_together(api, _test_skills_core):
    r = (await api.get("/api/features")).json()
    assert [t["id"] for t in r["tiers"]] == ["core", "base"], "no user module: no user tier"
    assert [t["label"] for t in r["tiers"]] == ["Core", "Built-in"]
    assert {f["tier"] for f in r["catalog"]} == {"base"}
    # the core is the chat and every core skill no feature owns; no switch, no feature id
    owned = set(features.skill_owners())
    assert {c["id"] for c in r["core"]} == {"chat"} | (_test_skills_core - owned)   # skills.CORE as shipped
    assert "skills" in {c["id"] for c in r["core"]}, "META, the guides' skill"
    assert not {c["id"] for c in r["core"]} & set(r["features"])
    assert all(c["label"] and c["about"] and "{{" not in c["about"] for c in r["core"])
    # its computer's choices sit together, the Mac right after the shellbox
    ids = [f["id"] for f in r["catalog"]]
    assert ids[:3] == ["shellbox", "mac", "shares"]
    assert r["catalog"][1]["group_label"] == r["catalog"][0]["group_label"] != ""


import httpx as _httpx
_CLIENT = _httpx.AsyncClient      # before any test patches it


def _answering(handler):
    """An httpx.AsyncClient stand-in answered by `handler` (a MockTransport); patched on
    the module under test, so the real class is kept here."""
    import httpx

    def make(**kw):
        return _CLIENT(**{**kw, "transport": httpx.MockTransport(handler)})
    return make


async def test_a_connector_probe_says_one_thing(api, monkeypatch):
    import httpx
    from celine import mcp
    refused = lambda r: httpx.Response(401, json={})  # noqa: E731
    monkeypatch.setattr(mcp.httpx, "AsyncClient", _answering(refused))
    said = await mcp.probe_discord(api.cfg, api.services)
    assert said == {"state": "missing", "detail":
                    "The Discord connector at 127.0.0.1:8768 does not accept this app's key. Give it the "
                    "same key as this app, then press Check."}

    def down(r):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(mcp.httpx, "AsyncClient", _answering(down))
    said = await mcp.probe_discord(api.cfg, api.services)
    assert said["state"] == "missing" and said["detail"] == (
        "No Discord connector answers at 127.0.0.1:8768. Add discord to COMPOSE_PROFILES in "
        ".env and run docker compose up -d.")


async def test_a_connector_that_answers_but_is_not_logged_in_is_not_connected(api, monkeypatch):
    import httpx
    from celine import mcp
    from celine.settings import features
    status = {"connection": {"state": "needs_login", "error": None}}
    monkeypatch.setattr(mcp.httpx, "AsyncClient", _answering(
        lambda r: httpx.Response(200, json=status)))
    said = await mcp.probe_discord(api.cfg, api.services)
    assert said == {"state": "missing", "blocks": False,
                    "detail": "Discord is not logged in."}
    assert features.shown(said)["blocks"] is False, "its switch stays on for the login"
    status["connection"] = {"state": "connected"}
    assert (await mcp.probe_discord(api.cfg, api.services))["state"] == "ready"


async def test_a_connector_error_answer_says_its_words(api, monkeypatch):
    import httpx
    from celine import mcp
    monkeypatch.setattr(mcp.httpx, "AsyncClient", _answering(
        lambda r: httpx.Response(500, json={"error": "journal locked"})))
    said = await mcp.probe_discord(api.cfg, api.services)
    assert said == {"state": "missing", "detail":
                    "The Discord connector at 127.0.0.1:8768 returned 500: journal locked"}


async def test_the_shellbox_probe_tries_the_default_address_and_hands_it_over(api, monkeypatch):
    import httpx
    from celine import shellbox

    def box(handler):         # the shellbox client, answered by `handler`
        monkeypatch.setattr(shellbox, "client", lambda cfg, read, transport=None: _CLIENT(
            transport=httpx.MockTransport(handler)))
    assert services_url(api.cfg, "shellbox") == ""
    box(lambda r: httpx.Response(200, json={}))
    found = await features.probe(api.cfg, api.services, "shellbox")
    assert found == {"state": "ready", "detail": "Found at http://127.0.0.1:8770.",
                     "url": "http://127.0.0.1:8770"}
    box(lambda r: httpx.Response(401 if r.url.path == "/status" else 200, json={}))
    bad = await features.probe(api.cfg, api.services, "shellbox")
    assert bad["state"] == "missing" and bad["url"] == "http://127.0.0.1:8770"

    def down(r):
        raise httpx.ConnectError("refused")
    box(down)
    none = await features.probe(api.cfg, api.services, "shellbox")
    assert none["state"] == "unset" and "url" not in none


async def test_a_shellbox_health_error_says_the_boxs_words(api, monkeypatch):
    import httpx
    from celine import shellbox
    api.cfg.settings.services["shellbox"] = {"url": "http://box:8770"}
    monkeypatch.setattr(shellbox, "client", lambda cfg, read, transport=None: _CLIENT(
        transport=httpx.MockTransport(lambda r: httpx.Response(503, text="home not mounted"))))
    got = await features.probe(api.cfg, api.services, "shellbox")
    assert got == {"state": "missing", "detail": "The shellbox at box:8770 returned 503: home not mounted",
                   "why": "The shellbox at box:8770 returned 503: home not mounted"}


async def test_the_browser_probe_reads_browserd_state(api, monkeypatch):
    import httpx
    from celine.browser import sync
    monkeypatch.setattr(sync.services_mod, "url", lambda cfg, sid: "http://box:8771")
    answers = {"state": "down", "reason": "Brave could not start"}
    monkeypatch.setattr(sync, "_client", lambda cfg, read=0: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answers))))
    said = await features.probe(api.cfg, api.services, "browser")
    assert said == {"state": "missing", "detail":
                    "The browser service answers at box:8771, but its browser is not running: "
                    "Brave could not start."}
    answers = {"state": "up", "reason": None}
    assert (await features.probe(api.cfg, api.services, "browser"))["state"] == "ready"


async def test_a_browser_box_error_answer_says_its_words(api, monkeypatch):
    import httpx
    from celine.browser import sync
    monkeypatch.setattr(sync.services_mod, "url", lambda cfg, sid: "http://box:8771")
    monkeypatch.setattr(sync, "_client", lambda cfg, read=0: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(
            502, text="<html><title>502 Bad Gateway</title></html>"))))
    said = await features.probe(api.cfg, api.services, "browser")
    assert said == {"state": "missing", "detail": "The browser at box:8771 returned 502: 502 Bad Gateway"}


async def test_the_guard_probe_names_its_two_models(api):
    by = {f["id"]: f for f in (await api.get("/api/features")).json()["catalog"]}
    assert by["guard"]["state"] == "ready"
    assert by["guard"]["detail"] == "Decision model: Small. No second look."
    r = await api.put("/api/guard/rules", json={"chain": {"provider": "main", "model": "big"}})
    assert r.status_code == 200 and r.json()["chain"]["model"] == "big"
    assert r.json()["chain"]["seconds"] == 300, "the rest of the table stays"
    assert (await api.get("/api/features/guard/probe")).json()["detail"] == \
        "Decision model: Small. Second look: Big."
    await api.put("/api/guard/rules", json={"chain": {"provider": "gone", "model": "huge"}})
    assert (await api.get("/api/features/guard/probe")).json()["detail"] == \
        "Decision model: Small. Second look: huge is not on a saved provider."
    await api.put("/api/roles/guard", json={"chain": []})
    said = (await api.get("/api/features/guard/probe")).json()
    assert said["state"] == "unset" and said["detail"].startswith("Pick a decision model")


async def test_guard_rules_merge_and_refuse_bad_values(api):
    r = (await api.get("/api/guard/rules")).json()
    assert r["saved"] is False and r["chain"]["provider"] == "" and r["patrol"]["on"] is True
    v = r["version"]
    put = await api.put("/api/guard/rules", json={"patrol": {"every_minutes": 5}},
                        headers={"If-Match": f'"{v}"'})
    assert put.status_code == 200 and put.json()["patrol"]["every_minutes"] == 5
    assert put.json()["patrol"]["turns"] == 3 and put.json()["saved"] is True
    again = await api.put("/api/guard/rules", json={"chain": {"provider": "x"}})
    assert again.json()["patrol"]["every_minutes"] == 5, "a PUT merges"
    bad = await api.put("/api/guard/rules", json={"patrol": {"every_minutes": 0}})
    assert bad.status_code == 400 and bad.json()["error"]["detail"]["field"] == "guard.patrol.every_minutes"
    assert (await api.put("/api/guard/rules", json={"laser": {}})).status_code == 400
    stale = await api.put("/api/guard/rules", json={}, headers={"If-Match": f'"{v}"'})
    assert stale.status_code == 412


def _fake(state: str, detail: str):
    async def probe(cfg, services):
        return {"state": state, "detail": detail}
    return probe


async def test_get_carries_the_probes_and_caches_them(api, monkeypatch):
    from celine.skills import shell
    monkeypatch.setattr(shell, "probe", _fake("missing", "The shellbox at box:8770 refused."))
    by = {f["id"]: f for f in (await api.get("/api/features")).json()["catalog"]}
    assert by["shellbox"] == {**by["shellbox"], "state": "missing",
                              "detail": "The shellbox at box:8770 refused."}
    assert by["email"]["state"] == "unset"
    monkeypatch.setattr(shell, "probe", _fake("ready", "The shellbox at box:8770 answers."))
    by = {f["id"]: f for f in (await api.get("/api/features")).json()["catalog"]}
    assert by["shellbox"]["state"] == "missing", "cached for 10 s"
    fresh = (await api.get("/api/features/shellbox/probe")).json()
    assert fresh == {"state": "ready", "detail": "The shellbox at box:8770 answers.",
                     "blocks": False}
    api.services.feature_probes = None
    by = {f["id"]: f for f in (await api.get("/api/features")).json()["catalog"]}
    assert by["shellbox"]["state"] == "ready"
    assert (await api.get("/api/features/laser/probe")).status_code == 404


async def test_a_slow_or_broken_probe_is_missing(api, monkeypatch):
    import anyio
    from celine.skills import web

    async def slow(cfg, services):
        await anyio.sleep_forever()

    async def broken(cfg, services):
        raise RuntimeError("boom")
    monkeypatch.setattr(features, "PROBE_SECONDS", 0.05)
    monkeypatch.setattr(web, "probe", slow)
    assert (await api.get("/api/features/web/probe")).json() == {
        "state": "missing", "detail": "Web did not answer in time.", "blocks": True}
    monkeypatch.setattr(web, "probe", broken)
    assert (await api.get("/api/features/web/probe")).json()["state"] == "missing"


async def test_done_is_sticky_and_is_the_config_status_setup(api):
    await api.put("/api/features", json={"features": {"web": False}})
    assert (await api.get("/api/status")).json()["setup"] is False
    r = await api.put("/api/features", json={"features": {}, "done": True})
    assert r.json()["done"] is True and r.json()["features"]["web"] is True
    assert (await api.get("/api/status")).json()["setup"] is True
    await api.put("/api/features", json={"features": {"web": False}})
    again = (await api.get("/api/features")).json()
    assert again["done"] is True and again["features"]["web"] is False
    bad = await api.put("/api/features", json={"features": {}, "done": "yes"})
    assert bad.status_code == 400 and bad.json()["error"]["detail"]["field"] == "done"


async def test_the_messages_probe_says_what_search_can_do(api, monkeypatch):
    from celine.kb import KBs
    from celine.kb.connectors import Connectors
    api.services.kbs = KBs(api.cfg, lambda e: None)
    api.services.connectors = Connectors(api.cfg, api.services.kbs, lambda e: None)
    for sid in ("discord", "whatsapp"):
        api.services.connectors.open(sid)
    said = await features.probe(api.cfg, api.services, "messages")
    assert said == {"state": "unset", "detail": "Connect Discord or WhatsApp first."}, "no connector answered yet"
    for c in api.services.connectors.all.values():
        c.status = {"connection": {"state": "connected"}}
    said = await features.probe(api.cfg, api.services, "messages")
    assert said["state"] == "ready" and "only by their words" not in said["detail"]
    await api.put("/api/roles/embeddings", json={"chain": []})
    await api.put("/api/roles/reranker", json={"chain": []})
    said = await features.probe(api.cfg, api.services, "messages")
    assert said["detail"].endswith(" Search finds messages only by their words. Pick an Embeddings model in "
                                 "Settings, Models to search by topic too. Pick a Reranking model in Settings, "
                                 "Models to put the best matches first.")
    assert said["detail"].startswith("Sources: ")
    files.write(api.var / "settings", "features", {"discord": False, "whatsapp": False})
    reload.apply(api.services)
    api.services.kbs = KBs(api.cfg, lambda e: None)
    api.services.connectors = Connectors(api.cfg, api.services.kbs, lambda e: None)
    assert (await features.probe(api.cfg, api.services, "messages"))["state"] == "unset"


async def test_put_provider_fills_the_empty_roles_from_caps_and_presets(tmp_path, monkeypatch,
                                                                       store):
    from settings_fixtures import PROVIDERS
    scratch(tmp_path, monkeypatch, providers={}, roles={})
    cfg = boot.load()
    async with client(make_app(cfg, store)) as c:
        assert (await c.get("/api/status")).json()["problems"] == []
        r = await c.put("/api/providers/main", json=PROVIDERS["main"])
        assert r.status_code == 200, r.text
        roles = (await c.get("/api/roles")).json()["roles"]
        assert roles["chat"]["chain"] == ["main/big"] and roles["small"]["chain"] == ["main/big"]
        assert roles["embeddings"]["chain"] == ["main/emb"]
        assert roles["reranker"]["chain"] == ["main/rr"]
        assert roles["vision"]["chain"] == ["main/eyes"]
        assert not roles.get("image_generation", {}).get("chain")
        r = await c.put("/api/providers/comfyui", json={
            "kind": "comfyui", "label": "ComfyUI", "base_url": "http://127.0.0.1:8188"})
        assert r.status_code == 200, r.text
        roles = (await c.get("/api/roles")).json()["roles"]
        from celine.comfyui import presets
        images = [f"comfyui/{p}" for p in presets.of("images")]
        assert roles["image_generation"]["chain"] == images[:6] and len(images) >= 2
        assert roles["music_generation"]["chain"] == [f"comfyui/{p}" for p in presets.of("music")]
        # a second provider with the same caps changes nothing: the roles are set
        r = await c.put("/api/providers/lan", json=PROVIDERS["lan"])
        assert (await c.get("/api/roles")).json()["roles"]["chat"]["chain"] == ["main/big"]


async def test_guard_off_means_bastet_is_off(api):
    from celine.guard import switch
    await api.put("/api/features", json={"features": {"guard": True}})
    await api.put("/api/settings", json={"general": {"guard": "on"}})
    assert switch.mode(api.cfg) == "on"
    await api.put("/api/features", json={"features": {"guard": False}})
    assert switch.mode(api.cfg) == "off" and not switch.enabled(api.cfg)


class FakeRunner:
    features = ()
    on_stop = None

    def __init__(self):
        self.log: list[str] = []
        self.running = False

    async def start(self):
        if not self.running:
            self.running = True
            self.log.append("start")

    async def stop(self):
        if self.running:
            self.running = False
            self.log.append("stop")


async def test_a_switch_or_an_address_change_starts_and_stops_what_runs(api, monkeypatch):
    from celine.core.runners import Runners

    async def unset(cfg, services, cache=True):      # no probe of the made-up addresses
        return {f.id: {"state": "unset", "detail": ""} for f in features.catalog()}
    monkeypatch.setattr(features, "probe_all", unset)
    runners = api.services.runners = Runners()
    runners["shellbox"] = box = FakeRunner()
    runners["browser"] = browser = FakeRunner()
    await api.put("/api/features", json={"features": {"shellbox": False}})
    assert box.log == [] and browser.log == ["start"]
    await api.put("/api/features", json={"features": {}})
    assert box.log == ["start"]
    r = await api.put("/api/services/shellbox", json={"url": "http://b:8770"})
    assert r.status_code == 200, r.text
    assert box.log == ["start", "stop", "start"] and browser.log == ["start"]
    await api.put("/api/services/shellbox", json={"url": "http://b:8770"})
    await api.put("/api/services/browser", json={"url": "http://c:1"})
    assert box.log == ["start", "stop", "start"] and browser.log == ["start", "stop", "start"]
    await api.put("/api/features", json={"features": {"shellbox": False}})
    assert box.log == ["start", "stop", "start", "stop"] and not box.running


async def test_a_real_runner_runs_under_its_own_scope(api):
    import anyio
    from celine.core.runners import Runner
    ran: list[str] = []

    async def follow():
        ran.append("in")
        try:
            await anyio.sleep_forever()
        finally:
            ran.append("out")
    async with anyio.create_task_group() as tg:
        r = Runner(tg, follow)
        await r.start()
        await r.start()
        await anyio.sleep(0)
        assert ran == ["in"] and r.running
        await r.stop()
        assert ran == ["in", "out"] and not r.running
        await r.start()
        await anyio.sleep(0)
        assert ran == ["in", "out", "in"]
        tg.cancel_scope.cancel()


async def test_a_runner_that_finished_its_setup_is_not_run_again_by_the_next_apply(api):
    """The vault's runner logs in and returns: a later apply (any settings save) must not
    log in again, which would lock the vault the user unlocked. A crash may start again."""
    import anyio
    from celine.core.runners import Runner, Runners
    ran: list[str] = []

    async def login():
        ran.append("login")

    async def crash():
        ran.append("crash")
        raise RuntimeError("down")
    async with anyio.create_task_group() as tg:
        runners = Runners(vault=Runner(tg, login), box=Runner(tg, crash))
        await runners.apply({})
        await anyio.wait_all_tasks_blocked()
        assert runners["vault"].running and not runners["box"].running
        await runners.apply({})
        await anyio.wait_all_tasks_blocked()
        assert ran.count("login") == 1 and ran.count("crash") == 2
        await runners.apply({"vault": False, "box": False})
        assert not runners["vault"].running
        tg.cancel_scope.cancel()


async def test_discord_off_closes_its_archive_and_its_server_and_on_opens_them(
        tmp_path, monkeypatch, store):
    import anyio
    from celine.core.runners import Runner, Runners
    from celine.kb import KBs
    from celine.kb.connectors import Connectors
    from celine.mcp import Supervisor
    var = scratch(tmp_path, monkeypatch)
    files.write(var / "settings", "features", {"discord": False})
    cfg = boot.load()
    kbs = KBs(cfg, lambda e: None)
    assert "discord" not in kbs.all and "whatsapp" in kbs.all
    app = make_app(cfg, store)
    from celine.api import kb as kb_api
    app.include_router(kb_api.router)
    services = app.state.services
    services.kbs = kbs
    connectors = services.connectors = Connectors(cfg, kbs, lambda e: None)
    sup = Supervisor(cfg, store, services.registry, kbs=kbs)
    ran: list[str] = []

    async def run_one(sid):
        ran.append(sid)
        await anyio.sleep_forever()
    monkeypatch.setattr(sup, "run_one", run_one)

    async def sources(c):
        return {k["id"] for k in (await c.get("/api/sources")).json()["kbs"]}
    async with anyio.create_task_group() as tg:
        runners = services.runners = Runners()

        async def discord():
            kbs.open("discord")
            connectors.open("discord")
            try:
                await sup.run_one("discord")
            finally:
                connectors.close("discord")
                kbs.close("discord")
        runners["discord"] = Runner(tg, discord)
        async with client(app) as c:
            assert "discord" not in await sources(c)
            await c.put("/api/features", json={"features": {}})
            assert "discord" in await sources(c) and ran == ["discord"]
            assert connectors.get("discord") is not None
            await c.put("/api/features", json={"features": {"discord": False}})
            assert "discord" not in await sources(c) and "whatsapp" in await sources(c)
            assert connectors.get("discord") is None and not runners["discord"].running
        tg.cancel_scope.cancel()
    async with anyio.create_task_group() as tg:      # start() leaves a feature's server alone
        await sup.start(tg)
        assert "discord" not in sup.skills and "whatsapp" not in sup.skills
        tg.cancel_scope.cancel()


async def test_bad_writes_are_400_with_a_field(api):
    _fresh(api)
    for body, field in (({"features": {"laser": True}}, "features.laser"),
                        ({"features": {"web": "off"}}, "features.web"),
                        ({"features": []}, "features")):
        r = await api.put("/api/features", json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", body
        assert r.json()["error"]["detail"]["field"] == field
    assert (await api.get("/api/features")).json()["saved"] is False


async def test_services_hold_the_addresses_and_show_the_key_hashes(api, monkeypatch, tmp_path):
    from celine import keys
    from celine.settings import services as services_mod
    (api.cfg.data_dir / "keys" / "shell.key").write_text("s3cret\n")
    keys.ensure(api.cfg.data_dir)
    r = (await api.get("/api/services")).json()
    assert r["saved"] is False and r["services"]["shellbox"]["url"] == ""
    assert r["services"]["searxng"]["url"] == "http://127.0.0.1:8888", "the default"
    assert set(r["keys"]) == {"shellbox", "browser"}
    assert r["keys"]["shellbox"] == {"hash": keys.sha256("s3cret")}, "the hash, never the key"
    assert "s3cret" not in (await api.get("/api/services")).text
    assert [f["key"] for f in r["fields"]["shellbox"]] == ["url"]
    put = await api.put("/api/services/shellbox", json={"url": "http://box:8770/"})
    assert put.status_code == 200, put.text
    assert put.json()["services"]["shellbox"]["url"] == "http://box:8770"
    assert services_mod.url(api.cfg, "shellbox") == "http://box:8770", "every caller reads the save"
    assert services_mod.url(api.cfg, "searxng") == "", "a service never saved has none"
    for sid, body, field in (("browser", {"url": "box"}, "services.browser.url"),
                             ("browser", {"url": "http://b:1", "key": "x"}, "key"),
                             ("browser", {}, "url")):
        bad = await api.put(f"/api/services/{sid}", json=body)
        assert bad.status_code == 400 and bad.json()["error"]["detail"]["field"] == field
    assert (await api.put("/api/services/laser", json={"url": "http://l:1"})).status_code == 404
    from celine.skills import shell
    monkeypatch.setattr(shell, "probe", _fake("missing", "The shellbox at box:8770 refused."))
    assert (await api.post("/api/services/shellbox/test")).json()["state"] == "missing"
    assert (await api.post("/api/services/laser/test")).status_code == 404


def _saved(var) -> dict:
    import tomllib
    return tomllib.loads((var / "settings" / "services.toml").read_text())


async def test_the_environment_fills_every_service_until_that_one_is_saved(
        tmp_path, monkeypatch, store):
    """The real case: a services.toml saved once froze SearXNG's address while compose's
    variable moved on. Each service is saved on its own; the variable fills the rest."""
    from celine.settings import services as services_mod
    monkeypatch.setenv("CELINE_SHELL_URL", "http://shellbox:8770/")
    monkeypatch.setenv("CELINE_SEARXNG_URL", "http://searxng:8080")
    var = scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    assert services_mod.url(cfg, "shellbox") == "http://shellbox:8770"
    assert services_mod.url(cfg, "searxng") == "http://searxng:8080"
    async with client(make_app(cfg, store)) as c:
        r = await c.get("/api/services")
        assert r.json()["services"]["searxng"]["url"] == "http://searxng:8080"
        put = await c.put("/api/services/shellbox", json={"url": "http://box:1"},
                          headers={"If-Match": r.json()["version"]})
        assert put.status_code == 200, put.text
        assert _saved(var) == {"shellbox": {"url": "http://box:1"}}, "shellbox alone"
        monkeypatch.setenv("CELINE_SEARXNG_URL", "http://10.0.0.9:8888")
        assert (await c.get("/api/services")).json()["services"]["searxng"]["url"] == \
            "http://10.0.0.9:8888", "a later change of the variable is followed"
        await c.put("/api/services/searxng", json={"url": ""})
        assert _saved(var) == {"shellbox": {"url": "http://box:1"}, "searxng": {"url": ""}}
        stale = await c.put("/api/services/browser", json={"url": "http://b:1"},
                            headers={"If-Match": r.json()["version"]})
        assert stale.status_code == 412
    cfg = boot.load()
    assert services_mod.url(cfg, "shellbox") == "http://box:1"
    assert services_mod.url(cfg, "searxng") == "", "a cleared address stays cleared"
    assert services_mod.default("searxng") == "http://127.0.0.1:8888", \
        "what a probe tries then: never the variable"


def test_the_migration_drops_the_addresses_the_variables_had_filled_once(tmp_path, monkeypatch):
    """The old save wrote every service: one that equals its variable was never typed."""
    import importlib.util
    from celine.db.migrate import MIGRATIONS_DIR
    spec = importlib.util.spec_from_file_location(
        "m0024", next(MIGRATIONS_DIR.glob("0024_*.py")))
    step = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(step)
    db = tmp_path / "celine.db"
    step.up(None, db)                                 # no services file: nothing to do
    monkeypatch.setenv("CELINE_SHELL_URL", "http://shellbox:8770")
    monkeypatch.setenv("CELINE_SEARXNG_URL", "http://10.0.0.9:8888")
    path = tmp_path / "settings" / "services.toml"
    path.parent.mkdir()
    path.write_text('[shellbox]\nurl = "http://shellbox:8770/"\n\n[browser]\n\n'
                    '[searxng]\nurl = "http://searxng:8080"\n')
    step.up(None, db)
    assert _saved(tmp_path) == {"browser": {}, "searxng": {"url": "http://searxng:8080"}}, \
        "a cleared one and one that differs stay"
    before = path.read_bytes()
    step.up(None, db)
    assert path.read_bytes() == before, "run again, it writes nothing"


async def test_the_agents_skill_saves_only_the_services_it_changes(tmp_path, monkeypatch, store):
    from celine.skills import settings as settings_skill
    monkeypatch.setenv("CELINE_SEARXNG_URL", "http://searxng:8080")
    var = scratch(tmp_path, monkeypatch)
    cfg = boot.load()
    app = make_app(cfg, store)
    services = app.state.services
    t = settings_skill.target_of(services, "services")
    field = {f["key"]: f for f in t.fields}
    assert field["searxng"]["value"] == "http://searxng:8080"
    new = t.merge({"shellbox": "http://box:1"})
    t.check(new)
    await t.save(services, new, {}, t.version)
    assert _saved(var) == {"shellbox": {"url": "http://box:1"}}, "no searxng key"
    t = settings_skill.target_of(services, "services")
    assert {f["key"]: f["default"] for f in t.fields}["shellbox"] == "", "what null leaves"
    await t.save(services, t.merge({"shellbox": None}), {}, t.version)
    assert _saved(var) == {}, "null forgets it: the variable fills it again"


async def test_the_agents_talk_is_stored_as_typed_and_placeholders_still_fill(api):
    """The page edits the text with {{username}} and {{name}} in it; it is stored exactly
    as typed (a name typed in full stays the name), and a placeholder typed by hand is
    filled when a request is built."""
    await api.put("/api/settings", json={"general": {"user_name": "Joe"}})
    r = (await api.get("/api/agent")).json()
    assert r["talk"] is None and "{{username}}" in r["talk_shipped"]
    typed = f"Talk to Joe like {api.cfg.agent.name} would, {{{{username}}}}.\n"
    put = await api.put("/api/agent", json={"talk": typed})
    assert put.status_code == 200, put.text
    assert put.json()["talk"] == typed
    assert api.cfg.agent.talk == typed
    assert api.cfg.substitute(api.cfg.agent.talk) == \
        f"Talk to Joe like {api.cfg.agent.name} would, Joe.\n"


async def test_put_answers_from_the_probes_the_page_saw(api, monkeypatch):
    """Next in the onboarding saves with a PUT: it answers with the states the GET found
    and runs no probe (a dead name's DNS wait would hold every step)."""
    await api.get("/api/features")
    assert api.services.feature_probes is not None

    async def never(*a, **k):
        raise AssertionError("the PUT probed")
    monkeypatch.setattr(features, "probe_all", never)
    r = await api.put("/api/features", json={"features": {"web": False}})
    assert r.status_code == 200 and {f["id"] for f in r.json()["catalog"]} == set(features.ids())
    assert api.services.feature_probes is None, "the next GET probes anew"


async def test_shares_start_off_and_their_switch_saves_on(api, monkeypatch):
    """Shares are off on a fresh install and for an id left out; while off its three
    share tools are not built, the shell's others are; saved on, they are back. Off
    again, a share that still runs answers 404 (tests/test_shares.py)."""
    from celine import shares
    tools = {"shell__share", "shell__unshare", "shell__list_shares"}
    _fresh(api)
    assert features.on(api.cfg, "shares") is False
    assert set(features.get("shares").tools) == tools
    await api.put("/api/features", json={"features": {}})
    assert features.on(api.cfg, "shares") is False, "an id left out stays off"
    reg = api.services.registry
    assert "shell" in reg.skills and "shell__run" in reg.tools
    assert not tools & set(reg.tools)
    shell = next(s for s in (await api.get("/api/skills")).json()["skills"] if s["name"] == "shell")
    assert not tools & {t["wire_name"] for t in shell["tools"]}
    put = await api.put("/api/features", json={"features": {"shares": True}})
    assert put.json()["features"]["shares"] is True
    assert "shares = true" in (api.var / "settings" / "features.toml").read_text()
    assert tools <= set(reg.tools)
    import celine.skills.shell as shell_mod
    box = {"state": "missing", "detail": "page words", "why": "The shellbox at box does not answer."}

    async def box_probe(cfg, services):
        return box
    monkeypatch.setattr(shell_mod, "probe", box_probe)
    down = (await api.get("/api/features/shares/probe")).json()
    assert down["state"] == "missing" and down["why"] == box["why"], \
        "a share opens only while the box answers"
    box = {"state": "ready", "detail": "The shellbox at box answers."}
    assert (await api.get("/api/features/shares/probe")).json()["state"] == "ready"
    assert down["blocks"] is False, "its switch follows the shellbox's switch, not the box"
    shares_view = next(f for f in (await api.get("/api/features")).json()["catalog"]
                       if f["id"] == "shares")
    assert shares_view["after"] == "shellbox"
    await api.put("/api/features", json={"features": {"shares": True, "shellbox": False}})
    assert features.on(api.cfg, "shares") is False, "off while the shellbox is off"
    assert tools.isdisjoint(reg.tools)
    assert f"{shares.PRIVATE_HOURS} hours" in features.get("shares").warn


async def test_the_guard_starts_off_until_the_user_switches_it_on(api):
    """A fresh install has no Bastet, a decision model picked or not: the Guard feature is
    on only once saved on (Settings, Features), and an id left out stays off."""
    from celine import guard
    _fresh(api)
    assert features.on(api.cfg, "guard") is False and guard.mode(api.cfg) == "off"
    await api.put("/api/features", json={"features": {}})
    assert features.on(api.cfg, "guard") is False, "an id left out stays off"
    put = await api.put("/api/features", json={"features": {"guard": True}})
    assert put.json()["features"]["guard"] is True
    assert guard.mode(api.cfg) == "watch"


async def test_terminals_and_browser_stay_while_their_box_or_the_mac_is_set_up(api, monkeypatch):
    """A place leaves the rail when no feature of its own is on and set up: Terminals is
    the shellbox's and the Mac's (plugins/mac/plugin.toml places)."""
    for var in ("CELINE_SHELL_URL", "CELINE_BROWSER_URL"):
        monkeypatch.delenv(var, raising=False)
    mac = {"state": "unset", "detail": "Address."}
    monkeypatch.setattr(features, "_plugin_state",
                        lambda cfg, fid: mac if fid == "mac" else {"state": "none", "detail": ""})

    async def off() -> set[str]:
        return set((await api.get("/api/status")).json()["places_off"])
    await api.put("/api/features", json={"features": {"shellbox": True, "browser": True,
                                                      "mac": True}})
    for sid in ("shellbox", "browser"):
        await api.put(f"/api/services/{sid}", json={"url": ""})
    assert {"terminals", "browser"} <= await off(), "no address, no Mac: gone"
    await api.put("/api/services/shellbox", json={"url": "http://box:8770"})
    assert "terminals" not in await off() and "browser" in await off()
    await api.put("/api/services/shellbox", json={"url": ""})
    mac["state"] = "ready"                          # the Mac reported its Address
    assert not {"terminals", "browser"} & await off(), "the Mac's shell and browser"
    await api.put("/api/features", json={"features": {"mac": False}})
    assert {"terminals", "browser"} <= await off(), "the Mac off: gone again"
