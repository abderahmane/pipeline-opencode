"""External audit request/receipt gate; never proves Claude execution or admits release."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from threading import Lock
from typing import Any


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _hex(value: Any, length: int = 64) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None
    )


def _label(value: Any) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", value) is not None
    )


def _integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    allow_dispatch: bool = False
    reviewer_id: str = ""
    model: str = ""
    public_key_hex: str = ""
    scopes: tuple[str, ...] = (
        "regression",
        "live-contracts",
        "security",
        "configuration",
    )
    ttl_seconds: int = 3600
    max_evidence: int = 256
    max_findings: int = 100
    max_report_bytes: int = 262144

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.allow_dispatch) is not bool
            or (self.allow_dispatch and not self.enabled)
        ):
            raise ValueError("invalid audit switches")
        if (
            not isinstance(self.scopes, tuple)
            or not 1 <= len(self.scopes) <= 64
            or not all(_label(s) for s in self.scopes)
            or len(set(self.scopes)) != len(self.scopes)
        ):
            raise ValueError("invalid audit scopes")
        for value, low, high in (
            (self.ttl_seconds, 1, 604800),
            (self.max_evidence, 1, 4096),
            (self.max_findings, 1, 1000),
            (self.max_report_bytes, 1024, 4194304),
        ):
            if not _integer(value, low, high):
                raise ValueError("invalid audit limit")
        if (
            not all(
                isinstance(v, str)
                for v in (self.reviewer_id, self.model, self.public_key_hex)
            )
            or (self.reviewer_id and not _label(self.reviewer_id))
            or (self.model and not _label(self.model))
            or (self.public_key_hex and not _hex(self.public_key_hex))
            or (
                self.enabled
                and not (
                    _label(self.reviewer_id)
                    and _label(self.model)
                    and _hex(self.public_key_hex)
                )
            )
        ):
            raise ValueError("invalid reviewer configuration")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("unknown audit configuration")
        values = dict(data)
        if isinstance(values.get("scopes"), list):
            values["scopes"] = tuple(values["scopes"])
        return cls(**values)


def _context(
    config: Config, candidate_sha256: Any, evidence: Any, now: Any
) -> dict[str, str]:
    if not config.enabled:
        raise ValueError("audit disabled")
    if (
        not _hex(candidate_sha256)
        or not _integer(now, 1, 2**53 - 1 - config.ttl_seconds)
        or not isinstance(evidence, dict)
        or not 1 <= len(evidence) <= config.max_evidence
        or not all(_label(k) and _hex(v) for k, v in evidence.items())
    ):
        raise ValueError("invalid audit context")
    return dict(evidence)


class Controller:
    """Single pending request; trusted caller authenticates operator and supplies fresh hashes.

    Optional dispatch invokes an injected, trusted adapter exactly once, after approval.
    No network transport is provided. Signer identity is a local trust assumption.
    State is intentionally in-memory: restart invalidates pending requests.
    """

    def __init__(self, config: Config) -> None:
        if not isinstance(config, Config):
            raise ValueError("validated configuration required")
        self.config = config
        self._lock = Lock()
        self._pending: dict[str, Any] | None = None
        self._token_sha: str | None = None

    def prepare(
        self, *, candidate_sha256: str, evidence: dict[str, str], now: int
    ) -> dict[str, Any]:
        evidence = _context(self.config, candidate_sha256, evidence, now)
        with self._lock:
            req = {
                "schema": "v3-audit-request/1",
                "nonce": secrets.token_hex(24),
                "candidate_sha256": candidate_sha256,
                "evidence": evidence,
                "reviewer_id": self.config.reviewer_id,
                "model": self.config.model,
                "scopes": list(self.config.scopes),
                "issued_at": now,
                "expires_at": now + self.config.ttl_seconds,
                "review_only": True,
                "production_ready": False,
            }
            token = secrets.token_urlsafe(24)
            self._pending = req
            self._token_sha = digest(token)
            return {
                "request": json.loads(canonical(req)),
                "approval_token": token,
                "request_sha256": digest(req),
                "dispatch_authorized": False,
            }

    @classmethod
    def resume_review_only(cls, config: Config, request: dict[str, Any]) -> Controller:
        """Restore a trusted private request for receipt verification, never dispatch."""
        if (
            config.allow_dispatch
            or not isinstance(request, dict)
            or set(request)
            != {
                "schema",
                "nonce",
                "candidate_sha256",
                "evidence",
                "reviewer_id",
                "model",
                "scopes",
                "issued_at",
                "expires_at",
                "review_only",
                "production_ready",
            }
        ):
            raise ValueError("invalid persisted review request")
        _context(
            config,
            request["candidate_sha256"],
            request["evidence"],
            request["issued_at"],
        )
        if (
            request["schema"] != "v3-audit-request/1"
            or not _hex(request["nonce"], 48)
            or request["reviewer_id"] != config.reviewer_id
            or request["model"] != config.model
            or request["scopes"] != list(config.scopes)
            or type(request["expires_at"]) is not int
            or request["expires_at"] != request["issued_at"] + config.ttl_seconds
            or request["review_only"] is not True
            or request["production_ready"] is not False
        ):
            raise ValueError("persisted review request mismatch")
        controller = cls(config)
        controller._pending = json.loads(canonical(request))
        return controller

    def cancel(self) -> None:
        with self._lock:
            self._pending = None
            self._token_sha = None

    def _current(
        self, candidate_sha256: str, evidence: dict[str, str], now: int
    ) -> dict[str, Any]:
        evidence = _context(self.config, candidate_sha256, evidence, now)
        req = self._pending
        if (
            req is None
            or not req["issued_at"] <= now < req["expires_at"]
            or req["candidate_sha256"] != candidate_sha256
            or req["evidence"] != evidence
        ):
            raise ValueError("missing, expired or changed audit request")
        return req

    def dispatch(
        self,
        token: str,
        adapter: Callable[[dict[str, Any]], Any],
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
    ) -> Any:
        with self._lock:
            req = self._current(candidate_sha256, evidence, now)
            if (
                not self.config.allow_dispatch
                or not callable(adapter)
                or not isinstance(token, str)
                or len(token) > 128
                or self._token_sha is None
                or not hmac.compare_digest(self._token_sha, digest(token))
            ):
                raise ValueError("audit dispatch not approved")
            self._token_sha = (
                None  # even ambiguous delivery is never automatically retried
            )
            snapshot = json.loads(canonical(req))
        return adapter(snapshot)

    def accept(
        self,
        report: dict[str, Any],
        signature_hex: str,
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
    ) -> dict[str, Any]:
        with self._lock:
            req = self._current(candidate_sha256, evidence, now)
            if not isinstance(report, dict) or not _hex(signature_hex, 128):
                raise ValueError("invalid signed report")
            # Bound the schema before canonicalization; arbitrary nested objects are rejected.
            required = {
                "schema",
                "request_sha256",
                "reviewer_id",
                "model",
                "completed_at",
                "checks",
                "findings",
            }
            if (
                set(report) != required
                or report["schema"] != "v3-audit-report/1"
                or report["request_sha256"] != digest(req)
                or report["reviewer_id"] != req["reviewer_id"]
                or report["model"] != req["model"]
                or not _integer(report["completed_at"], req["issued_at"], now)
            ):
                raise ValueError("report/request mismatch")
            checks, findings = report["checks"], report["findings"]
            if (
                not isinstance(checks, dict)
                or set(checks) != set(req["scopes"])
                or not all(
                    isinstance(v, str) and v in ("pass", "fail", "not_run")
                    for v in checks.values()
                )
                or not isinstance(findings, list)
                or len(findings) > self.config.max_findings
            ):
                raise ValueError("invalid audit coverage")
            seen: set[str] = set()
            for item in findings:
                if (
                    not isinstance(item, dict)
                    or set(item) != {"id", "severity", "evidence", "summary"}
                    or not _label(item["id"])
                    or item["id"] in seen
                    or item["severity"]
                    not in ("info", "low", "medium", "high", "critical")
                    or not isinstance(item["summary"], str)
                    or not 1 <= len(item["summary"]) <= 4096
                    or not isinstance(item["evidence"], list)
                    or not 1 <= len(item["evidence"]) <= self.config.max_evidence
                    or not all(
                        isinstance(v, str) and v in req["evidence"]
                        for v in item["evidence"]
                    )
                ):
                    raise ValueError("invalid audit finding")
                seen.add(item["id"])
            raw = canonical(report)
            if len(raw) > self.config.max_report_bytes:
                raise ValueError("audit report size limit")
            try:
                from cryptography.exceptions import InvalidSignature
                from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                    Ed25519PublicKey,
                )
            except ImportError as exc:
                raise ValueError("trusted cryptography dependency unavailable") from exc
            try:
                Ed25519PublicKey.from_public_bytes(
                    bytes.fromhex(self.config.public_key_hex)
                ).verify(bytes.fromhex(signature_hex), raw)
            except (ValueError, InvalidSignature) as exc:
                raise ValueError("review signature invalid") from exc
            self._pending = None
            self._token_sha = None
            blocked = any(v != "pass" for v in checks.values()) or any(
                f["severity"] != "info" for f in findings
            )
            return {
                "schema": "v3-audit-receipt/1",
                "status": "review_blocked" if blocked else "signed_review_pass",
                "request_sha256": digest(req),
                "report_sha256": hashlib.sha256(raw).hexdigest(),
                "signature_verified": True,
                "reviewer_id": req["reviewer_id"],
                "model": req["model"],
                "claude_execution_verified": False,
                "independence_proven": False,
                "production_ready": False,
                "release_authorized": False,
            }
