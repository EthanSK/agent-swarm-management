#!/usr/bin/env bash
# Build normally, then use the one app-owned native replacement transaction. — GPT-6.1 Sol
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"
./scripts/build-mac-app.sh
python3 scripts/install-app.py "$repo_root/dist/Agent Swarm Management.app"
