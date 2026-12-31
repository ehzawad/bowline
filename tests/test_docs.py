"""The documentation points to things that exist, and its drawings are what the script draws."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_the_drawings_are_up_to_date() -> None:
    p = subprocess.run([sys.executable, str(ROOT / "docs/diagrams/draw.py"), "--check"], capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr


def test_links_to_files_lead_somewhere() -> None:
    for page in (ROOT / "README.md", *(ROOT / "docs").glob("*.md")):
        for link in re.findall(r'(?:\]\(|src="|srcset=")(?!https?:|#)([^)#"]+)', page.read_text()):
            assert (page.parent / link).exists(), f"{page.name}: {link}"
