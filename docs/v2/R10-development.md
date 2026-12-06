# R10 — development checkpoint (not a pilot qualification)

Base: user's R9 Git export, compared with canonical R9. The two accidental empty root files (`--out`, `--authorize-synthetic`) were removed. Patch base is the clean canonical R9 (source manifest `a572bf4c3fb9543fcd58ca45cca8bd10974140a5d527a8709ce79f7395cf78ff`).

- C0: clean Git archive, root option-file guard.
- C1: minimal agent Dockerfile and extraction/context tool, no npm; build untested. The npm integrity is the tarball hash, not a hash of the executable. The local executable is compared to the R9 manifest and lockfile; independent tarball verification remains outstanding. Supply a pinned, reviewed agent base and a separate pinned Python helper base. Smoke may reveal additional shared libraries. No image lock is issued here.
- C2: opt-in edit-only profile, global and agent shell denials, native build-fix/review-fix requests without commands. Not wired into a production runner. The previous R9 profiles remain for historical tests only.
- C3: bounded stdout capture for both existing confined export recipes; a named export helper is removed even on overflow. Quota argv and journal state machine are implemented and unit-tested; actual quota enforcement, volume keeper and crash recovery of containers remain unimplemented/unverified. A tmpfs volume must remain mounted via a trusted keeper until the export is verified.
- C4: strict regular file modes (0644/0755), preserve on load; record mode manifest and compare on current recipe paths. Legacy callers without mode baseline are explicitly marked as not proving mode comparison.
- C7: optional full-layer fingerprint diagnostics in repository; no blanket exclusions or changed scanner admission. The temporary raw report is used only for hashing; it may contain sensitive values until deleted, so keep the working directory private. Exact review integration and certificate policy remain to be implemented. Report paths/hashes require private handling.
- C8: extended secret-name exclusions and optional generated-directory exclusion. Real target repository measurement and configurable limits are pending.

Not delivered: completed C5, C6, C9, C10, C11, WP-R10-1/2/4, G0–G4 qualification, or actual agent-to-pipeline execution. No production V1 file changed. No Docker, no provider calls, no deployment or promotion. No runtime admission is granted by any of these changes.
