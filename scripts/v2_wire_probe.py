#!/usr/bin/env python3
"""V2 local-only wire observation. Does not qualify delegation or policies."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import socket
from typing import Any

from opencode_pipeline import native_v2 as native

TOKEN = "synthetic-wire-token-not-a-secret"
MARKER = "V2_WIRE_FIXTURE_OK"
MODELS = ("orchestrator", "developer", "auditor")
MAX_CALLS = 12
MAX_BODY = 2 * 1024 * 1024


def encode(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()


def completion(model: str, stream: bool, marker: str = MARKER, call: dict[str, Any] | None = None) -> bytes:
    common = {"id": "fixture-1", "created": 1, "model": model}
    message: dict[str, Any] = {"role": "assistant", "content": marker}
    reason = "stop"
    if call is not None:
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        reason = "tool_calls"
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    if not stream:
        return encode({**common, "object": "chat.completion", "choices": [
            {"index": 0, "message": message, "finish_reason": reason}], "usage": usage})
    delta_message = message if call is None else {**message, "tool_calls": [{"index": 0, **call}]}
    frames = [{**common, "object": "chat.completion.chunk", "choices": [
        {"index": 0, "delta": delta, "finish_reason": reason}]}
        for delta, reason in ((delta_message, None), ({}, reason))]
    frames.append({**common, "object": "chat.completion.chunk", "choices": [], "usage": usage})
    return b"".join(b"data: " + encode(f) + b"\n\n" for f in frames) + b"data: [DONE]\n\n"


def tool_shape(tools: object) -> list[dict[str, Any]]:
    """Only bounded identifier/schema structure, never tool descriptions or values."""
    if not isinstance(tools, list):
        return []
    def name(v: object) -> str:
        return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", v) else "<redacted>"
    result = []
    for t in tools[:100]:
        f = t.get("function") if isinstance(t, dict) else None
        if not isinstance(f, dict):
            continue
        p = f.get("parameters")
        p = p if isinstance(p, dict) else {}
        props = p.get("properties", {})
        required = p.get("required", [])
        result.append({"name": name(f.get("name")),
                       "fields": sorted(name(k) for k in props) if isinstance(props, dict) else [],
                       "required": sorted(name(k) for k in required) if isinstance(required, list) else []})
    return result


class Delegation:
    """A single deterministic tool call and correlated child result, not a session audit."""
    def __init__(self, phase: str) -> None:
        self.child = native.DEVELOPER if phase == "tdd" else native.AUDITOR
        self.model = "developer" if phase == "tdd" else "auditor"
        self.call_id = "call_fixture_" + secrets.token_hex(8)
        self.prompt = "V2_CHILD_PROMPT_" + secrets.token_hex(12)
        self.child_marker = "V2_CHILD_RESULT_" + secrets.token_hex(12)
        self.parent_marker = "V2_PARENT_RESULT_" + secrets.token_hex(12)
        self.issued = False
        self.child_requests = 0
        self.correlated = False
        self.errors: list[str] = []
        self.parent_traces: list[dict[str, Any]] = []
        self.correlation_kind: str | None = None
        self.async_correlated = False
        self._ack_prefixes: set[bytes] = set()

    def inspect_parent(self, messages: list[dict[str, Any]]) -> str | None:
        """Observe only synthetic marker presence and relational IDs; never print payloads."""
        ids: dict[str, str] = {}
        def alias(value: object) -> str | None:
            if not isinstance(value, str) or not value:
                return None
            if value == self.call_id:
                return "issued"
            if value not in ids:
                ids[value] = f"other-{len(ids) + 1}"
            return ids[value]

        matched_calls = set()
        correlated = None
        trace: list[dict[str, Any]] = []
        ack = False
        # The observed V2 transport has an immediate tool response without
        # the result, followed by a later user-role notification. Compare
        # exact transcript prefixes across requests, never log their content.
        def fingerprint(items: object) -> bytes:
            return hashlib.sha256(encode(items)).digest()

        for index, m in enumerate(messages):
            role = m.get("role")
            role = role if role in ("system", "user", "assistant", "tool", "developer", "function") else "unknown"
            content = m.get("content")
            has_marker = self.child_marker in json.dumps(content)
            entry: dict[str, Any] = {"role": role, "content_type": type(content).__name__,
                     "child_marker": has_marker, "tool_id": alias(m.get("tool_call_id"))}
            calls = m.get("tool_calls")
            if isinstance(calls, list):
                entry["calls"] = []
                for c in calls:
                    if not isinstance(c, dict):
                        continue
                    f = c.get("function")
                    f = f if isinstance(f, dict) else {}
                    args = f.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = None
                    exact = (role == "assistant" and f.get("name") == "subagent"
                             and args == {"agent": self.child, "description": "Synthetic delegation",
                                          "prompt": self.prompt})
                    cid = c.get("id")
                    if exact and isinstance(cid, str) and cid:
                        matched_calls.add(cid)
                    entry["calls"].append({"id": alias(cid), "exact_call": exact})
            if role == "tool" and has_marker:
                cid = m.get("tool_call_id")
                if cid == self.call_id:
                    correlated = "issued-id"
                elif isinstance(cid, str) and cid in matched_calls and correlated is None:
                    correlated = "replayed-exact-call"
            if (role == "tool" and m.get("tool_call_id") == self.call_id
                    and self.call_id in matched_calls and not has_marker
                    and isinstance(content, str) and content.strip()):
                ack = True
                if (index == len(messages) - 1 and self.child_requests == 1
                        and not any(e["child_marker"] for e in trace)):
                    self._ack_prefixes.add(fingerprint(messages))
            trace.append(entry)
        if (correlated is None and ack and self.child_requests == 1
                and len(messages) >= 4 and trace[-1]["role"] == "user"
                and isinstance(messages[-1].get("content"), str)
                and messages[-1]["content"].count(self.child_marker) == 1
                and trace[-2]["role"] == "assistant"
                and isinstance(messages[-2].get("content"), str)
                and not any(e["child_marker"] for e in trace[:-1])
                and fingerprint(messages[:-2]) in self._ack_prefixes):
            correlated = "async-user-notification"
        # Input body is bounded by MAX_BODY. Keep only a compact tail of message metadata.
        self.parent_traces.append({"message_count": len(messages), "messages": trace[-12:]})
        return correlated

    def reply(self, data: dict[str, Any]) -> bytes:
        model, stream = data["model"], data.get("stream", False)
        messages = data["messages"]
        if not all(isinstance(m, dict) for m in messages):
            self.errors.append("message-shape")
            return completion(model, stream)
        if model != "orchestrator":
            if (not self.issued or model != self.model or not any(
                    m.get("role") == "user" and self.prompt in json.dumps(m.get("content"))
                    for m in messages)):
                self.errors.append("unexpected-child")
                return completion(model, stream)
            self.child_requests += 1
            return completion(model, stream, self.child_marker)
        correlation = self.inspect_parent(messages) if self.issued else None
        if correlation:
            if not self.child_requests:
                self.errors.append("result-without-child")
                return completion(model, stream)
            if correlation == "async-user-notification":
                self.async_correlated = True
            else:
                self.correlated = True
            self.correlation_kind = correlation
            return completion(model, stream, self.parent_marker)
        if not self.issued and any(t["name"] == "subagent" for t in tool_shape(data.get("tools"))):
            self.issued = True
            call = {"id": self.call_id, "type": "function", "function": {"name": "subagent",
                    "arguments": json.dumps({"agent": self.child, "description": "Synthetic delegation",
                                             "prompt": self.prompt})}}
            return completion(model, stream, call=call)
        return completion(model, stream)

    def evidence(self) -> dict[str, Any]:
        return {"call_issued": self.issued, "expected_child": self.child,
                "child_requests": self.child_requests, "correlated_tool_result": self.correlated,
                "delegation_errors": self.errors, "correlation_kind": self.correlation_kind,
                "correlated_async_notification": self.async_correlated,
                "parent_traces": self.parent_traces}


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, *args: object) -> None:
        pass

    def respond(self, status: int, data: bytes, content_type: str = "application/json") -> None:
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, status: int) -> None:
        self.respond(status, encode({"error": {"message": "synthetic fixture refused"}}))

    def admit(self) -> bool:
        s = self.server
        s.count += 1
        if s.count > MAX_CALLS:
            self.refuse(429)
            return False
        # Never accept a real credential or record headers.
        if self.headers.get_all("Authorization") != [f"Bearer {TOKEN}"]:
            s.errors.append("auth")
            self.refuse(401)
            return False
        return True

    def do_GET(self) -> None:
        if not self.admit():
            return
        if self.path != "/v1/models":
            self.server.errors.append("get-route")
            self.refuse(404)
            return
        self.respond(200, encode({"object": "list", "data": [
            {"id": m, "object": "model", "created": 1, "owned_by": "fixture"} for m in MODELS]}))

    def do_POST(self) -> None:
        if not self.admit():
            return
        if self.path != "/v1/chat/completions":
            self.server.errors.append("responses-route" if self.path == "/v1/responses" else "post-route")
            self.refuse(404)
            return
        try:
            lengths = self.headers.get_all("Content-Length") or []
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
                raise ValueError
            size = int(lengths[0])
            if not 0 < size <= MAX_BODY:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            model, stream = data["model"], data.get("stream", False)
            if model not in MODELS or type(stream) is not bool or not isinstance(data.get("messages"), list):
                raise ValueError
        except (ValueError, KeyError, TypeError, OSError):
            self.server.errors.append("request-format")
            self.refuse(400)
            return
        self.server.events.append({"model": model, "stream": stream, "tools": tool_shape(data.get("tools"))})
        payload = self.server.delegation.reply(data) if self.server.delegation else completion(model, stream)
        self.respond(200, payload, "text/event-stream" if stream else "application/json")


class Server(HTTPServer):
    def __init__(self, delegation: Delegation | None = None) -> None:
        self.delegation = delegation
        self.count = 0
        self.events: list[dict[str, Any]] = []
        self.errors: list[str] = []
        super().__init__(("127.0.0.1", 0), Handler)

    def get_request(self) -> tuple[socket, Any]:
        sock, addr = super().get_request()
        sock.settimeout(3)
        return sock, addr

    def handle_error(self, *args: object) -> None:
        self.errors.append("transport")


@contextmanager
def fixture(delegation: Delegation | None = None) -> Iterator[Server]:
    with Server(delegation) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(5)


def session_linkage(listing: object, details: dict[str, Any], delegation: Delegation) -> dict[str, Any]:
    """Check the two observed session identities, not completeness or provenance."""
    rows = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(rows, list) or len(rows) != 2 or not all(isinstance(r, dict) for r in rows):
        return {"ok": False, "reason": "expected-two-listed-sessions"}
    roots = [r for r in rows if r.get("agent") == native.PARENT and not r.get("parentID")]
    children = [r for r in rows if r.get("agent") == delegation.child]
    if len(roots) != 1 or len(children) != 1:
        return {"ok": False, "reason": "unexpected-agents"}
    root, child = roots[0], children[0]
    rid, cid = root.get("id"), child.get("id")
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", v) for v in (rid, cid)):
        return {"ok": False, "reason": "invalid-session-id"}
    if rid == cid or child.get("parentID") != rid or set(details) != {rid, cid}:
        return {"ok": False, "reason": "unexpected-session-linkage"}
    for row, model in ((root, "orchestrator"), (child, delegation.model)):
        item = details[row["id"]]
        if not isinstance(item, dict) or any(item.get(k) != row.get(k) for k in
                ("id", "parentID", "agent", "model", "projectID", "location")):
            return {"ok": False, "reason": "list-detail-mismatch"}
        m = item.get("model")
        if not isinstance(m, dict) or m.get("id") != model or m.get("providerID") != native.PROVIDER:
            return {"ok": False, "reason": "unexpected-model"}
    project, location = root.get("projectID"), root.get("location")
    if not isinstance(project, str) or not project or project != child.get("projectID"):
        return {"ok": False, "reason": "project-mismatch"}
    if not isinstance(location, dict) or not isinstance(location.get("directory"), str) or not location["directory"] or location != child.get("location"):
        return {"ok": False, "reason": "location-mismatch"}
    return {"ok": True, "reason": "observed-list-and-details-consistent"}


def message_trace(response: object, delegation: Delegation, session_ids: dict[str, str]) -> dict[str, Any]:
    """Locate evidence within message fields, never emit content or raw IDs.

    Field/type discovery only: no assertion of notification authenticity.
    """
    rows = response.get("data") if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) > 100 or not all(isinstance(r, dict) for r in rows):
        return {"shape_ok": False, "messages": []}
    markers = {"prompt": delegation.prompt, "child_result": delegation.child_marker,
               "parent_result": delegation.parent_marker, "call_id": delegation.call_id}
    markers.update({"ref_" + alias: sid for sid, alias in session_ids.items()})
    # Only conventional schema identifiers; redact arbitrary keys and strings.
    known_keys = set("id type role agent model providerID content text value data input output arguments result callID toolCallID tool_call_id name tool state status message sessionID parentID childID metadata body payload error title finish rawFinish reason time outcome notification source parts context snapshot synthetic author target origin".split())
    enums = set("user assistant system tool developer message text tool-call tool-result tool_call tool_result reasoning step-start step-finish step_start step_finish notification synthetic event completed success succeeded failed error aborted cancelled canceled interrupted pending running idle busy stop tool_calls done ok start finish shell subagent".split())
    def enum(v: object) -> str | None:
        return v if isinstance(v, str) and v in enums else "other" if v is not None else None
    def hits(value: object, path: str = "", depth: int = 0) -> list[dict[str, Any]]:
        if depth > 10:
            return []
        if isinstance(value, str):
            return [{"path": path, "signal": k, "exact": value == marker, "count": value.count(marker)}
                    for k, marker in markers.items() if marker in value]
        if isinstance(value, list):
            return [h for i, part in enumerate(value[:100]) for h in hits(part, f"{path}[{i}]", depth + 1)]
        if isinstance(value, dict):
            return [h for k, v in list(value.items())[:100] for h in hits(v, path + "." + (k if k in known_keys else "<field>"), depth + 1)]
        return []
    result = []
    for i, row in enumerate(rows):
        m = row.get("model")
        model = m.get("id") if isinstance(m, dict) else None
        agent = row.get("agent")
        content = row.get("content")
        parts = []
        if isinstance(content, list):
            for p in content[:100]:
                parts.append({"type": enum(p.get("type")), "keys": sorted(k for k in p if k in known_keys)}
                             if isinstance(p, dict) else {"kind": type(p).__name__})
        result.append({"index": i, "type": enum(row.get("type")), "outcome": enum(row.get("outcome")),
                       "agent": agent if agent in (native.PARENT, native.DEVELOPER, native.AUDITOR) else None,
                       "model": model if model in MODELS else None,
                       "provider_matches": isinstance(m, dict) and m.get("providerID") == native.PROVIDER,
                       "parts": parts, "hits": hits(row)[:100]})
    return {"shape_ok": True, "messages": result}


def session_message_chain(listing: object, details: dict[str, Any], messages: dict[str, Any],
                          delegation: Delegation) -> dict[str, Any]:
    """Check typed references in the observed API page, not global completeness.

    The synthetic notification must refer to the actual child, not merely
    repeat its marker. Unknown schema or ambiguous matches fail closed.
    """
    def refuse(reason: str) -> dict[str, Any]:
        return {"ok": False, "reason": reason}
    if not session_linkage(listing, details, delegation)["ok"]:
        return refuse("linkage")
    rid = next(k for k, v in details.items() if v["agent"] == native.PARENT)
    cid = next(k for k, v in details.items() if v["agent"] == delegation.child)
    if set(messages) != {rid, cid}:
        return refuse("message-sessions")
    def rows(sid: str) -> list[dict[str, Any]] | None:
        page = messages[sid]
        data = page.get("data") if isinstance(page, dict) else None
        if not isinstance(data, list) or not 0 < len(data) <= 100 or not all(isinstance(r, dict) for r in data):
            return None
        return data
    parent, child = rows(rid), rows(cid)
    if parent is None or child is None:
        return refuse("message-shape")
    def author(row: dict[str, Any], agent: str, model: str) -> bool:
        m = row.get("model")
        return (row.get("type") == "assistant" and row.get("agent") == agent
                and isinstance(m, dict) and m.get("id") == model and m.get("providerID") == native.PROVIDER)
    def parts(row: dict[str, Any]) -> list[Any]:
        data = row.get("content")
        return data if isinstance(data, list) else []
    def exact_text(row: dict[str, Any], marker: str) -> int:
        return sum(isinstance(p, dict) and p.get("type") == "text" and p.get("text") == marker
                   for p in parts(row))
    def indexes(rows: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]) -> list[int]:
        return [i for i, row in enumerate(rows) if predicate(row)]
    def contains_once(value: object, marker: str) -> bool:
        return isinstance(value, str) and value.count(marker) == 1
    def successful(row: dict[str, Any]) -> bool:
        return row.get("type") == "idle" and row.get("outcome") == "succeeded"
    # The observed endpoint returns newest first. Require this observed
    # ordering rather than accepting a marker in any arbitrary message.
    child_done = indexes(child, successful)
    child_result = indexes(child, lambda r: author(r, delegation.child, delegation.model)
                            and exact_text(r, delegation.child_marker) == 1)
    child_prompt = indexes(child, lambda r: r.get("type") == "user" and contains_once(r.get("text"), delegation.prompt))
    if not (len(child_done) == len(child_result) == len(child_prompt) == 1
            and child_done[0] < child_result[0] < child_prompt[0]):
        return refuse("child-message-chain")
    calls = [(i, p, row) for i, row in enumerate(parent) for p in parts(row)
             if isinstance(p, dict) and p.get("type") == "tool"]
    if len(calls) != 1:
        return refuse("parent-tool-count")
    i, tool, row = calls[0]
    state = tool.get("state")
    if (not author(row, native.PARENT, "orchestrator") or tool.get("id") != delegation.call_id
            or tool.get("name") != "subagent" or not isinstance(state, dict)):
        return refuse("parent-call")
    args, meta = state.get("input"), state.get("metadata")
    # Validate the identity and prompt at their typed paths; additional
    # optional input fields do not substitute for these required values.
    if (not isinstance(args, dict) or args.get("agent") != delegation.child
            or args.get("prompt") != delegation.prompt or args.get("description") != "Synthetic delegation"
            or not isinstance(meta, dict) or meta.get("sessionID") != cid):
        return refuse("parent-call-reference")
    synthetic = indexes(parent, lambda r: r.get("type") == "synthetic")
    if len(synthetic) != 1:
        return refuse("synthetic-count")
    j = synthetic[0]
    note = parent[j]
    meta = note.get("metadata")
    if (not isinstance(meta, dict) or meta.get("childID") != cid
            or not contains_once(note.get("text"), delegation.child_marker)
            or not contains_once(note.get("text"), cid)):
        return refuse("synthetic-reference")
    done = indexes(parent, successful)
    final = indexes(parent, lambda r: author(r, native.PARENT, "orchestrator")
                    and exact_text(r, delegation.parent_marker) == 1)
    if not (len(done) == len(final) == 1 and done[0] < final[0] < j < i):
        return refuse("parent-message-chain")
    return {"ok": True, "reason": "typed-observed-message-chain", "scope": "observed-pages-only"}


def session_observation(output: bytes, delegation: Delegation, repo: Path, env: dict[str, str]) -> dict[str, Any]:
    """Read-only API discovery in the same isolated HOME after standalone run.

    A new standalone API server may not recover all sessions. Missing records
    are an observation failure, not proof of absence or a qualified audit.
    """
    ids: dict[str, str] = {}
    errors: list[str] = []
    def alias(value: object) -> str | None:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
            return None
        if value not in ids:
            if len(ids) >= 6:
                return None
            ids[value] = f"session-{len(ids) + 1}"
        return ids[value]

    def api(path: str) -> Any:
        with tempfile.TemporaryFile() as out:
            try:
                proc = subprocess.run(["opencode", "api", "--standalone", "GET", path],
                                      cwd=repo, env=env, stdout=out,
                                      stderr=subprocess.DEVNULL, timeout=20)
                out.seek(0)
                raw = out.read(MAX_BODY + 1)
                if proc.returncode or len(raw) > MAX_BODY:
                    raise ValueError("api response")
                return json.loads(raw)
            except (OSError, ValueError, subprocess.SubprocessError):
                errors.append("api-read-failed")
                return None

    def shape(value: object, depth: int = 0) -> object:
        if depth >= 3:
            return type(value).__name__
        if isinstance(value, dict):
            return {k: shape(v, depth + 1) for k, v in list(value.items())[:30]
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,60}", k)}
        if isinstance(value, list):
            return {"count": len(value), "sample": [shape(x, depth + 1) for x in value[:2]]}
        return type(value).__name__

    markers = {"child_prompt": delegation.prompt, "child_result": delegation.child_marker,
               "parent_result": delegation.parent_marker, "call": delegation.call_id}
    def signals(obj: object) -> dict[str, bool]:
        raw = json.dumps(obj, ensure_ascii=True)
        return {name: marker in raw for name, marker in markers.items()}

    # Collect only explicit session fields, not message/tool IDs.
    def collect(obj: object, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("sessionID", "sessionId", "session_id", "parentSessionID", "parentID", "parentId"):
                    alias(v)
                elif isinstance(v, (dict, list)):
                    collect(v, depth + 1)
        elif isinstance(obj, list):
            for x in obj[:100]:
                collect(x, depth + 1)

    for line in output.splitlines()[:1000]:
        try:
            collect(json.loads(line))
        except ValueError:
            continue
    spec = api("/openapi.json")
    paths = spec.get("paths", {}) if isinstance(spec, dict) else {}
    if not isinstance(paths, dict):
        paths = {}
    routes = ("/api/session", "/api/session/{sessionID}", "/api/session/{sessionID}/message",
              "/api/session/{sessionID}/agent", "/api/session/active")
    get_routes = [r for r in routes if isinstance(paths.get(r), dict) and "get" in paths[r]]
    query_parameters = {}
    for r in get_routes:
        params = paths[r]["get"].get("parameters", [])
        query_parameters[r] = [p.get("name") for p in params if isinstance(p, dict)
                               and p.get("in") == "query" and isinstance(p.get("name"), str)]
    listing = api("/api/session") if "/api/session" in get_routes else None
    rows = listing if isinstance(listing, list) else listing.get("data", []) if isinstance(listing, dict) else []
    if isinstance(rows, list):
        for row in rows[:6]:
            if isinstance(row, dict):
                alias(row.get("id"))
                collect(row)
    records = []
    details = {}
    messages = {}
    for sid, label in list(ids.items()):
        record: dict[str, Any] = {"session": label}
        for suffix, route in (("", "/api/session/{sessionID}"),
                              ("/message", "/api/session/{sessionID}/message"),
                              ("/agent", "/api/session/{sessionID}/agent")):
            if route not in get_routes:
                continue
            value = api("/api/session/" + sid + suffix)
            if value is None:
                continue
            record[suffix or "detail"] = {"shape": shape(value), "markers": signals(value)}
            if suffix == "/message":
                messages[sid] = value
            if not suffix and isinstance(value, dict):
                item = value.get("data", value)
                if isinstance(item, dict):
                    details[sid] = item
                    record["identity"] = {
                        "id_matches": item.get("id") == sid,
                        "parent_fields": {k: alias(item[k]) for k in ("parentID", "parentId", "parentSessionID") if k in item},
                        "agent_fields": {k: item[k] if isinstance(item[k], str) and item[k] in
                                         (native.PARENT, native.DEVELOPER, native.AUDITOR) else "other"
                                         for k in ("agent", "agentID", "agentId") if k in item}}
        records.append(record)
    linkage = session_linkage(listing, details, delegation)
    traces = {ids[sid]: message_trace(value, delegation, ids) for sid, value in messages.items()}
    return {"get_routes": get_routes, "query_parameters": query_parameters,
            "list_shape": shape(listing), "sessions": records, "errors": errors,
            "linkage": linkage, "message_traces": traces,
            "message_chain": session_message_chain(listing, details, messages, delegation),
            "audit_qualified": False}


def probe(phase: str, delegate: bool = False, observe_sessions: bool = False) -> dict[str, Any]:
    delegation = Delegation(phase) if delegate else None
    with tempfile.TemporaryDirectory(prefix="v2-wire-") as tmp, fixture(delegation) as server:
        root = Path(tmp)
        home, repo, config = (root / x for x in ("home", "repo", "config"))
        for p in (home, repo, config):
            p.mkdir(mode=0o700)
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
        env.update(HOME=str(home), OPENCODE_RUNTIME="v2", OPENCODE_CONFIG_DIR=str(config),
                   AGENT_PERMISSIONS_ENABLED="true", AGENT_ALLOW_GIT_WRITE="false",
                   PIPELINE_V2_GATEWAY_TOKEN=TOKEN, NO_PROXY="*")
        env.update({f"XDG_{k}_HOME": str(home / k.lower()) for k in ("CONFIG", "DATA", "STATE", "CACHE")})
        subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True, timeout=15)
        cfg = native.native_config(phase, env)
        # Deliberately test-only routing. Never patch the production gateway address.
        cfg["providers"][native.PROVIDER]["settings"]["baseURL"] = f"http://127.0.0.1:{server.server_port}/v1"
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(cfg)
        with tempfile.TemporaryFile() as out:
            try:
                process = subprocess.run(["opencode", "run", "--standalone", "--agent", native.PARENT,
                                    "--model", f"{native.PROVIDER}/orchestrator", "--format", "json",
                                    "--", "Synthetic wire test only."], cwd=repo, env=env,
                                   stdout=out, stderr=subprocess.DEVNULL, timeout=75)
                exit_code = process.returncode
            except subprocess.TimeoutExpired:
                exit_code = 124
            out.seek(0)
            output = out.read(MAX_BODY + 1)
        marker = len(output) <= MAX_BODY and (delegation.parent_marker if delegation else MARKER).encode() in output
        received = any(e["model"] == "orchestrator" for e in server.events)
        ok = exit_code == 0 and marker and received and not server.errors and server.count <= MAX_CALLS
        if delegation:
            ok = ok and delegation.issued and delegation.child_requests == 1 and (delegation.correlated or delegation.async_correlated) and not delegation.errors
            return {"phase": phase, "delegation_observed": ok, "exit": exit_code,
                    "marker_seen": marker, "requests": server.count, **delegation.evidence(),
                    "models": [e["model"] for e in server.events], "errors": server.errors,
                    **({"session_observation": session_observation(output, delegation, repo, env)}
                       if observe_sessions else {})}
        return {"phase": phase, "wire_ok": ok, "exit": exit_code, "marker_seen": marker,
                "requests": server.count, "events": server.events, "errors": server.errors}


def loopback_only(sys_net: Path = Path("/sys/class/net")) -> bool:
    """Reject active non-loopback links, including kernel fallback tunnels.

    Docker's isolated Linux namespace may expose inactive IPIP/IP6 tunnel
    devices. Only those two known device names/types are tolerated, and only
    when administratively down. Unknown devices or unreadable metadata fail
    closed. The caller must still use Docker --network none, --cap-drop ALL
    and no-new-privileges; this is an additional check, not a sandbox.
    """
    try:
        names = {p.name for p in sys_net.iterdir()}
        if "lo" not in names or names - {"lo", "tunl0", "ip6tnl0"}:
            return False
        expected_types = {"lo": 772, "tunl0": 768, "ip6tnl0": 769}
        for name in names:
            p = sys_net / name
            flags = int((p / "flags").read_text().strip(), 16)
            kind = int((p / "type").read_text().strip())
            if kind != expected_types[name]:
                return False
            if name == "lo":
                if flags & 0x9 != 0x9:  # IFF_UP | IFF_LOOPBACK
                    return False
            elif flags & 0x1:  # IFF_UP: an active tunnel is not isolated
                return False
        return True
    except (OSError, ValueError):
        return False


def main() -> int:
    # Some isolated Linux namespaces include inactive kernel fallback tunnels.
    if (os.geteuid() == 0 or os.environ.get("OPENCODE_RUNTIME") != "v2"
            or not Path("/opt/opencode-v2/PILOT_ONLY").is_file()
            or not loopback_only()
            or os.environ.get("OPENCODE_CONFIG_CONTENT")):
        print("REFUS : pilote non-root, réseau loopback seul, sans config externe exigés")
        return 1
    if sys.argv[1:] not in ([], ["--delegate"], ["--session-observe"], ["--session-linkage"], ["--session-chain"]):
        return 2
    check_chain = sys.argv[1:] == ["--session-chain"]
    check_linkage = check_chain or sys.argv[1:] == ["--session-linkage"]
    observe_sessions = check_linkage or sys.argv[1:] == ["--session-observe"]
    delegate = bool(sys.argv[1:])
    ok = True
    for phase in native.PROBE_PHASES:
        try:
            result = probe(phase, delegate, observe_sessions)
            if check_chain:
                observed = result["session_observation"]
                print(json.dumps({"phase": phase, "delegation_observed": result["delegation_observed"],
                                  "linkage": observed["linkage"], "message_chain": observed["message_chain"],
                                  "api_errors": observed["errors"], "audit_qualified": False}), flush=True)
                ok &= observed["message_chain"]["ok"]
            elif check_linkage:
                observed = result["session_observation"]
                print(json.dumps({"phase": phase, "delegation_observed": result["delegation_observed"],
                                  "linkage": observed["linkage"], "message_traces": observed["message_traces"],
                                  "api_errors": observed["errors"], "audit_qualified": False}), flush=True)
            else:
                print(json.dumps(result), flush=True)
            ok &= result["delegation_observed" if delegate else "wire_ok"]
            if observe_sessions:
                observed = result["session_observation"]
                ok &= bool(observed["sessions"]) and not observed["errors"]
                ok &= any("detail" in r and "/message" in r for r in observed["sessions"])
                if check_linkage:
                    traces = observed["message_traces"]
                    ok &= observed["linkage"]["ok"] and len(traces) == 2 and all(
                        t["shape_ok"] and bool(t["messages"]) for t in traces.values())
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(phase, "REFUS", type(exc).__name__, flush=True)
            ok = False
    if check_chain:
        print("SESSION CHAIN : références typées sur pages observées seulement; exhaustivité et politiques non qualifiées; PILOT_ONLY maintenu.")
        return int(not ok)
    if check_linkage:
        print("SESSION LINKAGE : identités observées et traces seulement; exhaustivité, provenance et politiques non qualifiées; PILOT_ONLY maintenu.")
        return int(not ok)
    if observe_sessions:
        print("SESSION OBSERVATION : lecture API uniquement; provenance et politiques non qualifiées; PILOT_ONLY maintenu.")
        return int(not ok)
    if delegate:
        print("DELEGATION OBSERVATION : corrélation transport seulement; notification user non authentifiée par audit de session; politiques non qualifiées; PILOT_ONLY maintenu.")
        return int(not ok)
    print("WIRE SEULEMENT : aucune preuve de délégation ou de politiques; PILOT_ONLY maintenu.")
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
