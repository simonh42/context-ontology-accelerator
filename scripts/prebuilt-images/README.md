# Prebuilt amd64 images

Four of COA's images are built for `linux/amd64`: the ontology engine, database
enrichment, the document KG build and the document preprocessing Lambda. On an
ARM64 host (Graviton, Apple Silicon) Docker builds them under QEMU emulation,
which can take several hours. This directory builds them natively on an x86
CodeBuild project instead, and deploys with them passed in through the
`*_image_uri` CDK context keys. The arm64 images still build locally.

## One-time setup

Deploy the image-builder stack into the account you deploy COA to:

```bash
aws cloudformation deploy \
  --stack-name coa-image-builder \
  --template-file scripts/prebuilt-images/image-builder.yaml \
  --capabilities CAPABILITY_IAM
```

It creates:

- an ECR repository (`coa-prebuilt` by default) with immutable tags, scan on
  push, a lifecycle policy that keeps the newest 20 images, and a repository
  policy that lets Lambda functions in the same account pull from it;
- an x86 CodeBuild project (`coa-prebuilt-image-builder`) that clones the public
  repository at a given commit, runs `make generate`, and builds and pushes the
  four images tagged `<image>-<first 12 characters of the commit>`;
- the project's service role, limited to its log group and to pushing to that
  repository.

## Deploying

```bash
./scripts/prebuilt-images/deploy.sh            # images from the nearest tag, env dev
./scripts/prebuilt-images/deploy.sh v0.3.12    # a specific tag or commit
```

The script starts a CodeBuild build when any of the four images is missing for
that commit, waits for it, then runs `scripts/deploy-all.sh` with the image URIs
set. A commit whose images already exist deploys without a build. Other `SCL_*`
settings work as they do with `make deploy-dev`.

The images come from the commit you name, not from your working tree, so the
script refuses to run when files under `packages/`, `libs/` or `models/` (or the
image check scripts) differ from that commit. Use `make deploy-dev` to deploy
local changes to those files.

The commit must exist in the repository the build clones (the `SourceRepoUrl`
stack parameter, by default the public GitHub repository).

## Settings

| Variable | Meaning |
|---|---|
| `SCL_IMAGE_BUILDER_STACK` | Name of the image-builder stack (default `coa-image-builder`) |
| `SCL_ECR_REPOSITORY_ARN`, `SCL_ECR_REPOSITORY_NAME` | Repository the prebuilt images are in; `deploy.sh` sets them from the stack |
| `SCL_ONTOLOGY_ENGINE_IMAGE_URI`, `SCL_SOURCES_DB_ENRICHMENT_IMAGE_URI`, `SCL_SOURCES_KG_BUILD_IMAGE_URI`, `SCL_SOURCES_PREPROCESSING_IMAGE_URI` | Image URIs; `deploy.sh` sets them for the commit |

## Troubleshooting

**`ERROR: image build ... ended FAILED`**: read the build log with
`aws logs tail /aws/codebuild/coa-prebuilt-image-builder --since 2h`. A failure
in the `install` phase that mentions the commit means it is not in the cloned
repository.

**`ERROR: the working tree differs from ... in files the images are built from`**:
the images would not contain your local changes. Commit and push them and pass
that commit, or deploy with `make deploy-dev`.
