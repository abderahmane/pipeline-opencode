"""Opt-in, bounded public advisory and registry queries for V2.18 inventory."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from scripts import v2_ext_dependencies as inventory

OSV = "https://api.osv.dev/v1/query"
PYPI = "https://pypi.org/pypi/"
NPM = "https://registry.npmjs.org/"
Transport = Callable[[str, dict[str, Any] | None, int, int], dict[str, Any]]


def package_key(ecosystem: str, name: str) -> str:
    if ecosystem not in {"PyPI", "npm"}:
        raise ValueError("unsupported ecosystem")
    name = inventory.normalized(ecosystem, name)
    if any(part in {".", ".."} for part in name.removeprefix("@").split("/")):
        raise ValueError("invalid package path")
    return f"{ecosystem}:{name}"


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    allow_network: bool = False
    public_packages: tuple[str, ...] = ()
    osv_enabled: bool = True
    registry_enabled: bool = True
    timeout_seconds: int = 10
    max_requests: int = 100
    max_pages: int = 5
    max_response_bytes: int = 4 * 1024 * 1024

    def __post_init__(self) -> None:
        for key in ("enabled", "allow_network", "osv_enabled", "registry_enabled"):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f"invalid {key}")
        for key, low, high in [
            ("timeout_seconds", 1, 60),
            ("max_requests", 1, 1000),
            ("max_pages", 1, 50),
            ("max_response_bytes", 1024, 16 * 1024 * 1024),
        ]:
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"invalid {key}")
        if (
            not isinstance(self.public_packages, (tuple, list))
            or len(self.public_packages) > 10000
        ):
            raise ValueError("invalid public package list")
        normalized = []
        for entry in self.public_packages:
            if not isinstance(entry, str) or ":" not in entry:
                raise ValueError("invalid public package key")
            normalized.append(package_key(*entry.split(":", 1)))
        object.__setattr__(self, "public_packages", tuple(sorted(set(normalized))))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("unknown configuration field")
        return cls(**data)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate JSON key")
        result[k] = v
    return result


def http_json(
    url: str, payload: dict[str, Any] | None, timeout: int, limit: int
) -> dict[str, Any]:
    # No environment proxies, redirects, credentials, arbitrary destinations or package downloads.
    parts = urlsplit(url)
    allowed = (
        url == OSV
        and payload is not None
        or payload is None
        and parts.netloc == "pypi.org"
        and parts.path.startswith("/pypi/")
        and parts.path.endswith("/json")
        or payload is None
        and parts.netloc == "registry.npmjs.org"
        and parts.path.endswith("/latest")
    )
    if parts.scheme != "https" or parts.query or parts.fragment or not allowed:
        raise ValueError("destination not permitted")
    request = Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "OpenCode-V2-dependency-review",
        },
        method="GET" if payload is None else "POST",
    )
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("response limit exceeded")
    obj = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(obj, dict):
        raise ValueError("invalid response object")
    return obj


class BudgetExhausted(ValueError):
    pass


class Queries:
    def __init__(self, config: Config, transport: Transport):
        self.config = config
        self.transport = transport
        self.attempts = 0

    def get(self, url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.attempts >= self.config.max_requests:
            raise BudgetExhausted("request budget exhausted")
        self.attempts += 1
        result = self.transport(
            url, payload, self.config.timeout_seconds, self.config.max_response_bytes
        )
        if not isinstance(result, dict):
            raise ValueError("invalid response")
        return result

    def osv(self, ecosystem: str, name: str, version: str) -> dict[str, Any]:
        ids: set[str] = set()
        tokens: set[str] = set()
        payload: dict[str, Any] = {
            "package": {"ecosystem": ecosystem, "name": name},
            "version": version,
        }
        reason = "page_limit"
        for _ in range(self.config.max_pages):
            try:
                response = self.get(OSV, payload.copy())
                if set(response) - {"vulns", "next_page_token"}:
                    raise ValueError("unexpected OSV fields")
                records = response.get("vulns", [])
                if not isinstance(records, list):
                    raise ValueError("invalid advisory list")
                for advisory in records:
                    aid = advisory.get("id") if isinstance(advisory, dict) else None
                    if not isinstance(aid, str) or not inventory.ADVID.fullmatch(aid):
                        raise ValueError("invalid advisory id")
                    # A withdrawn record is not proof of an active vulnerability.
                    if "withdrawn" in advisory:
                        raise ValueError("withdrawn advisory requires review")
                    ids.add(aid)
                token = response.get("next_page_token", "")
                if not isinstance(token, str) or len(token) > 4096:
                    raise ValueError("invalid page token")
                if not token:
                    return {
                        "status": "matches_returned" if ids else "no_match_returned",
                        "advisory_ids": sorted(ids),
                        "pages_complete": True,
                    }
                if token in tokens:
                    reason = "repeated_page_token"
                    break
                tokens.add(token)
                payload["page_token"] = token
            except BudgetExhausted:
                reason = "request_budget"
                break
            except (OSError, HTTPException, ValueError, RecursionError):
                reason = "request_or_response_error"
                break
        return {
            "status": "partial",
            "advisory_ids": sorted(ids),
            "pages_complete": False,
            "reason": reason,
        }

    def latest(self, ecosystem: str, name: str) -> dict[str, Any]:
        encoded = quote(name, safe="")
        try:
            if ecosystem == "PyPI":
                result = self.get(PYPI + encoded + "/json")
                info = result.get("info")
                urls = result.get("urls")
                if (
                    not isinstance(info, dict)
                    or not isinstance(urls, list)
                    or not any(
                        isinstance(x, dict) and x.get("yanked") is False for x in urls
                    )
                ):
                    raise ValueError("no non-yanked distribution evidenced")
                version = info.get("version")
                returned_name = info.get("name")
            else:
                result = self.get(NPM + encoded + "/latest")
                version = result.get("version")
                returned_name = result.get("name")
            if not isinstance(returned_name, str) or not isinstance(version, str):
                raise ValueError("invalid registry metadata")
            if package_key(ecosystem, returned_name) != package_key(ecosystem, name):
                raise ValueError("registry identity mismatch")
            parsed = inventory.version_key(ecosystem, version)
            if ecosystem == "PyPI" and (parsed.is_prerelease or parsed.is_devrelease):
                raise ValueError("not a stable release")
            return {"status": "reported", "latest_version": version}
        except BudgetExhausted:
            reason = "request_budget"
        except (OSError, HTTPException, ValueError, TypeError, RecursionError):
            reason = "request_or_response_error"
        return {"status": "unavailable", "reason": reason}


def scan(
    root: Path, config: Config, *, transport: Transport | None = None
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "security_qualification_complete": False,
        "installed_environment_verified": False,
        "upgrade_validated": False,
        "requests_attempted": 0,
        "results": [],
    }
    if not config.enabled:
        return base | {"status": "disabled"}
    if not config.allow_network:
        return base | {"status": "network_not_authorized"}
    if not (config.osv_enabled or config.registry_enabled):
        return base | {"status": "no_sources_enabled"}
    report = inventory.scan(root)
    keys = Counter(
        (r["ecosystem"], r["name"], r["version"])
        for r in report["dependencies"]
        if r["version"] is not None
    )
    unresolved = sum(r["version"] is None for r in report["dependencies"])
    queries = Queries(config, http_json if transport is None else transport)
    allow = set(config.public_packages)
    latest: dict[str, dict[str, Any]] = {}
    results = []
    for (ecosystem, name, version), count in sorted(keys.items()):
        entry = {
            "ecosystem": ecosystem,
            "name": name,
            "version": version,
            "manifest_rows": count,
        }
        try:
            key = package_key(ecosystem, name)
        except ValueError:
            key = ""
        if key not in allow:
            entry.update(
                osv={"status": "not_allowlisted"},
                registry={"status": "not_allowlisted"},
            )
        else:
            entry["osv"] = (
                queries.osv(ecosystem, name, version)
                if config.osv_enabled
                else {"status": "disabled"}
            )
            if not config.registry_enabled:
                entry["registry"] = {"status": "disabled"}
            else:
                if key not in latest:
                    latest[key] = queries.latest(ecosystem, name)
                comparison = latest[key].copy()
                if comparison["status"] == "reported":
                    current = inventory.version_key(ecosystem, version)
                    new = inventory.version_key(ecosystem, comparison["latest_version"])
                    comparison["status"] = (
                        "newer_reported"
                        if new > current
                        else ("same_reported" if new == current else "older_reported")
                    )
                entry["registry"] = comparison
        results.append(entry)
    complete = (
        not unresolved
        and report["inventory_complete_for_supported_formats"]
        and all(
            r["osv"]["status"] in {"matches_returned", "no_match_returned", "disabled"}
            and r["registry"]["status"]
            in {"newer_reported", "same_reported", "older_reported", "disabled"}
            for r in results
        )
    )
    return base | {
        "status": "queries_completed" if complete else "incomplete",
        "provenance": "public_https_transport"
        if transport is None
        else "injected_transport",
        "as_of": datetime.now(UTC).isoformat(),
        "results": results,
        "requests_attempted": queries.attempts,
        "unresolved_rows": unresolved,
        "inventory_issue_count": len(report["issues"]),
        "query_coverage_complete": complete,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    try:
        config = Config.from_mapping(
            json.loads(
                inventory.read_regular(args.config, 1024 * 1024),
                object_pairs_hook=_unique_object,
            )
        )
        result = scan(args.root, config)
    except (OSError, ValueError, RuntimeError, RecursionError):
        parser.exit(2, "Dependency review failed: invalid input or resource limit.\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
