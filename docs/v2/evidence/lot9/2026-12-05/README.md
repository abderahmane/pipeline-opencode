# WP1 partial runtime capture — 2026-12-05

Origin: user-supplied archive from local isolated Docker image, synthetic workload. The archive's manifest and three host input hashes match ZIP (5) plus WP1. This is not a signed build attestation, nor an independently executed Docker test. Capture exit 1: pipeline-develop clean provider query failed. Both native hostile variants returned an additional `opencode` provider; no tripwire proof. Both active maps empty, but pagination not completed. Do not use as qualification or admission evidence.

`contract-review.json` is the retrospective report from `PYTHONPATH=. python scripts/v2_contract_review.py docs/v2/evidence/lot9/2026-12-05/wp1-user-capture.tar.gz` (intentional exit 1). 5/8 observed structural fields conform; no case qualified. Six distinct request body keys observed; the gateway test replays the ten redacted captured bodies against the actual Python Gateway and a simulated upstream, not the actual Docker networking path.

Remaining: full live contract, build identity, preflight integration and per-run admission, phase tokens and trusted ledger, isolated snapshot and pagination semantics, tripwire, enlarged repeated canaries, complete non-regression and lint/type checks. PILOT_ONLY and V1 stay unchanged. No Docker build in this delivery.
