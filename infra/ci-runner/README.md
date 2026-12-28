# Private-repo CI runner (Railway)

Public repositories keep using GitHub-hosted runners. Private repositories run on this
self-hosted runner so they do not consume paid GitHub Actions minutes.

- Image: `myoung34/github-runner` (Ubuntu 24.04) plus PostgreSQL 17 for test databases.
- Host: Railway project `ci-runners`, one service per runner scope.
- Labels: `self-hosted, linux, x64, railway`. Workflows use
  `runs-on: [self-hosted, linux, x64, railway]`.
- Docker is not available inside Railway containers, so `services:` containers do not work.
  Start the database with a step: `run: start-postgres` and connect to
  `postgresql://postgres@127.0.0.1:5432/postgres`.

## Local primary, Railway fallback (since 2026-11-03)

The owner's machine is now the primary host for every runner below (owner decision 2026-11-03,
replacing "never local" for CI: local runs are free, Railway runner-multi cost about $14 a month,
almost all of it idle memory). `local/run.sh up` builds this image and runs the same `RUNNERS`
(`local/runners.txt`, same names and order) in one Docker container named `ci-runner-local`:
runners `local-<name>`, labels `self-hosted,linux,x64,railway,local`, so no workflow changes. The
container has an 8 GB / 6 CPU limit, `--restart unless-stopped`, no Docker socket and no home-directory
mount, so jobs cannot read this machine's credentials. `JOB_CLEANUP=off` keeps dependency caches
(memory is not billed locally). Registrations live in `~/.local/share/ci-runner-local/config`.

**Host moved to Fedora (2026-11-10).** The container now runs on the Fedora homelab box
(`192.168.152.12`, Ryzen 7 4700U, 8 threads, 15 GiB), not on the workstation, so CI keeps
running when the workstation is off or rebooting into Windows. It has a 12 GB / 7 CPU limit and the
volume is mounted with `:Z` (SELinux). Fedora is set up as a server: the sleep, suspend and hibernate
targets are masked, the lid switch is ignored, it boots to `multi-user.target`, and Docker is enabled at
boot. The registrations were moved, not re-created (the same 29 `local-<name>` runner IDs). The old
workstation state is kept, but not used, at `~/.local/share/ci-runner-local.moved-to-fedora-2026-11-10`.
Drive Fedora from the workstation with the header of `local/run.sh`
(`DOCKER_HOST=ssh://bookchaowalit@192.168.152.12 CI_RUNNER_MEMORY=12g CI_RUNNER_CPUS=7 CI_RUNNER_SELINUX=1`,
with `~/.ssh/homelab_ed25519` in `ssh-agent`). Never run the container on two hosts at once.
The list on main (`local/runners.txt`) is the only source: Fedora had an old copy at `~/ci-runner` from
2026-11-10 that no longer matched the running container; it was renamed `~/ci-runner.stale-2026-12-11` on
2026-12-11. If the workstation has no docker CLI or `homelab_ed25519`, copy this folder to the host and run
`./run.sh up` there with the same variables (nothing new to register means no GitHub token is needed).
`up` rebuilds the image first (about 10 min on Fedora) and only then replaces the container, so check
that no job is running (`docker exec <container> pgrep -f Runner.Worker`) just before it.

**Retired 2026-12-11 (audit EDG-12):** architecture-docs, knowledge-base, venture-freelance-dev,
venture-saas and game-live-race (archived) and azure-migration-design (deleted) were removed from
`local/runners.txt` on both instances. Their saved registrations stay in the config volumes; GitHub drops
offline runners on its own.

**Railway stopped (owner decision 2026-11-10):** "use the VM runners, not Railway, to save cost".
`railway down -s runner-multi` was run, so all 29 `railway-*` runners are offline. The volume and
registrations are kept. A CI rerun afterwards ran all 5 architecture-docs jobs on `local-architecture-docs`.
Each repository now has **one** runner, so its jobs run one after another (that run took 12 minutes in a row,
where it ran in parallel before). If Fedora is down, jobs wait in the queue (up to 24 h) until it is back, or
until someone runs `railway redeploy -s runner-multi` by hand. The watchdog below can do that restart on its
own only after the owner sets `RAILWAY_TOKEN`.

**Two runners per repository (2026-11-10):** a second container `ci-runner-local-2` runs the same
`local/runners.txt` as `local2-<name>`, with its own registrations in `~/.local/share/ci-runner-local-2/config`
(`CI_RUNNER_INSTANCE=2 ... ./run.sh up`). Both containers are limited to 6 GB each (12 GB of Fedora's 15)
and 7 CPU each. The architecture-docs CI went from 12 min (all jobs one after another) to 7 min (two at a
time). Adding a runner means running `run.sh up` for both instances.

**Instance 2 moved to asus-pve (2026-12-10, owner decision):** Fedora (Ryzen 7 4700U, 8 threads) ran both
containers at load 8 and 70 °C while asus-pve (Ryzen 5 7535HS, 12 threads) averaged 0.8 % CPU. `ci-runner-local-2`
now runs in VM 210 `vivobook-s14-ci-runner` on asus-pve (SSH alias `ci-s14`, user `ci`, Docker from apt,
4200 MB / 6 CPU, VM 6 GiB with balloon floor 5 GiB, firewall group `client-dev`: internet only, no home LAN). The
registrations were copied from Fedora unchanged (same `local2-*` names, no new tokens). On Fedora the old
container is stopped with restart policy `no` and kept for rollback: to go back, stop the one on `ci-s14`
first with `DOCKER_HOST=ssh://ci-s14 CI_RUNNER_INSTANCE=2 bash local/run.sh down` (it takes the same lock as `up`, so no automatic update runs meanwhile; set
`CI_RUNNER_RECONCILE=off` or `launchctl bootout` the job while moving), then `docker update --restart unless-stopped ci-runner-local-2 && docker start ci-runner-local-2` on
Fedora. Never run both: they share registrations. The image on `ci-s14` is built there from this folder
(`~/ci-runner`).

**Docker-capable runners (2026-11-10):** `local/run-docker.sh` runs `docker-<name>` runners (labels
`self-hosted,linux,x64,docker`, list `local/runners-docker.txt`: the orgs plus private repos with a Dockerfile)
on Fedora under the unprivileged user `ci-docker` with rootless podman, as a podman Quadlet user service
`ci-runner-docker` (3 GB / 4 CPU). Jobs use that user's podman socket as `/var/run/docker.sock`
(`DOCKER_BUILDKIT=0` → podman's build API); short image names resolve to Docker Hub
(`~/.config/containers/registries.conf`), and `podman-ci-prune.timer` prunes images unused for 7 days every
Sunday. Only `platform-ci-workflows/image-scan.yml` targets them. Escape boundary = `ci-docker` (no root, no
`docker` group, home 700). One-time owner setup with sudo is in the script header.
The service runs the image **by ID** (recorded by `run-docker.sh up`), so a job that retags images in the
shared podman store cannot make a restart run its image. It is ordered after `podman.socket`.
Residual risk (accepted, single owner): all 13 runners share one container, so a job can read every
`docker-*` registration in it, and it can use the socket to stop or remove the runner container (DoS).
This is the same multi-runner trade-off as the `local`/`railway` sets. No org runner group allows public
repositories (checked 2026-11-10), so fork PRs cannot reach any of them. The stronger option, one ephemeral
(JIT) runner per job in a fresh container, is not built. Limit: a job's
`docker run -v $PWD:...` mounts the host path, not the runner container's `/_work`, so bind-mounting the
checkout into a container does not work; `docker build` (context upload) does.

**Instance 2 carries only the busy repositories (2026-12-15, owner decision):** VM 210 has 6 GiB and its
container 5 GB. 32 idle runners took about 3.5 GB and leftover checkouts in the `/_work` tmpfs another 1.3 GB,
so Chromium jobs (design-check) timed out on `local2-*` while the same jobs passed on Fedora.
`local/runners-2-only.txt` lists the runner names instance 2 runs (repositories with about one CI run a day
or more); `run.sh` and `reconcile.py` both apply it, so reconcile no longer restarts instance 2 to add the
others. Every repository keeps its instance-1 runner on Fedora. Add a name to the file when a repository
gets busy. The removed `local2-*` registrations stay offline until GitHub drops them.

**Memory limit below the VM's real memory (2026-12-25):** with the balloon the guest has 5033 MB and no
swap, so the old 5 GB (5120 MB) limit never took effect: a big `next build` used up the whole VM, which then
read the disk at 420 MB/s and answered neither SSH nor the guest agent. It hung three times that day. At
4200 MB the VM should stay up. The limit is for the whole container: when its jobs together need more, the
kernel kills a process of any one of them, so a small job can fail too; run it again. Keep `CI_RUNNER_MEMORY` at least
800 MB below `free -m` in the guest. If it hangs all the same: `timeout 8 qm agent 210 ping` on asus-pve
fails; read `pvenode task list --vmid 210 --source all` first (another session may be acting or have just
acted), ping once more, and reset with `qm reset 210` only when `ssh ci-s14 uptime` gets no answer either:
a stopped guest agent alone is not a hang, and a reset cuts running jobs. To raise the limit again, first raise the VM's balloon
minimum (not only `memory`) until `free -m` shows 800 MB more than the new limit, then in the guest (`ssh ci-s14`):
`docker update --memory 5g --memory-swap 5g ci-runner-local-2`, and use the same `CI_RUNNER_MEMORY` the next
time the container is made (`local/run.sh`).

**Work folder on disk on VM 210 (2026-12-28):** `/_work` of `ci-runner-local-2` is on the VM's disk, as on
Fedora. A runner's last checkout stays until its next job, whose checkout step cleans it. Files a job writes
outside its checkout can stay longer, until the container is replaced. Seen on 2026-12-28: 2.4 GB for Fedora's
39 runners; the VM had 60 GB free. Nothing limits the folder, so look at it when the disk fills (Check below).

- Why: from 2026-12-11 `/_work` was a 2 GB tmpfs, to spare asus-pve's only SSD the 140-300 GB a day that jobs
  wrote. The last checkouts of all 13 runners filled it (1.6-1.8 GB on 2026-12-28) and jobs failed in "Set up
  job" with "No space left on device". It also took about half of the container's 4200 MB: 12 processes were
  killed for memory in under three days. And the SSD was not spared: the VM wrote about 470 GB a day all the
  same (temp folders, `/tmp`, caches).
- Move a container that still has the tmpfs (new code alone does not: reconcile.py keeps the setting of the
  running container): `run.sh up` with the settings in the header of `local/run.sh`, `CI_RUNNER_WORK_TMPFS`
  unset and `CI_RUNNER_IDLE_WAIT=1800`.
- To write less, new files on the VM are due for writing to disk after about 10 minutes instead of 30 seconds
  (`local/vm210-sysctl.conf`, installed there as `/etc/sysctl.d/90-ci-runner.conf`, for the whole VM). Many temp
  files are gone by then and are not written. It is no promise: the kernel may write a little later, and writes earlier when much is
  waiting, when memory runs short or when a program asks for it (`fsync`). The price: a crash of the VM loses
  the last minutes of files that were not yet written.
- Check: `docker exec ci-runner-local-2 sh -c 'df -h /_work; du -sh /_work'` and
  `docker exec ci-runner-local-2 grep oom_kill /sys/fs/cgroup/memory.events` (0 in a new container).
- Undo: `run.sh up` with the settings in the header of `local/run.sh` plus `CI_RUNNER_WORK_TMPFS=2g` and
  `CI_RUNNER_IDLE_WAIT=1800` (reconcile.py keeps whichever the running container has). In the VM, put the
  defaults back in the sysctl file (`vm.dirty_expire_centisecs = 3000`, `vm.dirty_background_ratio = 10`,
  `vm.dirty_ratio = 20`) and run `sudo sysctl --system`.

**Temp folders on disk (2026-12-12), only with `CI_RUNNER_WORK_TMPFS`:** with the tmpfs, `run.sh up` also bind-mounts
`$STATE/temp/<name>` on disk over each runner's temp folder `/_work/<name>/_temp` (`RUNNER_TEMP`). Trivy fs (`platform-ci-workflows`
`security.yml`) unpacks its ~1 GB vulnerability DB in `RUNNER_TEMP`: two of those jobs at once filled
the 2 GB tmpfs (sales-crm PR 33, 2026-12-11: "No space left on device" while restoring the DB, then
three failed downloads). The checkouts stay in RAM; the runner empties `_temp` at the start and end of
each job. It must be a mount, not a symlink: the first version (#61) linked `_temp` to a Docker volume,
and the runner skips emptying a `_temp` that is a symlink, so files piled up between jobs. The cost is SSD writes again for what lands in `_temp`, about 1 GB per Trivy
fs job.

Railway runner-multi keeps its `railway-<name>` registrations as the fallback.
`.github/workflows/ci-runner-failover.yml` (every 10 minutes, GitHub-hosted, environment
`ci-runner-failover`) runs `infra/scripts/platform/ci_runner_failover.py`: if the first runner in
`local/runners.txt` is offline for longer than a 3-minute grace period, it restarts runner-multi's deployment
(`deploymentRestart`, runners online in about 65 s, measured 2026-11-03) and sends a Telegram alert. Once
the local runner is back and no `railway-*` runner is busy, it stops runner-multi again (`deploymentStop`,
volume and registrations kept). A job queued while both hosts are down waits for the fallback, because GitHub
queues self-hosted jobs for up to 24 hours. Both hosts take jobs while both are up (GitHub has no runner
priority).

### Add a repository to the homelab runners

Keep local-only private repository additions in the operator's config directory. Store entries for
the two standard instances in `${XDG_CONFIG_HOME:-$HOME/.config}/platform-ops-cli/ci-runner/runners.txt`
and entries for the Docker-capable instance in `runners-docker.txt` in the same directory.
Use `name=https://github.com/owner/repo`, the same form as the checked-in lists. Assign a unique,
stable runner name to each registration. A saved registration belongs to that name and original target.
Keep these files private to the operator and use the same files for every homelab controller.

`local/run.sh plan` and `local/run-docker.sh plan` show the labels, counts and default image capacity.
They validate names and repository scopes without contacting GitHub or the host. The `up` and `status`
commands use the same inputs. To select an additions file explicitly for an invocation, set
`CI_RUNNER_EXTRA_MANIFEST` to its path. Both standard instances use the same standard additions file.

Apply changes to both standard instances and, if needed, to the Docker instance using the host setup
above. Validate the repository's GitHub runner assignments and labels before retrying its workflow.
For repositories that also use the Railway fallback, maintain the corresponding registrations and
`RUNNERS` entries separately there. The local additions files apply to the homelab only.

### Automatic: new repositories get runners on both instances (2026-12-14)

`local/reconcile.py` does the steps above for the two standard instances without anyone acting. It
looks at every private, non-archived repository of `bookchaowalit` and of the organizations that already
have an org runner in the lists (no other owner; a new organization is added by hand, see below), and counts a repository as asking for the runners when a workflow (read as
YAML) on its default branch, or on the head of an open pull request the owner opened from that repository,
names the `railway` or `local` label (any case) in a job's `runs-on` or in the `runner` input it passes to a reusable
workflow. Pull requests by anyone else do not count, and a personal repository shared with anyone
(a collaborator, a pending invitation, or a deploy key that can write) is skipped. GitHub Apps are
not checked: the owner installs them account-wide, so they reach every runner repository alike and a
new repository adds no new writer: jobs in the shared container can read every runner's
registration, so only repositories that only the owner can push to get one on their own. Every run checks
the personal-repository entries of the additions file again: one that is no longer private and owner-only
(shared, public, archived or gone), as GitHub confirms it, is commented out of the file
(`# suspended <date> ...: name=url`; delete that prefix to put it back) and the update that follows takes
its runner off; the run says so in an `ACTION NEEDED` line and fails, so the owner hears of it. A GitHub
error stops the run with nothing changed. The runner comes off at the next swap, which waits for the
instance to be idle like any update; to cut it off at once, remove the runner in the repository's
settings (Actions > Runners). A repository that no entry covers (its own, or its organization's org runner) is appended to the
private additions file with a name made from the repository name; a name that already has a saved
registration on either host (also of a retired runner) or looks like an image slot (`slot<N>`) gets a
number added; while an instance is not running, nothing is added. Then each instance whose running container has another set of `RUNNERS` than the manifest
gets `run.sh up` with the settings read from that container (memory, CPUs, `/_work` tmpfs, state folder,
SELinux), so a run never changes them. After an update it waits up to 3 min for GitHub to show every
repository runner of that instance online; if not, the run fails (so `job_autorepair` hears of it) and
every later run checks again until they are (`~/.local/state/ci-runner-reconcile-verify.json`). Org
runners are not part of that check: the `gh` login cannot list them (needs `admin:org`). One run at a
time (a lock in `~/.local/state`).

`run.sh up` with `CI_RUNNER_IDLE_WAIT=1800` (set by the reconciler) replaces the container only once no
job runs in it: it pauses the container before the last look, so no runner can take a job between the
look and the stop. A runner logs "Running job" when it takes a job and starts its worker only after GitHub
confirms it, so any job taken in the last 2 minutes also counts as busy (a short job only delays the swap). A
pause is always undone if the script stops early, and a pause left by a cut-off run is undone by the next `run.sh up` (reconcile.py only reports it). Just before
registering, run.sh runs `CI_RUNNER_PRECHECK` (reconcile.py: the owner-only check again) and stops if it
fails. Known limit: Docker resumes the container to deliver the stop, and a runner could take a queued
job in that instant; the job then fails and needs a re-run. The first update after this change stops a
container whose `multi-runner.sh` does not yet pass the stop on, so Docker waits its 10 s before killing
it and that window is longer, once. Known limit, as before this change: on SELinux (fedora) `register` relabels the config folder (`:Z`)
while the old container is paused; if registering then fails, the old container may need `run.sh up`
again. To take a repository off for good (it still asks for the runners), remove its line from the additions
file and put `owner/name` in `skip.txt` beside it. `up` and `down` hold a lock while they run (a container named `<container>.lock`; creating a name
is atomic in Docker, so it works from any machine); one left by a cut-off run is named in the error:
`docker rm <container>.lock`. In automatic mode `up` replaces only a running container: one
stopped meanwhile (to move the runners elsewhere) is left alone.
Registration runs only after that wait, so its `:Z` relabel (SELinux) never happens under a container that
keeps running. A Docker that cannot be read (not "no such container") stops the run with nothing changed. Up to
30 min, then exit 75 and the next run tries again; new registrations are kept).
For every `up`, the old container is stopped and kept as `<container>.previous` until the new one has run
for `CI_RUNNER_START_CHECK` seconds (default 30) without a restart. If the new one does not start or is
stopped then (no job can be lost), the old one is put back (and the run says so loudly if even that fails);
if it restarted once but runs (not restarting), it stays (its runners may hold jobs) and the run fails. The old container is renamed
before it is stopped (`multi-runner.sh` passes the stop on to every runner, so each ends its GitHub
session cleanly and takes no new job), so a run cut off after the rename leaves `<container>.previous` and no `<container>`:
the next reconcile run names it in an `ACTION NEEDED` line with the commands to keep one, and leaves that
instance alone until it is cleared (it never swaps containers itself: a stop or a `run.sh up` by hand
looks the same). A container left paused, or a Docker state it cannot read, is handled the same way. An instance stays on the to-verify list from before its update until
GitHub shows its runners online.

- Dry run (default): `python3 local/reconcile.py`. Apply: `--apply`.
- It runs on the Mac mini every 30 minutes as launchd job `com.bookchaowalit.ci-runner-reconcile`
  (it reaches the hosts over Tailscale, `fedora-ts` and `ci-s14-ts` (an ssh alias that jumps via
`asus-pve-ts`), because macOS gives a launchd job's Python no Local Network permission; install with
`python3 local/reconcile.py --install-schedule`; run it again after an update that changes the job's settings, such as this Tailscale one, since the job pulls new code but not a new plist; the additions file in use then is written
into the job), from a main-only copy of this repository
  at `~/.local/share/bookchaowalit/platform-ops-cli` that it updates before each run. Log:
  `~/Library/Logs/ci-runner-reconcile.log`. A failed run (a container not running, `run.sh up` failing)
  exits 1, which `job_autorepair` picks up. Off: `CI_RUNNER_RECONCILE=off`, or
  `launchctl bootout gui/$(id -u)/com.bookchaowalit.ci-runner-reconcile`.
- It needs bash 4+ first on `PATH` (Homebrew bash), the `gh` login, the docker CLI and the SSH aliases
  `fedora` and `ci-s14`. Repository registration tokens come from the `gh` login and are never printed.
  A new organization (org runner) still needs the Infisical PAT and a hand edit of `local/runners.txt`.
- It refuses to go past the image's `RUNNER_SLOTS`; raise the slot count then.
- Removing runners stays manual: an entry dropped from a list is removed from the containers on the next
  run, but the reconciler never drops entries itself.
- The Docker-capable set (`run-docker.sh`, label `docker`) is not reconciled.

## Registration and credentials

No long-lived GitHub token is stored on Railway. Each service gets a one-hour registration
token (`RUNNER_TOKEN`) created with `gh api -X POST repos/<owner>/<repo>/actions/runners/registration-token`
(or `orgs/<org>/...` for an org-wide runner). The runner's configuration is kept on a Railway
volume mounted at `/runner-config` (`CONFIGURED_ACTIONS_RUNNER_FILES_DIR`), so restarts reuse
the registration. If the volume is lost, create a new registration token and redeploy.

Do not set `EPHEMERAL` at all: the image treats any non-empty value, including `false`, as
ephemeral, so the runner deregisters after one job. Set `DISABLE_AUTOMATIC_DEREGISTRATION=true`.
If GitHub deletes the registration (the runner was offline too long), the volume holds stale
config and the runner logs "registration has been deleted": replace the volume with an empty one,
set a fresh `RUNNER_TOKEN`, and redeploy.

Personal-account repositories (`bookchaowalit/*`) cannot use an organization runner; each needs its
own repo-scoped registration. Organization repositories share one org-scoped registration.

## Several runners in one service (`runner-multi`)

An idle runner container uses about 0.2 GB of memory (0.36 GB on average with jobs), roughly
$4 a month on Railway. To keep the cost down, new runners go into one service instead of one
service each: when `RUNNERS` is set, the image starts `multi-runner.sh`, which runs one runner per
`name=url` entry (`url` is a repository or an organization) in the same container. The image
holds sixteen runner slots hard-linked at build time, so all runners share one set of binaries and
one page cache (linking at runtime would copy every file up into the container layer and cost
about 1 GB of billed memory). Measured 2026-10-23: eight idle runners use 0.17 GB after a restart and about
0.64 GB after jobs, against 0.24 GB idle for one single-runner service.

After each job, `job-cleanup.sh` (the runner's job-completed hook) deletes the dependency caches
(`~/.cache`, `~/.npm`, `~/.local`, the tool cache) and stops the test PostgreSQL when no other job
in the container is running: Railway bills page cache as memory and an idle container never
reclaims it (2.5 GB after one sales-crm run without the hook, 0.64 GB with it). Jobs download their
dependencies again, which makes them slower; inbound traffic is not billed. The runner runs the hook
with `bash -e -o pipefail` and only accepts a `.sh` path, so every step in it must be non-fatal. Registration files are kept per runner under
`/runner-config/<name>` on the volume.

Add a runner (the service restarts and the other runners re-attach from the volume):

```bash
# one-hour registration token from the Infisical GitHub PAT (has admin:org), never printed
infisical run --projectId "$INFISICAL_PROJECT_ID" --env dev --path /github --silent -- bash -c '
  t=$(curl -sf -X POST -H "Authorization: token $GITHUB_PERSONAL_ACCESS_TOKEN" \
      https://api.github.com/repos/<owner>/<repo>/actions/runners/registration-token | jq -r .token)
  npx -y @railway/cli@latest variables -s runner-multi --skip-deploys \
      --set "RUNNERS=<existing entries> <name>=https://github.com/<owner>/<repo>" \
      --set "RUNNER_TOKEN_<NAME>=$t"'
npx -y @railway/cli@latest up --detach -s runner-multi   # from this folder
```

Redeploy only while no job is running: a job queued while the old container is shutting down can
stay queued after the new runners are online (seen 2026-10-23); cancel and re-run it.

Then delete `RUNNER_TOKEN_<NAME>` (it has expired anyway; the script also unsets every
`RUNNER_TOKEN_*` before any runner takes a job).

Trust model (accepted 2026-10-23): runners in one container share a filesystem and run jobs as root,
as the single-runner services already do, so a job could read another runner's registration on the
volume. That is acceptable only because every runner here serves the owner's own private
repositories (no outside contributors, no fork pull requests). A repository with outside
contributors, or a client repository, must not join `runner-multi`: give it its own service. If GitHub removes a registration after
the runner was offline too long, delete `/runner-config/<name>` (or the whole volume) and register
again. Peak memory is the sum of the jobs running at once, so a busy day costs more than idle.

## Services

| Service | Runner | Scope | Target |
| --- | --- | --- | --- |
| `runner-multi` | `railway-architecture-docs` | repo | `bookchaowalit/architecture-docs` |
| `runner-multi` | `railway-realestate-lead-extension` | repo | `bookchaowalit/realestate-lead-extension` |
| `runner-multi` | `railway-sales-crm` | repo | `bookchaowalit/sales-crm` |
| `runner-multi` | `railway-book-storybook` | repo | `bookchaowalit/book-storybook` |
| `runner-multi` | `railway-azure-migration-design` | repo | `bookchaowalit/azure-migration-design` |
| `runner-multi` | `railway-digital-products` | repo | `bookchaowalit/commerce-digital-products-web` |
| `runner-multi` | `railway-org-ai` | org | `bookchaowalit-ai` |
| `runner-multi` | `railway-linerichmenu` | repo | `bookchaowalit/marketing-linerichmenu-web` |
| `runner-multi` | `railway-business-catalog` | repo | `bookchaowalit/business-catalog` |
| `runner-multi` | `railway-knowledge-base` | repo | `bookchaowalit/knowledge-base` |
| `runner-multi` | `railway-media-assets` | repo | `bookchaowalit/media-assets` |
| `runner-multi` | `railway-venture-freelance-dev` | repo | `bookchaowalit/venture-freelance-dev` |
| `runner-multi` | `railway-venture-freelance-seo` | repo | `bookchaowalit/venture-freelance-seo` |
| `runner-multi` | `railway-venture-saas` | repo | `bookchaowalit/venture-saas` |
| `runner-multi` | `railway-venture-job-agency` | repo | `bookchaowalit-agency/venture-job-agency` |
| `runner-multi` | `railway-solo-empire` | repo | `bookchaowalit/solo-empire` (archived 2026-11-13; removed from `local/runners.txt`, drop from Railway `RUNNERS` on its next redeploy) |

On 2026-10-24 `commerce-digital-products-web` and `marketing-linerichmenu-web` moved from their
organizations to the personal account (Vercel Hobby refuses Git links to private organization
repositories). Their organizations had no other repository with CI, so the org runners
`org-products` and `org-website` were replaced in place in `RUNNERS` (same slots) by the repo runners
`digital-products` and `linerichmenu`. The org registrations stay on GitHub, offline, until GitHub
removes them; their saved config under `/runner-config/org-*` is kept, so putting the entries back
restores them.

On 2026-10-24 seven private docs repositories joined `runner-multi` (repo-scoped, one slot each, image
raised to sixteen slots). They only run `markdownlint-cli2`, so they add little memory. All seven have
the owner as the only collaborator, so they fit the trust model above.

On 2026-10-25 the hub `bookchaowalit/solo-empire` took the sixteenth (last) slot for its weekly
`mcp-catalog-refresh` workflow (one small Python job a week; owner is the only collaborator). The image
is now full: the next runner needs more slots in the image or a second service.

On 2026-11-03 the image went to thirty-two slots (`ARG RUNNER_SLOTS`) for thirteen more runners:
org runners `org-ar`, `org-desktop`, `org-game`, `org-products`, `org-startup`, `org-vr`, `org-mobile`,
`org-backend`, `org-agency` and `org-website` (one per organization, so every private repository in it
can run CI, starting with each org hub), and repo runners `personal-hub`, `bookchaowalit-empire` and
`ai-stack` for the personal account. Checked the same day against the trust model: every one of those
organizations has the owner as its only member and no outside collaborators, and the three personal
repositories have the owner as their only collaborator. Idle runners stay small (about 20 MB each).

On 2026-10-23 the four one-runner services (`runner-sales-crm`, `runner-book-storybook`,
`runner-azure-migration-design`, `runner-marketing-linerichmenu-web`) moved into `runner-multi` and
were stopped with `railway down` (services and volumes kept). To go back: redeploy the old service
with a fresh `RUNNER_TOKEN` and remove its entry from `RUNNERS`. Only `sales-crm` uses
`start-postgres`; the shared PostgreSQL would need one database per repository before a second
repository starts using it.

On 2026-12-07 `bookchaowalit/content-photo-api` (private; its CI had stayed queued since
2026-11-29 because no runner served it) joined `local/runners.txt` and `local/runners-docker.txt`
(owner approval 2026-12-07): runners `local-content-photo-api`, `local2-content-photo-api` and
`docker-content-photo-api` (its `image-scan.yml` job). The owner is its only collaborator, so it fits
the trust model above. Thirty of the thirty-two slots are now used. It is **not** in Railway
`RUNNERS`: runner-multi is stopped, and a registration token expires in an hour, so the fallback can
only take it on its next redeploy. Until then this repository has no fallback if Fedora is down.

On 2026-12-07 the image gained Chromium's system libraries and fonts (Dockerfile,
`playwright install-deps chromium` pinned to the design-floor checker's Playwright 1.61.0), so the
design floor check (`platform-ci-workflows` `design-floor.yml`, G3) runs on these runners with
`install-browser-deps: false`. The job still downloads the browser build its Playwright expects.
Checked as root in a throwaway container: Chromium 149 rendered a Thai page and took a screenshot;
the previous image failed with `libnspr4.so: cannot open shared object file`. The image grew from
4.5 to 5.0 GB. When the checker moves to another Playwright version, raise `PLAYWRIGHT_VERSION`.

On 2026-12-07 `bookchaowalit/content-photo-editor-web` (private; every CI run since 2026-11-30 was
queued until cancelled because no runner served it) joined `local/runners.txt` (owner approval
2026-12-07): runners `local-content-photo-editor-web` and `local2-content-photo-editor-web`. It has
no image job, so no `docker-` runner. The owner is its only collaborator. All thirty-two
slots were then used. Not in
Railway `RUNNERS` either (same reason as content-photo-api above).

On 2026-12-11 `bookchaowalit/geo-delivery-zones` and `bookchaowalit/solo-empire-content-frontend`
(both private; their new design-floor job, ADR-0007, stayed queued because no runner served them)
joined `local/runners.txt` (owner approval 2026-12-11): runners `local-<name>` and `local2-<name>`.
Neither has a Dockerfile, so no `docker-` runner. The owner is the only collaborator on both, so they fit
the trust model above. Thirty-five of forty-eight slots are used. Not in Railway `RUNNERS` (same reason
as content-photo-api above).

On 2026-12-07 the image went to forty-eight slots (`ARG RUNNER_SLOTS`): thirty-two of
forty-eight are used, so sixteen runners can join `local/runners.txt` before the next raise. Slots
are hard links in one layer, so the image size and idle memory do not change. The same rebuild moved
the `docker-` runners (`run-docker.sh up`) to the image with Chromium's libraries.

Org-scoped
registration tokens need `admin:org`: the local `gh` token lacks it, the Infisical `/github` PAT has it.
Other organizations with private repositories (`bookchaowalit-freelance` client work, the `*-hub`
repositories) have no CI workflows, so they get no runner until they do.

## Client repositories: no CI

Client repositories do not get CI/CD or a runner (owner decision, 2026-10-17): they are deployed
on the PaaS or our own servers. Their workflows are disabled with `gh workflow disable`, not
deleted, so they can be turned back on with `gh workflow enable`. Disabled on 2026-10-17:

- `bookchaowalit/{ev3-web, ev3-api, ev3-mobile, findfox-frontend, findfox-backend, findfox-mobile,
  tma-moldflow-api, tma-moldflow-web, a2n-web, a2n-api}`

`Happy-Teeth/*` are client repositories as well and get no runner. Their workflows were left enabled
because `happy-teeth-line` runs the production deploy and the hourly toothbrush-reminder cron, and
these jobs use the org's own hosted minutes.
