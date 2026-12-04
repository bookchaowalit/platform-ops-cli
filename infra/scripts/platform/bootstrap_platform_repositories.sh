#!/usr/bin/env bash
# Create the local, uncommitted Book Platform repository boundaries.
# This script is intentionally offline: it does not create remotes, commit,
# push, provision infrastructure, or alter a product database.
set -euo pipefail

script_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_root/../../.." && pwd)"
template_root="$repo_root/infra/scaffolds/platform-repository"
github_root="${SOLO_BOOK_DEV_GITHUB_ROOT:-$repo_root/../../..}"
platform_root="$github_root/bookchaowalit-backend/public/book-backend"

if [[ ! -d "$template_root" ]]; then
  echo "missing scaffold template: $template_root" >&2
  exit 1
fi

# id|repository|display name|capabilities|current source paths (;-separated, or none)|source status|data owner
# Keep the source paths, source status and data owner equal to
# repository-catalog/registries/platforms.yaml (checked by
# the platform_repository_guard tests in the registry repository).
platforms=(
  "api-gateway|platform-api-gateway|API Gateway|routing, request identity, rate limiting, ingress policy|src/book_api_gateway/server.py;src/book_api_gateway/edge.py;src/book_api_gateway/routes.py;src/book_api_gateway/limiter.py;src/book_api_gateway/jwt_verify.py;src/book_api_gateway/assertion.py;routes.json|implemented-in-this-repository|none"
  "identity|platform-identity|Identity|authentication, tenant, membership, RBAC, API keys|services/platform/platform_api/routes.py;src/empire_platform/jwks.py;services/platform/migrations/0001_platform_core.sql;services/platform/migrations/0003_authorization_decision_point.sql|adjacent-domain-repository|platform-identity"
  "payment|platform-payment|Payment|payment intent, checkout, billing, ledger, reconciliation|src/platform_payment|implemented-in-this-repository|platform-payment"
  "commerce|platform-commerce|Commerce|catalog, cart, pricing, order, promotion|projects/product/engineering/book-dev/github/bookchaowalit/public/book-apps/tools/commerce-product-scraper|adjacent-domain-repository|platform-commerce"
  "logistics|platform-logistics|Logistics|carrier adapters, shipment, shipping rates, labels, tracking|none|new-boundary|platform-logistics"
  "communication|platform-communication|Communication|email, SMS, push, templates, delivery status|bookchaowalit/platform-notifications-api|adjacent-domain-repository|platform-communication"
  "media|platform-media|Media|signed upload, file metadata, object storage, image processing|src/platform_media;book_media_platform/graphics|implemented-in-this-repository|platform-media"
  "data|platform-data|Data|event ingress, lake contract, query, analytics, lineage|src/platform_data|implemented-in-this-repository|platform-data"
  "ai|platform-ai|AI|LLM gateway, model routing, budget, prompt policy, RAG|bookchaowalit/platform-ai-gateway-api|adjacent-domain-repository|platform-ai"
  "workflow|platform-workflow|Workflow|jobs, queues, schedules, retries, approvals, execution history|src/platform_workflow|implemented-in-this-repository|platform-workflow"
  "security|platform-security|Security|secret references, policy, audit, WAF controls, privacy|src/platform_security/__main__.py;src/platform_security/app.py;src/platform_security/store.py;src/platform_security/migrations.py;src/platform_security/gateway.py;src/platform_security/_edge.py|implemented-in-this-repository|platform-security"
  "observability|platform-observability|Observability|logs, metrics, traces, alerts, status|src/platform_observability/__init__.py;src/platform_observability/middleware.py;src/platform_observability/export.py;config/prometheus.yaml;config/shared-alerts.yaml;config/discovery-rbac.yaml|implemented-in-this-repository|none"
  "developer|platform-developer|Developer|repository templates, CI/CD, config, feature flags|src/platform_developer/__main__.py;src/platform_developer/app.py;src/platform_developer/store.py;src/platform_developer/migrations.py;src/platform_developer/gateway.py;Dockerfile|implemented-in-this-repository|platform-developer"
)

escape_sed() {
  printf '%s' "$1" | sed 's/[\\&|]/\\&/g'
}

render_token() {
  local file="$1"
  local token="$2"
  local value="$3"
  local escaped
  escaped="$(escape_sed "$value")"
  sed -i "s|$token|$escaped|g" "$file"
}

# Write current_implementation.source_paths as a JSON list and record who owns
# the current implementation.  Only freshly rendered contracts reach this.
render_contract_sources() {
  python3 - "$1" "$2" "$3" <<'PY'
import json
import sys

path, joined, status = sys.argv[1:4]
with open(path, encoding="utf-8") as handle:
    contract = json.load(handle)
paths = [] if joined == "none" else [item for item in joined.split(";") if item]
implementation = contract["current_implementation"]
implementation["source_path"] = paths[0] if paths else "none"
implementation["source_paths"] = paths
implementation["source_status"] = status
if status == "implemented-in-this-repository":
    implementation["repository"] = contract["repository"]
with open(path, "w", encoding="utf-8") as handle:
    json.dump(contract, handle, indent=2)
    handle.write("\n")
PY
}

copy_if_missing() {
  local source="$1"
  local destination="$2"
  if [[ ! -e "$destination" ]]; then
    mkdir -p "$(dirname -- "$destination")"
    cp "$source" "$destination"
  fi
}

mkdir -p "$platform_root"
created=0
for record in "${platforms[@]}"; do
  IFS='|' read -r platform_id repository platform_name capabilities source_paths source_status data_owner <<< "$record"
  source_path="${source_paths%%;*}"
  destination="$platform_root/$repository"
  # A generic scaffold cannot recreate an existing runtime or its pilot contract.
  # Skip before touching the destination, including any existing owner checkout.
  if [[ "$source_status" == "implemented-in-this-repository" ]]; then
    echo "SKIP $repository: existing local implementation; generic scaffold not created or modified."
    echo "Use the canonical implementation: git clone https://github.com/bookchaowalit-backend/$repository.git $destination (only if destination is absent)."
    continue
  fi
  mkdir -p "$destination/scripts"

  copy_if_missing "$template_root/README.md" "$destination/README.md"
  copy_if_missing "$template_root/contract.json" "$destination/contract.json"
  copy_if_missing "$template_root/scripts/check.py" "$destination/scripts/check.py"
  copy_if_missing "$template_root/scripts/check.sh" "$destination/scripts/check.sh"
  copy_if_missing "$template_root/.gitignore" "$destination/.gitignore"

  for file in "$destination/README.md" "$destination/contract.json"; do
    if grep -q '__' "$file"; then
      render_token "$file" '__PLATFORM_ID__' "$platform_id"
      render_token "$file" '__REPOSITORY__' "$repository"
      render_token "$file" '__PLATFORM_NAME__' "$platform_name"
      render_token "$file" '__CAPABILITIES__' "$capabilities"
      render_token "$file" '__SOURCE_PATH__' "$source_path"
      render_token "$file" '__DATA_OWNER__' "$data_owner"
      render_token "$file" '__SOURCE_STATUS__' "$source_status"
      render_token "$file" '__TARGET_URL__' "https://github.com/bookchaowalit-backend/$repository.git"
      if [[ "$file" == */contract.json ]]; then
        render_contract_sources "$file" "$source_paths" "$source_status"
      fi
    fi
  done

  if [[ ! -e "$destination/.git" ]]; then
    git init -q -b main "$destination" 2>/dev/null || git -C "$destination" init -q
    created=$((created + 1))
  fi
  chmod +x "$destination/scripts/check.sh" "$destination/scripts/check.py"
done

echo "Created or prepared $created new local Git boundary(ies)."
echo "Platform boundaries: ${#platforms[@]}"
echo "No remotes, commits, pushes, provider calls, or database writes were performed."
