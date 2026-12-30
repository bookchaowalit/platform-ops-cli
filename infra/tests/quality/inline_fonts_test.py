#!/usr/bin/env python3
"""The one-file docpack reports hold their fonts and ask no other site for them."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

DOCPACK = Path(__file__).resolve().parents[2] / "scripts" / "docpack"
sys.path.insert(0, str(DOCPACK))

import app_catalog  # noqa: E402
from inline_fonts import inline_fonts  # noqa: E402


class InlineFontsTest(unittest.TestCase):
    def test_every_file_is_named_and_put_into_the_rules(self) -> None:
        files = sorted(p.name for p in (DOCPACK / "fonts").glob("*.woff2"))
        named = (DOCPACK / "fonts" / "fonts.css").read_text(encoding="utf-8")
        self.assertTrue(files)
        self.assertEqual([f for f in files if f'url("{f}")' not in named], [])
        self.assertEqual(inline_fonts().count("url(data:font/woff2;base64,"), len(files))

    def test_the_catalog_page_holds_the_fonts(self) -> None:
        page = app_catalog.render_html({})
        self.assertIn(inline_fonts(), page)
        self.assertNotIn("/*FONTS*/", page)

    def test_no_report_names_google_and_each_one_asks_for_the_fonts(self) -> None:
        for name in ("app_catalog.html", "app_catalog.py", "as_is_to_be_report.py", "business_rules_report.py"):
            text = (DOCPACK / name).read_text(encoding="utf-8")
            self.assertNotIn("fonts.googleapis.com", text, name)
            if name.endswith(".py"):
                self.assertIn("inline_fonts()", text, name)


if __name__ == "__main__":
    unittest.main()
