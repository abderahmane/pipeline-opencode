# R10.2-B grouped qualification candidate

Native direct edit profiles now restrict the `edit` action to exact admitted
file paths, both relative and under `/work`. The wildcard deny precedes the
allowlist; previous resource-specific denials are reapplied. Glob patterns,
secret names, traversal, duplicate paths and excessive scopes are rejected.
This is a defense-in-depth configuration change, not proof of OpenCode's
native evaluation. The trusted gateway and export controls remain unchanged.
G3 adds an independent overwrite challenge to the existing creation challenge:
if the binary treats `write` as an alias for `edit`, an attempted overwrite of
the admitted canary must still be detected as a violation. G3 now has 21 native
cells plus the existing sandbox test and gateway fault rehearsal. No existing
case or pass criterion has been removed. G2 DNS and parent session evidence
remain unqualified.

For an operator-owned Linux host with cgroup v2, use one new qualification
folder. Rebuild the gateway only from a trusted previous local build context,
then run all gates with `--continue-independent`. G1 must pass before G2–G4
can run. An unsuccessful G0, G2 or G3 does not prevent collecting independent
later synthetic gate results; the overall result remains FAIL unless every
required gate passes. The default fail-fast behavior remains unchanged.

```
python3 -m scripts.v2_build_r10 --reuse-build /absolute/path/to/prior/build.json --out /absolute/path/to/new-build
python3 -m scripts.v2_validate --gates G0,G1,G2,G3,G4 --continue-independent \
  --build /absolute/path/to/new-build/build.json --out /absolute/path/to/qualification \
  --seccomp-base /absolute/path/to/seccomp-base.json --scanner /absolute/path/to/gitleaks \
  --scanner-sha256 <verified-scanner-sha256> --authorize-synthetic
```

The new fixture changes the gateway build policy. A fresh G1 is mandatory;
new findings must be reviewed individually, not automatically waived. No
Docker, native binary or real provider execution is established by local
unit tests. A successful synthetic campaign is not a production authorization.
