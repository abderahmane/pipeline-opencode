# Consolidated candidate follow-up — Q1 and regression triage

This follows the consolidated candidate ZIP, SHA-256
`3acc92ece9c2790ea3d289f05f3b60dc91c59336984c588899693b26a14a874f`.

- Q1: an optional `--image-archive` input to `scripts.v2_qualify` requires the pinned scanner. It checks the archive against the exact immutable image configuration digest and each uncompressed layer diff ID. Every referenced layer is inspected, including files removed by later layers. Only neutral local filenames are used for scanner inputs. No archive paths are extracted. Scanner findings are counted, not returned. Sensitive filenames require review, even if the scanner has no findings. Resource limits, malformed metadata, scanner failure or archive changes block the step. The receipt binds the archive SHA-256 to the campaign.
- This is scanner coverage, not proof of secret absence. Binary, nested/encoded formats and scanner detection limitations remain. Sensitive names can include public certificates and legitimately require manual review; no automatic exemptions. Gzip and uncompressed layer tar supported. Other formats fail closed. A real Docker save archive and real Gitleaks are still required.
- Q0: the 22 historical failing test IDs were replayed on the previous consolidated candidate. Two passed; 20 still failed. Those same 20 IDs also fail on the historical ZIP (5) in this environment (21 tests replayed, including the Git identity test that passed). Both invocations used the same synthetic Git identity. No V1 changes, no tag fabrication, no timing relaxation and no test exclusions were made. This is baseline reproduction, not a waiver of Q0 or proof that every failure is harmless.
- The V2 structural contract now validates the expected permission block shape as well as the observed rules. The pinned static tools have not been executed.

## Local, optional Q1 only

On an authorized host, export the existing image (no pull or build):

```sh
docker image save opencode-recette-v2-fixed -o "$HOME/Downloads/v2-image.tar"
python3 -m scripts.v2_image_scan \
  --archive "$HOME/Downloads/v2-image.tar" \
  --image "$(docker image inspect --format '{{.Id}}' opencode-recette-v2-fixed)" \
  --scanner "$GITLEAKS_ABSOLUTE" --scanner-sha256 "$GITLEAKS_SHA256" \
  --out "$HOME/Downloads/v2-q1-image-review"
```

Do not share the image tar: historical layers may contain sensitive data. For a grouped preliminary campaign, supply the same `--image-archive` along with the existing `--scanner` and digest options. No full qualification is asserted, and production stays disabled. Do not run a provider or rebuild the image to satisfy this check without authorization.
