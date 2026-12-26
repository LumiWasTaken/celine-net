"""Dockerfiles and line endings: a Windows checkout with CRLF builds working Linux entrypoints."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEREDOC = re.compile(r"^\s*(?:COPY|ADD)\b.*<<", re.M)


def test_gitattributes_keeps_lf_line_endings():
    attrs = (ROOT / ".gitattributes").read_text()
    assert "* text=auto eol=lf" in attrs.splitlines()


def test_no_dockerfile_copies_a_heredoc_script():
    for path in sorted(ROOT.rglob("Dockerfile")):
        text = path.read_text()
        assert not HEREDOC.search(text), f"{path.relative_to(ROOT)} uses a COPY/ADD heredoc"
