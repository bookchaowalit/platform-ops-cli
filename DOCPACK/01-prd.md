---
title: Platform Ops CLI — ข้อกำหนดผลิตภัณฑ์
doc_id: OP-DOC-01
doc_type: prd
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Product Owner และ Business Analyst
related: 00-overview.md, 02-architecture.md, 04-runbook.md
---

# Platform Ops CLI — ข้อกำหนดผลิตภัณฑ์

## ปัญหา เป้าหมาย และขอบเขต

การตรวจหลาย checkout และ hosted spaces ต้องรู้ว่าคำสั่งใช้ทะเบียน snapshot และ dependency ใด ผู้ใช้คือ Auditor, Role Owner, QA และ Release Reviewer Operator ตรวจเอกสารของ repo ด้วยคำสั่งที่รันซ้ำได้และส่งหลักฐานที่ผูก revision ให้เจ้าของงาน ขอบเขตคือ capability ที่ตรวจจาก source และ fixtures ตามตาราง ส่วน UAT หรือการอนุมัติ action ของระบบจริงเป็นหน้าที่เจ้าของ environment

## ข้อกำหนดและลำดับ

| ID | บทบาทและงาน | เกณฑ์รับ | ผลปฏิเสธหรือส่งต่อ |
| --- | --- | --- | --- |
| FR-01 | Operator เริ่ม audit | ตรึง repo/SHA แล้วชี้ทะเบียนและ snapshot ให้ตรง; ส่ง JSON พร้อมคำสั่ง | ถ้า target ไม่ปรากฏให้แก้ path หรือ selection ก่อนให้ผล |
| FR-02 | Role Owner รับ finding | แก้ใน checkout หรือ hosted space เจ้าของงาน ส่ง source/version | ถ้าขาดที่มาหรือสิทธิ์ให้บันทึกคำถามและส่งผู้ตัดสิน |
| FR-03 | QA ได้ revision ใหม่ | รัน fixture และทวน missing, stale PDF และ problems | บันทึก skip, dependency และผลจริงควบคู่กับ SHA |
| FR-04 | Release Reviewer รับหลักฐาน | ทวน scope, UAT, risk และผู้รับมอบ | เสนอ authority ตัดสินการรับรองหรือเผยแพร่ |

FR-01 ถึง FR-03 เป็น P0 สำหรับการทำงานใน scope ปัจจุบันและ FR-04 เป็น P1 สำหรับการส่งต่อหลักฐาน

## ตัววัดและระยะถัดไป

QA เก็บจำนวนกรณีที่ผ่าน ล้มเหลว และข้ามต่อ revision ส่วนการใช้งานจริงและหลักฐาน acceptance ให้เจ้าของกำหนด baseline แยก As-Is G4 และคู่มือเก่าใช้คำอธิบาย strict/core คนละจังหวะกับ checkout ปัจจุบัน G1–G3 รอหลักฐานปฏิบัติการและเจ้าของตัดสิน

ให้ Maintainer เทียบชื่อ strict/core ที่เอกสารอ้างกับ Taskfile และกำหนด evidence ของ standalone, owner และ release review

## การอนุมัติ

Product Owner และ Business Analyst · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [Role evidence runbook](../docs/operations/documentation-review-runbook.md)
- [Taskfile](../Taskfile.yml)
- [Portfolio tasks](../infra/tasks/portfolio.yml)
- [Docpack validator](../infra/scripts/utils/docpack_coverage.py)
- [Docpack fixture](../infra/tests/quality/docpack_coverage_test.py)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
