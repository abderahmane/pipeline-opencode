# R10.2-B direct runtime boundary candidate

The latest Mac diagnostics show native `write` was advertised and executed, and
G4 ended with CLI exit 1 after two unsuccessful gateway requests. The synthetic
G4 fixture previously refused any advertised `write` (even if never invoked).
G4 now uses the existing trusted real-provider read/edit boundary, with a fixed
one-file inventory and complete response validation before release. This fixes
the reproduced inventory conflict locally; the exact cause of the reported CLI
failure is not yet proven. The G3 native gateway remains deliberately unfiltered,
so its adversarial challenges still reach OpenCode. G3 reports unauthorized file
effects before session reconciliation, and reports only fixed boolean identity
checks on parent identity failure. Neither missing session proof nor absence of
an effect alone qualifies native permission enforcement.

Rebuild the gateway only from the previous trusted local build context:

```
python3 -m scripts.v2_build_r10 --reuse-build /absolute/path/to/previous/build.json --out /absolute/path/to/new-build
```

The prior Dockerfile, binary and APK inventories are checked; agent/helper/test
image IDs are retained; only the gateway target is built, with no pull and no
build network. A fresh G1 is mandatory, including review of any findings for the
new gateway image ID. The previous image lock cannot be reused. This helper
requires the original local build context and exact pinned bases. No Docker or
real provider execution was performed in this delivery.

G2 external DNS proof, G3 native write denial and secret edit denial, parent
session evidence, and G4 operational execution remain open. Final qualification
requires Linux cgroup v2. No production promotion or security exemption.
