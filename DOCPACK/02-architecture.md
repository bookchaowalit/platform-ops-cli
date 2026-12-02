---
title: Platform Ops CLI — สถาปัตยกรรม
doc_id: OP-DOC-02
doc_type: architecture
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Solution Architect
related: 00-overview.md, 01-prd.md, 03-nfr-security.md
---

# Platform Ops CLI — สถาปัตยกรรม

## Context และองค์ประกอบ

Taskfile เป็น facade เรียก Python scripts หรือ owner CLI ข้อมูลที่ตรวจอาจมาจาก checkout, architecture snapshot หรือทะเบียนตาม configuration. Docpack checker ใช้ทะเบียนเพื่อหา clone ส่วน As-Is report อ่าน root ที่ระบุ

```mermaid
flowchart LR
  A["Selected repo or snapshot"] --> B["Task check adapters"] --> C["Python validators"] --> D["Revision-bound evidence"]
```

## เหตุผลและการแบ่งขอบเขต

Task facade เลือก Python guard และ report ให้ตรงขอบเขต ดู JSON และ exit status ร่วมกันเพื่อแยกผลตรวจจาก target ที่ไม่ปรากฏ บันทึกแหล่งอ้างอิงที่ตั้งค่า เช่น owning path, snapshot หรือทะเบียน กับ SHA ที่ตรวจ หลักฐาน QA ใช้ fixture ตามขอบเขตของ runner

## Quality scenarios และหลักฐาน

ใช้ fixture tier, frontmatter, PDF และ role evidence เพื่อทดสอบสัญญาของรายงาน โดยแยกผล missing, skipped และ target ที่ไม่ปรากฏ หาก environment หรือ dependency ไม่พร้อม ให้ Operator บันทึกเงื่อนไขที่ขาดและส่งเจ้าของส่วนนั้น As-Is G4 และคู่มือเก่าใช้คำอธิบาย strict/core คนละจังหวะกับ checkout ปัจจุบัน G1–G3 รอหลักฐานปฏิบัติการและเจ้าของตัดสิน

## การอนุมัติ

Solution Architect · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [Role evidence runbook](../docs/operations/documentation-review-runbook.md)
- [Taskfile](../Taskfile.yml)
- [Portfolio tasks](../infra/tasks/portfolio.yml)
- [Docpack validator](../infra/scripts/utils/docpack_coverage.py)
- [Docpack fixture](../infra/tests/quality/docpack_coverage_test.py)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
