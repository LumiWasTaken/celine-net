"""Model facts come live from the servers: the context a model runs with (the running
numbers over the training size), the caps a server states over the saved ones, what is
loaded as its status says; the agent reads them in models__list, and a sub-agent's report
carries what its work took. Fake servers in the shapes the real ones answer."""
from __future__ import annotations

import types

import httpx
import pytest

from celine import boot
from celine.backends.llm import LLM
from celine.backends.router import Router
from celine.conversations import store as conversations
from celine.settings import agent_models, kinds
from celine.settings.registry import backend_config
from celine.skills import ToolContext
from celine.skills.models import Models
from celine.sub_agents.report import head, work
from celine.turns import tokens
from settings_fixtures import scratch

pytestmark = pytest.mark.anyio

# llama-server in router mode (a home server): the training size in context_length, the size it
# loaded with in meta.n_ctx and on its command line; a sleeping model is not loaded
LLAMA_SERVER = {"data": [
    {"id": "model-a", "owned_by": "llamacpp",
     "status": {"value": "sleeping", "args": ["llama-server", "--ctx-size", "32768",
                                              "--parallel", "1"]},
     "context_length": 262144, "meta": {"n_ctx": 32768, "n_ctx_train": 262144},
     "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
     "capabilities": {"vision": False, "function_calling": True, "reasoning": False},
     "supported_parameters": ["tools"]},
    {"id": "two-slots", "owned_by": "llamacpp",
     "status": {"value": "loaded", "args": ["llama-server", "--fit", "on", "-np", "2"]},
     "context_length": 131072, "meta": {"n_ctx": 16384}},
    {"id": "embed-a", "owned_by": "llamacpp", "status": {"value": "loaded"},
     "context_length": 40960, "meta": {"n_ctx": 8192}},
]}

# tabbyAPI behind a router: the list says max_seq_len while the
# model is unloaded; /v1/model and /props say what the loaded one runs with
TABBY_LIST = {"data": [
    {"id": "model-b", "owned_by": "tabbyAPI", "parameters": None,
     "meta": {"n_ctx": None, "n_ctx_train": 262144}, "context_length": 262144,
     "architecture": {"input_modalities": ["text", "image"]},
     "capabilities": {"vision": True, "function_calling": True},
     "supported_parameters": ["tools"], "status": {"value": "loaded"}},
    {"id": "Other", "owned_by": "tabbyAPI", "context_length": 131072,
     "parameters": {"max_seq_len": 131072, "cache_size": 49152}},
]}
TABBY_MODEL = {"id": "model-b", "parameters": {"max_seq_len": 65536,
                                                   "cache_size": 65536}}
PROPS = {"default_generation_settings": {"n_ctx": 65536}}


def _server(routes: dict):
    def answer(req):
        return httpx.Response(200, json=routes.get(req.url.path, {"detail": "none"}))
    return httpx.MockTransport(answer)


async def test_llama_server_states_the_size_it_runs_with_and_its_caps():
    found = {m["id"]: m for m in await kinds.discover(
        "llama-server", "http://home:8080/v1", transport=_server({"/v1/models": LLAMA_SERVER}))}
    assert found["model-a"]["context"] == 32768, "meta.n_ctx, not the training size"
    assert found["model-a"]["caps"] == ["chat", "tools"] and \
        "guessed" not in found["model-a"], "the server says: no vision"
    assert found["model-a"]["loaded"] is False, "sleeping is not loaded"
    assert found["two-slots"]["context"] == 8192, "two slots split what it loaded with"
    assert found["embed-a"]["context"] == 8192
    assert found["embed-a"]["guessed"], "it states no caps: a guess"


async def test_llama_server_with_ollama_shim_detects_as_llama_server_and_keeps_tools():
    routes = {
        "/api/tags": {"models": [{"name": "gemma-4-12b"}]},
        "/v1/models": {"data": [{"id": "gemma-4-12b", "owned_by": "llamacpp",
                                 "capabilities": {"completion": True}}]},
    }
    kind, answered, url = await kinds.detect("http://home:9931/v1", transport=_server(routes))
    assert (kind, answered, url) == ("llama-server", True, "http://home:9931/v1")
    found = await kinds.discover("llama-server", url, transport=_server(routes))
    assert found[0]["caps"] == ["chat", "tools"] and found[0].get("guessed") is True
    mm = kinds.reported_caps({"id": "gemma-4", "capabilities": {"completion": True, "multimodal": True}})
    assert mm == ["chat", "tools", "vision"]


async def test_tabby_states_the_size_its_loaded_model_runs_with():
    found = {m["id"]: m for m in await kinds.discover(
        "tabby", "http://gpu:11434/v1", transport=_server({
            "/v1/models": TABBY_LIST, "/v1/model": TABBY_MODEL,
            "/running": {"running": [{"model": "model-b", "state": "ready"}]}}))}
    assert found["model-b"]["context"] == 65536, "/v1/model over the list's max"
    assert found["model-b"]["caps"] == ["chat", "tools", "vision"]
    assert found["Other"]["context"] == 49152, "cache_size over max_seq_len"
    assert kinds.window_of({"id": "x", "context_length": 131072, "meta": {"n_ctx": None}}) \
        == 131072, "no running number: the context the list states"


PROVIDERS = {
    "home": {"kind": "llama-server", "label": "home", "base_url": "http://home:8080/v1",
             "models": {"model-a": {"caps": ["chat", "tools", "vision"]},
                        "two-slots": {"caps": ["chat"]},
                        "embed-a": {"caps": ["embeddings"]}}},
    "gpu": {"kind": "tabby", "label": "gpu", "base_url": "http://gpu:11434/v1",
            "models": {"model-b": {"caps": ["chat"]}}},
}


@pytest.fixture
def router(tmp_path, monkeypatch):
    scratch(tmp_path, monkeypatch, providers=PROVIDERS)
    cfg = boot.load()

    def answer(req):
        host, path = req.url.host, req.url.path
        if host == "home":
            return httpx.Response(200, json=LLAMA_SERVER)
        routes = {"/v1/models": TABBY_LIST, "/v1/model": TABBY_MODEL, "/running": {
            "running": [{"model": "model-b", "state": "ready"}]},
            "/upstream/model-b/props": PROPS}
        return httpx.Response(200, json=routes.get(path, {}))
    t = httpx.MockTransport(answer)
    return Router(cfg, None, transport=t, sync_transport=t)


async def _ask_all(router) -> None:
    """The startup check: each server asked once, and its model list read once it
    answers."""
    import asyncio
    router.bind(asyncio.get_running_loop())
    await router.check_all()
    for task in list(router._discovering.values()):
        await task


async def test_the_servers_caps_count_over_the_saved_ones(router):
    s = router.s
    assert backend_config(s, "home/model-a").raw["images"], "nothing stated yet: saved"
    await _ask_all(router)
    assert kinds.server_caps("http://home:8080/v1", "model-a") == ["chat", "tools"]
    assert not backend_config(s, "home/model-a").raw["images"], "the server: no vision"
    assert backend_config(s, "gpu/model-b").raw["images"], "the server: vision"
    assert backend_config(s, "gpu/model-b").raw["tools"]
    assert kinds.server_caps("http://home:8080/v1", "embed-a") is None
    assert kinds.caps_of(s.providers["home"], "embed-a") == ["embeddings"], \
        "it states nothing: saved"
    assert agent_models.allowed(s) == ["home/model-a", "home/two-slots", "gpu/model-b"]
    ordered = router._ordered("vision", ["home/model-a", "gpu/model-b"])
    assert ordered.refs == ["gpu/model-b"]
    assert ordered.skipped == [("home/model-a", "model-a cannot do Photo descriptions: "
                                                   "it has no 'vision' capability.")]


async def test_a_vision_twin_sees_as_its_server_says(router):
    p = {"base_url": "http://home:8080/v1", "models": {
        "text": {"caps": ["chat", "tools", "vision"], "vision_twin": "text-vision"}}}
    kinds.stated_caps("http://home:8080/v1", {"text": ["chat", "tools"],
                                              "text-vision": ["chat", "vision"]})
    assert kinds.caps_of(p, "text") == ["chat", "tools", "vision"]
    kinds.stated_caps("http://home:8080/v1", {"text": ["chat", "tools"],
                                              "text-vision": ["chat"]})
    assert kinds.caps_of(p, "text") == ["chat", "tools"]
    kinds.stated_caps("http://home:8080/v1", {"text": ["chat", "tools"]})
    assert kinds.caps_of(p, "text") == ["chat", "tools", "vision"], \
        "the twin's server states nothing: the saved vision"


async def test_loaded_is_what_the_status_says_and_windows_are_the_running_ones(router):
    await _ask_all(router)
    assert router.provider_state("home").loaded == {"two-slots", "embed-a"}, \
        "a sleeping model is not loaded"
    assert {m["ref"]: m["loaded"] for m in router.loaded_view()["models"]} == {
        "home/model-a": False, "home/two-slots": True, "home/embed-a": True,
        "gpu/model-b": True}
    assert tokens.server_window("http://home:8080/v1", "model-a") == 32768
    assert tokens.server_window("http://gpu:11434/v1", "model-b") == 65536


async def test_the_agents_model_list_says_window_caps_host_and_loaded(router, tmp_path):
    await _ask_all(router)
    cfg = router.cfg
    llm = LLM(cfg, router=router)
    skill = Models(cfg)
    skill.app = types.SimpleNamespace(llm=llm)
    ctx = ToolContext(conversation_id="c", turn_id="t", tool_call_id="x", store=None,
                      config=None, emit=None)  # type: ignore[arg-type]
    lines = (await skill.list(ctx)).content.splitlines()
    assert lines[0] == ("home/model-a: model-a on home. Its context window is 32,768 "
                        "tokens. It does not see images. It calls tools. Its server "
                        "answers. It is not loaded.")
    assert lines[2] == ("gpu/model-b: model-b on gpu. Its context window is 65,536 "
                        "tokens. It sees images. It calls tools. Its server answers. It is "
                        "loaded.")


async def test_a_report_carries_the_models_tokens_and_seconds(store):
    parent = await conversations.create(store)
    sub = await conversations.create(store, "s", agent_of=parent, agent_name="s")

    def rows(c):
        for tid, start, end in (("t0", "2026-10-29T10:00:00.000+00:00",
                                 "2026-10-29T10:00:30.000+00:00"),
                                ("t1", "2026-10-29T11:00:00.000+00:00",
                                 "2026-10-29T11:00:40.000+00:00"),
                                ("t2", "2026-10-29T11:01:00.000+00:00",
                                 "2026-10-29T11:01:02.500+00:00")):
            c.execute("INSERT INTO turns(id, conversation_id, state, created_at, finished_at) "
                      "VALUES(?,?,'done',?,?)", (tid, sub, start, end))
        for mid, tid, ref, p, o, at in (
                ("m0", "t0", "home/a", 999, 9, "2026-10-29T10:00:10.000+00:00"),
                ("m1", "t1", "gpu/b", 1000, 100, "2026-10-29T11:00:10.000+00:00"),
                ("m2", "t2", "home/a", 2345, 600, "2026-10-29T11:01:01.000+00:00")):
            c.execute("INSERT INTO requests(message_id, step, turn_id, provider, model, "
                      "body, prompt_tokens, completion_tokens, created_at) "
                      "VALUES(?,0,?,?,?,x'',?,?,?)", (mid, tid, ref, ref, p, o, at))
        # its last report came between t0 and t1: t0 is in that one
        c.execute("INSERT INTO intercom(created_at, from_addr, to_addr, kind) "
                  "VALUES('2026-10-29T10:30:00.000+00:00', ?, ?, 'report')",
                  (f"agent:{sub}", f"agent:{parent}"))
    await store.write(rows)
    w = await store.read(lambda c: work(c, sub))
    assert w == {"models": ["gpu/b", "home/a"], "prompt_tokens": 3345,
                 "completion_tokens": 700, "seconds": 42, "files": []}
    assert head("s", "done", w) == "[s, done, on gpu/b, home/a: 3,345 tokens in, 700 out, 42 s]"
    assert head("s", "failed", {**w, "models": [], "files": ["a.md"]}) == \
        "[s, failed; changed a.md]"
    whole = await store.read(lambda c: work(c, sub, whole=True))
    assert (whole["prompt_tokens"], whole["seconds"]) == (4344, 72), "ever, for the tree"


async def test_what_a_server_says_never_makes_the_settings_invalid(tmp_path, monkeypatch):
    """A role saved while its model could see, after the server says it cannot: the
    settings still load, and every save goes through (the first login stores the address;
    a change of that role saves). The router skips the model with the reason."""
    from celine.settings import write
    scratch(tmp_path, monkeypatch, providers=PROVIDERS,
            roles={"vision": {"chain": ["home/model-a"]}})
    monkeypatch.setattr(kinds, "_live", {})
    kinds.stated_caps("http://home:8080/v1", {"model-a": ["chat", "tools"]})
    cfg = boot.load()
    assert not [p for p in cfg.problems if p.fatal]
    assert write.save(cfg, {"address": {"origin": "https://celine.example.net"}}) == ["address"]
    assert write.save(cfg, {"roles": {"vision": {"chain": ["home/model-a"]},
                                      "small": {"chain": ["home/two-slots"]}}}) == ["roles"]


async def test_caps_override_and_gguf_display_names_and_embedding_guesses():
    from celine.settings import views
    from celine.settings.registry import Settings, validate_model

    win_id = r"C:\_genAI\textGen\GGUFs\Gemma4-12B\gemma-4-12b-it-Q6_K.gguf"
    assert kinds.short_name(win_id) == "gemma-4-12b-it-Q6_K.gguf"
    assert kinds.short_name("/models/qwen.gguf") == "qwen.gguf"
    assert kinds.short_name("Qwen/Qwen3-14B") == "Qwen/Qwen3-14B"
    assert kinds.short_name("my-model-27b") == "my-model-27b"

    found = await kinds.discover(
        "openai", "http://home:9931/v1", refresh=True,
        transport=_server({"/v1/models": {"data": [{"id": win_id}]}}))
    assert found[0]["id"] == win_id and found[0]["name"] == "gemma-4-12b-it-Q6_K.gguf"

    for emb in ("BAAI/bge-m3", "intfloat/e5-large-v2", "Alibaba-NLP/gte-large",
                "sentence-transformers/all-MiniLM-L6-v2", "mxbai-embed-large"):
        assert kinds.guess_caps(emb) == ["embeddings"], emb
    assert kinds.guess_caps("BAAI/bge-reranker-v2-m3") == ["rerank"]

    assert kinds.cmd_window(r'"C:\llama\llama-server.exe" -m "C:\My Models\m.gguf" --ctx-size=32768 --parallel=2') == 16384

    kinds.stated_caps("http://home:8080/v1", {"m1": ["chat"], "m2": ["chat", "tools", "vision"]})
    p = {"kind": "openai", "base_url": "http://home:8080/v1", "models": {
        "m1": validate_model("openai", "m1", {"caps": ["chat", "tools"], "caps_override": ["tools"]}, "m", "http://home:8080/v1"),
        "m2": validate_model("openai", "m2", {"caps": ["chat"], "caps_override": ["tools", "vision"]}, "m", "http://home:8080/v1"),
    }}
    assert kinds.caps_of(p, "m1") == ["chat", "tools"]
    assert kinds.caps_of(p, "m2") == ["chat"]
    s = Settings(providers={"home": p})
    assert views.merge_discovered(s, "home", [{"id": "m2", "caps": ["chat", "tools", "vision"]}]) is None
