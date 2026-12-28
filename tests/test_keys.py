"""The stack's own keys (server/celine/keys.py): private keys in <data>/keys, derived
per-service verifiers in keys-public/."""
from __future__ import annotations

import hashlib
import stat

from celine import keys
from celine.boot import load


def _mode(p) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_generation_is_idempotent_and_splits_private_keys_from_public_verifiers(tmp_path):
    d = tmp_path / "data"
    # pre-migration derived files in <data>/keys are removed on ensure()
    (d / "keys").mkdir(parents=True)
    for stale in ("shell.hash", "browser.hash", "connector-clients", "searxng-settings.yml"):
        (d / "keys" / stale).write_text("legacy\n")

    made = keys.ensure(d)
    expected_derived = {
        "shellbox/shell.hash",
        "shellbox/shellbox-llm.key",
        "browser/browser.hash",
        "connectors/connector-clients",
        "searxng/settings.yml",
        "searxng/limiter.toml",
    }
    assert set(made) == {f"{n}.key" for n in keys.NAMES} | expected_derived

    priv = {p.name: p.read_text() for p in (d / "keys").iterdir()}
    assert set(priv) == {f"{n}.key" for n in keys.NAMES}
    assert _mode(d / "keys") == 0o700
    assert all(_mode(d / "keys" / f"{n}.key") == 0o600 for n in keys.NAMES)

    pub = d / "keys-public"
    assert _mode(pub) == 0o755
    assert {p.name for p in pub.iterdir()} == {"shellbox", "browser", "connectors", "searxng"}
    assert all(_mode(pub / s) == 0o755 for s in ("shellbox", "browser", "connectors", "searxng"))

    pub_files = {
        p.relative_to(pub).as_posix(): p.read_text()
        for p in pub.rglob("*") if p.is_file()
    }
    assert set(pub_files) == expected_derived
    assert keys.ensure(d) == []
    assert {p.name: p.read_text() for p in (d / "keys").iterdir()} == priv

    shell = keys.read(d, "shell")
    assert len(shell) == 48 and shell == priv["shell.key"].strip()
    assert pub_files["shellbox/shell.hash"].strip() == hashlib.sha256(shell.encode()).hexdigest()
    assert pub_files["shellbox/shellbox-llm.key"] == f"{keys.read(d, 'shellbox-llm')}\n"
    assert pub_files["browser/browser.hash"].strip() == keys.sha256(keys.read(d, "browser"))
    assert keys.key_hash(d, "shell") == keys.sha256(shell)
    assert keys.key_hash(d, "browser") == keys.sha256(keys.read(d, "browser"))
    assert pub_files["connectors/connector-clients"] == f"live:{keys.read(d, 'connector')}:owner\n"
    assert f'  secret_key: "{keys.read(d, "searxng")}"\n' in pub_files["searxng/settings.yml"]
    assert "use_default_settings: true" in pub_files["searxng/settings.yml"]
    assert pub_files["searxng/limiter.toml"] == keys.SEARXNG_LIMITER.read_text()

    assert _mode(pub / "shellbox" / "shell.hash") == 0o644
    assert _mode(pub / "shellbox" / "shellbox-llm.key") == 0o600
    assert _mode(pub / "browser" / "browser.hash") == 0o644
    assert _mode(pub / "connectors" / "connector-clients") == 0o600
    assert _mode(pub / "searxng" / "settings.yml") == 0o644
    assert _mode(pub / "searxng" / "limiter.toml") == 0o644

    # a replaced key: its derived verifier follows, the others stay
    (d / "keys" / "shell.key").write_text("k" * 24 + "\n")
    assert keys.ensure(d) == ["shellbox/shell.hash"]
    assert (pub / "shellbox" / "shell.hash").read_text().strip() == keys.sha256("k" * 24)
    assert keys.key_hash(d, "shell") == keys.sha256("k" * 24)
    assert keys.read(d, "browser") == priv["browser.key"].strip()


def test_public_dir_respects_environment_override(tmp_path, monkeypatch):
    d = tmp_path / "app"
    override = tmp_path / "keys-public-ext"
    monkeypatch.setenv("CELINE_KEYS_PUBLIC_DIR", str(override))
    assert keys.public_dir(d) == override.resolve()
    keys.ensure(d)
    assert not (d / "keys-public").exists()
    assert _mode(override) == 0o755
    assert _mode(override / "searxng") == 0o755
    assert keys.key_hash(d, "shell") == keys.sha256(keys.read(d, "shell"))
    assert keys.env(d)["CONNECTOR_CLIENTS_FILE"] == str(
        override.resolve() / "connectors" / "connector-clients"
    )


def test_the_readers_find_the_key(tmp_path, stack_key, monkeypatch):
    """Startup makes the keys in the data dir; the connector header, the shellbox and
    browser clients and the model proxy read them from there."""
    from celine import shellbox
    from celine.api import llm_proxy
    from celine.browser import sync as browser_sync
    monkeypatch.delenv("CONNECTOR_KEY", raising=False)
    stack_key("shell", "s" * 24)
    stack_key("browser", "b" * 24)
    stack_key("shellbox-llm", "l" * 24)
    cfg = load()
    connector = (tmp_path / "var" / "keys" / "connector.key").read_text().strip()
    assert cfg.mcp["discord"].headers["Authorization"] == f"Bearer {connector}"
    assert cfg.mcp["whatsapp"].args[-1] == str(
        tmp_path / "var" / "keys-public" / "connectors" / "connector-clients"
    )
    assert shellbox.client(cfg).headers["authorization"] == "Bearer " + "s" * 24
    assert browser_sync._client(cfg).headers["authorization"] == "Bearer " + "b" * 24
    assert llm_proxy.key(cfg) == "l" * 24


def test_the_environment_still_wins_for_the_connector_key(monkeypatch):
    monkeypatch.setenv("CONNECTOR_KEY", "from-the-environment-1234")
    assert load().mcp["discord"].headers["Authorization"] == "Bearer from-the-environment-1234"
