# Organization hub registry sync

ชุดคำสั่งนี้อัปเดต metadata จาก GitHub ให้ hub ของแต่ละ Org และ personal hub
พร้อมตรวจลิงก์ของ umbrella โดยเก็บทะเบียนไว้ใน repo เจ้าของแต่ละแห่ง

## การเรียกใช้งาน

รันจาก checkout ของ `bookchaowalit/platform-ops-cli` และระบุที่อยู่ของทะเบียน
กับโฟลเดอร์ที่เก็บ hub โดยตรง ใช้ Python standard library, Git และ GitHub CLI
ที่ล็อกอินด้วยบัญชีเจ้าของอยู่แล้ว

```bash
task hubs:sync -- --index /home/bookchaowalit/bookchaowalit-empire/registry/hubs.json --checkouts-root /home/bookchaowalit
task hubs:sync -- --index /home/bookchaowalit/bookchaowalit-empire/registry/hubs.json --checkouts-root /home/bookchaowalit --check
task hubs:sync -- --index /home/bookchaowalit/bookchaowalit-empire/registry/hubs.json --checkouts-root /home/bookchaowalit --apply --publish
```

- ค่าเริ่มต้นแสดง preview; `--check` ออกด้วย code 1 เมื่อมีข้อมูลต่างจาก GitHub
- `--apply` อัปเดตไฟล์และ commit เฉพาะไฟล์ที่กำหนด; `--publish` จึงจะ push ด้วย
- Code 2 หมายถึงมีสิ่งที่ต้องแก้ เช่น checkout มีงานค้าง, branch/remote ไม่ตรง,
  สิทธิ์ Org เปลี่ยน, GitHub อ่านไม่ได้ หรือมี Org ใหม่ที่ยังไม่ลงทะเบียน
- ถ้าข้อมูลเหมือนเดิม จะคง snapshot date และไม่สร้าง commit

## ขอบเขตข้อมูล

Umbrella เก็บเฉพาะ hub metadata และตำแหน่งไฟล์ projection ในแต่ละ hub ผ่าน
`organizations[].sync.inventory_path` และ `organizations[].sync.readme_path`

`personal_hub.sync` เป็น block ที่ไม่บังคับ ใช้กฎ path และ symlink เดียวกับ Org
ถ้ามี worker จะอ่าน `/user/repos?affiliation=owner` (PAT) หรือ `/installation/repositories`
ของ installation บนบัญชีส่วนตัว (GitHub App) แล้วเก็บเฉพาะ repo ที่
`owner.login` ตรงกับเจ้าของ personal hub (`bookchaowalit/personal-hub`)
ทะเบียนใช้ schema เดียวกับ Org โดย field `organization` เก็บชื่อบัญชีส่วนตัว และ
`inventory_scope` ระบุว่าเป็น repo ของบัญชีส่วนตัว ส่วน repo ของ Org อยู่ใน hub ของ
Org นั้น ถ้าไม่มี `sync` personal hub จะเป็นเพียง reference ที่ตรวจ metadata
ชื่อ repo ที่ขึ้นต้นด้วยจุด เช่น `bookchaowalit/.github` ใช้ได้เฉพาะส่วนชื่อ repo
ส่วนชื่อ owner และ `checkout_name` ยังห้ามขึ้นต้นด้วยจุด

Org hubs และ personal hub ใช้ทะเบียน `repository-catalog/registries/repositories.json` และส่วน
`ORG-HUB INVENTORY` ใน README ส่วน Work Hub ใช้
`repository-catalog/registries/github-repositories.json` กับ
`repository-catalog/GITHUB-REPOSITORIES.md` แยกจาก client registry เดิม
ทะเบียน GitHub นี้แสดง repo ที่อยู่ใน Org ตาม provider; client registry อาจอ้างถึง
repo ของลูกค้าที่มี owner อื่นด้วย จึงมีขอบเขตต่างกัน

Worker อ่านเฉพาะ GitHub repository metadata และไฟล์ projection ที่ตั้งค่าไว้
เก็บ archived/private repos และ default branch ตาม GitHub โดยไม่รวม hub เอง
ตรวจ owner, URL, path, symlink และ marker ก่อนเขียน ไม่อ่านเนื้อหา product หรือ
เอกสารลูกค้า และไม่รวบรวม product records มาเก็บใน umbrella

## ตัวตั้งเวลาแบบ hosted

งาน `org-hub-sync` ของ [Platform Jobs Worker](https://github.com/bookchaowalit/platform-jobs-worker/blob/main/src/jobs.ts)
ตั้งตาราง `0 2 * * *` UTC ให้เริ่มทุกวัน **09:00 Asia/Bangkok** จากนั้น worker ส่ง `workflow_dispatch`
ไปยัง **Org hub sync** ใน `.github/workflows/org-hub-sync.yml` งานรันบน GitHub-hosted runner
และผู้ดูแลเริ่มรอบเองผ่าน workflow เดียวกันได้เมื่อได้รับอนุญาต

```bash
gh workflow run org-hub-sync.yml --repo bookchaowalit/platform-ops-cli
gh run list --workflow org-hub-sync.yml --repo bookchaowalit/platform-ops-cli --limit 5
```

แต่ละ run เริ่มจากเครื่องว่าง: worker clone `bookchaowalit-empire` เข้า `$RUNNER_TEMP/hubs`
เอง (`--clone-umbrella bookchaowalit/bookchaowalit-empire`) แล้วรันด้วย
`--clone-missing --apply --publish` worker จะ clone hub ที่ยังไม่มี
checkout (default branch, single branch) ก่อนตรวจตามกฎเดิมทุกข้อ ไม่แตะ checkout ที่มีอยู่แล้ว

### Credential: GitHub App (แนะนำ) หรือ PAT สำรอง

Secret ทั้งหมดอยู่ใน environment `org-hub-sync` (อนุญาตเฉพาะ branch `main`) ตั้งด้วย stdin
โดยไม่พิมพ์ค่า ถ้ามี secret ของ App ครบทั้งสองตัว workflow จะใช้ App และไม่ส่ง PAT ให้ gh/git เลย

| Secret ใน environment | ตัวแปรที่ worker อ่าน | ใช้เมื่อ |
|---|---|---|
| `GH_APP_ID` | `GITHUB_APP_ID` | App mode |
| `GH_APP_PRIVATE_KEY` (PEM แบบ PKCS#1 หรือ PKCS#8, `\n` แบบตัวอักษรใช้ได้) | `GITHUB_APP_PRIVATE_KEY` | App mode |
| `ORG_HUB_SYNC_TOKEN` | `GH_TOKEN` | เมื่อยังไม่ตั้ง secret ของ App |

ชื่อ secret ขึ้นต้นด้วย `GH_` เพราะ GitHub ไม่ยอมให้ตั้งชื่อ secret ที่ขึ้นต้นด้วย `GITHUB_`
workflow จึงแปลงชื่อเป็น `GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY` ให้ worker ตามสัญญาเดียวกับ
consumer อื่น เฉพาะ step `Sync hubs` (ที่รัน worker อย่างเดียว) ได้รับค่าเหล่านี้ step อื่น
(checkout, ตั้งค่า Git, summary) เห็นแค่ `APP_ID_SET` / `APP_KEY_SET` ว่าตั้งครบหรือไม่
ถ้าตั้งไว้ตัวเดียว job จะล้มพร้อม `::error::`

**App mode.** App ต้องติดตั้งแบบ *All repositories* บนบัญชี `bookchaowalit` และบนทุก Org ใน
`registry/hubs.json` ของ umbrella (ตอนนี้ 11 Org: `bookchaowalit-agency`, `-ai`, `-ar`, `-backend`,
`-desktop`, `-game`, `-mobile`, `-products`, `-startup`, `-vr`, `-website`) สิทธิ์ของ App ที่ต้องมี:
**Repository: Contents (Read and write)**, **Repository: Metadata (Read)** และ
**Organization: Members (Read)** เท่านั้น ต่อ owner หนึ่งราย worker ขอ installation token สองแบบ
(JWT RS256 อายุ 9 นาที, token อายุ 1 ชั่วโมง, ขอใหม่เมื่อเหลือไม่ถึง 5 นาที):

- token อ่าน ไม่จำกัด repo: Org ได้ `{"metadata": "read", "members": "read"}` บัญชีส่วนตัวได้
  `{"metadata": "read"}` (installation บนบัญชีผู้ใช้ไม่มีสิทธิ์ระดับ Org) ใช้อ่าน `repos/<hub>`,
  `orgs/<org>/repos`, `orgs/<org>/memberships/bookchaowalit` และ `installation/repositories`
  (แทน `/user/repos`)
- token เขียน `{"contents": "write", "metadata": "read"}` จำกัดเฉพาะ repo ที่ worker เขียนของ owner
  นั้น (ส่งเป็นชื่อ repo ไม่มี owner; `bookchaowalit`: `bookchaowalit-empire` และ `personal-hub`;
  แต่ละ Org: hub ของ Org) ใช้อ่าน ref และให้ git clone/fetch/push ก่อน fast-forward umbrella
  worker ขอ token เขียนเฉพาะ umbrella ส่วน token ของ hub ขอหลังโหลด index ล่าสุดแล้ว

Git ได้ token เฉพาะ owner ที่คำสั่ง clone/fetch/push นั้นติดต่อ ผ่าน
`http.https://github.com/<owner>/.extraheader` ใน environment ของคำสั่งนั้น (`GIT_CONFIG_COUNT`/
`KEY`/`VALUE`) คำสั่งในเครื่อง (เช่น `git commit` และ hook ของมัน) ไม่ได้ token เลย fetch/push ใช้ URL
HTTPS ที่ตรวจแล้ว แม้ `origin` จะเป็น SSH จึงไม่มี token ใน remote URL, `.git/config`,
`git remote -v` หรือ log และ private key ไม่ถูกส่งต่อให้ process ลูก คำสั่ง network ปิด Git config
ระดับ global/system (`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`) เพื่อไม่ให้
`url.*.insteadOf` / `pushInsteadOf` หรือ credential helper เปลี่ยน URL หรือ credential และถ้า checkout
มี rewrite ใน config ของตัวเองจะล้มด้วย `git_url_rewrite_not_allowed` ก่อน fetch หรือก่อน commit ส่วน `gh api` ถูกบังคับ
`--hostname github.com` เพื่อไม่ให้ `GH_HOST` ส่ง token ไป host อื่น

การตรวจตัวตนแทน `/user` และ `user/memberships/orgs`: App ติดตั้งได้จากทุกบัญชี รายการ installation
จึงไม่ได้พิสูจน์ความเป็นเจ้าของ worker จึงตรวจว่า (1) มี installation ชนิด User บน `bookchaowalit`
(ติดตั้งได้เฉพาะเจ้าของบัญชี) (2) ทุก Org ในทะเบียนมี installation ชนิด Organization แบบ
All repositories (`github_app_not_installed`, `github_app_installation_not_all_repositories`) และ
(3) `GET /orgs/<org>/memberships/bookchaowalit` ต้องได้ `role: admin` และ `state: active`
ทุก Org ไม่เช่นนั้นล้มแบบ fail closed ด้วย `organization_access_changed` installation บนบัญชีที่ไม่อยู่
ในทะเบียน (เช่นคนนอกสร้าง Org ชื่อ `bookchaowalit-*` แล้วติดตั้ง App) จะถูกข้ามและแสดงใน
`skipped_installations` (`unregistered_installation`) ของรายงานภายใน โดยไม่หยุด run และไม่มีการขอ
token ให้บัญชีนั้น summary ของ workflow (public) แสดงเพียงจำนวนที่ข้าม ไม่แสดงชื่อบัญชี
ถ้าตรวจ membership ไม่ได้ (เช่น GitHub ตอบ 404 เพราะเจ้าของไม่ได้เป็นสมาชิกแล้ว) จะได้
`organization_access_changed` พร้อมชื่อ Org
ความต่างจาก PAT: App mode ไม่แจ้ง `unregistered_owned_organizations` เมื่อมี Org ใหม่ที่เจ้าของเป็น
admin แต่ยังไม่ลงทะเบียนและยังไม่ติดตั้ง App ให้เพิ่ม Org ใหม่ลงทะเบียนและติดตั้ง App เอง
Code ของ App ที่ล้มจะมี `http_status` และ `owner` ในรายงาน ไม่มี key, JWT หรือ token
ถ้าตั้ง key ผิดในโหมด `--apply` ความล้มเหลวจะถูกเขียนลง `.runtime/org-hub-sync.json` ภายใต้ lock

Infisical เก็บ `GITHUB_APP_ID` และ `GITHUB_APP_PRIVATE_KEY` ไว้ที่ path `/github-app`
ตั้งเป็น environment secret ชื่อ `GH_APP_ID` / `GH_APP_PRIVATE_KEY` ด้วย stdin:

```bash
source ~/.config/solo-empire/environment.sh
infisical run --projectId "$INFISICAL_PROJECT_ID" --env dev --path /github-app --silent -- \
  bash -c 'printf %s "$GITHUB_APP_ID" | gh secret set GH_APP_ID --env org-hub-sync --repo bookchaowalit/platform-ops-cli &&
           printf %s "$GITHUB_APP_PRIVATE_KEY" | gh secret set GH_APP_PRIVATE_KEY --env org-hub-sync --repo bookchaowalit/platform-ops-cli'
```

หลัง run แบบ App ผ่านแล้วจึงลบ `ORG_HUB_SYNC_TOKEN` ออกจาก environment

**PAT สำรอง.** `ORG_HUB_SYNC_TOKEN` ต้องเป็น classic token ของบัญชีเจ้าของ (worker ตรวจ `/user`
ว่าเป็น `bookchaowalit`) ที่มี `repo` และ `read:org` เพราะ fine-grained token ครอบได้ owner เดียว
ส่วน Org อื่นที่บัญชีเป็นสมาชิก เช่น Happy-Teeth อยู่นอกทะเบียนและ worker ไม่แตะ

```bash
source ~/.config/solo-empire/environment.sh
infisical run --projectId "$INFISICAL_PROJECT_ID" --env dev --path /github --silent -- \
  bash -c 'printf %s "$GITHUB_PERSONAL_ACCESS_TOKEN" | gh secret set ORG_HUB_SYNC_TOKEN --env org-hub-sync --repo bookchaowalit/platform-ops-cli'
```

การรันในเครื่องด้วย `task hubs:sync` ใช้ gh ที่ล็อกอินอยู่ (PAT mode) เว้นแต่ export ตัวแปร App ทั้งสองไว้
ส่วน timer ในเครื่อง (`task hubs:timer`) ใช้ gh login เสมอ เพราะ unit ไม่มีตัวแปร App installer จึงตรวจ
ความพร้อมโดยตัด `GITHUB_APP_ID` / `GITHUB_APP_PRIVATE_KEY` ออกจาก environment และ service มี
`UnsetEnvironment=GITHUB_APP_ID GITHUB_APP_PRIVATE_KEY` เพื่อไม่รับค่าจาก user manager
(เช่นหลัง `systemctl --user import-environment`)

ขั้น Summary แสดงสถานะต่อ target (`unchanged`, `updated` หรือ `blocked` พร้อม code)
และ job ล้มเมื่อมี target ที่ blocked งาน `heartbeat` ส่งผลสำเร็จ ล้มเหลว หรือถูกยกเลิกไปยัง
Uptime Worker ซึ่งตรวจรอบที่ไม่มาด้วย ผู้รับช่วงเก็บ run ID, workflow revision, ผลต่อ target
และ revision ของทะเบียนที่ตรวจจริง รายงานเต็มเก็บใน runner และ log เผยแพร่เฉพาะสถานะ
Commit ใช้ชื่อ `bookchaowalit-org-hub-sync`

## ตัวตั้งเวลาในเครื่อง (ปิดแล้ว)

User systemd timer `bookchaowalit-org-hub-sync.timer` เดิมถูกปิดหลัง hosted run แรก
ผ่าน `task hubs:timer` ยังใช้ติดตั้งใหม่ได้ในกรณีฉุกเฉิน แต่ห้ามเปิดคู่กับ workflow
เพราะ lock ป้องกัน writer ซ้อนได้เฉพาะในเครื่องเดียวกัน

```bash
systemctl --user list-timers bookchaowalit-org-hub-sync.timer
journalctl --user -u bookchaowalit-org-hub-sync.service -n 20 --no-pager
```

สถานะของ run ในเครื่องอยู่ที่ `.runtime/org-hub-sync.json` ใน umbrella ซึ่งถูก Git ignore
ไม่มี token หรือเนื้อหาเอกสารอยู่ในรายงาน

## เมื่อมีงานค้างหรือ publish ไม่ผ่าน

Worker จะข้าม hub ที่มี working tree dirty หรือ branch/remote ไม่ตรง และรายงาน
ความสำเร็จบางส่วนให้เห็นชัดเจน Checkout ที่สะอาดและตามหลังอย่างเดียวสามารถ
fast-forward ได้ใน apply mode ส่วน unpushed/diverged commits ต้องให้เจ้าของจัดการ
ถ้า push ถูกปฏิเสธ worker จะเก็บ local commit ไว้และรายงาน `git_push_failed`
ตรวจสถานะและประสานงานที่ repo เจ้าของก่อนรันใหม่ ห้าม force-push หรือทิ้งงานค้าง

เมื่อต้องหยุดงานอัตโนมัติ:

```bash
gh workflow disable org-hub-sync.yml --repo bookchaowalit/platform-ops-cli
```
