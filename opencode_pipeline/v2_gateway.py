"""Experimental OpenAI-compatible admission gateway, one run/phase per instance.

Not exposed or started by the pipeline. Run in a separate trusted service;
only this service may reach OmniRoute. The agent must never access its DB or
upstream key. The callable is WSGI-compatible; production serving, network
isolation, upstream retry settings and real streaming remain to be validated.
"""
from __future__ import annotations

import hmac
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import requests

from opencode_pipeline.operational_limits import setting

from .v2_budget import Budget, BudgetDenied, Routes, authorize
from .v2_contract import parse_json
from .v2_failure_detail import transport_diagnostic
from .v2_ledger import Ledger, OutputWitness, digest, title_prompt_digest

UPSTREAM = "http://omniroute:20128/v1/chat/completions"
MAX_BODY = setting('v2_gateway.max_body', 2_000_000)
MAX_RESPONSE = setting('v2_gateway.max_response', 8_000_000)
FALLBACK = frozenset((402, 404, 429, 503))


def _post(body: dict, key: str, timeout: float) -> Any:
    # No redirects, ambient proxies or automatic HTTP retries.
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(UPSTREAM, json=body, headers={"Authorization": f"Bearer {key}",
                                "Accept-Encoding": "identity"}, stream=True,
                                allow_redirects=False, timeout=(min(5, timeout), min(10, timeout)))
    except BaseException:
        session.close()
        raise
    return response, session.close


class IncompleteResponse(RuntimeError):
    """Upstream did not prove a complete, bounded OpenAI response."""


class ResponseCheck:
    """Bound bytes and recognize a complete OpenAI-compatible response.

    The SSE path passes bytes through without rewriting them. A terminal
    [DONE] data event is required; mere HTTP EOF is not a successful stream.
    This is transport validation, not validation of model output or usage.
    """

    def __init__(self, streaming: bool, witness: OutputWitness | None = None):
        self.witness = witness
        self.streaming = streaming
        self.total = 0
        self.buffer = bytearray()
        self.data: list[bytes] = []
        self.done = False
        self.saw_choice = False

    def _payload(self, payload: bytes) -> None:
        if self.done:
            raise IncompleteResponse("événement après terminaison SSE")
        if self.streaming and payload == b"[DONE]":
            if not self.saw_choice:
                raise IncompleteResponse("flux sans choix")
            self.done = True
            return
        try:
            value = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise IncompleteResponse("réponse JSON invalide") from exc
        if not isinstance(value, dict) or "error" in value or not isinstance(value.get("choices"), list):
            raise IncompleteResponse("réponse amont invalide")
        self.saw_choice |= bool(value["choices"])
        if self.witness is not None:
            self.witness.feed(value)

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self.total > MAX_RESPONSE:
            raise IncompleteResponse("réponse trop volumineuse")
        self.buffer.extend(chunk)
        if not self.streaming:
            return
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        for raw in lines:
            line = raw.rstrip(b"\r")
            if not line:
                if self.data:
                    self._payload(b"\n".join(self.data))
                    self.data.clear()
            elif line.startswith(b"data:"):
                self.data.append(bytes(line[5:].removeprefix(b" ")))
            elif line.startswith(b"event:") and line[6:].strip() == b"error":
                raise IncompleteResponse("événement SSE d'erreur")

    def finish(self) -> None:
        if self.streaming:
            if self.buffer.strip() or self.data or not self.done:
                raise IncompleteResponse("flux SSE interrompu avant [DONE]")
        else:
            self._payload(bytes(self.buffer))
            if not self.saw_choice:
                raise IncompleteResponse("réponse sans choix")


class Gateway:
    def __init__(self, budget: Budget, routes: Routes, *, token: str, upstream_key: str,
                 child_role: str, post: Callable = _post, ledger: Ledger | None = None,
                 canaries: tuple[str, ...] = ()):
        if child_role not in ("developer", "auditor") or not isinstance(token, str) or len(token) < 32 or not upstream_key:
            raise ValueError("configuration gateway invalide")
        self.budget, self.routes, self.token, self.key = budget, routes, token, upstream_key
        self.allowed = frozenset(("orchestrator", child_role))
        self.post = post
        self.title_alias = "orchestrator"
        self.buffered_responses = False
        self.ledger = ledger
        if (canaries and ledger is None) or len(canaries) > 64 or any(
                not isinstance(n, str) or not re.fullmatch(r"V2_CANARY_[a-f0-9]{32}", n) for n in canaries):
            raise ValueError("invalid synthetic canaries")
        self.canaries = canaries
        if ledger is not None and (ledger.run != budget.run_id or ledger.phase != ("tdd" if child_role == "developer" else "code-review")):
            raise ValueError("ledger scope mismatch")

    @staticmethod
    def _error(start: Callable, status: str, message: str) -> Iterable[bytes]:
        payload = json.dumps({"error": {"message": message, "type": "pipeline_gateway"}}).encode()
        start(status, [("Content-Type", "application/json"), ("Content-Length", str(len(payload)))])
        return [payload]

    def __call__(self, env: dict, start: Callable) -> Iterable[bytes]:
        header = env.get("HTTP_AUTHORIZATION", "")
        if not hmac.compare_digest(str(header).encode(), ("Bearer " + self.token).encode()):
            return self._error(start, "401 Unauthorized", "unauthorized")
        if env.get("PATH_INFO") != "/v1/chat/completions" or env.get("REQUEST_METHOD") != "POST" or env.get("QUERY_STRING"):
            return self._error(start, "404 Not Found", "endpoint interdit")
        if env.get("HTTP_CONTENT_ENCODING", "identity") != "identity":
            return self._error(start, "400 Bad Request", "compression non supportée")
        try:
            length = int(env.get("CONTENT_LENGTH", ""))
            if not 0 < length <= MAX_BODY:
                raise ValueError
            raw = env["wsgi.input"].read(length)
            if len(raw) != length:
                raise ValueError
            body = parse_json(raw)
            if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not isinstance(body.get("messages"), list):
                raise ValueError
            alias = body["model"]
            if alias not in self.allowed or ("stream" in body and type(body["stream"]) is not bool):
                raise ValueError
            # Reject provider-specific routing overrides; only explicitly reviewed
            # OpenAI chat fields are accepted. No arbitrary upstream endpoints.
            allowed_keys = {"model", "messages", "stream", "stream_options", "tools", "tool_choice",
                            "parallel_tool_calls", "temperature", "top_p", "max_tokens",
                            "max_completion_tokens", "stop", "seed", "response_format",
                            "frequency_penalty", "presence_penalty", "reasoning_effort", "user"}
            if self.ledger is not None:
                # WP1 observed exactly this union of request keys. New
                # shapes in the ledger-backed pilot require review, not auto-allow.
                allowed_keys = {"model", "messages", "stream", "stream_options", "tools", "max_completion_tokens"}
            if body.keys() - allowed_keys:
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            return self._error(start, "400 Bad Request", "requête ou modèle interdit")
        # Inspect decoded JSON as well as raw bytes: escaped ASCII canaries
        # must not evade the detector. No body or nonce enters the ledger.
        if self.canaries and any(n in json.dumps(body, ensure_ascii=False) or n.encode() in raw
                                 for n in self.canaries):
            if self.ledger is None:
                raise RuntimeError("missing canary ledger")
            rid = uuid.uuid4().hex
            self.ledger.append(rid, "request", {"alias": alias, "canary_hit": True, "body_sha256": digest(body)})
            self.ledger.append(rid, "result", {"status": "canary-blocked"})
            return self._error(start, "403 Forbidden", "synthetic canary blocked")
        # Never forward a caller-selected user identity to the upstream.
        body.pop("user", None)
        return self._forward(body, alias, start)

    def _forward(self, body: dict, alias: str, start: Callable) -> Iterator[bytes]:
        previous = None
        status = None
        while True:
            rid = uuid.uuid4().hex
            try:
                admission = authorize(self.budget, self.routes, rid, alias,
                                      previous=previous, http_status=status)
            except BudgetDenied:
                yield from self._error(start, "429 Too Many Requests", "budget ou route épuisés")
                return
            if self.ledger is not None:
                self.ledger.append(rid, "request", {"alias": alias, "upstream_model": admission.model,
                    "body_sha256": digest(body), "has_tools": bool(body.get("tools")),
                    "title_prompt_sha256": title_prompt_digest(body, alias=self.title_alias)})
            deadline = time.monotonic() + admission.timeout_seconds
            try:
                response, close_session = self.post({**body, "model": admission.model}, self.key,
                                                    admission.timeout_seconds)
            except Exception as exc:
                self.budget.finish(rid, "uncertain")
                if self.ledger is not None:
                    self.ledger.append(rid, "result", {"status": "uncertain",
                        "transport_diagnostic": transport_diagnostic(exc)})
                yield from self._error(start, "502 Bad Gateway", "transport incertain; aucun replay")
                return
            completed = False
            witnessed: dict[str, Any] = {}
            buffered: bytearray | None = None
            try:
                status = response.status_code
                if status in FALLBACK:
                    # Explicit error response, no bytes passed to the client.
                    completed = True
                    previous = admission.model
                elif status != 200:
                    completed = True
                    yield from self._error(start, "502 Bad Gateway", "refus amont; aucun replay")
                    return
                else:
                    # No upstream headers, cookies or redirects are passed through.
                    streaming = body.get("stream", False)
                    witness = OutputWitness() if self.ledger is not None else None
                    check = ResponseCheck(streaming, witness)
                    if streaming and self.buffered_responses:
                        buffered = bytearray()
                    elif streaming:
                        start("200 OK", [("Content-Type", "text/event-stream"), ("Cache-Control", "no-store")])
                    for chunk in response.iter_content(chunk_size=1024):
                        if time.monotonic() >= deadline or self.budget.is_cancelled():
                            raise TimeoutError("deadline ou annulation")
                        if chunk:
                            check.feed(chunk)
                            if buffered is not None:
                                buffered.extend(chunk)
                            elif streaming:
                                yield chunk
                    if time.monotonic() >= deadline or self.budget.is_cancelled():
                        raise TimeoutError("deadline ou annulation")
                    check.finish()
                    if witness is not None:
                        witnessed = witness.result()
                    if not streaming:
                        if self.buffered_responses:
                            buffered = check.buffer
                        else:
                            start("200 OK", [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
                            yield bytes(check.buffer)
                    completed = True
                    if buffered is None:
                        return
            finally:
                try:
                    response.close()
                finally:
                    try:
                        close_session()
                    finally:
                        outcome = ("ok" if status == 200 else "failed") if completed else "uncertain"
                        self.budget.finish(rid, outcome)
                        if self.ledger is not None:
                            self.ledger.append(rid, "result", {"status": outcome, "http_status": status, **witnessed})
            # For the bounded external pilot, finish validation and accounting
            # before emitting any response bytes. Client EOF/cancellation after
            # receiving the result cannot race the trusted result witness.
            if buffered is not None:
                content_type = "text/event-stream" if body.get("stream", False) else "application/json"
                start("200 OK", [("Content-Type", content_type), ("Cache-Control", "no-store")])
                yield bytes(buffered)
                return


def phase_gateways(budgets: dict[str, Budget], routes: Routes, *, tokens: dict[str, str],
                   ledgers: dict[str, Ledger], upstream_key: str, post: Callable = _post) -> dict[str, Gateway]:
    """Trusted factory: distinct credentials and ledgers for the two phases."""
    phases = {"tdd": "developer", "code-review": "auditor"}
    if set(budgets) != set(phases) or set(tokens) != set(phases) or set(ledgers) != set(phases):
        raise ValueError("phase inventory")
    if len(set(tokens.values())) != 2:
        raise ValueError("phase tokens reused")
    return {phase: Gateway(budgets[phase], routes, token=tokens[phase], upstream_key=upstream_key,
                           child_role=role, post=post, ledger=ledgers[phase]) for phase, role in phases.items()}
