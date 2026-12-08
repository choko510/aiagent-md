#!/usr/bin/env sh
# Build aiagent-md Docker images (D3-F, D4-D, D5-B).
#
# Usage:
#   sh deploy/docker/build.sh [--dev] [--all] [--platform linux/amd64,linux/arm64] [--registry ghcr.io/choko510]
#
# Never pushes to any remote registry unless --push is explicitly passed by an operator.
set -eu
cd "$(dirname "$0")/../.."
TAG=${TAG:-dev}
REGISTRY=${REGISTRY:-}
PLATFORM=${PLATFORM:-}
BUILD_DEV=0
BUILD_ALL=${BUILD_ALL:-0}
PUSH=0
REV=$(git rev-parse --short HEAD 2>/dev/null || echo dev)

while [ $# -gt 0 ]; do
  case "$1" in
    --dev) BUILD_DEV=1 ;;
    --all) BUILD_ALL=1 ;;
    --platform) shift; PLATFORM="$1" ;;
    --registry) shift; REGISTRY="$1" ;;
    --push) PUSH=1 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

img_name() {
  if [ -n "$REGISTRY" ]; then
    printf '%s/aiagent-%s:%s' "$REGISTRY" "$1" "$TAG"
  else
    printf 'aiagent/%s:%s' "$1" "$TAG"
  fi
}

run_build() {
  dockerfile="$1"; target="$2"; name="$3"; packages="$4"; install_browser="$5"
  tag_ref=$(img_name "$name")
  if [ -n "$PLATFORM" ]; then
    set -- docker buildx build --platform "$PLATFORM" -f "$dockerfile" --build-arg OCI_REVISION="$REV" -t "$tag_ref"
    if [ -n "$target" ]; then set -- "$@" --target "$target"; fi
    if [ -n "$packages" ]; then set -- "$@" --build-arg PACKAGES="$packages" --build-arg INSTALL_BROWSER="$install_browser"; fi
    if [ "$PUSH" = "1" ]; then
      set -- "$@" --push
    elif echo "$PLATFORM" | grep -q ","; then
      : # multi-arch local build without push (builds & verifies cache/export without publishing)
    else
      set -- "$@" --load
    fi
    "$@" .
  else
    set -- docker build -f "$dockerfile" --build-arg OCI_REVISION="$REV" -t "$tag_ref"
    if [ -n "$target" ]; then set -- "$@" --target "$target"; fi
    if [ -n "$packages" ]; then set -- "$@" --build-arg PACKAGES="$packages" --build-arg INSTALL_BROWSER="$install_browser"; fi
    "$@" .
  fi
}

if [ "$BUILD_DEV" = "1" ]; then
  run_build deploy/docker/Dockerfile runtime-base all "aiagent-gateways aiagent-sentinel aiagent-api aiagent-runtime aiagent-core" 1
else
  run_build deploy/docker/Dockerfile runtime-base api      "aiagent-api" 0
  run_build deploy/docker/Dockerfile runtime-base runtime  "aiagent-runtime" 0
  run_build deploy/docker/Dockerfile runtime-base gateways "aiagent-gateways" 1
  run_build deploy/docker/Dockerfile runtime-base sentinel "aiagent-sentinel" 0
  run_build deploy/docker/Dockerfile runtime-base migrate  "aiagent-core" 0
  if [ "$BUILD_ALL" = "1" ]; then
    run_build deploy/docker/Dockerfile runtime-base all "aiagent-gateways aiagent-sentinel aiagent-api aiagent-runtime aiagent-core" 1
  fi
fi
run_build deploy/docker/Dockerfile.cell cell-runtime cell "" 1
