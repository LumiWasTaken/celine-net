"""Per provider kind: address normalisation, model discovery and the connection test.

Kinds: llama-swap, tabby (tabbyAPI behind the modality router: llama-swap's /running
for what is loaded), llama-server, ollama, openrouter, anthropic, openai (any
OpenAI-compatible), and comfyui (images and music: its "models" are the presets it can
run, comfyui/presets.py). A kind with a `default_url` lives at that one address.
Discovery and the test take an optional httpx transport so tests never touch a network.
"""
from __future__ import annotations

import re
import shlex
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..backends.openai import no_credits
from ..errors import answered, said

# Per kind: its label, the backend that talks to it (backends/openai.py build), whether
# it needs a key, its one address when it has one, where the router asks for its state
# (`probe`: the path under the address root, "/..." on the server root), how that answer
# lists the loaded models (`loaded`: llama-swap's /running, Ollama's /api/ps, a /models
# list; None: it does not say), and whether it has a model list that states each model's
# context and caps (`lists`; the router reads it on first answer and on Check).
KINDS: dict[str, dict[str, Any]] = {
    "llama-swap": {"label": "llama-swap", "backend": "llama-server", "key": "optional",
                   "probe": "/running", "loaded": "running", "lists": True},
    "tabby": {"label": "tabbyAPI", "backend": "llama-server", "key": "optional",
              "probe": "/running", "loaded": "running", "lists": True},
    "llama-server": {"label": "llama-server", "backend": "llama-server", "key": "optional",
                     "probe": "models", "loaded": "models", "lists": True},
    "ollama": {"label": "Ollama", "backend": "ollama", "key": "optional",
               "probe": "/api/ps", "loaded": "ps", "lists": True},
    # /models answers without a key; /key checks it
    "openrouter": {"label": "OpenRouter", "backend": "openrouter", "key": "required",
                   "default_url": "https://openrouter.ai/api/v1",
                   "probe": "key", "loaded": None, "lists": True},
    "anthropic": {"label": "Anthropic", "backend": "anthropic", "key": "required",
                  "default_url": "https://api.anthropic.com/v1",
                  "probe": "models", "loaded": None, "lists": True},
    "openai": {"label": "OpenAI-compatible", "backend": "openai", "key": "optional",
               "probe": "models", "loaded": None, "lists": True},
    "comfyui": {"label": "ComfyUI", "backend": "comfyui", "key": "optional",
                "probe": "/system_stats", "loaded": None, "lists": False},
}
# llama-swap's API (/running, /upstream/<m>/, /api/models/unload): llama-swap itself and
# the modality router in front of tabbyAPI
SWAPS = ("llama-swap", "tabby")
LLAMA = (*SWAPS, "llama-server")
CAPS = ("chat", "tools", "vision", "embeddings", "rerank", "image_generation",
        "music_generation", "transcription", "speech", "decisions")
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_BETAS = "thinking-binding-controls-2026-08-01"
EFFORTS = ("low", "medium", "high", "xhigh", "max")     # Anthropic's, weakest first


IN_DOCKER = Path("/.dockerenv").exists()


def address(raw: str, hosted: bool = False) -> str:
    """The address as typed, with a scheme and without a trailing slash or an endpoint:
    `192.168.1.20:11434/v1/chat/completions` -> `http://192.168.1.20:11434/v1`."""
    url = (raw or "").strip()
    if url and "://" not in url:
        url = ("https://" if hosted else "http://") + url
    url = url.rstrip("/")
    for tail in ("/chat/completions", "/completions", "/embeddings", "/models",
                 "/api/tags", "/api/chat", "/api/ps"):
        if url.endswith(tail):
            url = url[: -len(tail)]
            break
    return url


def normalize_url(kind: str, raw: str) -> str:
    """Forgiving input, one saved form: `192.168.1.20:11434` -> `http://192.168.1.20:11434/v1`."""
    default = KINDS.get(kind, {}).get("default_url")
    url = address(raw, bool(default))
    if not url and default:
        return default
    if kind not in ("openrouter", "comfyui") and urlsplit(url).path in ("", "/"):
        url = url + "/v1"
    return url


_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?\.?)+$|^\[?[0-9a-fA-F:]+\]?$")


def valid_url(url: str) -> bool:
    raw = url
    if any(c.isspace() for c in raw):
        return False
    try:
        u = urlsplit(raw)
        u.port                       # raises on a port that is not a number
    except ValueError:
        return False
    return u.scheme in ("http", "https") and bool(u.hostname) and bool(
        _HOST.match(u.hostname or ""))


def root_of(base_url: str) -> str:
    """http://h:p/v1 -> http://h:p (Ollama's /api and llama-swap's /running live there)."""
    u = base_url.rstrip("/")
    return re.sub(r"/(?:api/v1|v1|api)$", "", u)


def short_name(model_id: str) -> str:
    """File name for a path-like model ID (keeps .gguf); plain or org/model IDs stay."""
    if "\\" in model_id or model_id.startswith("/") or model_id.lower().endswith(".gguf") \
            or model_id.count("/") >= 2:
        tail = re.split(r"[\\/]+", model_id.rstrip("\\/"))[-1]
        if tail:
            return tail
    return model_id


# The last resort, for a model its server says nothing about: a word in its name. Wrong
# guesses are fixed in Settings, Models (the model's capabilities).
NAMED_CAPS = (("rerank", ["rerank"]), ("bge-reranker", ["rerank"]), ("jina-reranker", ["rerank"]),
              ("embed", ["embeddings"]), ("bge-", ["embeddings"]), ("e5-", ["embeddings"]),
              ("gte-", ["embeddings"]), ("minilm", ["embeddings"]), ("mxbai-", ["embeddings"]),
              ("whisper", ["transcription"]), ("stt", ["transcription"]),
              ("tts", ["speech"]), ("kokoro", ["speech"]),
              ("vision", ["chat", "tools", "vision"]), ("-vl", ["chat", "tools", "vision"]))


def guess_caps(model_id: str, name: str = "") -> list[str]:
    s = f"{model_id} {name}".lower()
    return next((list(caps) for word, caps in NAMED_CAPS if word in s), ["chat", "tools"])


# what a server states of a model: these caps follow it live (caps_of), the others
# stay as saved
STATED = ("tools", "vision")
_live: dict[tuple[str, str], list[str]] = {}    # (server, model) -> the caps it states


def stated_caps(base_url: str, caps: dict[str, list[str]]) -> bool:
    """The caps each model of one provider states ({model: caps}, the router's
    discovery), replacing what that provider said before. True when that changed
    something."""
    base_url = base_url.rstrip("/")
    old = {k[1]: v for k, v in _live.items() if k[0] == base_url}
    for model in old:
        del _live[(base_url, model)]
    _live.update({(base_url, m): list(c) for m, c in caps.items()})
    return old != caps


def server_caps(base_url: str, model: str) -> list[str] | None:
    """The caps the server states for `model`; None when it states none."""
    return _live.get((str(base_url or "").rstrip("/"), model))


def caps_of(p: dict[str, Any], name: str) -> list[str]:
    """One model's caps now: tools and vision as its server states them unless overridden
    in `caps_override`, else as saved (or guessed when it was added); the rest as saved.
    A model with a vision twin sees images as the twin does."""
    m = (p.get("models") or {}).get(name) or {}
    saved = list(m.get("caps") or [])
    over = set(m.get("caps_override") or ())
    url = str(p.get("base_url") or "")
    live = server_caps(url, name)
    if twin := m.get("vision_twin"):
        seen = server_caps(url, twin)
        sees = "vision" in (saved if seen is None or "vision" in over else seen)
        live = [c for c in live or saved if c != "vision"] + (["vision"] if sees else [])
    if live is None:
        return saved
    stated = [c for c in STATED if c not in over]
    return [c for c in saved if c not in stated] + [c for c in live if c in stated]


_outputs: dict[tuple[str, str], int] = {}   # (server, model) -> the most one answer takes


def reported_outputs(base_url: str, outputs: dict[str, int]) -> None:
    """The most one answer may take, as one provider's model list states it per model
    ({model: n}, the router's discovery), replacing what it said before."""
    base_url = base_url.rstrip("/")
    for key in [k for k in _outputs if k[0] == base_url]:
        del _outputs[key]
    _outputs.update({(base_url, m): n for m, n in outputs.items()})


def server_output(base_url: str, model: str) -> int | None:
    return _outputs.get((str(base_url or "").rstrip("/"), model))


def reset() -> None:
    """Tests."""
    _cache.clear()
    _live.clear()
    _outputs.clear()


def reported_caps(m: dict[str, Any]) -> list[str] | None:
    """The caps a /models entry states itself (llama-swap, OpenRouter, TabbyAPI): image
    input is vision, a tools parameter or function calling is tools. None when it states
    nothing."""
    arch = m.get("architecture") if isinstance(m.get("architecture"), dict) else {}
    told = m.get("capabilities") if isinstance(m.get("capabilities"), dict) else {}
    raw_params = m.get("supported_parameters")
    params = set(raw_params) if isinstance(raw_params, list) else set()
    mparams = m.get("parameters") if isinstance(m.get("parameters"), dict) else {}
    mods = m.get("modalities") if isinstance(m.get("modalities"), dict) else {}
    told_known = any(k in told for k in ("function_calling", "tools", "vision", "multimodal"))
    if not (arch or told_known or raw_params is not None
            or "use_vision" in mparams or "vision" in mods):
        return None
    # a decision model (System One, /v1/systemone): probabilities out, never text
    if "decisions" in (arch.get("output_modalities") or []):
        return ["decisions"]
    caps = ["chat"]
    explicit_no_tools = (
        (raw_params is not None and "tools" not in params)
        or told.get("function_calling") is False
        or told.get("tools") is False
    )
    if ("tools" in params or told.get("function_calling") or told.get("tools")
            or not explicit_no_tools):
        caps.append("tools")
    if ("image" in (arch.get("input_modalities") or []) or told.get("vision")
            or told.get("multimodal") or mparams.get("use_vision") or mods.get("vision")):
        caps.append("vision")
    return caps


# ---- discovery ---------------------------------------------------------------------

_cache: dict[tuple, tuple[float, list[dict]]] = {}
CACHE_SECONDS = 60.0


def _client(transport=None, timeout: float = 8.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, transport=transport)


def headers(kind: str, key: str | None) -> dict[str, str]:
    """The key as the kind's API takes it: Anthropic's own headers, else a bearer token."""
    if kind == "anthropic":
        return {"anthropic-version": ANTHROPIC_VERSION, "anthropic-beta": ANTHROPIC_BETAS,
                **({"x-api-key": key} if key else {})}
    return {"Authorization": f"Bearer {key}"} if key else {}


async def discover(kind: str, base_url: str, key: str | None = None, *,
                   refresh: bool = False, transport=None) -> list[dict[str, Any]]:
    """[{id, name, caps, guessed?, context?, output?, loaded?, price?, thinking_levels?}]
    from the provider itself (`guessed`: it states no caps, `caps` is a guess). Raises
    httpx.HTTPError / ValueError when the provider cannot be asked."""
    ck = (kind, base_url, bool(key))
    hit = _cache.get(ck)
    if hit and not refresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    url = base_url.rstrip("/")
    async with _client(transport) as c:
        if kind == "ollama":
            out = await _ollama(c, url)
        elif kind == "comfyui":
            from ..comfyui import server as comfyui
            out = await comfyui.discover(c, url, headers(kind, key))
        elif kind == "openrouter":
            out = await _openrouter(c, url, key)
        elif kind == "anthropic":
            out = await _anthropic(c, url, key)
        else:
            r = await c.get(f"{url}/models", headers=headers(kind, key))
            r.raise_for_status()
            out = []
            for m in r.json().get("data") or []:
                if not isinstance(m, dict) or not m.get("id"):
                    continue
                mid = str(m["id"])
                raw_name = str(m.get("name") or "")
                label = raw_name if raw_name and raw_name != mid else short_name(mid)
                told = reported_caps(m)
                entry: dict[str, Any] = {"id": mid, "name": label,
                                         "caps": told or guess_caps(mid, raw_name),
                                         **({} if told else {"guessed": True})}
                status = (m.get("status") or {}) if isinstance(m.get("status"), dict) else {}
                if ctx := window_of(m):
                    entry["context"] = ctx
                eff = (m.get("reasoning") or {}).get("supported_efforts") if isinstance(
                    m.get("reasoning"), dict) else None
                if eff or "reasoning" in (m.get("supported_parameters") or []):
                    entry["thinking_levels"] = [str(x) for x in (eff or ["low", "medium", "high"])
                                                if str(x) not in ("none", "off")]
                if status.get("value"):
                    entry["loaded"] = status["value"] == "loaded"
                elif isinstance(m.get("state"), str):
                    entry["loaded"] = m["state"] == "loaded"
                out.append(entry)
            if kind == "tabby" and (one := await _tabby_model(c, url, headers(kind, key))):
                for e in out:              # the model it runs, with what it runs with
                    if e["id"] == one[0]:
                        e["context"] = one[1]
            if kind in SWAPS:
                loaded = await _running(c, root_of(url))
                for e in out:
                    if loaded is not None:
                        e["loaded"] = e["id"] in loaded
                        if loaded.get(e["id"]):
                            e["context"] = loaded[e["id"]]   # what it really runs with
    out.sort(key=lambda e: e["id"].lower())
    _cache[ck] = (time.monotonic(), out)
    return out


def _docker_local_hint(url: str, head: str) -> str | None:
    if not IN_DOCKER:
        return None
    u = urlsplit(url)
    if (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = f":{u.port}" if u.port else ""
    return (f"{head} Inside Docker, localhost is this container: try "
            f"http://host.docker.internal{port} to reach the host machine.")


def window_of(m: dict[str, Any]) -> int | None:
    """The context one request gets, from a /models entry: the running numbers first
    (llama-server's `meta.n_ctx` with its command line in `status.args`, tabbyAPI's
    `cache_size`), then the context the model states (`context_length`, `max_seq_len`),
    which may be its training size. None when it states none."""
    mparams = m.get("parameters") if isinstance(m.get("parameters"), dict) else {}
    meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
    status = m.get("status") if isinstance(m.get("status"), dict) else {}
    cmd = " ".join(str(a) for a in status.get("args") or [])
    return (cmd_window(cmd, _int(meta.get("n_ctx"))) or _int(mparams.get("cache_size"))
            or _int(m.get("context_length")) or _int(mparams.get("max_seq_len")))


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


async def _tabby_model(c: httpx.AsyncClient, url: str,
                       hdrs: dict[str, str]) -> tuple[str, int] | None:
    """(id, context) of the model tabbyAPI has loaded (/v1/model): the smaller of its
    `max_seq_len` and `cache_size`. None when none is loaded or it does not say."""
    try:
        m = (await c.get(f"{url}/model", headers=hdrs)).json()
        mp = m.get("parameters") or {}
        sizes = [n for n in (_int(mp.get("max_seq_len")), _int(mp.get("cache_size"))) if n]
        return (str(m["id"]), min(sizes)) if m.get("id") and sizes else None
    except (httpx.HTTPError, ValueError, AttributeError, TypeError, KeyError):
        return None


def cmd_window(cmd: str | None, n_ctx: int | None = None) -> int | None:
    """The context one request gets from a llama-server command line (llama-swap
    `/running` shows it): `n_ctx` when the server states what it loaded with
    (llama-server's `meta.n_ctx`), else `-c/--ctx-size`. With `--parallel N` the slots
    split it, unless `--kv-unified`, where each request may use the whole of it. None
    when neither says: `--fit` sizes the context at load time and `--fit-ctx` is only
    the least it may shrink to, so a `--fit` line says nothing (the loaded server's
    /props does, backends/router.py)."""
    try:
        args = [a.strip("\"'") for a in shlex.split(cmd or "", posix=False)]
    except ValueError:
        args = (cmd or "").split()

    def val(*names: str) -> int | None:
        for i, a in enumerate(args):
            if a in names and i + 1 < len(args) and args[i + 1].isdigit():
                return int(args[i + 1])
            for name in names:
                if a.startswith(f"{name}=") and a[len(name) + 1:].isdigit():
                    return int(a[len(name) + 1:])
        return None
    n = n_ctx or val("-c", "--ctx-size")
    if not n:
        return None
    parallel = val("-np", "--parallel") or 1
    return n if "--kv-unified" in args or "-kvu" in args else n // parallel


async def _running(c: httpx.AsyncClient, root: str) -> dict[str, int | None] | None:
    """{model: cmd_window} of the models llama-swap has loaded."""
    try:
        r = await c.get(f"{root}/running", timeout=3.0)
        return {str(x.get("model")): cmd_window(x.get("cmd"))
                for x in r.json().get("running", [])
                if x.get("state") not in ("starting", "stopping")}
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


async def _ollama(c: httpx.AsyncClient, url: str) -> list[dict[str, Any]]:
    root = root_of(url)
    r = await c.get(f"{root}/api/tags")
    r.raise_for_status()
    out = []
    for m in (r.json().get("models") or [])[:200]:
        mid = str(m.get("name") or m.get("model") or "")
        if not mid:
            continue
        entry: dict[str, Any] = {"id": mid, "name": mid, "caps": guess_caps(mid),
                                 "guessed": True}
        try:
            s = (await c.post(f"{root}/api/show", json={"model": mid}, timeout=5.0)).json()
            caps = s.get("capabilities") or []
            mapped = []
            if "completion" in caps:
                mapped.append("chat")
            if "tools" in caps:
                mapped.append("tools")
            if "vision" in caps:
                mapped.append("vision")
            if "embedding" in caps:
                mapped.append("embeddings")
            if "thinking" in caps:
                entry["thinking_levels"] = ["low", "medium", "high"]
            if mapped:
                entry["caps"] = mapped
                del entry["guessed"]
            for k, v in (s.get("model_info") or {}).items():
                if k.endswith(".context_length") and isinstance(v, int):
                    entry["context"] = v
        except (httpx.HTTPError, ValueError, AttributeError):
            pass                        # no details: the name's guess stands
        out.append(entry)
    return out


def _docker_local_hint(url: str, head: str) -> str | None:
    if not IN_DOCKER:
        return None
    u = urlsplit(url)
    if (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = f":{u.port}" if u.port else ""
    return (f"{head} Inside Docker, localhost is this container: try "
            f"http://host.docker.internal{port} to reach the host machine.")


async def _openrouter(c: httpx.AsyncClient, url: str, key: str | None) -> list[dict[str, Any]]:
    r = await c.get(f"{url}/models", headers=headers("openrouter", key))
    r.raise_for_status()
    out = []
    for m in r.json().get("data") or []:
        mid = str(m.get("id") or "")
        if not mid:
            continue
        told = reported_caps(m)
        entry: dict[str, Any] = {"id": mid, "name": str(m.get("name") or mid),
                                 "caps": told or ["chat"], **({} if told else {"guessed": True})}
        if isinstance(m.get("context_length"), int):
            entry["context"] = m["context_length"]
        top = m.get("top_provider") if isinstance(m.get("top_provider"), dict) else {}
        if isinstance(top.get("max_completion_tokens"), int):
            entry["output"] = top["max_completion_tokens"]
        pr = m.get("pricing") or {}
        try:
            entry["price"] = {"in_per_m": round(float(pr.get("prompt", 0)) * 1e6, 4),
                              "out_per_m": round(float(pr.get("completion", 0)) * 1e6, 4)}
        except (TypeError, ValueError):
            pass
        eff = (m.get("reasoning") or {}).get("supported_efforts") if isinstance(
            m.get("reasoning"), dict) else None
        if "reasoning" in (m.get("supported_parameters") or []):
            entry["thinking_levels"] = [str(x) for x in (eff or ["low", "medium", "high"])
                                        if str(x) not in ("none", "off")]
        out.append(entry)
    return out


def _docker_local_hint(url: str, head: str) -> str | None:
    if not IN_DOCKER:
        return None
    u = urlsplit(url)
    if (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = f":{u.port}" if u.port else ""
    return (f"{head} Inside Docker, localhost is this container: try "
            f"http://host.docker.internal{port} to reach the host machine.")


async def _anthropic(c: httpx.AsyncClient, url: str, key: str | None) -> list[dict[str, Any]]:
    """Every page of /models (`has_more`, `after_id`). Every Claude model takes images and
    tools; its context is `max_input_tokens`, its output `max_tokens`, its thinking words
    the efforts it lists."""
    out: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        r = await c.get(f"{url}/models", headers=headers("anthropic", key),
                        params={"limit": 100, **({"after_id": after} if after else {})})
        r.raise_for_status()
        page = r.json()
        for m in page.get("data") or []:
            mid = str(m.get("id") or "")
            if not mid:
                continue
            entry: dict[str, Any] = {"id": mid, "name": str(m.get("display_name") or mid),
                                     "caps": ["chat", "tools", "vision"]}
            if isinstance(m.get("max_input_tokens"), int):
                entry["context"] = m["max_input_tokens"]
            if isinstance(m.get("max_tokens"), int):
                entry["output"] = m["max_tokens"]
            effort = (m.get("capabilities") or {}).get("effort") or {}
            levels = [w for w in EFFORTS if (effort.get(w) or {}).get("supported")]
            if levels:
                entry["thinking_levels"] = levels
            out.append(entry)
        after = page.get("last_id")
        if not page.get("has_more") or not after:
            return out


def _docker_local_hint(url: str, head: str) -> str | None:
    if not IN_DOCKER:
        return None
    u = urlsplit(url)
    if (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = f":{u.port}" if u.port else ""
    return (f"{head} Inside Docker, localhost is this container: try "
            f"http://host.docker.internal{port} to reach the host machine.")


# ---- what runs at an address ---------------------------------------------------------

async def detect(base_url: str, key: str | None = None, *,
                 transport=None) -> tuple[str | None, bool, str]:
    """(the kind of server at `base_url`, did anything answer at all, the address that
    answered), from what it answers: tabbyAPI has /v1/model (or /.well-known/serviceinfo)
    and wins over the /running of the router in front of it, llama-swap has /running,
    Ollama /api/tags, llama-server lists its models as owned by llamacpp, any other
    /models is OpenAI-compatible. ComfyUI answers /system_stats. A kind's own address
    (OpenRouter, Anthropic) is that kind. An address with no path that answers as no
    known kind is tried once more with `/v1` appended. Only reads lists; never loads a
    model."""
    kind, answered = await _detect(base_url, key, transport)
    if kind is None and urlsplit(base_url).path in ("", "/"):
        retry = base_url.rstrip("/") + "/v1"
        kind, more = await _detect(retry, key, transport)
        if kind:
            return kind, True, retry
        answered = answered or more
    return kind, answered, base_url


async def _detect(base_url: str, key: str | None, transport) -> tuple[str | None, bool]:
    host = (urlsplit(base_url).hostname or "").lower()
    for kind, k in KINDS.items():
        if k.get("default_url") and urlsplit(k["default_url"]).hostname == host:
            return kind, True
    root = root_of(base_url)
    answered = False
    async with _client(transport, timeout=5.0) as c:
        async def listed(url: str, field: str, headers: dict | None = None,
                         shape: type = list):
            nonlocal answered
            try:
                r = await c.get(url, headers=headers or {})
            except httpx.HTTPError:
                return None
            answered = True
            try:
                data = r.json() if r.status_code == 200 else None
            except ValueError:
                return None
            got = data.get(field) if isinstance(data, dict) else None
            return got if isinstance(got, shape) else None

        if await listed(f"{base_url.rstrip('/')}/model", "id", headers("openai", key),
                        str) is not None or await listed(
                f"{root}/.well-known/serviceinfo", "software", shape=dict) is not None:
            return "tabby", True
        if await listed(f"{root}/running", "running") is not None:
            return "llama-swap", True
        if await listed(f"{root}/system_stats", "devices") is not None:
            return "comfyui", True
        models = await listed(f"{base_url.rstrip('/')}/models", "data",
                              headers("openai", key))
        if models is not None and (
            any(isinstance(m, dict) and (
                m.get("owned_by") == "llamacpp"
                or (isinstance(m.get("status"), dict) and "value" in m["status"])
            ) for m in models)
            or await listed(f"{root}/props", "default_generation_settings",
                            headers("openai", key), dict) is not None
        ):
            return "llama-server", True
        if await listed(f"{root}/api/tags", "models") is not None:
            return "ollama", True
        if models is not None:
            return "openai", True
    return None, answered


# ---- connection test ---------------------------------------------------------------

async def check(kind: str, base_url: str, key: str | None, *, key_required: bool,
               transport=None) -> dict[str, Any]:
    """{ok, level: ok|needs_you, sentence?, models?, loaded?}. One plain sentence, only
    when something is wrong."""
    url = base_url
    host = urlsplit(url).netloc or url
    if key_required and not key:
        return {"ok": False, "level": "needs_you", "fix": "add_key",
                "sentence": "No API key yet."}
    try:
        models = await discover(kind, base_url, key, refresh=True, transport=transport)
    except httpx.TimeoutException:
        return {"ok": False, "level": "needs_you",
                "sentence": _docker_local_hint(url, f"{host} did not answer within 8 seconds.")
                or (f"{host} did not answer within 8 seconds. Make sure the server "
                    f"is running and the address is right.")}
    except httpx.ConnectError:
        return {"ok": False, "level": "needs_you",
                "sentence": _docker_local_hint(url, f"Nothing answered at {host}.")
                or (f"Nothing answered at {host}. Make sure the server is running "
                    f"and the address is right.")}
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        if code in (401, 403):
            return {"ok": False, "level": "needs_you",
                    "sentence": answered(host, e.response), "fix": "replace_key"}
        if no_credits(code, e.response.text):
            words = said(e.response.text, code).text
            words += "" if words.endswith((".", "!", "?")) else "."
            return {"ok": False, "level": "needs_you",
                    "sentence": f"{KINDS[kind]['label']} is out of credits: {words} Add "
                                f"credits on its website, then press Check."}
        return {"ok": False, "level": "needs_you", "sentence": answered(host, e.response)}
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "level": "needs_you",
                "sentence": f"Could not connect to {host} ({type(e).__name__}). Check the address."}
    # all is fine: no sentence, the page says nothing
    out: dict[str, Any] = {"ok": True, "level": "ok", "models": len(models)}
    loaded = [m["id"] for m in models if m.get("loaded")]
    if loaded:
        out["loaded"] = loaded
    if kind == "openrouter":
        try:
            async with _client(transport) as c:
                r = await c.get(f"{url.rstrip('/')}/key", headers=headers(kind, key))
            if r.status_code in (401, 403):
                return {"ok": False, "level": "needs_you", "fix": "replace_key",
                        "sentence": answered("OpenRouter", r)}
        except httpx.HTTPError:
            pass                        # /models answered: the key is checked next time
    return out


def _docker_local_hint(url: str, head: str) -> str | None:
    if not IN_DOCKER:
        return None
    u = urlsplit(url)
    if (u.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return None
    port = f":{u.port}" if u.port else ""
    return (f"{head} Inside Docker, localhost is this container: try "
            f"http://host.docker.internal{port} to reach the host machine.")
