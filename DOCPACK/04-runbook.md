---
title: Platform Ops CLI — Runbook สำหรับ Operator และ QA
doc_id: OP-DOC-04
doc_type: runbook
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Operations และ QA
related: 01-prd.md, 02-architecture.md, 03-nfr-security.md
---

# Platform Ops CLI — Runbook สำหรับ Operator และ QA

## สภาพแวดล้อมและการตรวจ

เริ่ม standalone ด้วย source และ fixtures จาก checkout ที่ตรึง revision `c04c354` · task test:docpack ผ่าน 18 tests ส่วน task test:role-task-workflow และ task test:role-practice-evidence ผ่านชุด assertion ของตน บันทึกผลแยกจากการตรวจที่ต้องใช้สิทธิ์หรือข้อมูลระบบจริง

## ขั้นปฏิบัติและข้อยกเว้น

| Trigger | ผู้ดำเนินการและวิธีทำ | หลักฐานหรือข้อยกเว้น |
| --- | --- | --- |
| เริ่ม audit เอกสาร | Operator ตรึง revision และ snapshot ใช้ docpack:check กับ system ID | ทวน JSON และ pdf เมื่อใน scope; report:as-is-to-be ใช้ --root และ scratch |
| ตรวจ standalone | QA รัน task test:docpack และสอง role test tasks | ส่ง results และ dependency ที่ขาดไปเจ้าของ |
| ตรวจขอบเขตใหญ่ขึ้น | Maintainer ดู Taskfile และ task --list-all ก่อนเลือก task check | checkout นี้ check เรียก docs:check แล้ว test; strict/core ใน README ยังไม่ได้ยืนยันเป็นคำสั่งของ checkout นี้ |
| เตรียมปล่อยหรือย้อนรุ่น | Reviewer เทียบ SHA, scope, UAT และ receiving owner | ส่ง authority อนุมัติและใช้ rollback procedure ของระบบเจ้าของงาน |

## การปล่อยและการคืนสภาพ

Reviewer เทียบ revision, scope และผลทดสอบกับข้อกำหนดก่อนส่งต่อ Owner บันทึก UAT และการอนุมัติแยกจากผล automated check ถ้าต้องย้อนรุ่นให้ผู้ดูแลตรวจข้อมูลที่เปลี่ยนไปและให้เจ้าของระบบต้นทางใช้ขั้นกู้คืนในขอบเขตของตน

## การอนุมัติ

Operations และ QA · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [Role evidence runbook](../docs/operations/documentation-review-runbook.md)
- [Taskfile](../Taskfile.yml)
- [Portfolio tasks](../infra/tasks/portfolio.yml)
- [Docpack validator](../infra/scripts/utils/docpack_coverage.py)
- [Docpack fixture](../infra/tests/quality/docpack_coverage_test.py)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
