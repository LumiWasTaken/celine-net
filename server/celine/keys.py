"""The stack's own keys: private keys in <data>/keys, per-service verifiers in keys-public.

`ensure(data_dir)` writes what is missing: one random key per service (`<name>.key`,
mode 600, in `0700` `<data>/keys`) and per-service verifier files under
`public_dir(data_dir)` (`CELINE_KEYS_PUBLIC_DIR` when set, else `<data>/keys-public`,
with `0755` subdirectories): `shellbox/shell.hash` and `shellbox/shellbox-llm.key`,
`browser/browser.hash`, `connectors/connector-clients` (`live:<key>:owner`), and
`searxng/settings.yml` plus `searxng/limiter.toml`. Compose mounts each service's
directory read-only; the app reads the keys with `read(data_dir, name)` and shows a
box's hash with `key_hash(data_dir, name)` (Setup, for a box that runs elsewhere).
Startup runs ensure once (__main__.preflight), before the app reports healthy, which is
what the other containers wait for (docker-compose.yml); `celine keys [dir]` runs it on
its own."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

from .config import CONFIG_DIR

NAMES = ("shell", "browser", "connector", "shellbox-llm", "searxng")
SEARXNG_SETTINGS = CONFIG_DIR / "searxng" / "settings.yml"
SEARXNG_LIMITER = CONFIG_DIR / "searxng" / "limiter.toml"
_PUBLIC_SUBDIRS = ("shellbox", "browser", "connectors", "searxng")
_LEGACY_DERIVED = ("shell.hash", "browser.hash", "connector-clients", "searxng-settings.yml")
_HASH_FILES = {
    "shell": ("shellbox", "shell.hash"),
    "browser": ("browser", "browser.hash"),
}


def sha256(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def public_dir(data_dir: Path) -> Path:
    """Where per-service derived verifier files live."""
    if v := os.environ.get("CELINE_KEYS_PUBLIC_DIR"):
        return Path(os.path.expandvars(os.path.expanduser(v))).resolve()
    return Path(data_dir) / "keys-public"


def _file(data_dir: Path, name: str) -> str:
    try:
        return (Path(data_dir) / "keys" / name).read_text().strip()
    except FileNotFoundError:
        return ""


def read(data_dir: Path, name: str) -> str:
    """One key, "" when ensure() never ran on this data dir."""
    return _file(data_dir, f"{name}.key")


def values(data_dir: Path) -> list[str]:
    """Every key there is, for the redaction set (errors.set_secrets, source "keys")."""
    return [v for name in NAMES if (v := read(data_dir, name))]


def key_hash(data_dir: Path, name: str) -> str:
    """The sha256 of a key as its box checks it: what a route shows, so the user puts it
    into a box that runs elsewhere. "" when ensure() never ran."""
    sub = _HASH_FILES.get(name)
    if sub is None:
        return ""
    try:
        return (public_dir(data_dir) / sub[0] / sub[1]).read_text().strip()
    except FileNotFoundError:
        return ""


def _put(path: Path, text: str, mode: int) -> bool:
    """Write `text` when the file differs; True when it was written."""
    if path.exists() and path.read_text() == text:
        if (path.stat().st_mode & 0o777) != mode:
            path.chmod(mode)
        return False
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.chmod(mode)
    os.replace(tmp, path)
    return True


def ensure(data_dir: Path) -> list[str]:
    """Ensure private keys in <data_dir>/keys and per-service verifiers in public_dir(data_dir).
    Idempotent: existing keys stay, derived files follow the keys. Returns names written."""
    d = Path(data_dir) / "keys"
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    for old in _LEGACY_DERIVED:
        (d / old).unlink(missing_ok=True)

    written: list[str] = []
    keys: dict[str, str] = {}
    for name in NAMES:
        p = d / f"{name}.key"
        if not p.exists() or not p.read_text().strip():
            _put(p, secrets.token_hex(24) + "\n", 0o600)
            written.append(p.name)
        elif (p.stat().st_mode & 0o777) != 0o600:
            p.chmod(0o600)
        keys[name] = p.read_text().strip()

    pub = public_dir(data_dir)
    pub.mkdir(parents=True, exist_ok=True)
    pub.chmod(0o755)
    for sub in _PUBLIC_SUBDIRS:
        sd = pub / sub
        sd.mkdir(parents=True, exist_ok=True)
        sd.chmod(0o755)

    derived = {
        "shellbox/shell.hash": (sha256(keys["shell"]) + "\n", 0o644),
        "shellbox/shellbox-llm.key": (keys["shellbox-llm"] + "\n", 0o600),
        "browser/browser.hash": (sha256(keys["browser"]) + "\n", 0o644),
        "connectors/connector-clients": (f"live:{keys['connector']}:owner\n", 0o600),
        "searxng/settings.yml": (_searxng_settings(keys["searxng"]), 0o644),
        "searxng/limiter.toml": (SEARXNG_LIMITER.read_text(), 0o644),
    }
    for rel, (text, mode) in derived.items():
        if _put(pub / rel, text, mode):
            written.append(rel)
    return written


def _searxng_settings(secret: str) -> str:
    text = SEARXNG_SETTINGS.read_text()
    line = f"  secret_key: \"{secret}\"\n"
    if re.search(r"^  secret_key:", text, re.M):
        return re.sub(r"^  secret_key:.*\n", line, text, count=1, flags=re.M)
    if not re.search(r"^server:\n", text, re.M):
        raise ValueError(f"{SEARXNG_SETTINGS} has no server: block for the secret_key")
    return re.sub(r"^server:\n", "server:\n" + line, text, count=1, flags=re.M)


def env(data_dir: Path) -> dict[str, str]:
    """What config/mcp.toml's `${...}` may ask for when the environment lacks it."""
    return {
        "CONNECTOR_KEY": read(data_dir, "connector"),
        "CONNECTOR_CLIENTS_FILE": str(public_dir(data_dir) / "connectors" / "connector-clients"),
    }
