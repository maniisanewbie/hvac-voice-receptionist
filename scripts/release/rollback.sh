#!/usr/bin/env bash
# Roll the live Container App back to any previously built image tag.
#
#   ./scripts/release/rollback.sh                 # roll back to the last good tag
#   ./scripts/release/rollback.sh <commit-or-tag> # roll back to a specific image tag
#
# Image tags are commit ids (the build workflow tags the image with the commit).
# This re-points the image only: no env, no secrets, no revision activation.
set -euo pipefail

APP="${APP:-servicering-hvac3}"
GROUP="${GROUP:-servicering-rg}"
REGISTRY="${REGISTRY:-serviceringacr.azurecr.io}"
IMAGE="${REGISTRY}/servicering-hvac"
LAST_GOOD="${LAST_GOOD:-b1f8cab}"   # previous release, verified live and healthy 10 Dec 2026
TARGET="${1:-$LAST_GOOD}"
HEALTH_URL="${HEALTH_URL:-https://servicering-hvac3.gentlebeach-c40c14f7.koreacentral.azurecontainerapps.io/health}"

echo "Rolling $APP to $IMAGE:$TARGET"
az containerapp update -n "$APP" -g "$GROUP" --image "$IMAGE:$TARGET" \
  --query "properties.template.containers[0].image" -o tsv

echo "Waiting for the revision to report healthy..."
for attempt in $(seq 1 30); do
  state=$(az containerapp revision list -n "$APP" -g "$GROUP" \
    --query "[?properties.active].{health:properties.healthState,image:properties.template.containers[0].image} | [0]" -o tsv)
  echo "  attempt $attempt: $state"
  case "$state" in
    *Healthy*) break ;;
  esac
  sleep 10
done

echo "Health endpoint:"
curl -s "$HEALTH_URL"; echo
echo "Done. Live image tag: $TARGET"
