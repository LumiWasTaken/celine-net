"""The shellbox's morning reset (shellbox-manager/manager.sh): opt-in daily snapshots of
/home/celine (SHELLBOX_SNAPSHOT_KEEP_DAYS=0 disables snapshots by default).
A fake docker stands in for the real daemon: it answers inspect calls, logs invocations,
and runs the snapshot container script on the host with its bind mounts as symlinks."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
DAY = "2026-10-23"

FAKE_DOCKER = r'''
import os, re, subprocess, sys
from pathlib import Path
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(" ".join(a) + "\n")
if a[0] == "inspect":
    t = a[a.index("-f") + 1]
    print("celine" if "compose.project" in t else "img" if ".Config.Image" in t
          else os.environ["FAKE_SOURCE"])
elif a[0] == "compose" and "ps" in a:
    print("box")
elif a[0] == "run":
    root = Path(os.environ["FAKE_ROOT"])
    for i, x in enumerate(a):
        if x == "-v":
            src, dst = a[i + 1].split(":")[:2]
            Path(src).mkdir(parents=True, exist_ok=True)
            link = Path(str(root) + dst)
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(src)
    i = a.index("-c")
    script = re.sub(r"(?<![A-Za-z0-9_.-])/(source|snapshots)(?=/|\s|\"|'|$)",
                    lambda m: f"{root}/{m.group(1)}", a[i + 1])
    sys.exit(subprocess.call(["sh", "-c", script] + a[i + 2:]))
'''
FAKE_DATE = f'''
import sys
from datetime import datetime, timezone
now = datetime(2026, 10, 23, 4, 0, tzinfo=timezone.utc)
a = sys.argv[1:]
if a == ["+%F"]:
    print("{DAY}")
elif a == ["+%s"]:
    print(int(now.timestamp()))
elif a[:1] == ["-d"] and a[1].startswith("@") and a[2:] == ["+%F"]:
    print(datetime.fromtimestamp(int(a[1][1:]), timezone.utc).strftime("%F"))
else:
    print("{DAY} 04:00")
'''


def run(tmp_path: Path, source: str, **overrides: str) -> tuple[str, str]:
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "docker").write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
    (bin_ / "date").write_text(f"#!{sys.executable}\n{FAKE_DATE}")
    for p in bin_.iterdir():
        p.chmod(0o755)
    root = tmp_path / "root"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir()
    log = tmp_path / "docker.log"
    log.write_text("")
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("SHELLBOX_SNAPSHOT_KEEP_DAYS", "SHELLBOX_SNAPSHOTS")
    }
    env.update({
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_SOURCE": source,
        "FAKE_ROOT": str(root),
        "SHELLBOX_SNAPSHOTS": "",
        **overrides,
    })
    out = subprocess.run(
        ["sh", str(ROOT / "shellbox-manager" / "manager.sh"), "reset"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out, log.read_text()


@pytest.fixture(autouse=True)
def needs_rsync():
    if not shutil.which("rsync"):
        pytest.skip("rsync")


def home(at: Path) -> Path:
    at.mkdir(parents=True, exist_ok=True)
    (at / "same.txt").write_text("kept\n")
    (at / "new.txt").write_text("today\n")
    return at


def test_snapshots_are_off_by_default_and_when_keep_days_is_zero(tmp_path):
    src = home(tmp_path / "data" / "shellbox")
    for extra in ({}, {"SHELLBOX_SNAPSHOT_KEEP_DAYS": "0"}):
        out, log = run(tmp_path, str(src), **extra)
        assert out.strip() == f"{DAY} 04:00 shellbox reset"
        assert "snapshot" not in out
        assert "run --rm" not in log
        assert not (tmp_path / "data" / "shellbox-snapshots").exists()
        assert "up -d --force-recreate --no-deps shellbox" in log


def test_positive_keep_days_snapshots_home_read_only_hardlinks_and_prunes(tmp_path):
    data_dir = tmp_path / "data"
    (data_dir / "app").mkdir(parents=True)
    src = home(data_dir / "shellbox")
    snaps = data_dir / "shellbox-snapshots"
    for stale in ("2026-10-10", "2026-10-15"):
        (snaps / stale).mkdir(parents=True)
        (snaps / stale / "same.txt").write_text("old\n")
    kept_edge = snaps / "2026-10-16"
    kept_edge.mkdir(parents=True)
    (kept_edge / "same.txt").write_text("edge\n")

    prev = snaps / "2026-10-22"
    prev.mkdir(parents=True)
    (prev / "same.txt").write_text("kept\n")
    (prev / "gone.txt").write_text("deleted since\n")
    os.utime(prev / "same.txt", ns=(os.stat(src / "same.txt").st_mtime_ns,) * 2)

    out, log = run(tmp_path, str(src), SHELLBOX_SNAPSHOT_KEEP_DAYS="7")
    assert "home snapshot kept" in out
    assert f"{DAY} 04:00 shellbox reset" in out
    assert f"-v {src}:/source:ro" in log
    assert f"-v {snaps}:/snapshots" in log
    assert not re.search(rf"-v {re.escape(str(data_dir))}(?:/app)?:", log)

    day = snaps / DAY
    assert sorted(p.name for p in day.iterdir()) == ["new.txt", "same.txt"]
    assert (day / "same.txt").stat().st_ino == (prev / "same.txt").stat().st_ino
    assert (prev / "gone.txt").exists()
    assert sorted(p.name for p in snaps.iterdir()) == ["2026-10-16", "2026-10-22", DAY]
    assert "up -d --force-recreate --no-deps shellbox" in log


def test_custom_snapshots_folder_and_missing_home_mount(tmp_path):
    src = home(tmp_path / "data" / "shellbox")
    custom = tmp_path / "custom-snaps"
    out, log = run(
        tmp_path,
        str(src),
        SHELLBOX_SNAPSHOT_KEEP_DAYS="3",
        SHELLBOX_SNAPSHOTS=str(custom),
    )
    assert "home snapshot kept" in out
    assert f"-v {custom}:/snapshots" in log
    assert (custom / DAY / "new.txt").read_text() == "today\n"

    out_missing, log_missing = run(tmp_path, "", SHELLBOX_SNAPSHOT_KEEP_DAYS="7")
    assert "no mount on /home/celine" in out_missing
    assert "home snapshot failed, the reset goes on" in out_missing
    assert "run --rm" not in log_missing
    assert "up -d --force-recreate --no-deps shellbox" in log_missing
