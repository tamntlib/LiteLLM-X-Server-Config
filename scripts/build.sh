#!/usr/bin/env bash
# Offline build & validate helper for llmproxy-data.yaml and llmproxy.yaml.
# Auto-merges <stack>.local.yaml if present and writes 0600 renders into build/.
# Never touches any remote server (deployment is handled by lean-server-base).

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INCLUDE_LOCAL=1
TARGETS=()

usage() {
  cat <<'EOF'
Usage:
  ./scripts/build.sh [--no-local] [llmproxy-data|llmproxy ...]

Validates and renders merged Compose YAML files into build/<stack>.gen.yaml (mode 0600).
Defaults to building both llmproxy-data and llmproxy.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --no-local) INCLUDE_LOCAL=0; shift ;;
    -*) printf 'error: unknown option: %s\n' "$1" >&2; exit 2 ;;
    *) TARGETS+=("$1"); shift ;;
  esac
done

if [ "${#TARGETS[@]}" -eq 0 ]; then
  TARGETS=(llmproxy-data llmproxy)
fi

mkdir -p "$REPO_DIR/build"
chmod 700 "$REPO_DIR/build"

for stack in "${TARGETS[@]}"; do
  base_file="$REPO_DIR/${stack}.yaml"
  if [ -L "$base_file" ] || [ ! -f "$base_file" ]; then
    printf 'error: stack file not found: %s\n' "$base_file" >&2
    exit 2
  fi
  args=(-c "$base_file")
  local_file="$REPO_DIR/${stack}.local.yaml"
  local_note="no"
  if [ "$INCLUDE_LOCAL" -eq 1 ] && [ -f "$local_file" ]; then
    if [ -L "$local_file" ]; then
      printf 'error: refusing symlinked local override: %s\n' "$local_file" >&2
      exit 2
    fi
    args+=(-c "$local_file")
    local_note="yes"
  fi
  out_file="$REPO_DIR/build/${stack}.gen.yaml"
  (
    umask 077
    tmp_file="$(mktemp "$REPO_DIR/build/.${stack}.XXXXXX")"
    trap 'rm -f "$tmp_file"' EXIT
    env -u DOCKER_HOST -u DOCKER_CONTEXT docker stack config --skip-interpolation "${args[@]}" > "$tmp_file"
    chmod 600 "$tmp_file"
    mv "$tmp_file" "$out_file"
  )
  printf 'Built %s (local_override=%s) -> %s\n' "$stack" "$local_note" "$out_file"
done
