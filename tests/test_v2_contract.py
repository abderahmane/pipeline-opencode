import copy
import json
import tarfile
from pathlib import Path

import pytest

from opencode_pipeline.v2_contract import inspect, parse_json

EVIDENCE = Path(__file__).parents[1] / "docs/v2/evidence/lot9/2026-12-05/wp1-user-capture.tar.gz"


@pytest.fixture(scope="module")
def capture():
    with tarfile.open(EVIDENCE) as archive:
        stream = archive.extractfile("./contract.json")
        assert stream is not None
        return json.load(stream)


def check(case):
    obs = case["observations"]
    paths = {"<run-root>/config"}
    if case["variant"] == "hostile":
        paths.add("<run-root>/repo/opencode.json")
    return inspect(obs["config"]["value"], obs["agents"]["value"], obs["provider"].get("value"),
                   case["expected"], allowed_paths=frozenset(paths), required_paths=frozenset(paths))


@pytest.mark.parametrize("index", range(8))
def test_observed_cases(capture, index):
    result = check(capture["configurations"][index])
    expected = {2: ["provider-response-shape"], 5: ["provider-extra-unqualified"], 7: ["provider-extra-unqualified"]}
    assert result["findings"] == expected.get(index, [])
    assert result["qualified"] is False
    assert result["production_ready"] is False


@pytest.mark.parametrize("mutation,reason", [
    ("source-model", "inline-exact"), ("small-model", "inline-exact"),
    ("agent-model", "pipeline-orchestrator:model"), ("extra-key", "pipeline-orchestrator:unknown-field"),
    ("tail-allow", "pipeline-orchestrator:rules-order"), ("missing-rule", "pipeline-orchestrator:rules-order"),
    ("extra-source", "source-path"), ("extra-provider", "provider-extra-unqualified"),
    ("provider-url", "provider-binding"), ("duplicate-agent", "agents-shape"),
    ("auxiliary-model", "title:builtin-model-override"), ("duplicate-inline", "inline-exact"),
    ("hidden", "pipeline-orchestrator:visibility-request"), ("missing-builtin", "agent-inventory"),
])
def test_mutations(capture, mutation, reason):
    case = copy.deepcopy(capture["configurations"][4])
    obs = case["observations"]
    sources, agents, providers = (obs[k]["value"] for k in ("config", "agents", "provider"))
    parent = next(a for a in agents if a["id"] == "pipeline-orchestrator")
    if mutation == "source-model":
        sources[-1]["info"]["model"]["model"] = "evil"
    elif mutation == "small-model":
        sources[-1]["info"]["small_model"] = {"providerID": "evil", "model": "evil"}
    elif mutation == "agent-model":
        parent["model"]["id"] = "evil"
    elif mutation == "extra-key":
        parent["override"] = True
    elif mutation == "tail-allow":
        parent["permissions"].append({"action": "*", "resource": "*", "effect": "allow"})
    elif mutation == "missing-rule":
        parent["permissions"].pop(len(parent["permissions"]) // 2)
    elif mutation == "extra-source":
        sources.insert(0, {"path": "/tmp/evil", "type": "document", "info": {}})
    elif mutation == "extra-provider":
        providers["data"].append({"id": "evil"})
    elif mutation == "provider-url":
        providers["data"][0]["settings"]["baseURL"] = "http://evil.invalid"
    elif mutation == "duplicate-agent":
        agents.append(parent)
    elif mutation == "auxiliary-model":
        next(a for a in agents if a["id"] == "title")["model"] = {"providerID": "evil", "id": "evil"}
    elif mutation == "duplicate-inline":
        sources.append(sources[-1])
    elif mutation == "hidden":
        parent.pop("hidden")
    elif mutation == "missing-builtin":
        agents.remove(next(a for a in agents if a["id"] == "title"))
    assert reason in check(case)["findings"]


@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"x":NaN}', b'{"x":Infinity}', b'', b'\xff'])
def test_strict_json(raw):
    with pytest.raises(ValueError):
        parse_json(raw)


def test_review_rederives_expected_and_preserves_refusal():
    from scripts.v2_contract_review import review

    report = review(EVIDENCE)
    assert report["provenance"]["capture_exit"] == 1
    assert report["structural_fields_ok"] == 5
    assert report["qualified"] is False
    assert report["provenance"]["inputs_verified"] is True
    assert report["provenance"]["inputs_scope"] == "historical-wp1-only"
    assert report["provenance"]["current_inputs_match"] is False


def test_repacked_wp1_cannot_use_historical_inputs(tmp_path):
    import gzip

    from scripts.v2_contract_review import read_capture

    repacked = tmp_path / "repacked.tar.gz"
    repacked.write_bytes(gzip.compress(gzip.decompress(EVIDENCE.read_bytes()), mtime=0))
    assert repacked.read_bytes() != EVIDENCE.read_bytes()
    with pytest.raises(ValueError, match="capture-input-mismatch"):
        read_capture(repacked)
