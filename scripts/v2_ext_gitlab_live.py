"""Explicit GitLab LIVE pilot using the existing V2 confined dual-model route.

Separate from strict V2 single-model production admission. No publication.
Preflight is read-only remotely, with local sandboxed baseline tests.
"""
from __future__ import annotations

import argparse
import fcntl
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from opencode_pipeline import v2_real_git
from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_contract import parse_json
from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_external_gateway import (
    PORTS,
    ProbeQuota,
    Route,
    native_call_limit,
)
from opencode_pipeline.v2_output_guard import validate_archive
from opencode_pipeline.v2_r13_issue_gateway import MAX_ISSUE_PATHS, MAX_PATH_ENUM_BYTES
from opencode_pipeline.v2_real_publish import GitLab
from opencode_pipeline.v2_run_state import RunJournal
from opencode_pipeline.v2_test_sandbox import run_tests_v2
from scripts import v2_actions as actions
from scripts import v2_ext_routing as routing
from scripts import v2_install as install
from scripts import v2_qualified_runtime as qualified
from scripts import v2_r13_gitlab_candidate as candidate
from scripts import v2_r13_private_issue as private
from scripts import v2_r13_private_transport as transport
from scripts.v2_freellmapi_bootstrap import Admin


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    live_enabled: bool = False
    legacy_dual_model: bool = False
    account_policy: str = "strict-zero"
    baseline_tests: bool = True

    def __post_init__(self) -> None:
        if (any(type(v) is not bool for v in (self.enabled, self.live_enabled,
                                             self.legacy_dual_model, self.baseline_tests))
                or self.account_policy not in ("strict-zero", "operator-confirmed-free")
                or (self.live_enabled and not (self.enabled and self.legacy_dual_model
                    and self.account_policy == "operator-confirmed-free"))):
            raise ValueError("gitlab-pilot-policy")

    @classmethod
    def parse(cls, raw: bytes) -> Policy:
        row = parse_json(raw)
        if not isinstance(row, dict) or set(row) - {f.name for f in fields(cls)}:
            raise ValueError("gitlab-pilot-policy")
        return cls(**row)


@contextmanager
def exclusive(root: Path) -> Iterator[None]:
    qualified.private_directory(root)
    fd = os.open(root / "v3-gitlab-pilot.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("gitlab-pilot-lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def host(args: argparse.Namespace, policy: Policy, token: str, password: str) -> None:
    if (args.command not in ("preflight", "run")
            or not policy.enabled or not policy.legacy_dual_model or sys.platform != "linux"
            or os.getenv("GITHUB_ACTIONS") == "true" or not token or not password
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.run_name)
            or args.run_name in ("quota", "consents")
            or not routing.pin(args.qualification_sha256) or args.issue <= 0):
        raise ValueError("gitlab-pilot-host-or-policy")
    qualified.private_directory(args.state_dir)
    if args.state_dir == install.ROOT or install.ROOT in args.state_dir.parents:
        raise ValueError("gitlab-pilot-state-inside-source")
    out = args.state_dir / args.run_name
    if out.exists() or out.is_symlink():
        raise ValueError("gitlab-pilot-output-exists")


def quota_check(root: Path, calls: int) -> dict[str, Any]:
    # Same durable per-request ledger as the V2 controller, not a second ledger.
    quota = ProbeQuota(root / "quota")
    model = "openai/gpt-oss-20b"
    route = Route("freellmapi", "groq", model, model, PORTS["freellmapi"], True)
    days = quota.reservation_days(route)
    today = quota.day()
    month_used = sum(count for day, count in days.items() if day[:7] == today[:7])
    remaining = min(transport.CALL_CAP - month_used, native_call_limit(route) - days.get(today, 0))
    required = calls * 4
    if not setting("v2_ext_gitlab_live.min_calls", 4) <= calls <= transport.CALL_CAP // 4 or remaining < required:
        raise ValueError("gitlab-pilot-insufficient-quota")
    return {"required_max_calls": required, "local_remaining": remaining,
            "upstream_remaining_verified": False}


def inspect_target(args: argparse.Namespace,
                   runtime: qualified.Runtime, docker: Docker, proposal: dict[str, Any],
                   token: str, policy: Policy) -> dict[str, Any]:
    allowed, new = tuple(proposal["allowed"]), tuple(proposal["new_tests"])
    issue = proposal["issue"]
    task = json.dumps({k: issue[k] for k in ("project", "iid", "title", "description")},
                      ensure_ascii=False)
    if len(task.encode()) > setting("v2_ext_gitlab_live.max_task_bytes", 8000):
        raise ValueError("issue-controller-task-size")
    # Keep private evidence for reconciliation if a Docker volume is retained.
    temp = Path(tempfile.mkdtemp(prefix="v2-gitlab-preflight-", dir=args.state_dir))
    source = temp / "source.git"
    actions.clone_pinned(source, temp, {"base": proposal["base"]}, proposal["project"],
                         proposal["target"], token, proposal["commit"])
    inventory = v2_real_git.inventory(source, proposal["commit"])
    actions.check_inventory(inventory, allowed, proposal["profile"], new)
    all_paths = set(inventory) | set(new)
    if (len(all_paths) > MAX_ISSUE_PATHS
            or sum(len(p.encode()) + 6 for p in all_paths) > MAX_PATH_ENUM_BYTES):
        raise ValueError("gitlab-pilot-inventory-budget")
    out = temp / "prepared"
    v2_real_git.prepare(source, proposal["commit"], out, runtime.scanner, runtime.scanner_sha256)
    if not any(e.name == "tests" and e.data is None
               for e in validate_archive((out / "baseline.tar").read_bytes())):
        raise ValueError("issue-controller-tdd-inventory")
    if not policy.baseline_tests:
        return {"baseline": "NOT_REQUESTED", "files": len(inventory), "evidence_dir": str(temp)}
    rid = secrets.token_hex(12)
    with RunJournal(temp / rid, rid) as journal:
        result = run_tests_v2(out / "candidate", proposal["profile"], args.test_timeout,
            docker=docker, images={role: {"image_id": image} for role, image in runtime.images.items()},
            seccomp=runtime.seccomp, scanner=runtime.scanner, scanner_sha=runtime.scanner_sha256,
            journal=journal)
    if result.exit_code != 0:
        raise ValueError("gitlab-pilot-baseline-tests-not-green")
    return {"baseline": "PASS", "files": len(inventory), "evidence_dir": str(temp)}


def run(args: argparse.Namespace, policy: Policy, env: dict[str, str], token: str,
        password: str) -> dict[str, Any]:
    stage = "host"
    try:
        host(args, policy, token, password)
        if args.command == "run" and (not policy.live_enabled
                or args.confirm_free_only is not True
                or args.exclusive_gateway is not True
                or args.authorize_external_processing is not True):
            raise ValueError("gitlab-pilot-live-disabled")
        with exclusive(args.state_dir):
            stage = "qualified-runtime"
            spec = qualified.Qualification(args.qualification_dir, args.qualification_sha256)
            docker = Docker()
            runtime = qualified.load(spec, docker)
            stage = "gitlab-issue"
            api = GitLab(actions.settings(env)["base"], token)
            proposal = candidate.preview(api, env, args.issue, qualification=spec,
                            calls=args.calls, test_timeout=args.test_timeout)
            if not proposal.get("new_tests"):
                raise ValueError("private-issue-tdd-required")
            pin = candidate.fingerprint(proposal)
            if args.command == "run" and (not routing.pin(args.approve)
                    or not hmac.compare_digest(pin, args.approve)):
                raise ValueError("gitlab-pilot-approval-changed")
            stage = "prior-consent"
            consents = args.state_dir / "consents"
            if consents.exists() or consents.is_symlink():
                qualified.private_directory(consents)
                used = consents / (pin + ".json")
                if used.exists() or used.is_symlink():
                    raise ValueError("gitlab-pilot-consent-already-used")
            stage = "local-quota"
            quota = quota_check(args.state_dir, args.calls)
            stage = "gateway-readback"
            admin = Admin(3001)
            admin.login(password)
            transport.readback(admin)  # GET/admin only, no inference.
            stage = "repository-and-tests"
            local = inspect_target(args, runtime, docker, proposal, token, policy)
            stage = "gitlab-recheck"
            if candidate.preview(api, env, args.issue, qualification=spec,
                    calls=args.calls, test_timeout=args.test_timeout) != proposal:
                raise ValueError("gitlab-pilot-issue-changed")
            if args.command == "preflight":
                return {"status": "PREFLIGHT_PASS", "proposal": proposal, "approve_sha256": pin,
                        "local": local, "quota": quota, "provider_called": False,
                        "live_enabled": policy.live_enabled, "free_proven": False,
                        "production_ready": False, "published": False}
            stage = "live-candidate"
            # Existing private controller checks one-use consent, rereads GitLab and
            # gateway, accounts for each call, scans all data and never publishes.
            result = private.dispatch(args, env, token, password)
            if (result.get("published") is not False or result.get("free_proven") is not False
                    or result.get("production_ready") is not False):
                raise ValueError("gitlab-pilot-unexpected-result")
            return result
    except Exception as exc:
        reason = actions.reason_code(exc)
        if not reason.startswith(("gitlab-", "qualification-", "issue-controller-", "private-",
                                  "gateway-", "real-git-", "missing-", "invalid-", "target-",
                                  "allowed-", "image-", "test-", "issue-")):
            reason = type(exc).__name__
        return {"status": "BLOCKED", "stage": stage, "reason": reason,
                "provider_called": None if stage == "live-candidate" else False,
                "free_proven": False, "production_ready": False, "published": False}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--policy", required=True, type=Path)
    for name in ("state-dir", "qualification-dir"):
        p.add_argument("--" + name, required=True, type=Path)
    for name in ("run-name", "qualification-sha256"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--issue", required=True, type=int)
    p.add_argument("--calls", type=int, default=12)
    p.add_argument("--test-timeout", type=int, default=120)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight")
    launch = sub.add_parser("run")
    launch.add_argument("--approve", required=True)
    for flag in ("confirm-free-only", "exclusive-gateway", "authorize-external-processing"):
        launch.add_argument("--" + flag, required=True, action="store_true")
    args = p.parse_args(argv)
    token = os.environ.pop("GITLAB_TOKEN", "")
    password = os.environ.pop("V2_FREELLMAPI_ADMIN_PASSWORD", "")
    try:
        policy = Policy.parse(read_private(args.policy, 8192))
        result = run(args, policy, dict(os.environ), token, password)
    except Exception:
        result = {"status": "BLOCKED", "stage": "policy", "provider_called": False,
                  "production_ready": False, "published": False, "free_proven": False}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] in ("PREFLIGHT_PASS", "PASS") else 2


if __name__ == "__main__":
    raise SystemExit(main())
