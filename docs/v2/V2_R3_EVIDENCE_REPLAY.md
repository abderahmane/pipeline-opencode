# V2 candidate R3 — evidence retention and replay

Base: `opencode-V2-L9-L16-candidate-r2.zip` SHA-256
`01def1268d4f1a0e58ecc4dc80a1aa1ccb3b98eb29e036b983c31a0bd9df76ef`.

The preliminary synthetic confined runtime now retains bounded live session
pages for offline reconciliation, unless the known run token or canary occurs
in the serialized data. The token and nonce are also checked against the
export before assigning the runtime verdict. Retained pages are synthetic
recipe evidence only, not a general-purpose production transcript collector.
The gateway ledger, run identifier, and detector-control observation allow
replay without invoking Docker or a provider. This does not establish an
independent acquisition of the OpenCode database, nor authentication of the
host or of the fixture's claims. It is not a proof of confidentiality against
encoded or previously unknown secrets. Keep evidence private.

The campaign requires an exact manifest, expected case inventory and matching
per-case reports; the live pages and gateway ledger are replayed before a
runtime PASS is accepted. The fixed OS smoke also requires a manifest and
recomputes its verdict from recorded checks. Cleanup errors cannot turn a
recorded OS violation into an inconclusive result. Older evidence lacking the
new files will not pass replay. No automatic promotion or V1 changes.

Offline replay of a **newly generated** runtime child evidence directory:

```sh
python3 -m scripts.v2_evidence_replay --source /path/to/runtime-child/run
```

No real Docker execution or independent acquisition was performed in this
release. Q4 exhaustive matrix, Q5 lifecycle failures and independent store
acquisition, Q6/Q7 per-run proofs, Q8 operational wiring, Q0 locked linters
and full suite, and Q9 final qualification remain open.
