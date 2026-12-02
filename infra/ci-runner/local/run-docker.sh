#!/usr/bin/env bash
# Docker-capable runners for image builds and image scans (label `docker`), on the Fedora homelab
# box under the unprivileged user `ci-docker` with rootless podman. Jobs talk to that user's podman
# socket as /var/run/docker.sock, so a job that breaks out of its containers is `ci-docker`: no root,
# no `docker` group, no access to other users' homes. The normal runners (run.sh, label `railway`)
# have no container engine at all; only jobs that ask for `docker` land here.
#
# Run from the workstation (gh + infisical mint the one-hour registration tokens):
#   ./run-docker.sh up       load the image, register missing runners, (re)start the service
#   ./run-docker.sh down     stop the service
#   ./run-docker.sh status   service state and each runner's GitHub status
#
# One-time host setup (owner, sudo), done 2026-11-10: user ci-docker (nologin, subuid/subgid),
# `loginctl enable-linger ci-docker`, and /etc/sudoers.d/ci-docker =
# `bookchaowalit ALL=(ci-docker) NOPASSWD: ALL` (run as that user only, never as root).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
HOST=${CI_DOCKER_HOST:-bookchaowalit@192.168.152.12}
KEY=${CI_DOCKER_KEY:-$HOME/.ssh/homelab_ed25519}
IMAGE=docker.io/library/ci-runner-local:latest
UNIT=ci-runner-docker
LABELS=self-hosted,linux,x64,docker
source "$here/runner-manifest.sh"
action=${1:-status}
case "$action" in
  plan|up|status) load_runner_manifest "$here/runners-docker.txt" ;;
esac

# cd /tmp first: sudo -u ci-docker cannot enter this user's home.
remote() { ssh -i "$KEY" -o BatchMode=yes "$HOST" "cd /tmp && $*"; }
# Commands as ci-docker, with its user systemd and podman socket.
AS='sudo -n -u ci-docker env XDG_RUNTIME_DIR=/run/user/$(id -u ci-docker) HOME=/home/ci-docker'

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

load_image() {
  # Build with the host's Docker (same context as run.sh), then copy into ci-docker's podman store.
  tar -czf - -C "$here/.." Dockerfile entrypoint.sh job-cleanup.sh multi-runner.sh start-postgres.sh |
    remote "rm -rf \$HOME/ci-runner-ctx && mkdir -p \$HOME/ci-runner-ctx && tar -xzf - -C \$HOME/ci-runner-ctx &&
      docker build -q -t ci-runner-local \$HOME/ci-runner-ctx >/dev/null &&
      docker save ci-runner-local | $AS podman load -q >/dev/null"
  # Run by image ID, not by tag: a job can retag images in this podman store, but cannot forge an ID
  # (a content hash), so a restart never picks up an image a job planted.
  IMAGE_ID=$(remote "$AS podman image inspect --format '{{.Id}}' $IMAGE")
  [[ $IMAGE_ID =~ ^[0-9a-f]{64}$ ]] || { echo "bad image id: $IMAGE_ID" >&2; exit 1; }
  echo "image loaded: ${IMAGE_ID:0:12}"
}

register() {
  local saved name token
  saved=$(remote "$AS bash -c 'mkdir -p ~/runner-config && for f in ~/runner-config/*/.runner; do [ -f \"\$f\" ] && basename \"\$(dirname \"\$f\")\"; done; true'")
  envfile=$(mktemp); chmod 600 "$envfile"
  trap 'rm -f "${envfile:-}"' EXIT
  for spec in $RUNNERS; do
    name=${spec%%=*}
    grep -qx "$name" <<<"$saved" && continue
    token=$(ghx "$(api_path "${spec#*=}")/actions/runners/registration-token" -X POST -q .token)
    [[ -n $token ]] || { echo "$name: no registration token" >&2; exit 1; }
    echo "RUNNER_TOKEN_$(tr 'a-z-' 'A-Z_' <<<"$name")=$token" >>"$envfile"
  done
  if [[ -s $envfile ]]; then
    # Tokens go over SSH stdin into a 0600 file that is deleted right after registration.
    remote "$AS bash -c 'umask 077; cat > ~/.reg.env; podman run --rm --security-opt label=disable \
      -e RUNNERS=\"$RUNNERS\" -e LABELS=$LABELS -e RUNNER_NAME_PREFIX=docker -e REGISTER_ONLY=1 \
      --env-file ~/.reg.env -v ~/runner-config:/runner-config $IMAGE_ID | tail -1; rc=\${PIPESTATUS[0]}; rm -f ~/.reg.env; exit \$rc'" <"$envfile"
  fi
  rm -f "$envfile"
}

install_unit() {
  # Quadlet unit: podman generates ci-runner-docker.service; Restart=always, starts at boot (linger).
  remote "$AS bash -c 'mkdir -p ~/.config/containers/systemd && umask 077 && cat > ~/.config/containers/systemd/$UNIT.env && cat > ~/.config/containers/systemd/$UNIT.container <<EOF
[Unit]
Description=GitHub Actions runners with a container engine (label docker)
# Jobs use the podman API socket of ci-docker; it must exist before the bind mount below.
Requires=podman.socket
After=podman.socket

[Container]
ContainerName=$UNIT
Image=$IMAGE_ID
EnvironmentFile=%h/.config/containers/systemd/$UNIT.env
# Read-write: multi-runner.sh chmods each saved registration on start (a :ro mount makes it exit).
Volume=%h/runner-config:/runner-config
Volume=%t/podman/podman.sock:/var/run/docker.sock
SecurityLabelDisable=true
PodmanArgs=--memory 3g --cpus 4

[Service]
Restart=always

[Install]
WantedBy=default.target
EOF
systemctl --user enable --now podman.socket && systemctl --user daemon-reload && systemctl --user restart $UNIT.service && systemctl --user is-active $UNIT.service'" <<EOF
RUNNERS=$RUNNERS
LABELS=$LABELS
RUNNER_NAME_PREFIX=docker
JOB_CLEANUP=off
DISABLE_AUTOMATIC_DEREGISTRATION=true
DOCKER_HOST=unix:///var/run/docker.sock
DOCKER_BUILDKIT=0
EOF
}

install_prune_script() {
  # Prune script on the host, run by up and by the weekly timer. Older runner images keep the label,
  # so the filtered prune skips them: remove every labelled image except the one the unit runs (one
  # still used by a container fails rmi and is retried next week), then prune the rest.
  remote "$AS bash -c 'umask 077; mkdir -p ~/.local/bin && cat > ~/.local/bin/ci-runner-prune && chmod 700 ~/.local/bin/ci-runner-prune'" <<'SCRIPT'
#!/bin/sh
cur=$(sed -n 's/^Image=//p' "$HOME/.config/containers/systemd/ci-runner-docker.container")
# No readable image ID (unit file missing or mid-write): keep every runner image this run.
case $cur in *[!0-9a-f]*|"") echo "ci-runner-prune: unit image unreadable, runner images kept" >&2; cur=keep-all ;; esac
# Only images older than a day: up loads a new image before the unit switches to it. Known gap: the
# age is the build time, so an image loaded from an old build cache while the timer fires can still go.
[ "$cur" = keep-all ] || for id in $(podman images -q --no-trunc --filter label=io.bookchaowalit.ci-runner=keep --filter until=24h); do
  id=${id#sha256:}
  [ "$id" = "$cur" ] || podman rmi "$id" >/dev/null 2>&1 || true
done
exec podman system prune --all --force --filter until=168h --filter label!=io.bookchaowalit.ci-runner=keep
SCRIPT
}

install_prune() {
  # Refuse while the image the unit runs lacks the keep label: the filtered prune would delete it.
  local unit_image keep
  unit_image=$(remote "$AS sed -n 's/^Image=//p' /home/ci-docker/.config/containers/systemd/$UNIT.container" || true)
  # ci-docker (and so any job) can write that file: accept only a bare image ID before reusing it.
  [[ $unit_image =~ ^[0-9a-f]{64}$ ]] || { echo "unit image is not an image ID: run '$0 up' first" >&2; exit 1; }
  keep=$(remote "$AS podman image inspect --format '{{index .Labels \"io.bookchaowalit.ci-runner\"}}' $unit_image" 2>/dev/null || true)
  [[ $keep == keep ]] || { echo "the unit's image ${unit_image:0:12} has no keep label: run '$0 up' first" >&2; exit 1; }
  # Weekly: drop images, build cache and stopped containers unused for 7 days. The runner image
  # carries LABEL io.bookchaowalit.ci-runner=keep and is skipped: the timer is Persistent, so after a
  # reboot it can fire before the runner container starts, and an unfiltered prune then deleted the
  # image (2026-11-22: every docker-* runner offline until run-docker.sh up reloaded it).
  remote "$AS bash -c 'mkdir -p ~/.config/systemd/user && cat > ~/.config/systemd/user/podman-ci-prune.service <<EOF
[Unit]
Description=Prune old CI images and build cache (ci-docker)
After=$UNIT.service

[Service]
Type=oneshot
ExecStart=%h/.local/bin/ci-runner-prune
EOF
cat > ~/.config/systemd/user/podman-ci-prune.timer <<EOF
[Unit]
Description=Weekly prune of CI images (ci-docker)

[Timer]
OnCalendar=Sun 04:00 Asia/Bangkok
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload && systemctl --user enable --now podman-ci-prune.timer >/dev/null 2>&1 && systemctl --user is-enabled podman-ci-prune.timer'"
}

case "$action" in
  plan) print_runner_plan ;;
  up) load_image; register; install_unit; install_prune_script; install_prune ;;
  prune-timer) install_prune_script; install_prune ;;
  down) remote "$AS systemctl --user stop $UNIT.service" ;;
  status)
    remote "$AS systemctl --user is-active $UNIT.service" || true
    for spec in $RUNNERS; do
      ghx "$(api_path "${spec#*=}")/actions/runners" \
        -q '.runners[]|select(.name|startswith("docker-"))|"  "+.name+" "+.status+(if .busy then " busy" else "" end)'
    done
    ;;
  *) echo "usage: $0 plan|up|down|status|prune-timer" >&2; exit 2 ;;
esac
