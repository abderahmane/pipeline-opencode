# R10.2-B — bounded real-candidate correction and network evidence

Base: R10.2-B host-integration applied to the export 20261206-184909.

* The local Git qualification controller accepts one initial full export and,
  only after test exit 1, at most one correction supplied by a trusted host
  producer. It scans the test diagnostics before sending them to the producer,
  persists the failed candidate, validates both exports against the original
  inventory and allowed files, and commits only after green tests. The index
  must contain exactly the approved changed paths and tested bytes. No commit
  on a second failure, timeout or infrastructure error. No push or MR.
* The CLI accepts an optional `--fix-candidate` archive. This is a preproduced
  candidate, not an automatic call to OpenCode or OmniRoute. The callable
  producer seam is available for later real-runtime orchestration.
* Direct session identity now checks exact agent, provider and model IDs,
  independently of unrelated extra model metadata, consistently with the
  native session auditor. No change to terminal, call or ledger checks.
  This is a candidate fix; the actual reason for parent identity mismatch
  remains unproved in the supplied report.
* The synthetic test sandbox checks network interface names, flags, IPv4 and
  IPv6 addresses, and both routing tables. Only loopback and inactive builtin
  `tunl0`/`ip6tnl0` with no addresses or routes may be accepted. Missing evidence
  fails closed. This changes the earlier interface-count criterion; it does
  not establish external DNS isolation. G2 is unchanged.

No V1 or qualified image build inputs changed. No native permission or G4
failure is waived. The write violation remains critical. The G4 CLI error
remains unresolved; a rejected gateway response is suspected, not proved.
The real provider deployment and automatic producer, real subagent workflow,
publication and final Linux qualification are still pending. The tests use
real local Git with doubled Docker and scanner; no real paid provider call.
