#!/usr/bin/env sh
# Build one image per process with only that process's packages (no provider SDK in the runtime image, no
# LangGraph in the gateways, no DB driver in the cell image).
# Pass --dev (or BUILD_ALL=1) to also build aiagent/all:$TAG for compose.dev.yaml.
set -eu
cd "$(dirname "$0")/../.."
TAG=${TAG:-dev}
BUILD_DEV=0
BUILD_ALL=${BUILD_ALL:-0}
for arg in "$@"; do
  case "$arg" in
    --dev) BUILD_DEV=1 ;;
    --all) BUILD_ALL=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done
b() { docker build -f deploy/docker/Dockerfile --target runtime-base --build-arg PACKAGES="$2" -t "aiagent/$1:$TAG" .; }
if [ "$BUILD_DEV" = "1" ]; then
  b all "aiagent-gateways aiagent-sentinel aiagent-api aiagent-runtime aiagent-core"
else
  b api        "aiagent-api"
  b runtime    "aiagent-runtime"
  b gateways   "aiagent-gateways"
  b sentinel   "aiagent-sentinel"
  b migrate    "aiagent-core"
  if [ "$BUILD_ALL" = "1" ]; then
    b all "aiagent-gateways aiagent-sentinel aiagent-api aiagent-runtime aiagent-core"
  fi
fi
docker build -f deploy/docker/Dockerfile.cell -t "aiagent/cell:$TAG" .
