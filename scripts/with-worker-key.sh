#!/usr/bin/env bash
#
# Run a command with an environment's ingestion-worker OPENROUTER_API_KEY
# (WRI's org key) exported. The key is read from the worker's ECS task
# definition and never printed.
#
#   ./scripts/with-worker-key.sh production <command> [args...]
#
# Compose with with-remote-env.sh for DB access as well:
#   ./scripts/with-remote-env.sh production ./scripts/with-worker-key.sh production <command>
#
# Requires: aws CLI with a valid session (aws login --region us-east-2).
set -euo pipefail

REGION="${AWS_REGION:-us-east-2}"

[ $# -ge 2 ] || { echo "Usage: $0 <qa|production> <command> [args...]" >&2; exit 2; }
ENVIRONMENT="$1"; shift
case "$ENVIRONMENT" in
  qa|production) ;;
  *) echo "Unknown environment '$ENVIRONMENT'." >&2; exit 2 ;;
esac

FAMILY="askwri-app-${ENVIRONMENT}-ingestion-worker"
OPENROUTER_API_KEY=$(aws ecs describe-task-definition \
  --task-definition "$FAMILY" --region "$REGION" \
  --query "taskDefinition.containerDefinitions[].environment[?name=='OPENROUTER_API_KEY'].value | [] | [0]" \
  --output text)
if [ -z "$OPENROUTER_API_KEY" ] || [ "$OPENROUTER_API_KEY" = "None" ]; then
  echo "$FAMILY has no OPENROUTER_API_KEY" >&2
  exit 1
fi
export OPENROUTER_API_KEY
echo "→ OPENROUTER_API_KEY from $FAMILY" >&2
exec "$@"
