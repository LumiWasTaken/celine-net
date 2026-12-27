"""What the Settings pages show: one view per section, built from the loaded settings
and the app's services. The routes (api/settings.py) only call these and answer."""
from __future__ import annotations

import copy
import logging
from typing import Any

from . import features as features_mod, agent_models, kinds, mail as mail_mod
from . import secrets as secrets_mod
from . import services as services_mod, tools_meta, vault as vault_mod
from .files import version
from .registry import ROLES, key_state

log = logging.getLogger("celine.settings")


def model_router(services):
    """The router the app's models go through (a test's app may have no llm)."""
    from ..backends.router import app_router
    return services.llm.router if services.llm is not None else app_router(services.cfg)


# ---- providers -----------------------------------------------------------------------

def used_by(s, pid: str, model: str | None = None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for role, r in s.roles.items():
        for ref in r.get("chain") or []:
            p, _, m = ref.partition("/")
            if p == pid and (model is None or m == model):
                out.setdefault(m, []).append(role)
    return out


def _task_labels(roles) -> list[str]:
    """The task names the Models page shows, in its order."""
    return [spec["label"] for r, spec in ROLES.items() if r in roles]


def provider(s, pid: str, router) -> dict[str, Any]:
    from .thinking import levels
    p = s.providers[pid]
    used = used_by(s, pid)
    missing = s.key_missing(pid)
    st = router.provider_state(pid).public()
    models = []
    for name, m in (p.get("models") or {}).items():
        ref = f"{pid}/{name}"
        ms = router.model_state(ref)
        models.append({"name": name, "ref": ref, **m,
                       # the context the server says it runs with: turns budget with
                       # it over `context` (turns/tokens.py); null when no server says
                       "server_context": router.server_context(pid, name, m.get("context")),
                       # the caps the server states (its tools and vision count over
                       # `caps`, settings/kinds.py caps_of); null when it states none
                       "server_caps": kinds.server_caps(p["base_url"], name),
                       "caps_now": kinds.caps_of(p, name),
                       "thinking_offered": levels(p, m),
                       "used_by": _task_labels(used.get(name, [])),
                       # a provider without its key offers nothing to choose from
                       "offered": not missing,
                       "state": ms.public() if ms is not None else {"state": "ok"},
                       # the one sentence why it does not answer now (router.problem)
                       "problem": router.problem(None, ref)})
    return {"id": pid, "provider": p, "version": version(p),
            # the Cloud switch as it stands: its own, else what its address says
            "cloud": agent_models.provider_cloud(p),
            "key": key_state(pid, p, s.secrets_root),
            "state": {**st, "key_missing": missing},
            "models": models,
            "used_by": _task_labels({r for rs in used.values() for r in rs})}


def kinds_view() -> list[dict[str, Any]]:
    from .registry import OPTIONS, option_view
    return [{"kind": k, "label": v["label"], "key": v["key"],
             "default_url": v.get("default_url"),
             "options": [option_view(o, t, d, c) for o, (t, d, c) in OPTIONS[k].items()]}
            for k, v in kinds.KINDS.items()]


# the roles an empty one of fills itself from a new provider's models: the first model
# with the role's caps, every preset for the ComfyUI roles. Settings shows it, change it there.
# A cloud model provider fills none: the user picks its models in the role's list. ComfyUI
# (Images & Music, no Cloud switch) fills its preset roles wherever it runs.
AUTO_ROLES = ("chat", "tasks", "writer", "small", "embeddings", "reranker",
              "vision", "screen", "image_generation", "music_generation",
              "transcription", "speech")
_ALL = ("image_generation", "music_generation")


def fill_roles(s, pid: str, provider: dict[str, Any]) -> dict[str, Any] | None:
    """The roles with the empty ones filled from `provider`'s models, or None when no
    role changes or it is a cloud model provider (agent_models.provider_cloud)."""
    if provider.get("kind") != "comfyui" and agent_models.provider_cloud(provider):
        return None
    roles = copy.deepcopy(s.roles)
    changed = False
    for role in AUTO_ROLES:
        if s.chain(role):
            continue
        need = set(ROLES[role]["caps"])
        fits = [f"{pid}/{n}" for n, m in (provider.get("models") or {}).items()
                if need <= set(m.get("caps") or [])]
        if fits:
            roles[role] = {**roles.get(role, {}), "chain": fits[:6] if role in _ALL else fits[:1]}
            changed = True
    return roles if changed else None


def merge_discovered(s, pid: str, found: list[dict]) -> dict[str, Any] | None:
    """The providers with `pid`'s saved models picking up the capabilities, context and
    thinking levels its server now reports, user edits kept; None when nothing changes."""
    by_id = {m["id"]: m for m in found if isinstance(m, dict) and m.get("id")}
    p = s.providers.get(pid)
    if not by_id or not p or not p.get("models"):
        return None
    providers = copy.deepcopy(s.providers)
    changed = False
    for mid, stored in providers[pid]["models"].items():
        d = by_id.get(mid)
        if not d:
            continue
        over = set(stored.get("caps_override") or ())
        from_server = [c for c in (d.get("caps") or []) if c not in over]
        caps = list(dict.fromkeys([*(stored.get("caps") or []), *from_server]))
        if caps and caps != stored.get("caps"):
            stored["caps"] = caps
            changed = True
        if not stored.get("context") and isinstance(d.get("context"), int):
            stored["context"] = d["context"]
            changed = True
        if not stored.get("thinking_levels") and d.get("thinking_levels"):
            stored["thinking_levels"] = list(d["thinking_levels"])
            changed = True
    return providers if changed else None


# ---- roles ---------------------------------------------------------------------------

GONE = "This model is no longer on its provider. Pick another one."


def roles(s, router=None) -> dict[str, Any]:
    """Every role's list; each model's `problem`: that its provider no longer has it, else
    the router's one sentence for it in this role (backends/router.py problem: a
    capability it lacks, its provider's state, its last failed answer)."""
    out = {}
    for role, spec in ROLES.items():
        r = s.roles.get(role) or {"chain": []}
        chain = []
        for ref in r.get("chain") or []:
            m = s.model(ref)
            pid = s.split(ref)[0]
            chain.append({"ref": ref, "label": (m or {}).get("label", ref),
                          "provider": pid,
                          "provider_label": (s.providers.get(pid) or {}).get("label", pid),
                          "key_missing": s.key_missing(pid),
                          "problem": GONE if m is None else
                          router.problem(role, ref) if router is not None else None})
        out[role] = {"label": spec["label"], "help": spec["help"],
                     "needs": spec["caps"], "chain": r.get("chain") or [],
                     "models": chain, "version": version(s.roles.get(role))}
    return out


# ---- tools ---------------------------------------------------------------------------

def place_labels(cfg) -> dict[str, str]:
    """Where a turn runs (skills/places.py), in the words the Tools page uses."""
    return {k: cfg.substitute(v) for k, v in tools_meta.PLACE_LABELS.items()}


def tools(services, probes: dict) -> dict[str, Any]:
    """Settings, Tools: every skill with its state (`probes`: features.probe_all), its
    tools and their defaults."""
    from ..skills.catalog import state_of
    from ..skills.gating import default_enabled
    from ..skills.places import PLACE_NAMES, offered
    cfg = services.cfg
    s = cfg.settings
    reg = services.registry
    mcp_skills = getattr(services.mcp, "skills", None) or {}
    skills = []
    if reg is not None:
        for name, skill in reg.skills.items():
            specs = [t for t in reg.tools.values() if t.skill == name]
            meta = tools_meta.skill_meta(name, getattr(skill, "description", ""),
                                         cfg.substitute)
            rows = []
            for t in specs:
                tm = tools_meta.tool_meta(t.wire_name, t.name, t.description, cfg.substitute)
                on = default_enabled(t, cfg)
                rows.append({"wire_name": t.wire_name, "name": t.name, **tm,
                             "mutating": t.mutating, "default": "on" if on else "off",
                             "set_in_settings": t.wire_name in s.tools,
                             "approval": t.wire_name in s.approval})
            rows.sort(key=lambda x: x["label"].lower())
            states = {x["default"] for x in rows}
            skills.append({"name": name, **meta,
                           "source": "mcp" if name in mcp_skills else "built-in",
                           **state_of(services, name, skill, probes),
                           "default": states.pop() if len(states) == 1 else "mixed",
                           "set_in_settings": name in s.tools,
                           "places": [p for p in PLACE_NAMES if offered(name, p)],
                           "tools": rows})
    skills.sort(key=lambda x: (x["source"] != "built-in", x["label"].lower()))
    labels = place_labels(cfg)
    return {"skills": skills, "places": [{"name": p, "label": labels[p]} for p in PLACE_NAMES],
            "defaults": dict(s.tools), "version": version(s.tools),
            "saved": bool(s.saved.get("tools"))}


# ---- features and services -----------------------------------------------------------

async def features(services, probes: dict | None = None) -> dict[str, Any]:
    """`probes`: the states to show (a PUT answers with the ones the page saw: no probe,
    with its DNS wait, on a save); None asks probe_all (cached 10 s)."""
    s = services.cfg.settings
    if probes is None:
        probes = await features_mod.probe_all(services.cfg, services)
    cfg = services.cfg
    catalog = features_mod.catalog()
    return {"features": features_mod.effective(s.features),
            "catalog": [{**features_mod.view(f, cfg.substitute),
                         **{k: v for k, v in features_mod.shown(probes[f.id]).items()
                            if k != "why"},
                         "group_label": cfg.substitute(features_mod.GROUPS.get(f.group, ""))}
                        for f in catalog],
            # the tiers in order, each with a row; the core's rows have no switch
            "tiers": [{"id": t, "label": label} for t, label in features_mod.TIERS.items()
                      if t == "core" or any(f.tier == t for f in catalog)],
            "core": [{"id": i, "label": label, "about": cfg.substitute(about)}
                     for i, label, about in features_mod.CORE],
            "saved": bool(s.saved.get("features")), "done": features_mod.done(s.features),
            "version": version(s.features)}


async def apply_runners(services, changed: set[str] = frozenset()) -> None:
    """What runs for a feature starts or stops at once (core/runners.py)."""
    if services.runners is not None:         # a test's app has none
        await services.runners.apply(features_mod.effective(services.cfg.settings.features),
                                     changed)
    services.feature_probes = None


def services_view(services) -> dict[str, Any]:
    """The addresses of the shellbox, the browser and SearXNG, each with where it comes
    from (services.view), and the hash of each box's key (celine/keys.py): what goes into
    a box's key.hash file."""
    from .. import keys
    s = services.cfg.settings
    return {"fields": services_mod.FIELDS,
            "services": {sid: services_mod.view(s.services, sid) for sid in services_mod.IDS},
            "keys": {sid: {"hash": keys.key_hash(services.cfg.data_dir, name)}
                     for sid, name in services_mod.KEYS.items()},
            "version": version(s.services), "saved": bool(s.saved.get("services"))}


# ---- email, vault -------------------------------------------------

def email(cfg) -> dict[str, Any]:
    s = cfg.settings
    root = secrets_mod.secrets_dir(cfg.data_dir)
    st = secrets_mod.state(root, mail_mod.SECRET)
    return {"fields": mail_mod.FIELDS,
            "email": {f["key"]: mail_mod.value(s.email, f["key"]) for f in mail_mod.FIELDS},
            "password": {"state": st["state"], "set_at": st["set_at"]},
            "version": version(s.email), "saved": bool(s.saved.get("email"))}


def vault(services) -> dict[str, Any]:
    s = services.cfg.settings
    root = secrets_mod.secrets_dir(services.cfg.data_dir)
    v = services.vault
    fill = services.cfg.substitute
    return {"fields": [{**f, "help": fill(f["help"])} for f in vault_mod.FIELDS],
            "vault": {f["key"]: vault_mod.value(s.vault, f["key"]) for f in vault_mod.FIELDS},
            "client_secret": secrets_mod.state(root, vault_mod.CLIENT_SECRET),
            "unlocked": v.session is not None,
            "asks": services.approvals.view("vault") if services.approvals is not None else [],
            "status": v.status,
            "version": version(s.vault), "saved": bool(s.saved.get("vault"))}
