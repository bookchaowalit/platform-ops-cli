#!/usr/bin/env python3
"""Required-section rules for each docpack doc type (doc-standard.md, "Doc types and required sections").

`docpack_coverage.py` only knew whether a file existed with valid front matter; a two-heading PRD passed.
These rules check that each required section is actually there. A section counts as present when any of:

- a heading (`##`-`####`) or a bold lead-in (`**...**` at the start of a line or list item) matches one of
  its `heading` patterns;
- for a rule with `intro`, the document has a paragraph between its title and the first `##` heading
  (a one-paragraph summary often has no heading of its own);
- a table row matches one of its `row` patterns (NFR and similar attributes are often table rows);
- the prose outside code blocks matches its `content` pattern (an ID series such as `FR-01`);
- the document, code blocks included, matches its `diagram` pattern (a mermaid block, `erDiagram`, ...).

`heading` and `row` patterns are case-insensitive regular expressions, Thai and English, taken from the headings
real packs use; `content` and `diagram` patterns are case-sensitive.
The check is a floor, not a review: it proves a section exists, not that it is good.
A rule with `from_tier` applies only from that docpack tier up (the standard lets L1 architecture docs mark
style, quality scenarios, fitness functions and the phase 07 table not applicable).
"""

from __future__ import annotations

import re
from typing import Any

TIER_ORDER = ("L0", "L1", "L2", "L3")

ENDING = [
    {"name": "การอนุมัติ", "heading": [r"การอนุมัติ", r"approval", r"sign-?off"]},
    {"name": "แหล่งข้อมูล", "heading": [r"แหล่งข้อมูล", r"แหล่งอ้างอิง", r"sources?\b", r"references?\b"]},
]

MERMAID = r"```mermaid"

SECTION_RULES: dict[str, list[dict[str, Any]]] = {
    "product-card": [
        {"name": "สรุปคุณค่าในหนึ่งประโยค", "heading": [r"คุณค่า", r"สรุป", r"value"], "intro": True},
        {"name": "ปัญหาและผู้ใช้เป้าหมาย", "heading": [r"ปัญหา", r"ผู้ใช้", r"problem", r"user"]},
        {"name": "สิ่งที่ทำได้จริงตอนนี้", "heading": [r"ทำได้", r"ความสามารถ", r"ฟีเจอร์", r"feature", r"capabilit"]},
        {"name": "หลักฐานสถานะ", "heading": [r"หลักฐาน", r"สถานะ", r"evidence", r"status"]},
        {"name": "คุณค่าและจุดต่าง", "heading": [r"จุดต่าง", r"คุณค่า", r"แตกต่าง", r"differen"]},
        {"name": "ช่องว่างสำคัญ", "heading": [r"ช่องว่าง", r"gap", r"ข้อจำกัด"]},
        {"name": "คำตัดสิน", "heading": [r"คำตัดสิน", r"verdict"]},
        {"name": "ขั้นต่อไป", "heading": [r"ขั้นต่อไป", r"ต่อไป", r"next"]},
    ],
    "overview": [
        {"name": "สรุประบบ", "heading": [r"สรุป", r"ภาพรวม", r"summary", r"overview"], "intro": True},
        {"name": "สถานะปัจจุบัน", "heading": [r"สถานะ", r"status"]},
        {"name": "ผู้ใช้หลัก", "heading": [r"ผู้ใช้", r"บทบาท", r"users?\b", r"persona"]},
        {"name": "ตารางรายการเอกสาร", "heading": [r"เอกสาร", r"สารบัญ", r"documents?\b", r"contents"]},
        {"name": "วิธีอ่าน", "heading": [r"วิธีอ่าน", r"ลำดับ(การ)?อ่าน", r"how to read", r"reading"]},
    ],
    "prd": [
        {"name": "ปัญหาและเป้าหมาย", "heading": [r"ปัญหา", r"เป้าหมาย", r"problem", r"goal"]},
        {"name": "ผู้ใช้/persona", "heading": [r"ผู้ใช้", r"persona", r"users?\b"]},
        {"name": "ขอบเขต in/out", "heading": [r"ขอบเขต", r"scope"]},
        {"name": "ฟีเจอร์หลักพร้อมลำดับความสำคัญ", "heading": [r"ฟีเจอร์", r"feature", r"ลำดับความสำคัญ", r"priorit"]},
        {"name": "ตัวชี้วัดความสำเร็จ", "heading": [r"ตัวชี้วัด", r"kpi", r"metric", r"การวัด", r"success"]},
        {"name": "roadmap/phase", "heading": [r"roadmap", r"phase", r"เฟส", r"milestone"]},
        {"name": "ข้อสมมติฐานและความเสี่ยง", "heading": [r"สมมติฐาน", r"ความเสี่ยง", r"assumption", r"risk"]},
    ],
    "architecture": [
        {"name": "architecture style และเหตุผล", "heading": [r"style", r"รูปแบบสถาปัตยกรรม", r"เหตุผล", r"rationale"], "from_tier": "L2"},
        {"name": "quality-attribute scenarios", "heading": [r"quality", r"คุณลักษณะ"], "from_tier": "L2"},
        {"name": "context diagram", "heading": [r"context", r"บริบท"]},
        {"name": "components/containers", "heading": [r"component", r"container", r"องค์ประกอบ", r"โมดูล", r"module"]},
        {"name": "tech stack", "heading": [r"stack", r"เทคโนโลยี", r"technolog"]},
        {"name": "data stores", "heading": [r"data ?store", r"ฐานข้อมูล", r"database", r"storage", r"ที่เก็บข้อมูล", r"เส้นทางข้อมูล", r"data flow"]},
        {"name": "integrations", "heading": [r"integration", r"การเชื่อม", r"ระบบภายนอก", r"external"]},
        {"name": "deployment topology", "heading": [r"deploy", r"topology", r"infrastructure", r"โครงสร้างพื้นฐาน", r"การติดตั้ง"]},
        {"name": "ADR สำคัญ", "heading": [r"\badr", r"decision", r"การตัดสินใจ"], "content": r"\bADR-\d"},
        {"name": "fitness functions", "heading": [r"fitness"], "from_tier": "L2"},
        {"name": "ตารางเอกสารลงรายละเอียด phase 07", "heading": [r"phase 07", r"ลงรายละเอียด", r"sdlc"], "from_tier": "L2"},
    ],
    "nfr-security": [
        {"name": "performance", "heading": [r"performance", r"ประสิทธิภาพ", r"latency"], "row": [r"performance", r"ประสิทธิภาพ", r"latency", r"response time"]},
        {"name": "availability", "heading": [r"availab", r"พร้อมใช้", r"uptime", r"reliab"], "row": [r"availab", r"พร้อมใช้", r"uptime", r"reliab"]},
        {"name": "scalability", "heading": [r"scal", r"การขยาย", r"รองรับปริมาณ"], "row": [r"scal", r"การขยาย", r"รองรับปริมาณ"]},
        {"name": "security controls", "heading": [r"security", r"ความปลอดภัย", r"การควบคุม", r"controls?\b"], "row": [r"security", r"ความปลอดภัย", r"\bauth"]},
        {"name": "privacy/PDPA", "heading": [r"privacy", r"pdpa", r"ส่วนบุคคล", r"ความเป็นส่วนตัว", r"คุ้มครอง"], "row": [r"privacy", r"pdpa", r"ส่วนบุคคล"]},
        {"name": "observability", "heading": [r"observab", r"monitor", r"เฝ้าระวัง", r"logging", r"alert"], "row": [r"observab", r"monitor", r"logging", r"alert"]},
        {"name": "backup/DR", "heading": [r"backup", r"\bdr\b", r"สำรอง", r"กู้คืน", r"disaster", r"restore"], "row": [r"backup", r"สำรอง", r"restore", r"กู้คืน"]},
        {"name": "เป้าหมายที่วัดได้ต่อ NFR-xx", "heading": [r"วัดได้", r"measurable"], "content": r"\bNFR-\d"},
    ],
    "runbook": [
        {"name": "environments", "heading": [r"environment", r"สภาพแวดล้อม", r"\blocal\b", r"staging", r"production"]},
        {"name": "build/deploy", "heading": [r"build", r"deploy", r"ติดตั้ง", r"การปล่อย", r"release", r"ส่งมอบ", r"เผยแพร่", r"publish"]},
        {"name": "config/secret", "heading": [r"config", r"secret", r"ตั้งค่า", r"ตัวแปร", r"\benv\b"]},
        {"name": "health check", "heading": [r"health", r"ตรวจสถานะ", r"ตรวจสุขภาพ"]},
        {"name": "rollback", "heading": [r"rollback", r"roll back", r"ย้อนกลับ", r"คืนสภาพ", r"revert"]},
        {"name": "incident/troubleshooting", "heading": [r"incident", r"troubleshoot", r"แก้ปัญหา", r"ผิดปกติ", r"failure", r"เหตุขัดข้อง", r"ตอบสนอง"]},
        {"name": "backup/restore", "heading": [r"backup", r"restore", r"สำรอง", r"กู้คืน"]},
    ],
    "srs": [
        {"name": "บทบาทและสิทธิ์", "heading": [r"บทบาท", r"สิทธิ์", r"roles?\b", r"permission"]},
        {"name": "use case/user story พร้อม acceptance criteria", "heading": [r"use case", r"user stor", r"acceptance"], "content": r"\b(UC|US)-\d"},
        {"name": "ตาราง FR-xx", "content": r"\bFR-\d"},
    ],
    "ux-flows": [
        {"name": "รายการหน้าจอ", "heading": [r"หน้าจอ", r"screen", r"พื้นผิว", r"surface"], "content": r"\bSCR-\d"},
        {"name": "user flow หลัก (mermaid)", "diagram": MERMAID},
        {"name": "design system/component", "heading": [r"design system", r"component", r"คอมโพเนนต์"]},
    ],
    "test-uat": [
        {"name": "ระดับการทดสอบ", "heading": [r"ระดับ", r"levels?\b", r"\bunit\b", r"integration", r"e2e"]},
        {"name": "สภาพแวดล้อม", "heading": [r"สภาพแวดล้อม", r"environment"]},
        {"name": "test cases TC-xx", "content": r"\bTC-\d"},
        {"name": "เกณฑ์ผ่าน entry/exit", "heading": [r"เกณฑ์", r"entry", r"exit", r"criteria"]},
        {"name": "หลักฐานที่มี", "heading": [r"หลักฐาน", r"evidence", r"ผลทดสอบ", r"ผล local"]},
    ],
    "rtm": [
        {"name": "ตารางโยง FR ↔ TC", "content": r"\bTC-\d"},
        {"name": "ช่องว่างที่ยังไม่ครอบคลุม", "heading": [r"ช่องว่าง", r"\bgaps?\b", r"ยังไม่ครอบคลุม"]},
    ],
    "business-case": [
        {"name": "วัตถุประสงค์ธุรกิจ", "heading": [r"วัตถุประสงค์", r"objective", r"เป้าหมาย"]},
        {"name": "ประโยชน์ที่วัดได้", "heading": [r"ประโยชน์", r"benefit"]},
        {"name": "ทางเลือก", "heading": [r"ทางเลือก", r"option", r"alternative"]},
        {"name": "stakeholder map/RACI", "heading": [r"stakeholder", r"raci", r"ผู้มีส่วน"], "content": r"\bRACI\b"},
        {"name": "governance", "heading": [r"governance", r"กำกับ", r"ทบทวน"]},
    ],
    "business-flow": [
        {"name": "value chain", "heading": [r"value chain", r"ห่วงโซ่คุณค่า"]},
        {"name": "swimlane flows (mermaid)", "diagram": MERMAID},
        {"name": "journey/service blueprint", "heading": [r"journey", r"blueprint", r"ลำดับ", r"เส้นทาง", r"to-be", r"as-is"]},
        {"name": "จุดผิดปกติ", "heading": [r"ผิดปกติ", r"exception", r"ข้อยกเว้น", r"error", r"pain"]},
    ],
    "business-rules-data": [
        {"name": "ตาราง BR-xx", "content": r"\bBR-\d"},
        {"name": "state machines", "heading": [r"state", r"สถานะ"], "diagram": r"stateDiagram"},
        {"name": "decision tables", "heading": [r"decision", r"ตัดสินใจ"]},
        {"name": "data dictionary/entity หลัก", "heading": [r"dictionary", r"ข้อมูลหลัก", r"entit", r"data"]},
        {"name": "data classification", "heading": [r"classification", r"ชั้นความลับ", r"ความลับ", r"sensitiv"]},
    ],
    "trd-api-data": [
        {"name": "ER diagram", "heading": [r"\ber\b", r"entity.relationship"], "diagram": r"erDiagram"},
        {"name": "ตาราง/entity", "heading": [r"entit", r"ตาราง", r"tables?\b", r"แหล่งข้อมูล", r"data model"]},
        {"name": "API endpoints", "heading": [r"endpoint", r"\bapi\b", r"route"]},
        {"name": "integration contracts", "heading": [r"integration", r"contract", r"สัญญา"]},
        {"name": "sequence diagrams", "heading": [r"sequence"], "diagram": r"sequenceDiagram"},
    ],
    "delivery-raid": [
        {"name": "phase/milestone (gantt)", "heading": [r"milestone", r"phase", r"แผนส่งมอบ", r"ลำดับส่งมอบ"], "diagram": r"```mermaid\s+gantt"},
        {"name": "deliverables", "heading": [r"deliverable", r"ส่งมอบ"]},
        {"name": "acceptance per phase", "heading": [r"acceptance", r"ตรวจรับ"]},
        {"name": "RAID log", "heading": [r"raid", r"risk", r"ความเสี่ยง"], "content": r"\bR-\d"},
    ],
    "decisions-glossary": [
        {"name": "D-xx decisions", "heading": [r"decision"], "content": r"\bD-\d"},
        {"name": "Q-xx open questions", "heading": [r"คำถาม", r"question"], "content": r"\bQ-\d"},
        {"name": "glossary", "heading": [r"glossary", r"อภิธาน", r"คำศัพท์"]},
    ],
}

FRONT_MATTER = re.compile(r"^---\n.*?\n---\n", re.S)
FENCE = re.compile(r"^(```|~~~)")
HEADING = re.compile(r"^#{2,4}\s+(.+?)\s*#*\s*$")
LEAD_IN = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)?\*\*([^*]+)\*\*")


def _parts(text: str) -> tuple[list[str], list[str], str, str, bool]:
    """Headings and bold lead-ins, table rows, prose outside code blocks, the whole body (front matter
    removed), and whether a paragraph sits between the title and the first `##` heading."""
    body = FRONT_MATTER.sub("", text, count=1)
    headings: list[str] = []
    rows: list[str] = []
    prose: list[str] = []
    intro = False
    in_fence = False
    for line in body.splitlines():
        stripped = line.strip()
        if FENCE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        prose.append(line)
        if not headings and stripped and not stripped.startswith("#"):
            intro = True
        if match := HEADING.match(stripped):
            headings.append(match.group(1))
        elif match := LEAD_IN.match(stripped):
            headings.append(match.group(1))
        elif stripped.startswith("|"):
            rows.append(stripped)
    return headings, rows, "\n".join(prose), body, intro


def _any(patterns: list[str], lines: list[str]) -> bool:
    return any(re.search(p, line, re.I) for p in patterns for line in lines)


def _applies(rule: dict[str, Any], tier: str | None) -> bool:
    start = rule.get("from_tier")
    if not start or tier not in TIER_ORDER:
        return True
    return TIER_ORDER.index(tier) >= TIER_ORDER.index(start)


def missing_sections(doc_type: str, text: str, tier: str | None = None) -> list[str]:
    """Names of the required sections this document lacks; [] for a doc type without rules (e.g. kpi-plan)."""
    rules = SECTION_RULES.get(doc_type)
    if rules is None:
        return []
    headings, rows, prose, body, intro = _parts(text)
    missing = []
    for rule in [*rules, *ENDING]:
        if not _applies(rule, tier):
            continue
        if _any(rule.get("heading", []), headings) or _any(rule.get("row", []), rows):
            continue
        if rule.get("intro") and intro:
            continue
        if rule.get("content") and re.search(rule["content"], prose):
            continue
        if rule.get("diagram") and re.search(rule["diagram"], body):
            continue
        missing.append(rule["name"])
    return missing
