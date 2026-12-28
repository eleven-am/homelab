#!/bin/bash
# Builds the LiteLLM image into the local Docker image store, reproducibly: the same inputs give
# the same manifest digest, so the digest pinned in deployment.yaml can be checked before a push.
# Usage: bash build.sh <image reference> [metadata file]
set -eu
exec docker buildx build --builder default --platform linux/amd64 --no-cache --provenance=false --sbom=false \
  --build-arg SOURCE_DATE_EPOCH=0 --output "type=image,name=$1,rewrite-timestamp=true" \
  ${2:+--metadata-file "$2"} "$(dirname "$0")"
