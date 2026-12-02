# ตรวจเอกสารและส่งต่องานตามบทบาท

ใช้จาก checkout ของ ops-toolkit เมื่อตรวจเอกสาร repo หรือ project และเทียบข้อกำหนดกลางกับงานส่งมอบ เก็บผลตามขอบเขตและ revision ที่ตรวจ ภายใต้สิทธิ์ของระบบเจ้าของงาน

| บทบาท | การกระทำ | ผลส่งต่อ |
|---|---|---|
| Operator / Auditor | เลือก repo, project หรือ system ID ระบุ revision และ snapshot แล้วรันตัวตรวจที่ตรงขอบเขต | คำสั่ง วันตรวจ ขอบเขต ผลจริง ลิงก์รายงาน และรายการที่ตรวจไม่ได้ |
| Role owner | ทวนหลักฐานต้นทางและแก้เอกสารตามหน้าที่ใน repo หรือ hosted space เจ้าของงาน | เอกสารรุ่นแก้ไข พร้อมเหตุผล Step ID ผลคาดหวัง หลักฐาน และผู้รับช่วง |
| Release reviewer | เทียบไฟล์กับผลทดสอบของ revision ที่ส่งมอบ ทวนสิทธิ์ ข้อที่ตรวจไม่ผ่าน ความเสี่ยง และผู้รับมอบ | ผล review ที่ผูกกับ commit หรือ document version ส่งต่อให้ authority ของด่านนั้น |
| Automation | อ่านทะเบียน ตรวจรูปแบบ และสร้างรายการช่องว่างตาม Task | JSON/HTML รหัสออก ข้อผิดพลาด และ `SKIP` สำหรับให้ operator ตีความ |
| Accountable approver | ตัดสินใจเรื่อง scope, UAT, risk, release หรือ handoff ในขอบเขตอำนาจที่กำหนด | คำตัดสินพร้อม scope/version, หลักฐาน ข้อยกเว้น และเงื่อนไขทบทวน |

## 1. ระบุซอร์สและที่เก็บผลตรวจ

ใช้ `git rev-parse --show-toplevel`, `git rev-parse HEAD` และ `git status --short` ใน repo ที่จะตรวจเพื่อบันทึก path, commit และไฟล์ที่เปลี่ยนใน working tree ระบุ path ของ sub-system เพิ่มถ้างานอยู่ในโฟลเดอร์ย่อย

จาก ops-toolkit ใช้ snapshot ในเครื่องตรวจเอกสารกลาง และตั้ง `SOLO_REGISTRY_DIR` เป็นโฟลเดอร์ `repository-catalog` ของทะเบียนที่ต้องการ ใช้ shell เดิมในทุกขั้นเพื่อให้ตัวแปร `audit_dir` ใช้ต่อได้

```bash
export SOLO_ARCHITECTURE_ROOT="$HOME/.cache/solo-empire/architecture-docs"
export SOLO_KNOWLEDGE_ROOT="$HOME/.cache/solo-empire/knowledge-base"
test -s "$SOLO_ARCHITECTURE_ROOT/.snapshot.json" &&
  test -s "$SOLO_KNOWLEDGE_ROOT/.snapshot.json"

audit_dir=$(mktemp -d "${TMPDIR:-/tmp}/solo-doc-audit.XXXXXXXX")
printf 'Audit output: %s\n' "$audit_dir"
```

ถ้า marker หาย ให้บันทึกว่ายืนยัน snapshot ไม่ได้แล้วส่งต่อผู้ดูแล snapshot หากตรวจซ้ำจากสำเนาแก้ไขของ architecture ให้ระบุ path ของสำเนาและ guard ที่ใช้ เก็บ path หรือรุ่นของ snapshot ที่ตรวจไว้กับผลเพื่อตรวจ drift ในรอบถัดไป [การหา architecture root](../../architecture/scripts/_env.py)

## 2. ตรวจรายการเอกสารที่ระบบต้องมี

ตัวอย่างใช้ `ai-doc-assistant` เป็น system ID ในทะเบียน เรียก checker ระดับ systems หนึ่งรายการแล้วอ่าน JSON จากโฟลเดอร์ผลตรวจ

```bash
test -s "${SOLO_REGISTRY_DIR:?set SOLO_REGISTRY_DIR to repository-catalog}/registries/docpack-coverage.yaml"

task docpack:check -- --scope systems --system ai-doc-assistant --json \
  > "$audit_dir/docpack.json"
docpack_status=$?
printf 'Docpack task exit: %s\n' "$docpack_status"
python3 -m json.tool "$audit_dir/docpack.json" > /dev/null
```

ตรวจว่า `total` และ ID ใน `systems` ตรงกับขอบเขตที่ขอ อ่าน `missing`, `errors`, `skipped`, `warnings` และรายละเอียด `pdf` หากต้องส่ง PDF ให้รันคำสั่งเดิมพร้อม `--require-pdf` เพื่อรวม PDF ที่ขาดหรือเก่าไว้ในเกณฑ์ สำหรับ worktree ที่อยู่คนละ path กับทะเบียน ให้ทวนไฟล์ `DOCPACK` ของ worktree นั้นโดยตรงด้วย

- พบ `missing` หรือ `errors` ให้ role owner ตรวจ tier, front matter, ไฟล์อ้างอิง และแม่แบบ แล้วรันซ้ำที่ revision ใหม่
- พบ `skipped` หรือข้อความ `SKIP` ให้ operator แก้ทะเบียนหรือ checkout แล้วรันใหม่ ตัวตรวจอาจออกด้วยรหัส 0 เมื่อทะเบียนไม่พร้อม ให้ตรวจ JSON และรายชื่อระบบควบคู่กับรหัสออก
- หากต้องตรวจหลาย repo ให้ใช้ `--scope repos` หรือ `--scope all` และเทียบรายชื่อผลกับขอบเขตที่ขอก่อนสรุปจำนวน

ผลของขั้นนี้ยืนยันรายการไฟล์ตาม tier ให้ role owner ทวนเนื้อหา สิทธิ์ และหลักฐานของขั้นงานต่อ [Task adapters](../../infra/tasks/portfolio.yml) · [Docpack checker](../../infra/scripts/utils/docpack_coverage.py)

## 3. ตรวจ As-Is / To-Be และรายการช่องว่าง

ตั้ง `target_checkout` เป็น path จากขั้น 1 ใช้ `--root` แบบชัดเจนเพื่อให้อ่าน branch ที่ตั้งใจ และใช้ `--today` เมื่อต้องการทำซ้ำตามวันที่ตรวจเดิม

```bash
test -d "${target_checkout:?set target_checkout to the repository under review}"

task report:as-is-to-be -- \
  --root "$target_checkout" \
  --out "$audit_dir/as-is-to-be" \
  --today 2026-12-02

python3 -m json.tool "$audit_dir/as-is-to-be/as-is-to-be.json" > /dev/null
```

ผลเป็น `as-is-to-be.json` และ `index.html` ตรวจ `repositories` เทียบขอบเขตที่ขอ จากนั้นอ่าน `systems`, `missing` และ `problems` รหัส 0 ยืนยันว่ารายงานถูกสร้าง ส่วนรูปแบบตามมาตรฐานให้ดู `standard` และปัญหาของระบบ ถ้า repo มีหลาย sub-system ให้เปิด `docs/diagrams/01-business-process.md` ใต้แต่ละ sub-system ด้วย ตัวรายงานอ่าน path ที่ราก checkout

ส่งไฟล์ที่ขาดและปัญหา diagram, วันที่ หรือ Gap table ให้ Business Analyst กับเจ้าของระบบทวน As-Is กับซอร์ส และ To-Be กับ baseline ที่ตกลง เมื่อจำเป็นต้องตัดสินใจ ให้บันทึก `decide` พร้อมเจ้าของและคำถามที่ต้องตอบ แล้วรันซ้ำในขอบเขตเดิม [ตัวสร้างรายงาน](../../infra/scripts/docpack/as_is_to_be_report.py)

## 4. ตรวจวงจร บทบาท และจุดส่งต่อจาก snapshot

เลือกตัวตรวจแบบเจาะจงเมื่อต้องไล่ปัญหา รันชุดรวมเมื่อต้องการหลักฐานมาตรฐานจาก snapshot ที่ระบุ

```bash
task arch:lifecycle:check
task arch:roles:check
task arch:product-delivery:check
task arch:delivery-documents:check
task arch:delivery-refinement:check
task arch:delivery-context:check

task step:role-set -- --list-profiles --json

task arch:check
```

| ผลตรวจ | อ่านอะไร | ผู้รับช่วงเมื่อพบปัญหา |
|---|---|---|
| Lifecycle และ roles | ช่วงงาน แม่แบบ กลุ่มบทบาท ขั้นย่อย และ reference ที่ประกาศ | ผู้ดูแลมาตรฐานเอกสารหรือ role registry |
| Product Delivery, documents, refinement และ context | Step ID, เจ้าของ ผู้ตรวจ authority, ชนิดเอกสาร คำถามทบทวน และ drift ของไฟล์ generated | เจ้าของนิยามของขั้นและผู้ดูแลเอกสารกลาง |
| Role-set profiles | Profile และ packs ที่ทะเบียนรองรับ เมื่อตรวจ project จริงใช้ `task step:role-set -- --scope project:book-dev:<project-slug> --json` แล้วอ่าน `role_set.status` | Project owner ทวนบทบาทที่ใช้และทะเบียนของขอบเขตนั้น |
| arch:check | ผล guards และ tests รวมข้อความเตือนหรือข้าม | Operator แก้ input ที่ไม่พร้อม เจ้าของเอกสารแก้ drift ที่ยืนยันได้ |

`not_verified` ระบุสิ่งที่ต้องใช้หลักฐานของระบบจริง ถ้า generated docs ต่างจากนิยาม ให้เจ้าของเอกสารทวน source ในสำเนาแก้ไขของ hosted space จากนั้น operator ตรวจซ้ำโดยระบุรุ่นที่ใช้ [Architecture tasks](../../architecture/Taskfile.yml) · [ตัวตรวจ Product Delivery](../../architecture/scripts/product_delivery_flow.py)

## 5. ส่ง review ให้ authority ก่อนตัดสินใจเผยแพร่

1. Operator รวม scope, commit หรือ document version, ผลตรวจ, สิ่งที่ยังไม่ได้ตรวจ, ความเสี่ยง และ owner ของแต่ละ gap ให้ reviewer เปิดผลซ้ำได้
2. Role owner ตรวจ action จริงจาก SRS หรือ runbook รวมเงื่อนไขสิทธิ์ input ผลสำเร็จ ผลปฏิเสธ และวิธีกู้คืน ในงานแก้เอกสารให้ระบุ source หรือ artifact ที่ดูเพื่อยืนยันข้อความ
3. Release reviewer เทียบหลักฐานกับ revision เดียวกันและบันทึกผล Business Acceptance, Release และการรับมอบตามด่าน ส่ง blocking findings กลับให้ role owner แก้ แล้วตรวจ revision ใหม่ สำหรับ Book Dev dispatch ให้ใช้รายงานผล review และ SHA ของรอบนั้น
4. งานเผยแพร่เอกสารกลางให้ตรวจรายการ path ด้วย `task arch:status DIR="$architecture_working_copy"` โดยตั้งตัวแปรเป็นสำเนาแก้ไขที่เตรียมไว้ จากนั้นส่งให้ผู้อนุมัติเอกสารตามนโยบาย hosted space
5. เมื่อถึง UAT หรือ production ให้ส่งหลักฐานและ known gaps ให้ authority ที่ระบุ เช่น client/business owner สำหรับ QA11 และ release authority สำหรับ REL04 ส่งต่อ rollback, recovery, post-release verification และผู้รับผิดชอบตาม runbook ให้ receiving owner

เมื่อด่านยังไม่พร้อม ให้บันทึกสถานะรอตรวจหรือ blocked พร้อมสิ่งที่ต้องแก้ ผู้รับช่วง และวิธียืนยันก่อนทบทวนใหม่ [Book Dev review และ PR gate](../diagrams/08-adr/ADR-0005-book-dev-build-review-pr-gate.md) · [คุณภาพและหลักฐานระดับแกนระบบ](../core-quality.md)
