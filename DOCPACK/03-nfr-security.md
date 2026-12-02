---
title: Platform Ops CLI — NFR และความปลอดภัย
doc_id: OP-DOC-03
doc_type: nfr-security
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Solution Architect และ Security
related: 02-architecture.md, 04-runbook.md
---

# Platform Ops CLI — NFR และความปลอดภัย

## ข้อกำหนดและการตรวจ

| ID | ข้อกำหนด | วิธีตรวจหรือข้อจำกัด |
| --- | --- | --- |
| NFR-01 | ผลตรวจผูกกับ owning path และ revision | อ่าน JSON และ exit status ตรวจว่า scope มี target ที่ต้องการ |
| NFR-02 | ทะเบียนและ snapshot เป็น dependency ที่ operator ชี้ได้ | เก็บ marker และ output ใน scratch แยกจาก source และข้อมูลที่จำกัดสิทธิ์ |
| NFR-03 | ผลตรวจรูปแบบแยกจากการยืนยันผลจริง | ผู้รับผิดชอบบันทึก UAT, acceptance และ release decision ตาม authority |
| NFR-04 | ชุด test ตั้ง timeout ต่อ script | ติดตามผลของแต่ละ suite และบันทึก skip ที่เกิดจาก dependency โดยเฉพาะ standalone |

## หลักฐานและการรับช่วง

task test:docpack ผ่าน 18 tests ส่วน task test:role-task-workflow และ task test:role-practice-evidence ผ่านชุด assertion ของตน หลักฐานที่แชร์ประกอบด้วย revision, เวลา, ผลตรวจ และตัวอ้างอิงที่เปิดเผยได้ ส่งต่อผู้ดูแลตามขอบเขตของ dependency หรือสิทธิ์

## คุณภาพในระบบจริง

As-Is G4 และคู่มือเก่าใช้คำอธิบาย strict/core คนละจังหวะกับ checkout ปัจจุบัน G1–G3 รอหลักฐานปฏิบัติการและเจ้าของตัดสิน เป้าหมายเวลา ความพร้อม การกู้คืน และเกณฑ์รับของปลายทางให้เจ้าของระบุใน release ที่เกี่ยวข้อง

## การอนุมัติ

Solution Architect และ Security · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [Role evidence runbook](../docs/operations/documentation-review-runbook.md)
- [Taskfile](../Taskfile.yml)
- [Portfolio tasks](../infra/tasks/portfolio.yml)
- [Docpack validator](../infra/scripts/utils/docpack_coverage.py)
- [Docpack fixture](../infra/tests/quality/docpack_coverage_test.py)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
