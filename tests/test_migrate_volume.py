"""Volume-to-folder migration (scripts/migrate-volume.sh): copies a legacy <project>_data
Docker volume into ${CELINE_DATA_DIR:-./data} safely, verifies SQLite header and size,
preserves permissions, and stays a fast no-op on fresh or already-migrated installs."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "migrate-volume.sh"
SQLITE_BYTES = b"SQLite format 3\x00" + b"x" * 4080

FAKE_DOCKER = r'''
import os, re, subprocess, sys
from pathlib import Path

a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(a) + "\n")

vols = Path(os.environ["FAKE_VOLUMES"])

if a[:2] == ["compose", "config"]:
    print(f"name: {os.environ.get('FAKE_PROJECT', 'celine-net')}")
    sys.exit(0)

if a[0] == "compose" and "down" in a:
    sys.exit(0)

if a[:2] == ["volume", "ls"]:
    v = os.environ.get("FAKE_LABEL_VOL", "")
    if v and (vols / v).is_dir():
        print(v)
    sys.exit(0)

if a[:2] == ["volume", "inspect"]:
    name = a[2]
    sys.exit(0 if (vols / name).is_dir() else 1)

if a[:2] == ["image", "inspect"]:
    sys.exit(0 if os.environ.get("FAKE_HAS_APP_IMAGE") == "1" else 1)

if a[0] == "run":
    mnt_base = Path(os.environ["FAKE_MNT"])
    mnt_base.mkdir(parents=True, exist_ok=True)
    idx = sum(1 for _ in mnt_base.iterdir())
    mnt = mnt_base / f"run-{idx}"
    mnt.mkdir()
    ro_dst = False
    for i, tok in enumerate(a):
        if tok == "-v":
            parts = a[i + 1].split(":")
            src, dst = parts[0], parts[1]
            opts = parts[2] if len(parts) > 2 else ""
            if dst == "/dst" and "ro" in opts:
                ro_dst = True
            src_path = Path(src) if src.startswith("/") else (vols / src)
            src_path.mkdir(parents=True, exist_ok=True)
            link = Path(str(mnt) + dst)
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(src_path)
    c_idx = a.index("-c")
    script = re.sub(
        r"(?<![A-Za-z0-9_.-])/(src|dst)(?=/|\s|\"|'|$)",
        lambda m: f"{mnt}/{m.group(1)}",
        a[c_idx + 1],
    )
    if not ro_dst and os.environ.get("FAKE_TRUNCATE_COPY") == "1":
        hook = (
            f'cp() {{ command cp "$@"; '
            f'if [ -f "{mnt}/dst/app.migrating/celine.db" ]; then '
            f'printf "corrupt" > "{mnt}/dst/app.migrating/celine.db"; fi; }}\n'
        )
        script = hook + script
    sys.exit(subprocess.call(["sh", "-c", script] + a[c_idx + 2:]))

sys.exit(0)
'''


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    ws = tmp_path / "stack"
    (ws / "scripts").mkdir(parents=True)
    target = ws / "scripts" / "migrate-volume.sh"
    shutil.copy2(SCRIPT, target)
    target.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
    fake.chmod(0o755)

    vols = tmp_path / "volumes"
    vols.mkdir(exist_ok=True)
    return ws, bin_dir, vols


def _run(ws: Path, bin_dir: Path, vols: Path, **overrides: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    log = ws.parent / "docker.log"
    log.write_text("")
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("CELINE_DATA_DIR", "COMPOSE_PROJECT_NAME", "CELINE_IMAGES", "CELINE_TAG")
    }
    env.update({
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_VOLUMES": str(vols),
        "FAKE_MNT": str(ws.parent / "mnt"),
        **overrides,
    })
    res = subprocess.run(
        ["sh", str(ws / "scripts" / "migrate-volume.sh")],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
    )
    lines = [ln for ln in log.read_text().splitlines() if ln.strip()]
    return res, lines


def test_fresh_install_without_legacy_volume_is_a_fast_noop(tmp_path):
    ws, bin_dir, vols = _setup_workspace(tmp_path)
    res, calls = _run(ws, bin_dir, vols)
    assert res.returncode == 0
    assert res.stdout == ""
    assert not any(c.startswith("run ") for c in calls)
    assert not any(" down " in f" {c} " for c in calls)


def test_migrates_legacy_volume_atomically_preserving_modes_and_keeping_volume(tmp_path):
    ws, bin_dir, vols = _setup_workspace(tmp_path)
    vol = vols / "celine-net_data"
    (vol / "app" / "keys").mkdir(parents=True)
    (vol / "app").chmod(0o700)
    (vol / "app" / "keys").chmod(0o700)
    db = vol / "app" / "celine.db"
    db.write_bytes(SQLITE_BYTES)
    db.chmod(0o600)
    key = vol / "app" / "keys" / "shell.key"
    key.write_text("s" * 48 + "\n")
    key.chmod(0o600)

    for sub, fname, content in (
        ("shellbox", "hello.txt", "box-home\n"),
        ("discord-link", "state.db", "dc\n"),
        ("wa-link", "store.db", "wa\n"),
        ("reranker", "model.gguf", "gguf\n"),
    ):
        d = vol / sub
        d.mkdir(parents=True)
        (d / fname).write_text(content)

    # pre-existing empty ./data/app and ./data/shellbox should not block atomic move or copy
    (ws / "data" / "app").mkdir(parents=True)
    (ws / "data" / "shellbox").mkdir(parents=True)

    res, calls = _run(ws, bin_dir, vols, FAKE_LABEL_VOL="celine-net_data")
    assert res.returncode == 0, res.stderr
    assert "docker volume rm celine-net_data" in res.stdout

    down_calls = [c for c in calls if c.startswith("compose ") and "down" in c]
    assert len(down_calls) == 1
    assert "--remove-orphans" in down_calls[0]
    assert " -v" not in down_calls[0]
    assert not any(c.startswith("volume rm") for c in calls)

    data = ws / "data"
    assert not (data / "app.migrating").exists()
    assert (data / "app" / "celine.db").read_bytes() == SQLITE_BYTES
    assert _mode(data / "app") == 0o700
    assert _mode(data / "app" / "celine.db") == 0o600
    assert _mode(data / "app" / "keys" / "shell.key") == 0o600
    assert (data / "shellbox" / "hello.txt").read_text() == "box-home\n"
    assert (data / "discord-link" / "state.db").read_text() == "dc\n"
    assert (data / "wa-link" / "store.db").read_text() == "wa\n"
    assert (data / "reranker" / "model.gguf").read_text() == "gguf\n"
    # legacy volume stays intact as backup
    assert (vol / "app" / "celine.db").read_bytes() == SQLITE_BYTES

    # second run is idempotent even with 0700 ./data/app and legacy volume still present
    (data / "shellbox" / "hello.txt").write_text("newer-live-edit\n")
    res2, calls2 = _run(ws, bin_dir, vols, FAKE_LABEL_VOL="celine-net_data")
    assert res2.returncode == 0
    assert res2.stdout == ""
    assert not any("down" in c for c in calls2)
    assert (data / "shellbox" / "hello.txt").read_text() == "newer-live-edit\n"


def test_empty_legacy_volume_without_celine_db_is_ignored(tmp_path):
    ws, bin_dir, vols = _setup_workspace(tmp_path)
    (vols / "celine-net_data" / "shellbox").mkdir(parents=True)
    res, calls = _run(ws, bin_dir, vols)
    assert res.returncode == 0
    assert res.stdout == ""
    assert not any("down" in c for c in calls)
    assert not (ws / "data" / "app").exists()


def test_corrupted_copy_fails_verification_without_creating_app_dir(tmp_path):
    ws, bin_dir, vols = _setup_workspace(tmp_path)
    vol = vols / "celine-net_data"
    (vol / "app").mkdir(parents=True)
    (vol / "app" / "celine.db").write_bytes(SQLITE_BYTES)

    res, _ = _run(ws, bin_dir, vols, FAKE_TRUNCATE_COPY="1")
    assert res.returncode != 0
    assert not (ws / "data" / "app" / "celine.db").exists()
    assert not (ws / "data" / "app.migrating").exists()
