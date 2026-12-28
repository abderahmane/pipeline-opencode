# R12.4.1 — explicit per-role FreeLLMAPI route selection

Base tree: `f36ed7eecbbbe4d9aebb211aaa858442526fd46b` (R12.4.0).

## Scope

The three roles now have independent operator-selected routes in the existing
synthetic FreeLLMAPI workflow. A run still starts an ephemeral gateway with
one active Groq key and one allowed model. No real repository, issue, ECC
command, delegation or multi-agent session is admitted by this change.
The shared route policy currently permits exactly `openai/gpt-oss-20b` and
`openai/gpt-oss-120b` on Groq, with the existing image pin and exact
provider-qualified dispatch. The latter model is a candidate for manual LIVE
qualification, not a previously qualified route. See the Groq model/tool
catalog and the pinned FreeLLMAPI revision `3251ddd19b5a2b23d3cf9c321bb844290116384e`
(`server/src/db/model-pricing.ts`, which lists both Groq models; it does not
prove free access or live catalog membership).

Other providers and mixed DIRECT/OMNIROUTE execution are NOT enabled by this
map. Those transports and production guards stay unchanged. Distinct model
selection on one provider does not demonstrate independent auditing. The
model family and provider can still share failure modes.

## Operator configuration (browser only)

No new secrets. First push R12.4.1, wait for all seven automatic checks
(including the new offline route-policy tests) to pass. Use the existing
protected environment `v2-gateway-freellmapi`. Add one optional variable
`V2_FREELLMAPI_ROLE_ROUTES` with the JSON value:

```json
{"developer":{"gateway":"freellmapi","provider":"groq","model":"openai/gpt-oss-20b"},"auditor":{"gateway":"freellmapi","provider":"groq","model":"openai/gpt-oss-120b"},"orchestrator":{"gateway":"freellmapi","provider":"groq","model":"openai/gpt-oss-20b"}}
```

Keep all previous gateway variables and secrets, including the original
20B base variables. Leave API key and state absent to use ephemeral bootstrap.
All three role entries are mandatory when the map is present; no unknown or
duplicate keys, auto/fallback/alias, custom endpoint, extra provider or secret
field is accepted. If the map is absent, the base route is used, as before.
Each selected route still requires admin model scope, tool capability, active
key, guardrail and catalogue readback, and matching response identity. Invalid
configuration stops before Docker is started.

Set `V2_FREELLMAPI_PILOT_ROLE=auditor`, manually dispatch the existing
`quality-v2-maintenance` workflow on `opencode-v2-freellmapi`, with the same
explicit free-only authorization as before. Check `gateway-native-live`:
`status=SYNTHETIC_NATIVE_PASS`, `pilot_role=auditor`,
`route=groq/openai/gpt-oss-120b`, `native_session.status=PASS`,
`native_session.independent_reader=true`, `canary_read=PASS`,
`readonly_export=PASS`, and budget model/role counts matching the chosen route.
No skipped job is accepted. If 120B is not listed or its response cannot be
validated, STOP; do not automatically switch to 20B. The operator may remove
the map to return to the qualified base route. Remove temporary manual LIVE
opt-in after the job starts; role selection alone never authorizes a LIVE run.

The six-attempt local ceiling, 240 s limit, one in-flight call, quota keyed by
provider/day across models on one host, and read-only restrictions are intact.
GitHub runners do not share this local ledger. No pricing, internal upstream
attempt or independent provider proof is added. `PILOT_ONLY` remains mandatory.
