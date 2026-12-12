#!/usr/bin/env bash
# Run several GitHub Actions runners in one container to share its base memory.
# RUNNERS is a space-separated list of name=url entries, where url is a repository
# (https://github.com/<owner>/<repo>) or an organization (https://github.com/<org>).
# A runner registers once with RUNNER_TOKEN_<NAME> (name upper-cased, - becomes _);
# its registration files are then kept on the volume and reused on restart.
set -euo pipefail
export RUNNER_ALLOW_RUNASROOT=1
# Railway bills page cache, so the default hook drops caches after each job; a host that does not
# bill memory (the local primary, see local/) sets JOB_CLEANUP=off and keeps them.
if [[ ${JOB_CLEANUP:-on} != off ]]; then
  export ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/usr/local/bin/job-cleanup.sh
fi

CONFIG_ROOT=${CONFIG_ROOT:-/runner-config}
LABELS=${LABELS:-self-hosted,linux,x64,railway}
# Runner names are <prefix>-<name>, so the Railway and local registrations of a repo can coexist.
NAME_PREFIX=${RUNNER_NAME_PREFIX:-railway}
slot=0

# Register everything first, then drop the registration tokens from the environment so no job
# (all runners share this container) can read them.
specs=${RUNNERS:?set RUNNERS to name=url entries}
for spec in $specs; do
  name=${spec%%=*}
  url=${spec#*=}
  saved=$CONFIG_ROOT/$name
  # Pre-built hard-linked copies (Dockerfile) share the runner binaries; config writes new files.
  slot=$((slot + 1))
  dir=/opt/runners/slot$slot
  if [[ ! -d $dir ]]; then
    echo "$name: no runner slot $slot (the image has $(ls -d /opt/runners/slot* | wc -l))" >&2
    exit 1
  fi
  ln -sfn "$dir" "/opt/runners/$name"
  if [[ -f $saved/.runner ]]; then
    cp -p "$saved"/.[!.]* "$dir"/
  else
    var=RUNNER_TOKEN_$(tr 'a-z-' 'A-Z_' <<<"$name")
    token=${!var:-}
    if [[ -z $token ]]; then
      echo "$name: no saved registration and no $var" >&2
      exit 1
    fi
    (cd "$dir" && ./config.sh --unattended --replace --url "$url" --token "$token" \
      --name "$NAME_PREFIX-$name" --labels "$LABELS" --work "/_work/$name")
    mkdir -p "$saved"
    cp -p "$dir"/.runner "$dir"/.credentials "$dir"/.credentials_rsaparams "$saved"/
    for f in .env .path; do [[ -f $dir/$f ]] && cp -p "$dir/$f" "$saved"/; done
  fi
  chmod 700 "$saved"
done

for var in "${!RUNNER_TOKEN_@}"; do unset "$var"; done

# REGISTER_ONLY=1: register and exit, so registration tokens never sit in a long-running container.
if [[ ${REGISTER_ONLY:-} == 1 ]]; then
  echo "registered: $specs"
  exit 0
fi

for spec in $specs; do
  name=${spec%%=*}
  # RUNNER_TEMP_ROOT=<dir on disk> (local/run.sh sets it when /_work is a tmpfs): each runner's temp
  # folder /_work/<name>/_temp becomes a link to <dir>/<name>, so large temporary files (the
  # ~1 GB Trivy DB, cache archives, tool downloads) do not fill the RAM work folder. The runner
  # only ever empties _temp (contentsOnly), so the link stays for every job.
  if [[ -n ${RUNNER_TEMP_ROOT:-} ]]; then
    temp=$RUNNER_TEMP_ROOT/$name
    mkdir -p "$temp" "/_work/$name"
    find "$temp" -mindepth 1 -delete # leftovers of a job cut off by a restart
    [[ -L /_work/$name/_temp ]] || rm -rf "/_work/$name/_temp"
    ln -sfn "$temp" "/_work/$name/_temp"
  fi
  (cd "/opt/runners/$name" && exec ./run.sh) &
  echo "$name: started for ${spec#*=}"
done

# If any runner stops, exit so the host (Railway, or Docker locally) restarts the whole container.
wait -n
echo "a runner exited; restarting" >&2
exit 1
