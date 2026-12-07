# R10.2-B: explicit GitLab issue-to-draft-MR pilot

`issue-run` extends the real edit-only flow with one explicitly chosen GitLab
issue (optionally in a separate tasks project on the same GitLab instance) and
an opt-in create-only draft MR. No polling, automatic merging, issue labels,
notes, closing, retries or fallback to V1. Existing native G2–G4 gates remain
unchanged. The selected issue must be open, authored by an allowlisted user,
and explicitly reviewed/selected by the trusted operator. Author allowlisting
is not a proof of who last edited the description. Issue text is untrusted
model input, not authority to widen the allowed file set or security rules.

Before publication, the controller requires a green test result, the same
qualification report, the verified local commit and its single parent, the
same tested tree digest, a clean private checkout, and an existing review
bundle. It checks that the issue and target commit have not changed, creates
one unique branch using an empty expected remote ref (cannot overwrite an
existing ref), verifies the exact commit and creates a draft MR. It reads the
MR and branches back before reporting `published=true`. No branch on the
source checkout is modified. A crash or uncertain network response leaves a
durable intent; no automatic replay or remote deletion. Inspect the remote
branch and MR manually before taking further action. A concurrent target
update can leave a review branch or draft even when publication is not marked
successful; human review is mandatory and no merge is ever attempted.

After the new gateway image and Linux security qualification, an operator can
run the following single pilot command. Replace ALL placeholders. The first
real test should use a small trusted Python unittest repository and one
existing application file. GitLab and OmniRoute credentials must be separate
private mode-0600 files outside the project and output directory. The GitLab
token needs the API and Git write permissions for the named repositories only.
The GitLab API accepts HTTPS with no redirects; Git uses HTTPS, no configured
credential helper and a short-lived host-only askpass environment. Do not
upload keys or private output reports. Never provide a real key to the model.

```
python3 -m scripts.v2_real_git issue-run \
  --source /absolute/path/to/trusted/repo --commit FULL_TARGET_COMMIT_SHA \
  --out /absolute/path/to/new-private-output \
  --gitlab-url https://gitlab.example \
  --project namespace/code --target main \
  --issue-project namespace/tasks --issue 7 --allowed-author trusted-user \
  --gitlab-key-file /absolute/path/to/gitlab-private-key \
  --key-file /absolute/path/to/omniroute-private-key \
  --allow app.py --model APPROVED_MODEL --egress-network TRUSTED_NETWORK \
  --lock /absolute/path/to/new-G1/agent-image.lock.json \
  --seccomp /absolute/path/to/new-G1/seccomp.json \
  --scanner /absolute/path/to/gitleaks --scanner-sha256 APPROVED_SHA256 \
  --authorize-real-provider --max-calls 12 --seconds 180 --timeout 120 \
  --authorize-draft-publication
```

Omit `--authorize-draft-publication` for a local-only review bundle. The flag
is separate from provider authorization. GitLab requests and Docker/OmniRoute
were not exercised against live systems in this delivery; tests use actual
local Git objects and doubles for remote API, push, Docker and model calls.
This is a candidate integration, not production qualification. Native
`developer-write`, native session identity, synthetic G4 and final network
qualification remain open. The real path is restricted to read/edit, one
bounded correction and Python unittest; it is not native multi-agent G3.
