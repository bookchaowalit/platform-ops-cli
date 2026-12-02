---
title: Platform Ops CLI — Product Card
doc_id: CARD-platform-ops-cli
doc_type: product-card
verdict: invest
version: 0.1
date: 2026-12-02
status: ร่างเพื่อพิจารณา
owner: Product Owner
related: 00-overview.md
---

# Platform Ops CLI — Product Card

## สรุปคุณค่าในหนึ่งประโยค

Operator ตรวจเอกสารของ repo ด้วยคำสั่งที่รันซ้ำได้และส่งหลักฐานที่ผูก revision ให้เจ้าของงาน

## ปัญหาและผู้ใช้เป้าหมาย

การตรวจหลาย checkout และ hosted spaces ต้องรู้ว่าคำสั่งใช้ทะเบียน snapshot และ dependency ใด ผู้ใช้คือ Auditor, Role Owner, QA และ Release Reviewer

## สิ่งที่ทำได้จริงตอนนี้

Operator เลือก system ID และตรวจ docpack/As-Is ใน scratch Role Owner แก้ที่ source เจ้าของงาน QA เทียบ SHA และผล fixture ก่อนส่งผู้มีอำนาจตัดสิน

## หลักฐานสถานะ

Git 264 commits จาก `2a88aca` (2026-10-11) ถึง `c04c354` (2026-12-02) มี CI ใน repo · task test:docpack ผ่าน 18 tests ส่วน task test:role-task-workflow และ task test:role-practice-evidence ผ่านชุด assertion ของตน

## คุณค่าและจุดต่าง

Task facade เลือก Python guard และ report ให้ตรงขอบเขต ดู JSON และ exit status ร่วมกันเพื่อแยกผลตรวจจาก target ที่ไม่ปรากฏ

## ช่องว่างสำคัญ

As-Is G4 และคู่มือเก่าใช้คำอธิบาย strict/core คนละจังหวะกับ checkout ปัจจุบัน G1–G3 รอหลักฐานปฏิบัติการและเจ้าของตัดสิน

## คำตัดสิน

`invest` · ใช้ซ้ำได้หลาย workflow ทบทวนเมื่อเจ้าของเปลี่ยนขอบเขตหรืออนุมัติช่องทางใช้งานใหม่

## ขั้นต่อไป

ให้ Maintainer เทียบชื่อ strict/core ที่เอกสารอ้างกับ Taskfile และกำหนด evidence ของ standalone, owner และ release review

## การอนุมัติ

Product Owner · รอพิจารณา · วันและผู้ลงนามรอบันทึก

## แหล่งข้อมูล

- [Owner README](../README.md)
- [As-Is / To-Be](../docs/diagrams/01-business-process.md)
- [Product source](../PRODUCT.md)
