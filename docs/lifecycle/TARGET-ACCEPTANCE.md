# ตรวจรับทะเบียนความรู้และสิทธิ์ของ Owner CLI

ใช้กับผู้ดูแล CLI ผู้ถือข้อมูลของทะเบียนและ diary ผู้ดูแล service client และผู้รับมอบ [คู่มือบทบาท](./APPLICATION-ROLE-ACTIONS.md)

| ผู้ทำ | ขั้นตรวจ | หลักฐานที่ส่งต่อ |
| --- | --- | --- |
| ผู้ถือข้อมูลทะเบียน | ระบุ revision และ source ที่ใช้จริง ทวนลำดับการเลือก local copy กับ Knowledge Store space `architecture-docs` โดยตรวจชื่อและ revision ของทะเบียน | space, path, revision และผลทวนรหัสหน้าที่ตามทะเบียน |
| ผู้ดูแล CLI | ใช้ shared client อ่านเอกสารทดสอบจาก space ที่กำหนด ตรวจว่าเมื่อ local copy ไม่มี ระบบอ่าน hosted fixture ได้และไม่รับ role ID นอกทะเบียน | CLI revision, คำสั่งและผลแบบ JSON หรือ error code |
| ผู้ดูแล service client | ทวน scope ต่อคำสั่ง โดยแยกสิทธิ์อ่านทะเบียนกับเขียนเอกสารใน space ที่อนุมัติ ซ้อม `if_version` และ conflict ด้วยข้อมูลสังเคราะห์ | issuer/audience, scope, space และผล HTTP โดยละ token |
| ผู้รับมอบ | เทียบผลกับ MCP เฉพาะ tool ที่ใช้แหล่งเดียวกัน และเก็บรุ่นทะเบียนเดิมหรือ local snapshot ที่ยืนยันแล้วเพื่อคืนค่า | ผล parity เฉพาะคำสั่ง มติของผู้ถือข้อมูล และเหตุพักถ้าขอบเขต target ยังขาด |

ที่ revision `aec31e1` ผ่าน typecheck และซ้อมกับ Knowledge API บน HTTPS loopback เมื่อไม่มี local registry ฟังก์ชันโหลด role IDs อ่านจาก `architecture-docs` และปฏิเสธ ID นอกทะเบียน การแก้เอกสารใน `knowledge-base` ได้ version 2 และการเขียนซ้ำด้วย version เก่าถูกปฏิเสธ [ตัวเลือกแหล่งทะเบียน](../../infra/scripts/utils/function_share.py) · [ไคลเอนต์ Store](../../infra/scripts/utils/knowledge_store.py)

ชุด `task test` ผ่าน 128 จาก 133 scripts ในสำเนา Git ทดสอบ ยังมีผลล้มเหลวใน guard, portfolio loop และหลักฐาน role/R&D ที่ต้องตรวจต่อ `task docs:check` หยุดที่ `rnd:check` ซึ่งอ้างไฟล์หลักฐานที่ไม่มีในชุดทดสอบ พักจนเจ้าของทะเบียนและบริการ hosted ยืนยันสิทธิ์ของคำสั่งที่ใช้ พร้อมผลจากระบบเป้าหมาย [งานตรวจของ repo](../../Taskfile.yml)
