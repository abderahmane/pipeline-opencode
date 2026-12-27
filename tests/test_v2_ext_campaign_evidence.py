import json
from pathlib import Path

import pytest

from scripts import v2_ext_campaign_evidence as campaign

IDENTITY = {"commit": "a" * 40, "tree": "b" * 40, "run_id": "7", "run_attempt": "1"}


def write(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def junit(count):
    return (
        "<testsuites><testsuite>" + "<testcase/>" * count + "</testsuite></testsuites>"
    )


@pytest.fixture
def proofs(tmp_path):
    offline, native = tmp_path / "offline", tmp_path / "native"
    write(offline, "v3.xml", junit(10))
    write(
        offline,
        "v3-regression/result.json",
        {
            "schema": "v2-ci-regression/1",
            "reason": "pytest-exited",
            "exit": 0,
            "worker_exit": 0,
            "session_exit": 0,
            "cleanup_complete": True,
            "descendants_before_cleanup": [],
        },
    )
    write(offline, "v3-ruff.txt", "All checks passed!\n")
    for name in ("v3-mypy-historical.txt", "v3-mypy-imports.txt"):
        write(offline, name, "Success: no issues found in 1 source file\n")
    write(offline, "v3-ecc-node.txt", "# pass 48\n# fail 0\n")
    write(offline, "v3-ecc-inventory.json", {})
    write(
        offline,
        "v3-native-direct-profile.json",
        {
            "free_proven": False,
            "production_ready": False,
        },
    )
    write(
        native,
        "summary.json",
        {
            "status": "PASS_OFFLINE_SYNTHETIC_NATIVE",
            "phase": "complete",
            "tree": IDENTITY["tree"],
            "synthetic": True,
            "production_ready": False,
            "free_proven": False,
            "published": False,
            "real_provider_qualified": False,
            "original_plugins_qualified": False,
            "cross_runner_live_qualified": False,
            "source_python_tests": 5,
            "source_vault_tests": 3,
            "native_cases": 59,
        },
    )
    write(native, "ecc-source-tests.xml", junit(5))
    write(native, "ecc-vault-tests.txt", "# tests 3\n# pass 3\n# fail 0\n# skipped 0\n")
    write(
        native,
        "native/report.json",
        {
            "status": "PASS_SYNTHETIC_NATIVE",
            "passed": 59,
            "cases": [{"case": f"case-{n}", "status": "PASS"} for n in range(59)],
        },
    )
    write(native, "image-build.log", "synthetic test fixture")
    for root, stage in ((offline, "offline"), (native, "native")):
        write(
            root, f"v3-{stage}-evidence.json", campaign.evidence(root, stage, IDENTITY)
        )
    return offline, native


def test_consolidated_never_admits_production(proofs):
    result = campaign.verify(*proofs, IDENTITY)
    assert result["status"] == "PASS_OFFLINE_SYNTHETIC_ONLY"
    assert result["production_ready"] is False
    assert result["publication_authorized"] is False
    assert "provider_zero_spend" in result["remaining"]


@pytest.mark.parametrize(
    "name,data",
    [
        (
            "v3.xml",
            "<testsuites><testsuite><testcase><failure/></testcase></testsuite></testsuites>",
        ),
        ("v3-regression/result.json", {"exit": 0}),
        ("v3-mypy-imports.txt", "error"),
        (
            "v3-native-direct-profile.json",
            {"free_proven": True, "production_ready": False},
        ),
        ("v3-ecc-node.txt", "# pass 0\n# fail 0\n"),
        ("v3-ecc-inventory.json", {"altered": True}),
    ],
)
def test_offline_invalid_or_tampered(proofs, name, data):
    write(proofs[0], name, data)
    with pytest.raises(ValueError):
        campaign.verify(*proofs, IDENTITY)


@pytest.mark.parametrize(
    "name,data",
    [
        ("ecc-source-tests.xml", junit(4)),
        ("ecc-vault-tests.txt", "# tests 3\n# pass 2\n# fail 1\n# skipped 0\n"),
        (
            "native/report.json",
            {
                "status": "PASS_SYNTHETIC_NATIVE",
                "passed": 59,
                "cases": [{"case": "duplicate", "status": "PASS"}] * 59,
            },
        ),
    ],
)
def test_native_invalid(proofs, name, data):
    write(proofs[1], name, data)
    with pytest.raises(ValueError):
        campaign.verify(*proofs, IDENTITY)


def test_mismatched_run_attempt(proofs):
    with pytest.raises(ValueError):
        campaign.verify(*proofs, {**IDENTITY, "run_attempt": "2"})


def test_symlink_refused(proofs, tmp_path: Path):
    victim = proofs[0] / "v3-ruff.txt"
    target = tmp_path / "elsewhere"
    victim.rename(target)
    victim.symlink_to(target)
    with pytest.raises(ValueError):
        campaign.verify(*proofs, IDENTITY)
