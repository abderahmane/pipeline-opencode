# R10.2-B — first functional host integration

Base: R10.2 current export 20261206-184909 with runtime-diagnostics applied.
No change to the synthetic gateway image inputs or to V1.

## Implemented

- Local Git import at a full commit SHA into a private, detached candidate;
  no remote configured, no source checkout changes. Refuses secret-name,
  submodule, link and unsupported entries. Requires a successful pinned scanner.
- Full candidate tar validation against the admitted inventory. Explicit list
  of existing editable files, no creation, deletion or mode change. Tests use
  the locked Python unittest Docker sandbox. No commit on failure; the tested
  bytes must match the Git index before a local detached commit is made.
- A separately deployable real-provider WSGI adapter factory reusing the
  budget, ledger and fixed OmniRoute transport. Filters tool inventory,
  validates the complete response and paths before releasing any tool call;
  only explicit read/edit of named admitted files, one model, no fallback.
- Auxiliary model pinning for the direct synthetic profile and refusal of an
  empty Python unittest suite.

## Operator commands (local trusted project; not the pipeline's own source)

Run `python3 -m scripts.v2_real_git prepare --help` and
`python3 -m scripts.v2_real_git qualify --help` for options. Prepare requires
an exact Git SHA, an unused private output directory, a pinned scanner and its
SHA-256. The candidate tar must be created by an independently approved
runtime and is not obtained automatically by this CLI. Qualify takes that tar,
the allowed file names, the previously qualified image lock, seccomp, scanner
and timeout. A failed candidate is retained; no retry on the same directory.

The provider adapter is a library factory only. No service or live call is
started, and no token or model ID is invented. Its deployment, isolated network
and authenticated gateway lifecycle must be qualified before use. No claim
of resolving the native write violation or completing G2/G3/G4. No automatic
real provider, native subagent execution, autocorrection, dependency bundle
integration, tracker, push or MR publication. Docker/scanner calls in the new
unit tests are doubled; Git commands use a genuine local repository.
