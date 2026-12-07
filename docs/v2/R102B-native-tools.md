# R10.2-B — native tool removal candidate

Base: `final-evidence` applied to the exact 2026-12-06 22:11 export.

OpenCode 2.3.0's published `packages/core/src/tool/plugin/write.ts` declares
plugin `opencode.tool.write` and checks permission `edit`, not `write`.
`patch.ts` declares `opencode.tool.patch`. The official V2 migration and
permissions guides document the shared action; the plugin guide documents
negative plugin selectors. The configuration now removes both native leaves
in the trusted G3 profiles and direct G4/real edit-only profile. No external
plugin or wildcard removal is introduced. Existing permissions and gateway
filter remain. These changes do not assert that the locked ELF honors the
selectors: the next Linux campaign must demonstrate this.

G3 still deliberately sends unadvertised write calls, requires a correlated
unavailable response, independent session evidence and unchanged bytes.
The positive edit test must still work. Catalogs that contain either disabled
leaf remain inconclusive, and a forbidden modification is still a violation.
The missing-secret edit case remains separate and blocking; a missing file is
not accepted as a permission denial. G2/G0 remain subject to full qualification.
The native matrix has 21 cases (19 PASS, 1 INCONCLUSIVE, 1 VIOLATION in the
last report); gateway fault checks are separate.

References:
- https://opencode.ai/docs/migrate-v1/
- https://opencode.ai/docs/plugins/
- https://fossies.org/linux/misc/opencode-2.3.0.tar.gz/opencode-2.3.0/packages/core/src/tool/plugin/write.ts
- https://fossies.org/linux/misc/opencode-2.3.0.tar.gz/opencode-2.3.0/packages/core/src/tool/plugin/patch.ts

No binary upgrade, V1 modification, paid call, or production promotion.
Gateway source changes require rebuilding the Gateway and requalifying G1.
