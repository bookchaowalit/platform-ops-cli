---
title: Platform Ops CLI — ภาพรวมและบทบาท
doc_id: OP-DOC-00
doc_type: overview
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Product Owner
related: 00-product-card.md, 01-prd.md, 04-runbook.md
---

# Platform Ops CLI — ภาพรวมและบทบาท

Operator ตรวจเอกสารของ repo ด้วยคำสั่งที่รันซ้ำได้และส่งหลักฐานที่ผูก revision ให้เจ้าของงาน Task facade เลือก Python guard และ report ให้ตรงขอบเขต ดู JSON และ exit status ร่วมกันเพื่อแยกผลตรวจจาก target ที่ไม่ปรากฏ

## สถานะ

Checkout `c04c354` ตรวจวันที่ 2026-12-02 · task test:docpack ผ่าน 18 tests ส่วน task test:role-task-workflow และ task test:role-practice-evidence ผ่านชุด assertion ของตน การใช้กับ environment ของเจ้าของและการรับรองผลต้องมีหลักฐานแยก

## บทบาท

| บทบาทและจุดเริ่ม | การกระทำและผลส่งต่อ | ข้อยกเว้น |
| --- | --- | --- |
| Operator เริ่ม audit | ตรึง repo/SHA แล้วชี้ทะเบียนและ snapshot ให้ตรง; ส่ง JSON พร้อมคำสั่ง | ถ้า target ไม่ปรากฏให้แก้ path หรือ selection ก่อนให้ผล |
| Role Owner รับ finding | แก้ใน checkout หรือ hosted space เจ้าของงาน ส่ง source/version | ถ้าขาดที่มาหรือสิทธิ์ให้บันทึกคำถามและส่งผู้ตัดสิน |
| QA ได้ revision ใหม่ | รัน fixture และทวน missing, stale PDF และ problems | บันทึก skip, dependency และผลจริงควบคู่กับ SHA |
| Release Reviewer รับหลักฐาน | ทวน scope, UAT, risk และผู้รับมอบ | เสนอ authority ตัดสินการรับรองหรือเผยแพร่ |

## สารบัญ

| เอกสาร | ผู้อ่าน |
| --- | --- |
| [Product Card](00-product-card.md) | เจ้าของและผู้ประเมิน |
| [PRD](01-prd.md) | Product และ QA |
| [Architecture](02-architecture.md) | Maintainer และ Integrator |
| [NFR และความปลอดภัย](03-nfr-security.md) | Security และ QA |
| [Runbook](04-runbook.md) | Operator และ Release Reviewer |

เริ่มจาก Product Card เพื่อดูขอบเขต อ่าน PRD สำหรับผลที่รับ และเปิด Runbook เมื่อต้องรับช่วงเหตุหรือเตรียมส่งมอบ

## การอนุมัติ

Product Owner · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [Role evidence runbook](../docs/operations/documentation-review-runbook.md)
- [Taskfile](../Taskfile.yml)
- [Portfolio tasks](../infra/tasks/portfolio.yml)
- [Docpack validator](../infra/scripts/utils/docpack_coverage.py)
- [Docpack fixture](../infra/tests/quality/docpack_coverage_test.py)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
