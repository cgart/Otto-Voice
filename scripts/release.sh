#!/usr/bin/env bash
# Generic release script for otto-voice.
# All site-specific values come from command-line flags or environment variables.
set -euo pipefail

# Work from the repository root so the script can be run from any directory.
cd "$(git rev-parse --show-toplevel)"

version=""
publish_dir="${RELEASE_PUBLISH_DIR:-}"
base_url="${RELEASE_BASE_URL:-}"
remote="${RELEASE_REMOTE:-origin}"
branch="${RELEASE_BRANCH:-main}"
python_version="${RELEASE_PYTHON:-3.11}"
no_tests=false
no_push=false
dry_run=false

cleanup_cmds=()

cleanup_on_exit() {
  for cmd in "${cleanup_cmds[@]}"; do
    eval "$cmd" || true
  done
}

trap cleanup_on_exit EXIT

remove_tag_cleanup() {
  # Only temp-dir cleanup should remain.
  cleanup_cmds=("rm -rf '\$tmp_dir'")
}

usage() {
  cat <<EOF
Usage: $(basename "$0") <X.Y.Z> [options]

Options:
  --publish-dir DIR   Copy wheel to DIR/otto-voice/ (immutable; fails if wheel exists)
  --base-url URL      Print download URL as URL/otto-voice/<wheel>
  --remote NAME       Git remote name (default: origin)
  --branch NAME       Release branch (default: main)
  --no-tests          Skip unit tests
  --no-push           Create the annotated tag locally but do not push it
  --dry-run           Run checks, tests and build; print what would be tagged/published

Environment equivalents (flags override environment variables):
  RELEASE_PUBLISH_DIR, RELEASE_BASE_URL, RELEASE_REMOTE, RELEASE_BRANCH, RELEASE_PYTHON
EOF
}

if [[ $# -eq 0 ]]; then
  usage >&2
  exit 1
fi

version="$1"
shift

while [[ $# -gt 0 ]]; do
  case "$1" in
    --publish-dir)
      shift || { echo "error: --publish-dir requires a value" >&2; exit 1; }
      publish_dir="$1"
      ;;
    --base-url)
      shift || { echo "error: --base-url requires a value" >&2; exit 1; }
      base_url="$1"
      ;;
    --remote)
      shift || { echo "error: --remote requires a value" >&2; exit 1; }
      remote="$1"
      ;;
    --branch)
      shift || { echo "error: --branch requires a value" >&2; exit 1; }
      branch="$1"
      ;;
    --no-tests)
      no_tests=true
      ;;
    --no-push)
      no_push=true
      ;;
    --dry-run)
      dry_run=true
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "error: unknown flag: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      echo "error: unexpected argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
  shift
done

# ---------------------------------------------------------------------------
# Version validation
# ---------------------------------------------------------------------------
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "error: version must be semver X.Y.Z without a leading 'v'" >&2
  exit 1
fi

set_pyproject_version() {
  local file="$1"
  awk -v ver="$version" '
    /^\[/ { in_project = 0 }
    /^\[project\]$/ { in_project = 1 }
    in_project && /^version[[:space:]]*=/ { $0 = "version = \"" ver "\"" }
    { print }
  ' "$file" > "${file}.new"
  mv "${file}.new" "$file"
}

set_manifest_version() {
  local file="$1"
  python3 - "$file" "$version" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
version = sys.argv[2]
text = path.read_text(encoding="utf-8")
pattern = re.compile(r'("version"\s*:\s*")[^"]*(")')
updated, count = pattern.subn(
    lambda match: f"{match.group(1)}{version}{match.group(2)}", text
)
if count != 1:
    raise SystemExit(
        f"error: expected exactly one version key in {path}, found {count}"
    )
path.write_text(updated, encoding="utf-8")
PY
}

# The wheel produced by setuptools for otto-voice is pure-python
# (py3-none-any) so the filename is deterministic.
wheel_name="otto_voice-${version}-py3-none-any.whl"

# ---------------------------------------------------------------------------
# Preconditions (cheap checks first)
# ---------------------------------------------------------------------------
current_branch=$(git rev-parse --abbrev-ref HEAD)
if [[ "$current_branch" != "$branch" ]]; then
  echo "error: not on release branch '$branch' (currently on '$current_branch')" >&2
  exit 1
fi

if ! git diff --quiet HEAD; then
  echo "error: tracked working tree is dirty" >&2
  exit 1
fi

if git rev-parse -q --verify "refs/tags/v${version}" >/dev/null 2>&1; then
  echo "error: tag v${version} already exists locally" >&2
  exit 1
fi

echo "Fetching ${remote} ${branch} ..."
git fetch "$remote" "$branch"

remote_head=$(git rev-parse "${remote}/${branch}")
local_head=$(git rev-parse HEAD)
if [[ "$remote_head" != "$local_head" ]]; then
  echo "error: HEAD ($local_head) != ${remote}/${branch} ($remote_head)" >&2
  exit 1
fi

if git ls-remote --tags "$remote" "refs/tags/v${version}" | grep -q .; then
  echo "error: tag v${version} already exists on remote" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Immutable-publish check (before expensive work)
# ---------------------------------------------------------------------------
if [[ -n "$publish_dir" ]]; then
  target_dir="${publish_dir}/otto-voice"
  target_file="${target_dir}/${wheel_name}"

  if [[ -e "$target_file" ]]; then
    echo "error: $target_file already exists; published versions are immutable" >&2
    exit 1
  fi
fi

# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------
if [[ "$no_tests" == false ]]; then
  echo "Running unit tests ..."
  (
    cd server
    uv run --python "$python_version" pytest -q -p no:cacheprovider --no-cov tests/unit
  )
fi

# ---------------------------------------------------------------------------
# Build wheel from HEAD plus the release version bumps
# ---------------------------------------------------------------------------
tmp_dir=$(mktemp -d)
cleanup_cmds+=("rm -rf '\$tmp_dir'" )

echo "Archiving server and integration metadata from HEAD ..."
git archive HEAD server custom_components/otto_voice/manifest.json | tar -x -C "$tmp_dir"

echo "Setting version ${version} in the archived pyproject.toml and manifest.json ..."
set_pyproject_version "$tmp_dir/server/pyproject.toml"
set_manifest_version "$tmp_dir/custom_components/otto_voice/manifest.json"

echo "Building wheel ..."
mkdir -p dist
if command -v uv >/dev/null 2>&1; then
  (
    cd "$tmp_dir/server"
    uv build --wheel --python "$python_version"
  )
else
  (
    cd "$tmp_dir/server"
    python -m build --wheel
  )
fi

wheel_src=$(find "$tmp_dir/server/dist" -maxdepth 1 -name '*.whl' -print -quit)
if [[ -z "$wheel_src" ]]; then
  echo "error: no wheel produced" >&2
  exit 1
fi

built_name=$(basename "$wheel_src")
if [[ "$built_name" != "$wheel_name" ]]; then
  echo "error: built wheel name '$built_name' does not match expected '$wheel_name'" >&2
  echo "hint: package metadata or build environment may differ from this script's assumptions" >&2
  exit 1
fi

cp "$wheel_src" "dist/$built_name"
wheel_path="dist/$built_name"
wheel_sha=$(sha256sum "$wheel_path" | awk '{print $1}')

echo "Wheel:    $wheel_path"
echo "SHA256:   $wheel_sha"

# ---------------------------------------------------------------------------
# Dry-run summary (no tag, no publish, no push)
# ---------------------------------------------------------------------------
if [[ "$dry_run" == true ]]; then
  echo "[dry-run] would synchronize the server and integration versions (committing if needed)"
  echo "[dry-run] would create annotated tag v${version}"
  if [[ -n "$publish_dir" && -n "${target_dir:-}" ]]; then
    echo "[dry-run] would publish $wheel_name to $target_dir"
  fi
  if [[ -n "$base_url" ]]; then
    echo "[dry-run] would print download URL ${base_url%/}/otto-voice/$wheel_name"
  fi
  if [[ "$no_push" == false ]]; then
    echo "[dry-run] would push tag v${version} to ${remote}"
  else
    echo "[dry-run] would not push tag v${version} (--no-push)"
  fi
  exit 0
fi

# ---------------------------------------------------------------------------
# Version commit and tagging (local first)
# ---------------------------------------------------------------------------
echo "Synchronizing server and integration version ${version} ..."
set_pyproject_version server/pyproject.toml
set_manifest_version custom_components/otto_voice/manifest.json
if git diff --quiet -- server/pyproject.toml custom_components/otto_voice/manifest.json; then
  echo "Server and integration versions already match ${version}; no version commit needed"
else
  git add -- server/pyproject.toml custom_components/otto_voice/manifest.json
  git commit -m "chore: release v${version}"
fi

git tag -a "v${version}" -m "Release v${version}"
echo "Created tag v${version}"

# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------
# Schedule local-tag deletion in case publishing fails.  This is removed once
# publishing succeeds so that --no-push leaves the tag intact.
cleanup_cmds+=("git tag -d 'v${version}' >/dev/null 2>&1 || true")
if [[ -n "$publish_dir" ]]; then
  mkdir -p -m 755 "$target_dir"

  tmp_file=$(mktemp "$target_dir/.${wheel_name}.XXXXXX")
  cp "$wheel_path" "$tmp_file"
  chmod 644 "$tmp_file"
  mv -f "$tmp_file" "$target_file"

  (cd "$target_dir" && sha256sum *.whl | sort > SHA256SUMS.tmp && mv SHA256SUMS.tmp SHA256SUMS)
  printf '%s\n' "$wheel_name" > "$target_dir/LATEST"
  chmod 644 "$target_dir/LATEST" "$target_dir/SHA256SUMS"

  echo "Published: $target_file"
fi

# Publishing succeeded (or was not requested): keep the local tag.
remove_tag_cleanup

if [[ -n "$base_url" ]]; then
  download_url="${base_url%/}/otto-voice/$wheel_name"
  echo "Download: $download_url"
fi

# ---------------------------------------------------------------------------
# Push release commit and tag (publishing already succeeded)
# ---------------------------------------------------------------------------
if [[ "$no_push" == true ]]; then
  echo "Release commit and tag v${version} created locally; not pushing (--no-push)"
  exit 0
fi

if git push "$remote" "HEAD:refs/heads/${branch}" "refs/tags/v${version}"; then
  echo "Pushed ${branch} and tag v${version} to ${remote}"
else
  push_status=$?
  echo "error: failed to push ${branch} and tag v${version} to ${remote}" >&2
  echo "The package is already published. Push the release commit and tag manually with:" >&2
  echo "  git push ${remote} HEAD:refs/heads/${branch}" >&2
  echo "  git push ${remote} refs/tags/v${version}" >&2
  exit "$push_status"
fi
