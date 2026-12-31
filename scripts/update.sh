#!/usr/bin/env bash
# Standalone manual updater for clones of hermes-usage-meters.
#
# Never called by the plugin itself. Uses git fast-forward pulls only, refuses
# dirty or diverged checkouts, and tells you when a gateway restart is needed
# for backend API changes.
set -euo pipefail

PLUGIN_ID="usage-meters"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"

CHECK_ONLY=0
SKIP_VALIDATE=0
SKIP_RELOAD=0

usage() {
  cat <<'EOF'
Usage: scripts/update.sh [OPTIONS]

Update a local git clone of hermes-usage-meters using a fast-forward pull.

Options:
  --check          Fetch and report whether an update is available (no changes)
  --skip-validate  Skip running `hermes plugins validate` after updating
  --skip-reload    Skip reloading the plugin in Hermes after updating
  -h, --help       Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) CHECK_ONLY=1 ;;
    --skip-validate) SKIP_VALIDATE=1 ;;
    --skip-reload) SKIP_RELOAD=1 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

read_version() {
  if [[ -f "$REPO_DIR/plugin.yaml" ]]; then
    sed -nE 's/^version:[[:space:]]*"?([^"]+)"?[[:space:]]*$/\1/p' "$REPO_DIR/plugin.yaml" | head -n 1
  fi
}

command -v git >/dev/null 2>&1 || { echo "Error: git is not installed." >&2; exit 1; }
git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "Error: $REPO_DIR is not a git repository." >&2
  exit 1
}

if [[ "$CHECK_ONLY" -eq 0 && -n "$(git -C "$REPO_DIR" status --porcelain)" ]]; then
  echo "Error: working tree has uncommitted changes; aborting update." >&2
  echo "Commit, stash, or revert your changes, or run with --check." >&2
  exit 1
fi

BRANCH="$(git -C "$REPO_DIR" symbolic-ref --quiet --short HEAD || true)"
UPSTREAM="$(git -C "$REPO_DIR" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
if [[ -z "$UPSTREAM" ]]; then
  if [[ -n "$BRANCH" ]] && git -C "$REPO_DIR" remote get-url origin >/dev/null 2>&1; then
    UPSTREAM="origin/$BRANCH"
  else
    echo "Error: no upstream branch configured and no 'origin' remote found." >&2
    exit 1
  fi
fi
REMOTE_NAME="${UPSTREAM%%/*}"

echo "Fetching $REMOTE_NAME..."
git -C "$REPO_DIR" fetch --quiet "$REMOTE_NAME"

LOCAL_SHA="$(git -C "$REPO_DIR" rev-parse HEAD)"
REMOTE_SHA="$(git -C "$REPO_DIR" rev-parse --verify "$UPSTREAM")"
LOCAL_SHORT="$(git -C "$REPO_DIR" rev-parse --short "$LOCAL_SHA")"
REMOTE_SHORT="$(git -C "$REPO_DIR" rev-parse --short "$REMOTE_SHA")"
OLD_VERSION="$(read_version)"

if [[ "$LOCAL_SHA" == "$REMOTE_SHA" ]]; then
  echo "Already up to date (${OLD_VERSION:+v$OLD_VERSION, }$LOCAL_SHORT)."
  exit 0
fi

if ! git -C "$REPO_DIR" merge-base --is-ancestor "$LOCAL_SHA" "$REMOTE_SHA"; then
  if git -C "$REPO_DIR" merge-base --is-ancestor "$REMOTE_SHA" "$LOCAL_SHA"; then
    echo "Local checkout is ahead of $UPSTREAM (${OLD_VERSION:+v$OLD_VERSION, }$LOCAL_SHORT)."
    exit 0
  fi
  echo "Error: local branch ($LOCAL_SHORT) has diverged from $UPSTREAM ($REMOTE_SHORT)." >&2
  echo "Resolve manually with git before running this script again." >&2
  exit 1
fi

echo "Update available: $LOCAL_SHORT -> $REMOTE_SHORT ($UPSTREAM)"
git -C "$REPO_DIR" log --oneline "$LOCAL_SHA..$REMOTE_SHA"

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  exit 0
fi

CHANGED_FILES="$(git -C "$REPO_DIR" diff --name-only "$LOCAL_SHA" "$REMOTE_SHA")"
git -C "$REPO_DIR" merge --ff-only "$UPSTREAM"
NEW_VERSION="$(read_version)"
echo "Updated ${OLD_VERSION:+v$OLD_VERSION }($LOCAL_SHORT) -> ${NEW_VERSION:+v$NEW_VERSION }($REMOTE_SHORT)."

BACKEND_CHANGED=0
DESKTOP_CHANGED=0
while IFS= read -r file; do
  case "$file" in
    dashboard/*|plugin.yaml|__init__.py) BACKEND_CHANGED=1 ;;
    desktop/*) DESKTOP_CHANGED=1 ;;
  esac
done <<< "$CHANGED_FILES"

if ! command -v hermes >/dev/null 2>&1; then
  echo "Note: 'hermes' CLI not found on PATH; skipping validation and reload."
  exit 0
fi

if [[ "$SKIP_VALIDATE" -eq 0 ]]; then
  echo "Validating plugin..."
  hermes plugins validate "$REPO_DIR"
fi

LINK_PATH="$HERMES_HOME_DIR/plugins/$PLUGIN_ID"
if [[ "$SKIP_RELOAD" -eq 1 ]]; then
  echo "Skipped reload (--skip-reload)."
  exit 0
fi

if [[ ! -e "$LINK_PATH" ]]; then
  echo "Note: $LINK_PATH does not exist; skipping reload."
  exit 0
fi

if [[ "$(readlink -f "$LINK_PATH")" != "$(readlink -f "$REPO_DIR")" ]]; then
  echo "Note: $LINK_PATH does not point to $REPO_DIR; skipping reload."
  echo "If you installed via 'hermes plugins install', update with: hermes plugins update $PLUGIN_ID"
  exit 0
fi

if [[ "$BACKEND_CHANGED" -eq 1 ]]; then
  echo "Reloading $PLUGIN_ID..."
  hermes plugins disable "$PLUGIN_ID"
  hermes plugins enable "$PLUGIN_ID"
  echo "Note: if Hermes Desktop is connected to 'gateway run' (not 'hermes serve'),"
  echo "restart the Hermes gateway manually to load the updated backend API"
  echo "(restarting interrupts active sessions)."
fi

if [[ "$DESKTOP_CHANGED" -eq 1 ]]; then
  DESKTOP_COPY="$HERMES_HOME_DIR/desktop-plugins/$PLUGIN_ID/plugin.js"
  if [[ -f "$DESKTOP_COPY" ]] && ! cmp -s "$REPO_DIR/desktop/plugin.js" "$DESKTOP_COPY"; then
    echo "Desktop copy differs from repo; in Hermes Desktop open:"
    echo "  Hermes Market -> Plugins -> ... -> Reload local plugins"
  else
    echo "Desktop plugin synced (hot-reloads in Hermes Desktop)."
  fi
fi
