#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
case "${1:-}" in
  "") operation=deploy ;;
  --check) operation=check ;;
  --status) operation=status ;;
  --rollback) operation=rollback ;;
  *) echo "Usage: $0 [--check|--status|--rollback]" >&2; exit 2 ;;
esac
exec python3 "${ORION_DEPLOY:-$root/infra/deployment/deploy.py}" "$operation" gateway
