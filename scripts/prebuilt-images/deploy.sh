#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Full deploy (scripts/deploy-all.sh) with the linux/amd64 images taken from the
# prebuilt-image ECR repository instead of built locally. Images missing for this
# commit are built first by the image-builder CodeBuild project (x86, native).
# The arm64 images are still built locally.
#
# Usage: ./scripts/prebuilt-images/deploy.sh [git-ref] [env]
#   git-ref  tag or commit the images are built from (default: the nearest tag).
#            It must exist in the public repository the build clones.
#   env      deploy environment (default: dev)
#
# Uses the AWS credentials in effect (AWS_PROFILE / AWS_REGION), like make deploy-dev.
# SCL_IMAGE_BUILDER_STACK names the image-builder stack (default: coa-image-builder).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"

REF="${1:-$(git describe --tags --abbrev=0)}"
ENV="${2:-dev}"
STACK="${SCL_IMAGE_BUILDER_STACK:-coa-image-builder}"

SHA="$(git rev-parse --verify "${REF}^{commit}")"
TAG_SUFFIX="${SHA:0:12}"

# The images are built from $REF, not from this working tree. Refuse to deploy them
# if anything that goes into an image differs here.
IMAGE_INPUTS=(packages libs models scripts/image_import_check.py scripts/pip_sbom_check.py)
if ! git diff --quiet "$SHA" -- "${IMAGE_INPUTS[@]}"; then
  echo "ERROR: the working tree differs from $REF in files the images are built from:" >&2
  git diff --stat "$SHA" -- "${IMAGE_INPUTS[@]}" >&2
  echo "Commit and push those changes and pass that commit, or use make deploy-dev." >&2
  exit 1
fi

output() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
REPO_ARN="$(output RepositoryArn)"
REPO_NAME="$(output RepositoryName)"
REPO_URI="$(output RepositoryUri)"
PROJECT="$(output ProjectName)"

IMAGES=(ontology-engine sources-db-enrichment sources-kg-build sources-preprocessing)

missing_images() {
  local name
  for name in "${IMAGES[@]}"; do
    aws ecr describe-images --repository-name "$REPO_NAME" \
      --image-ids "imageTag=${name}-${TAG_SUFFIX}" >/dev/null 2>&1 || echo "$name"
  done
}

MISSING="$(missing_images)"
if [ -n "$MISSING" ]; then
  echo "=== Building amd64 images for $REF ($TAG_SUFFIX) in CodeBuild ==="
  echo "Missing: $(echo "$MISSING" | tr '\n' ' ')"
  BUILD_ID="$(aws codebuild start-build --project-name "$PROJECT" \
    --environment-variables-override "name=GIT_REF,value=$SHA,type=PLAINTEXT" \
    --query build.id --output text)"
  echo "Build: $BUILD_ID"
  while :; do
    read -r STATUS PHASE < <(aws codebuild batch-get-builds --ids "$BUILD_ID" \
      --query 'builds[0].[buildStatus,currentPhase]' --output text)
    [ "$STATUS" != "IN_PROGRESS" ] && break
    echo "  $(date -u +%H:%M:%S) $PHASE"
    sleep 30
  done
  if [ "$STATUS" != "SUCCEEDED" ]; then
    echo "ERROR: image build $BUILD_ID ended $STATUS. Logs: aws logs tail /aws/codebuild/${PROJECT} --since 2h" >&2
    exit 1
  fi
  MISSING="$(missing_images)"
  if [ -n "$MISSING" ]; then
    echo "ERROR: build succeeded but these images are still missing: $MISSING" >&2
    exit 1
  fi
fi
echo "=== Using prebuilt amd64 images ${REPO_URI}:*-${TAG_SUFFIX} ==="

export SCL_ECR_REPOSITORY_ARN="$REPO_ARN"
export SCL_ECR_REPOSITORY_NAME="$REPO_NAME"
export SCL_ONTOLOGY_ENGINE_IMAGE_URI="${REPO_URI}:ontology-engine-${TAG_SUFFIX}"
export SCL_SOURCES_DB_ENRICHMENT_IMAGE_URI="${REPO_URI}:sources-db-enrichment-${TAG_SUFFIX}"
export SCL_SOURCES_KG_BUILD_IMAGE_URI="${REPO_URI}:sources-kg-build-${TAG_SUFFIX}"
export SCL_SOURCES_PREPROCESSING_IMAGE_URI="${REPO_URI}:sources-preprocessing-${TAG_SUFFIX}"

exec "$REPO_ROOT/scripts/deploy-all.sh" "$ENV"
