#!/usr/bin/env bash
# Run the runner-multi image on this machine as the primary private-repo CI host. Railway's
# runner-multi stays registered and running as the fallback. Until a watchdog switches it on and
# off automatically, both hosts take jobs and Railway is not stopped.
#   ./run.sh up       build the image, register missing runners, (re)start the container
#   ./run.sh down     stop the container (Railway takes over after the watchdog notices)
#   ./run.sh status   container state and each runner's GitHub status
#
# Since 2026-11-10 the primary host is the Fedora homelab box (192.168.152.12), not the workstation.
# Run this script from the workstation (it needs gh + infisical for registration tokens) against
# Fedora's Docker over SSH:
#   eval "$(ssh-agent -s)"; ssh-add ~/.ssh/homelab_ed25519
#   DOCKER_HOST=ssh://bookchaowalit@192.168.152.12 CI_RUNNER_MEMORY=6g CI_RUNNER_CPUS=7 \
#     CI_RUNNER_SELINUX=1 ./run.sh up
# Since 2026-12-10 instance 2 runs on VM 210 on asus-pve (SSH alias ci-s14, user ci), not on Fedora:
#   DOCKER_HOST=ssh://ci-s14 CI_RUNNER_INSTANCE=2 CI_RUNNER_MEMORY=4200m CI_RUNNER_CPUS=6 \
#     CI_RUNNER_STATE=/home/ci/.local/share/ci-runner-local-2 ./run.sh up
# $HOME/STATE is resolved on the workstation; the user name and home path are the same on Fedora
# (on ci-s14 they are not, hence CI_RUNNER_STATE). The workstation needs the docker CLI for this.
# Never start it on two hosts at once: both would use the same registrations.
# Since 2026-12-14 local/reconcile.py runs `up` for both instances on its own when a private repository
# asks for these runners and has none (see README); run it by hand with the same settings as above.
set -euo pipefail
# A TERM (reconcile.py's timeout) ends through the EXIT trap: unpause, release the lock.
trap 'exit 143' TERM
here=$(cd "$(dirname "$0")" && pwd)
IMAGE=ci-runner-local
# CI_RUNNER_INSTANCE=2 runs a second, independent set of the same runners (container
# ci-runner-local-2, names local2-<name>, own registrations), so each repository gets two runners
# and its jobs run in parallel. Instance 1 (unset) keeps the original names.
INSTANCE=${CI_RUNNER_INSTANCE:-}
CONTAINER=ci-runner-local${INSTANCE:+-$INSTANCE}
STATE=${CI_RUNNER_STATE:-$HOME/.local/share/ci-runner-local${INSTANCE:+-$INSTANCE}}
PREFIX=local${INSTANCE}
LABELS=self-hosted,linux,x64,railway,local
source "$here/runner-manifest.sh"
action=${1:-status}
case "$action" in
  plan|up|status) load_runner_manifest "$here/runners.txt" ;;
esac
# runners-<instance>-only.txt keeps only the runner names it lists on that instance (reconcile.py reads
# the same file). Instance 2 lives on VM 210 (6 GiB): 32 idle runners took ~3.5 GB of its 5 GB
# container and Chromium jobs timed out (2026-12-15), so it carries only the busy repositories;
# every repository still has its instance-1 runner on Fedora.
ONLY=$here/runners${INSTANCE:+-$INSTANCE}-only.txt
if [[ ${RUNNERS:-} && -f $ONLY ]]; then
  keep=$(tr -d "\r" < "$ONLY" | sed -e "s/#.*//" | tr -s "[:blank:]" "\n" | grep -v "^$" || true)
  kept=()
  for spec in $RUNNERS; do
    grep -qx "${spec%%=*}" <<<"$keep" && kept+=("$spec")
  done
  for name in $keep; do
    # A name no longer in the manifest (taken off, or suspended by reconcile) is skipped, never kept.
    [[ " ${kept[*]} " == *" $name="* ]] || echo "${ONLY##*/}: $name is not in the manifest; skipped" >&2
  done
  if [[ ${#kept[@]} -eq 0 ]]; then
    echo "${ONLY##*/}: no runner of the manifest left for this instance" >&2
    exit 1
  fi
  RUNNERS="${kept[*]}"
  RUNNER_TOTAL=${#kept[@]}
  # shellcheck disable=SC2034  # read by print_runner_plan (runner-manifest.sh)
  RUNNER_ONLY_FILE=$ONLY
fi
MEMORY=${CI_RUNNER_MEMORY:-8g}
CPUS=${CI_RUNNER_CPUS:-6}
# SELinux hosts (Fedora) need the volume relabelled for the container.
RW=${CI_RUNNER_SELINUX:+:Z}
# The job work folder /_work is on disk. CI_RUNNER_WORK_TMPFS=<size> keeps it in RAM instead: VM 210 ran
# so from 2026-12-11 to 2026-12-28 to spare its host SSD, but the runners' last checkouts filled it ("No
# space left on device") and it took half of the container's memory (README "Work folder on disk"). The
# tmpfs counts toward --memory, so keep it well below that.
# With the tmpfs, each runner's temp folder (/_work/<name>/_temp, RUNNER_TEMP) is a bind mount of
# $STATE/temp/<name> on disk: one Trivy fs job unpacks a ~1 GB vulnerability DB there, and two at once
# filled the 2 GB tmpfs ("No space left on device", sales-crm PR 33, 2026-12-11). A mount, not a
# symlink: the runner refuses to empty a _temp that is a symlink (IOUtil.Enumerate asserts it is not
# a reparse point), so files piled up between jobs (2026-12-12).
WORK_TMPFS=${CI_RUNNER_WORK_TMPFS:-}
RO=:ro${CI_RUNNER_SELINUX:+,Z}

# GitHub API call with the right credentials: repo paths via the local gh token, org paths via
# the Infisical /github PAT. Extra arguments go to gh api.
ghx() {
  local path=$1; shift
  if [[ $path == repos/* ]]; then
    gh api "$path" "$@"
  else
    infisical run --projectId "$INFISICAL_PROJECT_ID" --env dev --path /github --silent -- \
      bash -c 'GH_TOKEN=$GITHUB_PERSONAL_ACCESS_TOKEN exec gh api "$@"' _ "$path" "$@"
  fi
}

api_path() {
  local path=${1#https://github.com/}
  [[ $path == */* ]] && echo "repos/$path" || echo "orgs/$path"
}

# Extra clean-up for an early exit (up sets it while the old container is paused).
on_exit() { :; }
# One `up` or `down` at a time per instance, from any machine: a container named <container>.lock is the
# lock (creating a name is atomic in Docker). Released on exit; one left by a cut-off run is named in
# the error and removed by hand (docker rm <container>.lock).
LOCK=$CONTAINER.lock
lock_held=""
take_lock() {
  local out image
  # The image of the container itself when there is one (its tag may be gone), else the tag.
  image=$(docker inspect --type container -f '{{.Image}}' "$CONTAINER" 2>/dev/null) || image=$IMAGE
  if ! out=$(docker create --name "$LOCK" --label ci-runner-lock=1 "$image" true 2>&1); then
    # `down` (soft) still stops when the lock cannot be made for another reason (no image, say):
    # stopping must always work. Only a lock someone holds stops it.
    if [[ ${1:-} == soft && $out != *"already in use"* ]]; then
      echo "$CONTAINER: no lock (${out:0:120}); stopping anyway" >&2
      return 0
    fi
    echo "$CONTAINER: another up or down holds $LOCK (if none runs, docker rm $LOCK): ${out:0:200}" >&2
    exit 1
  fi
  lock_held=1
}
drop_lock() { [[ -z $lock_held ]] || docker rm "$LOCK" >/dev/null 2>&1 || true; }

register() {
  local name saved token
  # Saved registrations are root-owned 0700 inside the volume, so list them from a container.
  saved=$(docker run --rm --entrypoint sh -v "$STATE/config:/c$RO" "$IMAGE" \
    -c 'for f in /c/*/.runner; do [ -f "$f" ] && basename "$(dirname "$f")"; done; true')
  envfile=$(mktemp); chmod 600 "$envfile"
  trap 'rm -f "$envfile"; on_exit; drop_lock' EXIT
  for spec in $RUNNERS; do
    name=${spec%%=*}
    grep -qx "$name" <<<"$saved" && continue
    # One-hour registration token, never printed.
    token=$(ghx "$(api_path "${spec#*=}")/actions/runners/registration-token" -X POST -q .token)
    [[ -n $token ]] || { echo "$name: no registration token" >&2; exit 1; }
    echo "RUNNER_TOKEN_$(tr 'a-z-' 'A-Z_' <<<"$name")=$token" >>"$envfile"
  done
  if [[ -s $envfile ]]; then
    docker run --rm "${common[@]}" -e REGISTER_ONLY=1 --env-file "$envfile" "$IMAGE"
  fi
  rm -f "$envfile"
}

case "$action" in
  plan) print_runner_plan ;;
  up)
    common=(-e RUNNERS="$RUNNERS" -e LABELS="$LABELS" -e RUNNER_NAME_PREFIX="$PREFIX" -e JOB_CLEANUP=off
      -e DISABLE_AUTOMATIC_DEREGISTRATION=true -v "$STATE/config:/runner-config$RW")
    # On a remote DOCKER_HOST the bind path must already exist there (Docker creates it root-owned otherwise).
    if [[ -z ${DOCKER_HOST:-} ]]; then mkdir -p "$STATE/config"; fi
    # The ID of this build is used from here on: another checkout's build may move the tag meanwhile.
    IMAGE=$(docker build -q -t "$IMAGE" "$here/..")
    take_lock
    trap drop_lock EXIT
    # The container's state: "true"/"false" when it exists, "" when there is none; stop on any other
    # error, so a Docker that cannot be read is never taken for "no container".
    state_of() {
      local out
      if out=$(docker inspect --type container -f "$2" "$1" 2>&1); then
        printf '%s' "$out"
      elif grep -q "No such container" <<<"$out"; then
        printf ''
      else
        echo "$1: cannot read the container state: ${out:0:200}" >&2
        exit 1
      fi
    }
    running=$(state_of "$CONTAINER" '{{.State.Running}}') || exit 1
    # CI_RUNNER_EXPECT_ID: the container the caller read its settings from; a different one (another
    # update finished meanwhile) stops here, so those settings never overwrite newer ones.
    if [[ -n ${CI_RUNNER_EXPECT_ID:-} ]] &&
        [[ $(state_of "$CONTAINER" '{{.Id}}' || echo unreadable) != "$CI_RUNNER_EXPECT_ID" ]]; then
      echo "$CONTAINER: changed since it was read; not replaced (the next run reads it again)" >&2
      exit 1
    fi
    # CI_RUNNER_PRECHECK: a command run once, after the idle wait and before the container is paused
    # for the swap (so a slow check never holds the runners); non-zero stops here. reconcile.py checks
    # again that every repository is still owner-only. It is given the exact list as RUNNERS.
    prechecked=""
    precheck() {
      [[ -z $prechecked && -n ${CI_RUNNER_PRECHECK:-} ]] || return 0
      if ! RUNNERS="$RUNNERS" bash -c "$CI_RUNNER_PRECHECK"; then
        echo "$CONTAINER: the pre-check failed; container not replaced" >&2
        exit 1
      fi
      prechecked=1
    }
    # A <container>.previous left by a cut-off run is the owner's to settle first (keep the old one or
    # the new one): starting another container next to it could run the same registrations twice.
    leftover=$(state_of "$CONTAINER.previous" '{{.State.Running}}') || exit 1
    if [[ -n $leftover ]]; then
      echo "$CONTAINER.previous exists (a cut-off update): remove it or rename it back first" >&2
      exit 1
    fi
    # CI_RUNNER_IDLE_WAIT=<seconds>: replace the container only once no job runs in it, waiting up
    # to that long (local/reconcile.py sets it). It is paused before the last look, so no runner can
    # take a job between the look and the stop. A runner logs "Running job" when it takes a job and
    # starts its worker only after GitHub confirms it, so any job taken in the last 2 minutes also counts
    # as busy (a short job only delays the swap). Exit 75 if still busy. Registration runs
    # after this (while paused), so its :Z relabel of the config folder (SELinux) never happens under a
    # container that keeps running. Unset: replace at once, as before.
    # Automatic mode (CI_RUNNER_IDLE_WAIT set) only replaces a running container: one stopped meanwhile
    # (for example to move the runners to another host) is left alone.
    if [[ -n ${CI_RUNNER_IDLE_WAIT:-} && $running != true ]]; then
      echo "$CONTAINER: not running (stopped by someone?); not replaced" >&2
      exit 1
    fi
    if [[ -n ${CI_RUNNER_IDLE_WAIT:-} && $running == true ]]; then
      deadline=$((SECONDS + CI_RUNNER_IDLE_WAIT))
      # docker top reads the processes from the host, also while paused; a failed read counts as busy.
      # 0 idle, 1 busy, 2 Docker could not be read (counted as busy, but reported apart at the end).
      unreadable=""
      idle() {
        local p l
        if ! p=$(docker top "$CONTAINER" -eo pid,args 2>/dev/null) ||
            ! l=$(docker logs --since 120s "$CONTAINER" 2>&1); then
          unreadable=1
          return 2
        fi
        unreadable=""
        ! grep -q Runner.Worker <<<"$p" && ! grep -q "Running job" <<<"$l"
      }
      # Never leave it paused: unpause on any exit before the stop, and undo a pause a cut-off run left.
      # By ID, which a rename does not change (a TERM just after the rename still finds it).
      cid=$(state_of "$CONTAINER" '{{.Id}}') || exit 1
      on_exit() { docker unpause "$cid" >/dev/null 2>&1 || true; }
      trap 'on_exit; drop_lock' EXIT
      docker unpause "$CONTAINER" >/dev/null 2>&1 || true
      while :; do
        if idle; then
          precheck
          docker pause "$CONTAINER" >/dev/null
          idle && break
          docker unpause "$CONTAINER" >/dev/null
          prechecked=""  # a job came in: the next try checks again (it may be much later)
        fi
        if (( SECONDS >= deadline )); then
          if [[ -n $unreadable ]]; then
            echo "$CONTAINER: cannot read its processes or logs; container not replaced" >&2
            exit 1
          fi
          echo "$CONTAINER: a job is still running; container not replaced" >&2
          exit 75
        fi
        sleep 15
      done
    fi
    precheck
    register
    # Keep the old container (stopped, renamed) until the new one runs, and put it back if it does not.
    # Renamed first, then stopped: a run cut off after the rename leaves <container>.previous and no
    # <container>, which reconcile.py reports (ACTION NEEDED) and leaves to the owner.
    previous=""
    if [[ -n $running ]]; then
      # Never removed here: a .previous that appeared since the check above belongs to another update
      # running at the same time, so the rename fails and this one stops.
      if ! docker rename "$CONTAINER" "$CONTAINER.previous"; then
        echo "$CONTAINER: cannot rename to $CONTAINER.previous (another update running?); not replaced" >&2
        exit 1
      fi
      previous=$CONTAINER.previous
      on_exit() { docker unpause "$previous" >/dev/null 2>&1 || true; }
      trap 'on_exit; drop_lock' EXIT
      docker stop "$previous" >/dev/null
      on_exit() { :; }
      trap drop_lock EXIT
    fi
    # The pre-check on the old container's own list; a list that cannot be read does not pass.
    old_list_passes() {
      [[ -n ${CI_RUNNER_PRECHECK:-} ]] || return 0
      local env list
      env=$(docker inspect --type container -f '{{range .Config.Env}}{{println .}}{{end}}' "$previous") ||
        return 1
      list=$(sed -n 's/^RUNNERS=//p' <<<"$env")
      [[ -n $list ]] && RUNNERS="$list" bash -c "$CI_RUNNER_PRECHECK"
    }
    restore() {
      # The new container runs no job (not created, stopped, or between restarts). Stop its restarts and
      # remove it without force; if it came back up meanwhile, keep it and the stopped old one.
      # An unreadable state stops here (state_of exits 1): nothing is started next to a container
      # that may be running.
      local now
      now=$(state_of "$CONTAINER" '{{.State.Running}}') || exit 1
      if [[ -n $now ]]; then
        docker update --restart no "$CONTAINER" >/dev/null 2>&1 || true
        for _ in 1 2 3 4 5 6; do
          now=$(state_of "$CONTAINER" '{{.State.Running}}') || exit 1
          [[ $now == true ]] || break
          sleep 5
        done
        if ! docker rm "$CONTAINER" >/dev/null 2>&1; then
          docker update --restart unless-stopped "$CONTAINER" >/dev/null 2>&1 || true
          echo "$CONTAINER: $1; the new container came back up: kept, the old one stays as ${previous:-none}" >&2
          exit 1
        fi
      fi
      if [[ -z $previous ]]; then
        echo "$CONTAINER: $1" >&2
      elif [[ $running != true ]] || ! old_list_passes; then
        # Stopped before this run (perhaps on purpose), or its own list no longer passes the pre-check
        # (a repository was shared and taken off): put back stopped, for the owner to decide.
        docker rename "$previous" "$CONTAINER" &&
          echo "$CONTAINER: $1; the previous container is back, stopped (start it by hand if wanted)" >&2
      # Started before the rename back: if the start fails, <container>.previous stays (reconcile.py reports it).
      elif docker start "$previous" >/dev/null && docker rename "$previous" "$CONTAINER" &&
          [[ $(docker inspect --type container -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null) == true ]]; then
        echo "$CONTAINER: $1; the previous container is back" >&2
      else
        echo "$CONTAINER: $1; PUTTING THE PREVIOUS CONTAINER BACK FAILED: no runners run here" >&2
      fi
      exit 1
    }
    # Limits keep a heavy job from starving the desktop; no Docker socket and no home mount, so
    # jobs cannot reach this machine's credentials.
    work=()
    if [[ -n $WORK_TMPFS ]]; then
      work=(--tmpfs "/_work:rw,exec,size=$WORK_TMPFS")
      for spec in $RUNNERS; do
        work+=(-v "$STATE/temp/${spec%%=*}:/_work/${spec%%=*}/_temp$RW")
      done
    fi
    if ! out=$(docker run -d --name "$CONTAINER" --restart unless-stopped --memory "$MEMORY" --cpus "$CPUS" \
        "${work[@]}" "${common[@]}" "$IMAGE" 2>&1); then
      # Put the old one back only when the new one does not exist or is not running (no jobs to lose).
      created=$(state_of "$CONTAINER" '{{.State.Running}}') || exit 1
      if [[ $created == true ]]; then
        echo "$CONTAINER: docker run failed but the new container runs; kept: ${out:0:200}" >&2
        exit 1
      fi
      restore "the new container did not start: ${out:0:200}"
    fi
    # multi-runner.sh exits when any runner stops, so a stop or restart within this time means a broken
    # runner. Stopped: no job can be lost, so the old one is put back. Running again after a restart:
    # its runners may hold jobs, so it stays, the old one is kept stopped, and the run fails.
    sleep "${CI_RUNNER_START_CHECK:-30}"
    state=$(state_of "$CONTAINER" '{{.State.Running}} {{.State.Restarting}} {{.RestartCount}}') || exit 1
    # Restarting (between two crashes) runs no job either.
    [[ $state == "true false "* ]] || restore "the new container stopped or keeps restarting"
    if [[ $state != "true false 0" ]]; then
      echo "$CONTAINER: the new container restarted; kept, the previous one stays stopped as ${previous:-none}" >&2
      exit 1
    fi
    [[ -z $previous ]] || docker rm "$previous" >/dev/null
    echo "started $CONTAINER with $RUNNER_TOTAL runners"
    ;;
  down)
    take_lock soft
    trap drop_lock EXIT
    docker stop "$CONTAINER"
    ;;
  status)
    docker ps -a --filter "name=^$CONTAINER\$" --format '{{.Names}} {{.Status}}'
    for spec in $RUNNERS; do
      ghx "$(api_path "${spec#*=}")/actions/runners" \
        -q '.runners[]|"  "+.name+" "+.status+(if .busy then " busy" else "" end)'
    done
    ;;
  *) echo "usage: $0 plan|up|down|status" >&2; exit 2 ;;
esac
