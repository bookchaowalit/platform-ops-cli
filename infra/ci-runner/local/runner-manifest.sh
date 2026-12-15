#!/usr/bin/env bash
# Load the checked-in inventory and optional repository-scoped additions.
load_runner_manifest() {
  local base=$1
  local config=${XDG_CONFIG_HOME:-$HOME/.config}/platform-ops-cli/ci-runner
  local private=${CI_RUNNER_EXTRA_MANIFEST:-$config/${base##*/}}
  local -a files=("$base") specs=() entries=()
  local -A names=()
  local LC_ALL=C
  local spec_pattern='^([a-z0-9][a-z0-9-]*)=https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*(/([A-Za-z0-9_.-]+))?$'
  local file kind=base line line_number spec name repo

  if [[ -n ${CI_RUNNER_EXTRA_MANIFEST:-} || -e $private || -L $private ]]; then
    files+=("$private")
  fi
  RUNNER_BASE_COUNT=0
  for file in "${files[@]}"; do
    if [[ ! -f $file || ! -r $file ]]; then
      printf 'Cannot read %s manifest.\n' "$kind" >&2
      return 1
    fi
    line_number=0
    while IFS= read -r line || [[ -n $line ]]; do
      line_number=$((line_number + 1))
      line=${line%$'\r'}
      [[ ! $line =~ ^[[:space:]]*(#|$) ]] || continue
      IFS=$' \t' read -r -a entries <<< "$line"
      for spec in "${entries[@]}"; do
        if [[ ! $spec =~ $spec_pattern ]]; then
          printf 'Invalid runner entry in %s manifest at line %s.\n' "$kind" "$line_number" >&2
          return 1
        fi
        name=${BASH_REMATCH[1]}
        repo=${BASH_REMATCH[3]}
        if [[ $repo == . || $repo == .. || ( $kind == private && -z $repo ) ]]; then
          printf 'Invalid repository scope in %s manifest at line %s.\n' "$kind" "$line_number" >&2
          return 1
        fi
        if [[ -n ${names[$name]:-} ]]; then
          printf 'Duplicate runner name in %s manifest at line %s.\n' "$kind" "$line_number" >&2
          return 1
        fi
        names[$name]=1
        specs+=("$spec")
      done
    done < "$file" || return 1
    if [[ $kind == base ]]; then
      RUNNER_BASE_COUNT=${#specs[@]}
      if [[ $RUNNER_BASE_COUNT -eq 0 ]]; then
        printf 'The base runner manifest is empty.\n' >&2
        return 1
      fi
      kind=private
    fi
  done
  RUNNER_TOTAL=${#specs[@]}
  RUNNER_SLOTS=$(sed -n 's/^ARG RUNNER_SLOTS=\([1-9][0-9]*\)$/\1/p' "${base%/*}/../Dockerfile")
  if [[ ! $RUNNER_SLOTS =~ ^[1-9][0-9]*$ || $RUNNER_TOTAL -gt $RUNNER_SLOTS ]]; then
    printf 'Runner manifest exceeds the default image capacity, or the slot count is unavailable.\n' >&2
    return 1
  fi
  # nosemgrep: bash.lang.security.ifs-tampering.ifs-tampering -- local scopes IFS to this function; it only joins the validated runner specs
  local IFS=' '
  RUNNERS="${specs[*]}"
}

print_runner_plan() {
  if [[ -n ${RUNNER_ONLY_FILE:-} ]]; then
    printf 'labels=%s\nonly=%s total=%s slots=%s\n' "$LABELS" "${RUNNER_ONLY_FILE##*/}" "$RUNNER_TOTAL" "$RUNNER_SLOTS"
    return
  fi
  printf 'labels=%s\nbase=%s extra=%s total=%s slots=%s\n' "$LABELS" "$RUNNER_BASE_COUNT" \
    "$((RUNNER_TOTAL - RUNNER_BASE_COUNT))" "$RUNNER_TOTAL" "$RUNNER_SLOTS"
}
