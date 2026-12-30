"""The fonts of the docpack reports."""
from __future__ import annotations

import base64
import re
from pathlib import Path


def inline_fonts() -> str:
    """The rules in fonts/fonts.css with the files inside them: the page is one file and asks no other site for a font."""
    folder = Path(__file__).resolve().parent / "fonts"
    css = " ".join(re.sub(r"/\*.*?\*/", "", (folder / "fonts.css").read_text(encoding="utf-8")).split())
    return re.sub(r'url\("([^"]+)"\)',
                  lambda m: "url(data:font/woff2;base64," + base64.b64encode((folder / m[1]).read_bytes()).decode() + ")", css)
