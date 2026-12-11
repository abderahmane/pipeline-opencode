# R10.5 consolidated follow-up — ECC image and memory

Two equivalent patches are delivered, depending on the operator's actual tree. Apply only one:

* `opencode-V2-R10.5-ECC-consolidated.patch`: R10.4 + session-correlation, before the image-candidate patch.
* `opencode-V2-R10.5-ECC-after-image.patch`: R10.5 image-candidate already applied.

Run `git apply --check` before `git apply`. No new image or plugin has been admitted to the read/edit-only production pilot. After applying, the single targeted Mac check remains:

```
python3 scripts/v2_ecc_image_mac.py
```

The image builds from the previously verified local OpenCode 2.3.0 binary and local V1 image; no npm install, paid AI or new G0–G4 qualification. The packaged check now uses the actual ECC 2.2.3 memory-vault implementation from the installed package (three source hashes pinned), with two explicit native tools `ecc-memory-save` and `ecc-memory-search`. The proof requires a new OpenCode process and the same saved memory ID in its completed correlated search result. The storage is confined to a project-specific folder under the disposable XDG state directory; it is not automatically included in prompts, and it is not durable across deletion of the whole test container. The vault rejects suspected secret patterns using ECC's original guard; this is not a general secret-detection guarantee.

Strict hooks emit format/typecheck requests, without executing hidden shell commands. Automatic format/typecheck execution under permissions, continuous-learning/instinct evolution, full plugin/MCP compatibility and the general V2 launch remain incomplete. The five workflows are tested with an offline fixture; the remaining catalogue is registered but not executed. Existing V1 and V2 image policy remain unchanged.

## Optional real pilot using verified ECC guidance

The existing `python3 -m scripts.v2_real_git run` and `issue-run` commands now accept both `--ecc-command plan` (or another verified catalogue command) and `--ecc-source /absolute/path/ecc-source.zip`. The CLI loads only the hash-pinned catalogue, not executable plugins or legacy permission grants. It includes the original command/agent text as advisory data; the real pilot still exposes only read/edit and uses the existing trusted test and draft-publication controllers. These options require `--authorize-real-provider` and all the existing admission parameters. Draft publication still requires its separate flag. This is not an execution of a native ECC slash command inside the real pipeline and does not imply GitLab/OmniRoute credentials or real network integration were tested. The old CLI works without the flags. For full option inventory run `python3 -m scripts.v2_real_git issue-run --help`.

Do not switch the normal `make build`/Compose to V2 until a native shared ECC/pipeline execution is demonstrated with a new admitted configuration. No silent fallback, no bypass of `PILOT_ONLY`, and no reuse of R10.2-C's image lock for the distinct candidate.
