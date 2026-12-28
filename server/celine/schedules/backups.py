"""The nightly backups, made at the start of a night's first run when Backups kept
(`backup_keep_days` in Settings, Advanced; default 0, off) is above 0: older ones are
deleted then. Keeps the notebook (notes, `.versions` and `.trash`, leaving out the
rebuildable `.index.db` files) as var/backups/notebook/<night>.tar.xz and celine.db as
var/backups/db/<night>.db.xz (SQLite's online backup, then xz). A night that has them is
not backed up again. Restore is by hand: unpack the notebook over its own, or unxz a
database in place of var/celine.db with the app stopped."""
from __future__ import annotations

import logging
import lzma
import shutil
import sqlite3
import tarfile
from datetime import date
from pathlib import Path

log = logging.getLogger("celine.backups")


FOLDERS = ("notebook", "db")


def paths(data_dir: Path, night: date) -> tuple[Path, Path]:
    root = data_dir / "backups"
    return (root / "notebook" / f"{night.isoformat()}.tar.xz",
            root / "db" / f"{night.isoformat()}.db.xz")


def _keep_notebook_entry(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if Path(ti.name).name.startswith(".index.db") else ti


def nightly(data_dir: Path, db_path: Path, notebook: Path | None, night: date,
            keep_days: int = 0) -> list[Path]:
    """The night's backups that are not there yet. -> the files written."""
    if keep_days <= 0:
        prune(data_dir, night, 0)
        return []
    nb, db = paths(data_dir, night)
    made = []
    if notebook is not None and notebook.is_dir() and not nb.exists():
        nb.parent.mkdir(parents=True, exist_ok=True)
        part = nb.with_suffix(".part")
        with tarfile.open(part, "w:xz") as tar:
            tar.add(notebook, arcname="notebook", filter=_keep_notebook_entry)
        part.rename(nb)
        made.append(nb)
    if db_path.exists() and not db.exists():
        _sqlite(db_path, db)
        made.append(db)
    for p in made:
        log.info("backup kept", extra={"event": "backup.kept", "path": str(p)})
    prune(data_dir, night, keep_days)
    return made


def _sqlite(src: Path, out: Path) -> None:
    """SQLite's online backup of `src`, xz-packed, at `out`."""
    out.parent.mkdir(parents=True, exist_ok=True)
    copy = out.with_suffix(".part")
    a, b = sqlite3.connect(src), sqlite3.connect(copy)
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()
    packed = out.with_suffix(".xz.part")
    with copy.open("rb") as f, lzma.open(packed, "wb") as z:
        shutil.copyfileobj(f, z)
    copy.unlink()
    packed.rename(out)


def prune(data_dir: Path, night: date, keep_days: int) -> list[Path]:
    """The backups of nights keep_days or more before `night` deleted. -> the files
    deleted. A name that is not a night is left alone."""
    gone = []
    for folder in (*FOLDERS, "log"):
        for p in (data_dir / "backups" / folder).glob("*.xz"):
            try:
                d = date.fromisoformat(p.name.split(".", 1)[0])
            except ValueError:
                continue
            if (night - d).days >= keep_days:
                p.unlink(missing_ok=True)
                gone.append(p)
                log.info("backup deleted", extra={"event": "backup.deleted",
                                                  "path": str(p)})
    return gone
