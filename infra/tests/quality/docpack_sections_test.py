#!/usr/bin/env python3
"""Regression tests for the docpack required-section rules."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "utils"))

import docpack_sections  # noqa: E402
from docpack_sections import SECTION_RULES, missing_sections  # noqa: E402

FRONT = "---\ntitle: X\ndoc_id: X-DOC-01\ndoc_type: prd\nversion: 0.1\nstatus: draft\n---\n# X\n\n"
ENDING = "\n## การอนุมัติ\n\nProduct · รอ\n\n## แหล่งข้อมูล\n\n[README](../README.md)\n"


def page(*headings: str, body: str = "") -> str:
    return FRONT + body + "".join(f"\n## {h}\n\ntext\n" for h in headings) + ENDING


class DocpackSectionsTest(unittest.TestCase):
    def test_full_prd_has_no_gaps(self) -> None:
        text = page("ปัญหาและเป้าหมาย", "ผู้ใช้ / persona", "ขอบเขต", "ฟีเจอร์หลักพร้อมลำดับความสำคัญ",
                    "ตัวชี้วัดความสำเร็จ", "Roadmap / phase", "ข้อสมมติฐานและความเสี่ยง")
        self.assertEqual(missing_sections("prd", text), [])

    def test_thin_prd_lists_each_missing_section(self) -> None:
        text = page("เป้าหมายและข้อกำหนด", "เกณฑ์ตรวจรับ")
        self.assertEqual(missing_sections("prd", text), [
            "ผู้ใช้/persona", "ขอบเขต in/out", "ฟีเจอร์หลักพร้อมลำดับความสำคัญ", "ตัวชี้วัดความสำเร็จ",
            "roadmap/phase", "ข้อสมมติฐานและความเสี่ยง",
        ])

    def test_approval_and_sources_are_required_everywhere(self) -> None:
        text = FRONT + "## ปัญหาและเป้าหมาย\n"
        gaps = missing_sections("prd", text)
        self.assertIn("การอนุมัติ", gaps)
        self.assertIn("แหล่งข้อมูล", gaps)

    def test_architecture_extras_start_at_l2(self) -> None:
        text = page("Context diagram", "Components / containers", "Tech stack", "Data stores", "Integrations",
                    "Deployment topology", "ADR สำคัญ")
        self.assertEqual(missing_sections("architecture", text, "L1"), [])
        self.assertEqual(missing_sections("architecture", text, "L2"), [
            "architecture style และเหตุผล", "quality-attribute scenarios", "fitness functions",
            "ตารางเอกสารลงรายละเอียด phase 07",
        ])

    def test_table_rows_and_id_series_count(self) -> None:
        rows = "| NFR-01 | Performance | p95 < 300 ms |\n| NFR-02 | Availability | 99.5% |\n" \
               "| NFR-03 | Scalability | 10x |\n| NFR-04 | Security | auth |\n| NFR-05 | PDPA | ไม่มี PII |\n" \
               "| NFR-06 | Monitoring | alert |\n| NFR-07 | Backup | รายวัน |\n"
        text = page(body="| ID | หัวข้อ | เป้าหมาย |\n|---|---|---|\n" + rows)
        self.assertEqual(missing_sections("nfr-security", text), [])

    def test_ids_inside_code_blocks_or_lowercase_do_not_count(self) -> None:
        text = page("บทบาทและสิทธิ์", "User stories และ acceptance criteria", body="```\nFR-01\n```\nfr-02\n")
        self.assertEqual(missing_sections("srs", text), ["ตาราง FR-xx"])

    def test_intro_paragraph_is_the_summary(self) -> None:
        text = page("สถานะปัจจุบัน", "ผู้ใช้หลัก", "สารบัญ", "วิธีอ่าน", body="ระบบนี้ช่วยผู้ขายออกใบเสนอราคา\n")
        self.assertEqual(missing_sections("overview", text), [])
        self.assertEqual(missing_sections("overview", page("สถานะปัจจุบัน", "ผู้ใช้หลัก", "สารบัญ", "วิธีอ่าน")),
                         ["สรุประบบ"])

    def test_numbered_bold_lead_ins_count_as_headings(self) -> None:
        items = ["คุณค่าในหนึ่งประโยค", "ปัญหาและผู้ใช้", "สิ่งที่ทำได้จริง", "หลักฐานสถานะ", "คุณค่าและจุดต่าง",
                 "ช่องว่างสำคัญ", "คำตัดสิน", "ขั้นต่อไป"]
        body = "".join(f"{i}. **{name}** ข้อความ\n" for i, name in enumerate(items, 1))
        self.assertEqual(missing_sections("product-card", page(body=body)), [])

    def test_mermaid_flow_is_required_for_ux_flows(self) -> None:
        text = page("รายการหน้าจอ", "User flow หลัก", "Design system / component")
        self.assertEqual(missing_sections("ux-flows", text), ["user flow หลัก (mermaid)"])
        flow = "```mermaid\nflowchart LR\n  A --> B\n```\n"
        self.assertEqual(missing_sections("ux-flows", page("รายการหน้าจอ", "Design system / component", body=flow)), [])

    def test_doc_type_without_rules_is_not_checked(self) -> None:
        self.assertEqual(missing_sections("kpi-plan", "# KPI\n"), [])

    def test_rules_cover_every_standard_doc_type(self) -> None:
        expected = {"product-card", "overview", "prd", "architecture", "nfr-security", "runbook", "srs", "ux-flows",
                    "test-uat", "rtm", "business-case", "business-flow", "business-rules-data", "trd-api-data",
                    "delivery-raid", "decisions-glossary"}
        self.assertEqual(set(SECTION_RULES), expected)
        for doc_type, rules in SECTION_RULES.items():
            for rule in rules:
                self.assertTrue(rule.get("heading") or rule.get("content") or rule.get("diagram"), f"{doc_type}: {rule['name']}")
                self.assertIn(rule.get("from_tier", "L0"), docpack_sections.TIER_ORDER)


if __name__ == "__main__":
    unittest.main()
