# Verify a release image

> **Repo moved 2026-12-10:** `kushalninjatech/eximflow-backend` → `Eximflow/eximflow-backend`. Images released before the move carry the old identity: verify those with `kushalninjatech` in place of `Eximflow` below.

Every image pushed by `.github/workflows/release.yml` is signed by digest with Sigstore cosign (keyless, GitHub OIDC) and carries a CycloneDX SBOM attestation. Verify before deploying an image you did not just build (ASVS 10.3.1, 14.2.4).

The release workflow is disabled until the AWS side exists (`RELEASE_ENABLED`); these steps apply once images are being pushed.

## Prerequisites

- `cosign` v3.x (the workflow signs with cosign v3.1.4; v3 stores signatures and attestations in the bundle format as OCI referrers, which cosign 2.x does not find by default), and docker/AWS access to read the image from ECR (`aws ecr get-login-password | docker login ...`).
- The image digest. Take it from the release run's "Image pushed" summary, or resolve a tag: `docker buildx imagetools inspect "$IMAGE:$TAG" --format '{{.Manifest.Digest}}'`. Always verify the digest, not the tag.

## Verify the signature

```sh
IMAGE=<account>.dkr.ecr.ap-south-1.amazonaws.com/eximflow-backend
DIGEST=sha256:<digest>
TAG=vX.Y.Z

cosign verify \
  --certificate-identity "https://github.com/Eximflow/eximflow-backend/.github/workflows/release.yml@refs/tags/${TAG}" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  "${IMAGE}@${DIGEST}"
```

To accept any tag of this workflow, replace `--certificate-identity` with `--certificate-identity-regexp "^https://github.com/Eximflow/eximflow-backend/\.github/workflows/release\.yml@refs/tags/v.*$"`.

## Verify the SBOM attestation

```sh
cosign verify-attestation \
  --type cyclonedx \
  --certificate-identity "https://github.com/Eximflow/eximflow-backend/.github/workflows/release.yml@refs/tags/${TAG}" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  "${IMAGE}@${DIGEST}" \
  | jq -r '.payload | @base64d | fromjson | .predicate.components | length'
```

The same SBOM is also a workflow artifact on the release run (`sbom-<tag>.cdx.json`).

## If verification fails

Do not deploy the image. Check that the digest is the pushed one, the tag and repository in the identity are right, and whether the run was a re-run. Report it as a security incident if the digest was pushed outside the workflow.

## Registry notes

- Signatures and attestations are stored as OCI referrers of the image digest. ECR tags are immutable, so this relies on ECR's OCI referrers API (no `sha256-<hex>` fallback tag is rewritten). Confirm with the first real release: `cosign tree "${IMAGE}@${DIGEST}"` must list the signature and attestation. If cosign reports a fallback tag write failure, add a tag-immutability exclusion for `sha256-*` tags in `deploy/terraform/cells/ap-south-1/main.tf` (separate ticket).
- Keyless signing records the repo URL, tag, commit SHA and artifact hashes in the public Rekor transparency log, even for a private repository.

## Recovery: image pushed but signing failed

The SBOM is generated before the push, so the usual failure is cosign (Fulcio/Rekor outage) after the push. The tag is immutable, so do not re-run the push. Instead, from a GitHub Actions context that can mint an OIDC token for this workflow identity, re-run only the sign and attest steps against the existing digest:

```sh
cosign sign --yes "${IMAGE}@${DIGEST}"
cosign attest --yes --type cyclonedx --predicate sbom.cdx.json "${IMAGE}@${DIGEST}"
```

Download `sbom-<tag>.cdx.json` from the failed run's artifacts as `sbom.cdx.json`. The certificate identity of a manual re-sign differs from the tag-ref identity above (for example a different workflow ref), so verify with `--certificate-identity-regexp` and treat the digest as unsigned until `cosign verify` passes. If a re-sign is not possible, do not deploy the image.
