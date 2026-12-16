#!/usr/bin/env python3
"""A2A v1.0 Agent Card and JSON-RPC server for the WordPress Showcase Scraper Apify Actor.

Serves the Agent-to-Agent discovery files and a working JSON-RPC 2.0 binding that
executes the public Apify Actor benthepythondev/wordpress-showcase-scraper and
returns normalized showcased website rows (and a deterministic site summary) as
A2A task artifacts.

Routes:
    GET  /.well-known/agent-card.json   A2A v1.0 AgentCard
    GET  /.well-known/agents.json       agents.json catalog (array of agents)
    POST /a2a                           A2A JSON-RPC 2.0 binding
    GET  /health                        health check
    GET  /                              endpoint index

Environment:
    APIFY_TOKEN          Apify API token used to run the Actor (required for requests)
    A2A_PUBLIC_URL       public origin for advertised URLs, e.g. https://agent.example.com
    APIFY_BASE_URL       override the Apify API base (default https://api.apify.com)
    A2A_ACTOR_ID         override the Actor id (default benthepythondev~wordpress-showcase-scraper)
    A2A_BEARER_TOKEN     when set, POST /a2a requires Authorization: Bearer <token>
    A2A_RUN_TIMEOUT      seconds to wait for an Actor run (default 240)
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import json
import os
import pathlib
import re
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

ROOT = pathlib.Path(__file__).resolve().parent
CARD_PATH = ROOT / "agent-card.json"
AGENTS_PATH = ROOT / "agents.json"

PRODUCT_URL = "https://apify.com/benthepythondev/wordpress-showcase-scraper"
DEFAULT_ACTOR = "benthepythondev~wordpress-showcase-scraper"
DEFAULT_APIFY_BASE = "https://api.apify.com"
A2A_VERSION = "1.0"
MAX_BODY_BYTES = 1_000_000
MAX_TASKS = 500
MIN_RESULTS = 1
MAX_RESULTS = 1000
MAX_TOTAL_RESULTS = 5000
DEFAULT_MAX_RESULTS = 10
MAX_URLS = 20
MAX_URL_LENGTH = 500
DEFAULT_SEARCH_URLS = ("https://wordpress.org/showcase/",)

SKILL_SEARCH = "wpshowcase.search_sites"
SKILL_SUMMARY = "wpshowcase.site_summary"
SKILL_IDS = (SKILL_SEARCH, SKILL_SUMMARY)

ALLOWED_INPUT_KEYS = ("searchUrls", "maxResults")

TERMINAL_STATES = {
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
}
TASK_STATES = {
    "TASK_STATE_SUBMITTED",
    "TASK_STATE_WORKING",
    "TASK_STATE_COMPLETED",
    "TASK_STATE_FAILED",
    "TASK_STATE_CANCELED",
    "TASK_STATE_REJECTED",
    "TASK_STATE_INPUT_REQUIRED",
    "TASK_STATE_AUTH_REQUIRED",
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class A2AError(Exception):
    def __init__(self, code: int, message: str, reason: str = "", metadata: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.metadata = metadata or {}


class InvalidParams(A2AError):
    def __init__(self, message: str, metadata: dict | None = None):
        super().__init__(-32602, message, "INVALID_PARAMS", metadata)


class ConfigError(Exception):
    pass


class ApifyRunError(Exception):
    pass


class TaskCanceled(Exception):
    def __init__(self, run_id: str = ""):
        super().__init__("task canceled")
        self.run_id = run_id


def _rpc_error(rpc_id, code: int, message: str, reason: str = "", metadata: dict | None = None) -> dict:
    err: dict = {"code": code, "message": message}
    if reason:
        err["data"] = [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": reason,
                "domain": "a2a-protocol.org",
                "metadata": metadata or {},
            }
        ]
    return {"jsonrpc": "2.0", "id": rpc_id, "error": err}


def _agent_message(text: str, task_id: str, context_id: str) -> dict:
    return {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_AGENT",
        "taskId": task_id,
        "contextId": context_id,
        "parts": [{"text": text, "mediaType": "text/plain"}],
    }


# ---- Input parsing ------------------------------------------------------------------------------------------------


def _maybe_json(text: str):
    text = (text or "").strip()
    if not text or text[0] not in "[{":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


_COUNT_PATTERNS = (
    re.compile(
        r"\b(?:top|first|latest|last|limit(?:\s+to)?|max(?:imum)?(?:\s+(?:results?|records?|rows?|items?|sites?|websites?|entries?|pages?))?(?:\s+of)?|maxResults)"
        r"\s*[:=]?\s*(\d{1,4})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(\d{1,4})\s+(?:recent\s+|latest\s+|newest\s+|top\s+|first\s+)?"
        r"(?:(?:showcased|wordpress(?:\s+showcase)?|website)\s+)?"
        r"(?:sites?|websites?|records?|results?|rows?|items?|entries?|listings?|pages?)\b",
        re.IGNORECASE,
    ),
)

_URL_RE = re.compile(r"https?://[^\s\"'<>),;]+", re.IGNORECASE)
_BARE_URL_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?:/[^\s\"'<>),;]*)?",
    re.IGNORECASE,
)


def _extract_urls(text: str) -> list[str]:
    text = text or ""
    spans: list[tuple[int, str]] = []
    for match in _URL_RE.finditer(text):
        spans.append((match.start(), match.group(0).rstrip(".,;:)")))
    for match in _BARE_URL_RE.finditer(text):
        if any(start <= match.start() < start + len(url) for start, url in spans):
            continue
        spans.append((match.start(), match.group(0).rstrip(".,;:)")))
    spans.sort(key=lambda item: item[0])
    seen: list[str] = []
    for _, url in spans:
        if url not in seen:
            seen.append(url)
    return seen


def _parse_text(text: str) -> dict:
    """Deterministically extract the Actor input from a plain-text request."""
    out: dict = {}
    urls = _extract_urls(text)
    if urls:
        out["searchUrls"] = urls[:MAX_URLS]
    best_pos: int | None = None
    for pattern in _COUNT_PATTERNS:
        for match in pattern.finditer(text or ""):
            if best_pos is None or match.start() < best_pos:
                best_pos = match.start()
                out["maxResults"] = int(match.group(1))
            break
    return out


def _wants_summary(text: str) -> bool:
    low = (text or "").lower()
    keywords = (
        "summary",
        "summarize",
        "summarise",
        "statistics",
        "stats",
        "breakdown",
        "analysis",
        "analyze",
        "analyse",
        "overview",
        "distribution",
        "how many",
        "unique domains",
        "unique urls",
        "top domains",
        "domain breakdown",
        "by domain",
        "by kind",
        "by input url",
        "by page",
        "description length",
        "average description",
        "missing field",
        "missing value",
        "completeness",
        "count by",
    )
    return any(k in low for k in keywords)


def parse_intent(message: dict) -> tuple[str, dict]:
    """Return (skill_id, raw_input) from an A2A Message."""
    data: dict = {}
    texts: list[str] = []
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("data"), dict):
            data.update(part["data"])
        elif isinstance(part.get("text"), str):
            texts.append(part["text"])
    text = " ".join(texts).strip()

    skill = data.pop("skill", None) or data.pop("skillId", None)
    if isinstance(data.get("arguments"), dict):
        args = dict(data.pop("arguments"))
        args.pop("skill", None)
        args.update({k: v for k, v in data.items() if k != "arguments"})
        data = args
    elif isinstance(data.get("input"), dict):
        args = dict(data.pop("input"))
        args.pop("skill", None)
        args.update({k: v for k, v in data.items() if k != "input"})
        data = args

    if text:
        parsed = _maybe_json(text)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("skill"), str) and not skill:
                skill = parsed.pop("skill")
            merged = dict(parsed)
            merged.update(data)
            data = merged
        else:
            for key, value in _parse_text(text).items():
                data.setdefault(key, value)

    if skill is None:
        skill = SKILL_SUMMARY if (text and _wants_summary(text)) else SKILL_SEARCH
    if not isinstance(skill, str) or skill not in SKILL_IDS:
        raise InvalidParams(
            f"unknown skill: {skill!r}; supported skills: {', '.join(SKILL_IDS)}",
            {"skill": str(skill)},
        )
    return skill, data


def _coerce_int(value, field: str) -> int:
    if isinstance(value, bool):
        raise InvalidParams(f"{field} must be an integer", {"field": field})
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise InvalidParams(f"{field} must be an integer", {"field": field})


def _normalize_url(value, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidParams(f"{field} must be a string", {"field": field})
    text = value.strip()
    if not text:
        raise InvalidParams(f"{field} must not be empty", {"field": field})
    if (
        len(text) > MAX_URL_LENGTH
        or re.search(r"\s", text)
        or any(ord(ch) < 32 for ch in text)
    ):
        raise InvalidParams(
            f"{field} must be 1 to {MAX_URL_LENGTH} printable characters without spaces",
            {"field": field, "maxLength": MAX_URL_LENGTH},
        )
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host or "." not in host:
        raise InvalidParams(
            f"{field} must be an http(s) URL with a hostname",
            {"field": field, "value": value[:120]},
        )
    return text


def build_actor_input(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise InvalidParams("input must be a JSON object")
    unknown = [k for k in raw if k not in ALLOWED_INPUT_KEYS]
    if unknown:
        raise InvalidParams(
            f"unknown input field(s): {', '.join(sorted(map(str, unknown)))}",
            {"allowed": list(ALLOWED_INPUT_KEYS)},
        )

    raw_urls = raw.get("searchUrls")
    if raw_urls is None or raw_urls == [] or (isinstance(raw_urls, str) and not raw_urls.strip()):
        urls = list(DEFAULT_SEARCH_URLS)
    else:
        if isinstance(raw_urls, str):
            raw_urls = [raw_urls]
        if not isinstance(raw_urls, list):
            raise InvalidParams(
                "searchUrls must be an array of page URLs",
                {"field": "searchUrls"},
            )
        if len(raw_urls) > MAX_URLS:
            raise InvalidParams(
                f"searchUrls supports at most {MAX_URLS} URLs per request",
                {"field": "searchUrls", "maxItems": MAX_URLS},
            )
        urls = [
            _normalize_url(url, f"searchUrls[{idx}]")
            for idx, url in enumerate(raw_urls)
        ]

    raw_value = raw.get("maxResults")
    if raw_value is None:
        raw_value = DEFAULT_MAX_RESULTS
    value = _coerce_int(raw_value, "maxResults")
    if value < MIN_RESULTS or value > MAX_RESULTS:
        raise InvalidParams(
            f"maxResults must be an integer from {MIN_RESULTS} to {MAX_RESULTS}",
            {"field": "maxResults", "min": MIN_RESULTS, "max": MAX_RESULTS, "value": value},
        )
    return {"searchUrls": urls, "maxResults": value}


def dataset_limit(actor_input: dict) -> int:
    urls = actor_input.get("searchUrls") or list(DEFAULT_SEARCH_URLS)
    per_url = actor_input.get("maxResults") or DEFAULT_MAX_RESULTS
    try:
        total = len(urls) * int(per_url)
    except (TypeError, ValueError):
        total = MAX_TOTAL_RESULTS
    return max(MIN_RESULTS, min(MAX_TOTAL_RESULTS, total or DEFAULT_MAX_RESULTS))


# ---- Deterministic aggregation over returned rows ------------------------------------------------------------------


CORE_SITE_FIELDS = (
    "title",
    "url",
    "description",
    "company",
    "kind",
    "source",
    "input_url",
    "source_url",
)

_DIGEST_FIELDS = ("title", "url", "kind", "source", "input_url", "source_url")


def _is_missing(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _row_digest(row: dict) -> dict:
    return {field: row.get(field) for field in _DIGEST_FIELDS}


def _domain_of(url) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    host = (urlparse(url.strip()).hostname or "").lower()
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host


def _length_stats(values: list[int]) -> dict:
    present = len(values)
    if not present:
        return {"present": 0, "min": None, "max": None, "mean": None, "median": None}
    ordered = sorted(values)
    total = sum(ordered)
    mid = present // 2
    median = ordered[mid] if present % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {
        "present": present,
        "min": ordered[0],
        "max": ordered[-1],
        "mean": round(total / present, 2),
        "median": median if isinstance(median, int) else round(median, 2),
    }


def summarize_rows(items: list) -> dict:
    rows = [r for r in items if isinstance(r, dict)]
    result_count = len(rows)

    kind_counts: Counter = Counter()
    input_counts: Counter = Counter()
    source_url_counts: Counter = Counter()
    domain_counts: Counter = Counter()
    domain_entries: list[str] = []
    urls: list[str] = []
    description_lengths: list[int] = []
    missing: Counter = Counter()
    first_result = None

    for row in rows:
        if first_result is None:
            first_result = _row_digest(row)
        kind = row.get("kind")
        if isinstance(kind, str) and kind.strip():
            kind_counts[kind.strip()] += 1
        input_url = row.get("input_url")
        if isinstance(input_url, str) and input_url.strip():
            input_counts[input_url.strip()] += 1
        source_url = row.get("source_url")
        if isinstance(source_url, str) and source_url.strip():
            source_url_counts[source_url.strip()] += 1
        row_url = row.get("url")
        if isinstance(row_url, str) and row_url.strip():
            urls.append(row_url.strip())
            domain = _domain_of(row_url)
            if domain:
                domain_entries.append(domain)
                domain_counts[domain] += 1
        description = row.get("description")
        if isinstance(description, str) and description.strip():
            description_lengths.append(len(description.strip()))
        for field in CORE_SITE_FIELDS:
            if _is_missing(row.get(field)):
                missing[field] += 1

    return {
        "result_count": result_count,
        "unique_urls": len(set(urls)),
        "by_kind": dict(sorted(kind_counts.items())),
        "by_input_url": dict(sorted(input_counts.items())),
        "by_source_url": dict(sorted(source_url_counts.items())),
        "domains": {
            "count": len(domain_entries),
            "unique": len(domain_counts),
            "values": sorted(domain_counts),
            "top": [
                {"domain": name, "results": count}
                for name, count in sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
        },
        "description_length": _length_stats(description_lengths),
        "missing_fields": {field: missing[field] for field in sorted(missing)},
        "first_result": first_result,
        "note": (
            "Computed only from the rows returned by the WordPress Showcase Scraper run. "
            "result_count counts rows; unique_urls counts distinct non-empty row url values; "
            "by_kind, by_input_url and by_source_url count rows per exact value; domains "
            "groups non-empty row url values by lowercase hostname with a leading www. removed, "
            "reports the number of domain entries, the unique domain count, sorted unique "
            "domains and the ten most frequent domains with deterministic tie-breaking; "
            "description_length reports min, max, mean and median character lengths of "
            "non-empty description values; missing_fields counts core output fields with a "
            "null or empty value; first_result is a digest of the first returned row."
        ),
    }


# ---- Apify API client ----------------------------------------------------------------------------------------------


class ApifyClient:
    def __init__(
        self,
        token: str | None = None,
        base_url: str | None = None,
        actor: str | None = None,
        timeout: float | None = None,
        poll_interval: float = 1.0,
    ):
        self.token = (token if token is not None else os.environ.get("APIFY_TOKEN", "")).strip()
        self.base_url = (base_url or os.environ.get("APIFY_BASE_URL") or DEFAULT_APIFY_BASE).rstrip("/")
        self.actor = actor or os.environ.get("A2A_ACTOR_ID") or DEFAULT_ACTOR
        if timeout is None:
            try:
                timeout = float(os.environ.get("A2A_RUN_TIMEOUT", "240"))
            except ValueError:
                timeout = 240.0
        self.timeout = timeout
        self.poll_interval = poll_interval

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not self.token:
            raise ConfigError(
                "APIFY_TOKEN is not set on the server; add it to the environment and restart so the agent can run the Actor."
            )
        query = urlencode({"token": self.token})
        url = f"{self.base_url}{path}?{query}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": "wordpress-showcase-scraper-a2a/1.0"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise ApifyRunError(f"Apify API returned HTTP {exc.code}: {detail or exc.reason}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise ApifyRunError(f"Apify API request failed: {exc}") from None
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError:
            raise ApifyRunError("Apify API returned a non-JSON response") from None

    def start_run(self, actor_input: dict) -> dict:
        result = self._request("POST", f"/v2/acts/{quote(self.actor, safe='~')}/runs", actor_input)
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict) or not data.get("id"):
            raise ApifyRunError("Apify API did not return a run object")
        return data

    def get_run(self, run_id: str) -> dict:
        result = self._request("GET", f"/v2/actor-runs/{quote(run_id)}")
        return result.get("data") or {}

    def abort_run(self, run_id: str) -> dict:
        result = self._request("POST", f"/v2/actor-runs/{quote(run_id)}/abort")
        return result.get("data") or {}

    def dataset_items(self, dataset_id: str, limit: int = 1000) -> list:
        query = urlencode({"token": self.token, "clean": "true", "limit": str(limit)})
        url = f"{self.base_url}/v2/datasets/{quote(dataset_id)}/items?{query}"
        request = Request(
            url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "wordpress-showcase-scraper-a2a/1.0"},
        )
        try:
            with urlopen(request, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise ApifyRunError(f"Apify dataset request returned HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            raise ApifyRunError(f"Apify dataset request failed: {exc}") from None
        return payload if isinstance(payload, list) else []

    def run_and_collect(self, actor_input: dict, cancel_event: threading.Event | None = None, on_run=None) -> tuple[dict, list]:
        run = self.start_run(actor_input)
        run_id = run["id"]
        if on_run:
            on_run(run)
        deadline = time.time() + self.timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    self.abort_run(run_id)
                except Exception:
                    pass
                raise TaskCanceled(run_id)
            status = run.get("status")
            if status == "SUCCEEDED":
                break
            if status in {"FAILED", "ABORTED", "TIMED-OUT"}:
                detail = run.get("statusMessage") or status
                raise ApifyRunError(f"Actor run {run_id} ended with {status}: {detail}")
            if time.time() > deadline:
                try:
                    self.abort_run(run_id)
                except Exception:
                    pass
                raise ApifyRunError(f"Actor run {run_id} did not finish within {int(self.timeout)} seconds")
            time.sleep(self.poll_interval)
            run = self.get_run(run_id)
        dataset_id = run.get("defaultDatasetId")
        if not dataset_id:
            raise ApifyRunError(f"Actor run {run_id} succeeded without a default dataset")
        raw_items = self.dataset_items(dataset_id, limit=dataset_limit(actor_input))
        items = [item for item in raw_items if isinstance(item, dict)]
        return run, items


# ---- In-memory task store ------------------------------------------------------------------------------------------


class TaskStore:
    def __init__(self, max_tasks: int = MAX_TASKS):
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._order: list[str] = []
        self._events: dict[str, threading.Event] = {}
        self._runs: dict[str, str] = {}
        self.max_tasks = max_tasks

    def create(self, context_id: str, message: dict) -> tuple[dict, threading.Event]:
        now = _now()
        task_id = uuid.uuid4().hex
        task = {
            "id": task_id,
            "contextId": context_id,
            "status": {"state": "TASK_STATE_SUBMITTED", "timestamp": now},
            "history": [message],
            "artifacts": [],
        }
        event = threading.Event()
        with self._lock:
            self._tasks[task_id] = task
            self._order.append(task_id)
            self._events[task_id] = event
            while len(self._order) > self.max_tasks:
                old = self._order.pop(0)
                self._tasks.pop(old, None)
                self._events.pop(old, None)
                self._runs.pop(old, None)
        return self._copy(task), event

    def _copy(self, task: dict) -> dict:
        return copy.deepcopy(task)

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return self._copy(task) if task else None

    def event(self, task_id: str) -> threading.Event | None:
        with self._lock:
            return self._events.get(task_id)

    def set_run(self, task_id: str, run_id: str) -> None:
        with self._lock:
            self._runs[task_id] = run_id

    def set_state(
        self,
        task_id: str,
        state: str,
        message: dict | None = None,
        artifacts: list | None = None,
        record_history: bool = False,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            if task["status"]["state"] in TERMINAL_STATES:
                return
            task["status"]["state"] = state
            task["status"]["timestamp"] = _now()
            if message is not None:
                task["status"]["message"] = message
                if record_history:
                    task["history"].append(message)
            if artifacts is not None:
                task["artifacts"] = artifacts

    def fail(self, task_id: str, text: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task["status"]["state"] in TERMINAL_STATES:
                return
            message = _agent_message(text, task_id, task["contextId"])
            task["status"]["state"] = "TASK_STATE_FAILED"
            task["status"]["timestamp"] = _now()
            task["status"]["message"] = message
            task["history"].append(message)

    def cancel(self, task_id: str) -> tuple[dict | None, bool]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None, False
            if task["status"]["state"] in TERMINAL_STATES:
                return self._copy(task), False
            event = self._events.get(task_id)
            if event is not None:
                event.set()
            message = _agent_message("Task canceled by the client.", task_id, task["contextId"])
            task["status"]["state"] = "TASK_STATE_CANCELED"
            task["status"]["timestamp"] = _now()
            task["status"]["message"] = message
            task["history"].append(message)
            return self._copy(task), True

    def list_tasks(self, context_id: str | None, status: str | None, page_size: int, offset: int, history_length: int | None, include_artifacts: bool) -> dict:
        with self._lock:
            tasks = [copy.deepcopy(t) for t in self._tasks.values()]
        tasks.sort(key=lambda t: t["status"].get("timestamp") or "", reverse=True)
        if context_id:
            tasks = [t for t in tasks if t.get("contextId") == context_id]
        if status:
            tasks = [t for t in tasks if t["status"].get("state") == status]
        total = len(tasks)
        page = tasks[offset : offset + page_size]
        rendered = []
        for task in page:
            if history_length is not None:
                if history_length <= 0:
                    task.pop("history", None)
                else:
                    task["history"] = (task.get("history") or [])[-history_length:]
            if not include_artifacts:
                task.pop("artifacts", None)
            rendered.append(task)
        next_offset = offset + page_size
        token = ""
        if next_offset < total:
            token = base64.urlsafe_b64encode(str(next_offset).encode()).decode().rstrip("=")
        return {"tasks": rendered, "nextPageToken": token, "pageSize": page_size, "totalSize": total}


# ---- A2A service ---------------------------------------------------------------------------------------------------


class A2AService:
    def __init__(self, card_template: dict, agents_template: list, client: ApifyClient, store: TaskStore):
        self.card_template = card_template
        self.agents_template = agents_template
        self.client = client
        self.store = store
        self.public_url = ""
        self.bearer_token = ""

    def card_for(self, origin: str) -> dict:
        card = copy.deepcopy(self.card_template)
        interfaces = card.get("supportedInterfaces") or []
        if interfaces:
            interfaces[0]["url"] = origin.rstrip("/") + "/a2a"
        if self.bearer_token:
            card["securitySchemes"] = {
                "bearerAuth": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}
            }
            card["securityRequirements"] = [{"schemes": {"bearerAuth": {"list": []}}}]
        return card

    def agents_for(self, origin: str) -> list:
        clean = origin.rstrip("/")
        catalog = copy.deepcopy(self.agents_template)
        for agent in catalog:
            agent["url"] = clean + "/a2a"
            if "agent_card_url" in agent:
                agent["agent_card_url"] = clean + "/.well-known/agent-card.json"
            if self.bearer_token:
                agent["authentication"] = {"type": "bearer", "header": "Authorization", "scheme": "Bearer"}
        return catalog

    def execute(self, task_id: str, context_id: str, skill: str, actor_input: dict, event: threading.Event) -> None:
        self.store.set_state(
            task_id,
            "TASK_STATE_WORKING",
            _agent_message(
                f"Running WordPress Showcase Scraper on Apify for {_params_text(actor_input)}.",
                task_id,
                context_id,
            ),
        )
        try:
            run, items = self.client.run_and_collect(
                actor_input, cancel_event=event, on_run=lambda r: self.store.set_run(task_id, r.get("id", ""))
            )
        except TaskCanceled:
            return
        except ConfigError as exc:
            self.store.fail(task_id, str(exc))
            return
        except ApifyRunError as exc:
            self.store.fail(task_id, f"The WordPress Showcase Scraper run failed: {exc}")
            return
        except Exception as exc:  # keep the task machine-readable on unexpected errors
            self.store.fail(task_id, f"Unexpected server error: {exc}")
            return

        if event.is_set():
            return

        payload = {
            "skill": skill,
            "input": actor_input,
            "count": len(items),
            "items": items,
            "runId": run.get("id"),
            "datasetId": run.get("defaultDatasetId"),
            "source": PRODUCT_URL,
        }
        if skill == SKILL_SUMMARY:
            summary = summarize_rows(items)
            payload["summary"] = summary
            text = _summary_text(summary, actor_input)
        else:
            text = _sites_text(len(items), actor_input)
        artifact = {
            "artifactId": uuid.uuid4().hex,
            "name": "wordpress-showcase-sites" if skill == SKILL_SEARCH else "wordpress-showcase-summary",
            "description": (
                "Showcased website rows returned by the WordPress Showcase Scraper Apify Actor."
                if skill == SKILL_SEARCH
                else "Deterministic site summary computed from the returned website rows."
            ),
            "parts": [
                {"data": payload, "mediaType": "application/json"},
                {"text": text, "mediaType": "text/plain"},
            ],
            "metadata": {
                "provider": "benthepythondev",
                "actor": self.client.actor.replace("~", "/"),
                "product_url": PRODUCT_URL,
                "run_id": run.get("id"),
                "dataset_id": run.get("defaultDatasetId"),
            },
        }
        message = _agent_message(text, task_id, context_id)
        self.store.set_state(task_id, "TASK_STATE_COMPLETED", message, artifacts=[artifact], record_history=True)

    def handle_rpc(self, request: dict, headers: dict) -> dict | None:
        if not isinstance(request, dict):
            raise A2AError(-32600, "Request payload validation error", "INVALID_REQUEST")
        rpc_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            return _rpc_error(rpc_id, -32600, "Request payload validation error", "INVALID_REQUEST")
        method = request.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(rpc_id, -32600, "Request payload validation error", "INVALID_REQUEST")
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(rpc_id, -32602, "Invalid parameters", "INVALID_PARAMS")

        version = (headers.get("A2A-Version") or headers.get("a2a-version") or "").strip()
        if version and version not in (A2A_VERSION, A2A_VERSION + ".0", "1"):
            return _rpc_error(
                rpc_id,
                -32009,
                f"Unsupported A2A protocol version: {version}",
                "VERSION_NOT_SUPPORTED",
                {"version": version},
            )

        try:
            result = self.dispatch(method, params)
        except A2AError as exc:
            return _rpc_error(rpc_id, exc.code, exc.message, exc.reason, exc.metadata)
        except Exception as exc:
            return _rpc_error(rpc_id, -32603, "Internal error", "INTERNAL_ERROR", {"detail": str(exc)})

        if "id" not in request:
            return None
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def dispatch(self, method: str, params: dict):
        if method == "SendMessage":
            return self.send_message(params)
        if method == "GetTask":
            return self.get_task(params)
        if method == "ListTasks":
            return self.list_tasks(params)
        if method == "CancelTask":
            return self.cancel_task(params)
        if method in ("SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"):
            raise A2AError(-32004, f"{method} is not supported by this agent (streaming and extended cards are disabled)", "UNSUPPORTED_OPERATION")
        if method in (
            "CreateTaskPushNotificationConfig",
            "GetTaskPushNotificationConfig",
            "ListTaskPushNotificationConfigs",
            "DeleteTaskPushNotificationConfig",
        ):
            raise A2AError(-32003, "Push notifications are not supported by this agent", "PUSH_NOTIFICATION_NOT_SUPPORTED")
        raise A2AError(-32601, f"Method not found: {method}", "METHOD_NOT_FOUND")

    def send_message(self, params: dict) -> dict:
        message = params.get("message")
        if not isinstance(message, dict):
            raise InvalidParams("message is required", {"field": "message"})
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip():
            raise InvalidParams("message.messageId is required", {"field": "message.messageId"})
        role = message.get("role")
        if not isinstance(role, str) or role.lower() not in ("role_user", "user"):
            raise InvalidParams("message.role must be ROLE_USER", {"field": "message.role"})
        parts = message.get("parts")
        if not isinstance(parts, list) or not parts:
            raise InvalidParams("message.parts must be a non-empty array", {"field": "message.parts"})
        for idx, part in enumerate(parts):
            if not isinstance(part, dict) or not any(k in part for k in ("text", "raw", "url", "data")):
                raise InvalidParams(f"message.parts[{idx}] must contain text, raw, url or data", {"field": f"message.parts[{idx}]"})

        skill, raw_input = parse_intent(message)
        actor_input = build_actor_input(raw_input)

        context_id = message.get("contextId") or uuid.uuid4().hex
        user_message = {
            "messageId": message_id,
            "role": "ROLE_USER",
            "contextId": context_id,
            "parts": parts,
        }
        if message.get("taskId"):
            user_message["taskId"] = message["taskId"]
        task, event = self.store.create(context_id, user_message)
        configuration = params.get("configuration") or {}
        if not isinstance(configuration, dict):
            raise InvalidParams("configuration must be an object", {"field": "configuration"})
        return_immediately = bool(configuration.get("returnImmediately"))

        if return_immediately:
            thread = threading.Thread(
                target=self.execute, args=(task["id"], context_id, skill, actor_input, event), daemon=True
            )
            thread.start()
            return {"task": task}

        self.execute(task["id"], context_id, skill, actor_input, event)
        return {"task": self.store.get(task["id"]) or task}

    def get_task(self, params: dict) -> dict:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required", {"field": "id"})
        task = self.store.get(task_id)
        if not task:
            raise A2AError(-32001, "Task not found", "TASK_NOT_FOUND", {"taskId": task_id})
        history_length = params.get("historyLength")
        if history_length is not None:
            if isinstance(history_length, bool) or not isinstance(history_length, int) or history_length < 0:
                raise InvalidParams("historyLength must be a non-negative integer", {"field": "historyLength"})
            if history_length == 0:
                task.pop("history", None)
            else:
                task["history"] = (task.get("history") or [])[-history_length:]
        return task

    def list_tasks(self, params: dict) -> dict:
        context_id = params.get("contextId")
        if context_id is not None and not isinstance(context_id, str):
            raise InvalidParams("contextId must be a string", {"field": "contextId"})
        status = params.get("status")
        if status is not None and (not isinstance(status, str) or status not in TASK_STATES):
            raise InvalidParams("status must be a valid TaskState name", {"field": "status"})
        page_size = params.get("pageSize", 20)
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1 or page_size > 100:
            raise InvalidParams("pageSize must be an integer from 1 to 100", {"field": "pageSize"})
        page_token = params.get("pageToken") or ""
        offset = 0
        if page_token:
            try:
                padded = page_token + "=" * (-len(page_token) % 4)
                offset = int(base64.urlsafe_b64decode(padded.encode()).decode())
            except Exception:
                raise InvalidParams("pageToken is invalid", {"field": "pageToken"}) from None
            if offset < 0:
                raise InvalidParams("pageToken is invalid", {"field": "pageToken"})
        history_length = params.get("historyLength")
        if history_length is not None and (
            isinstance(history_length, bool) or not isinstance(history_length, int) or history_length < 0
        ):
            raise InvalidParams("historyLength must be a non-negative integer", {"field": "historyLength"})
        include_artifacts = bool(params.get("includeArtifacts", False))
        return self.store.list_tasks(context_id, status, page_size, offset, history_length, include_artifacts)

    def cancel_task(self, params: dict) -> dict:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise InvalidParams("id is required", {"field": "id"})
        task, ok = self.store.cancel(task_id)
        if task is None:
            raise A2AError(-32001, "Task not found", "TASK_NOT_FOUND", {"taskId": task_id})
        if not ok:
            raise A2AError(-32002, "Task is not cancelable", "TASK_NOT_CANCELABLE", {"taskId": task_id})
        return task


def _params_text(actor_input: dict) -> str:
    urls = actor_input.get("searchUrls") or list(DEFAULT_SEARCH_URLS)
    shown = ", ".join(urls[:3]) + (f" and {len(urls) - 3} more" if len(urls) > 3 else "")
    return (
        f"{len(urls)} showcase page(s) ({shown}), "
        f"maxResults {actor_input.get('maxResults', DEFAULT_MAX_RESULTS)} per page"
    )


def _sites_text(count: int, actor_input: dict) -> str:
    if count == 0:
        return (
            f"WordPress Showcase Scraper returned no website rows for {_params_text(actor_input)}. "
            f"The run finished with an empty dataset. Actor page: {PRODUCT_URL}"
        )
    return (
        f"WordPress Showcase Scraper returned {count} website row(s) for {_params_text(actor_input)}. "
        f"Rows are in the task artifact as JSON. Actor page: {PRODUCT_URL}"
    )


def _summary_text(summary: dict, actor_input: dict) -> str:
    if not summary.get("result_count"):
        return (
            f"No website rows were returned for {_params_text(actor_input)}, so there is nothing to summarize. "
            f"Actor page: {PRODUCT_URL}"
        )
    parts = [
        f"WordPress Showcase summary of {summary['result_count']} website row(s) "
        f"for {_params_text(actor_input)}."
    ]
    domains = summary.get("domains") or {}
    if domains.get("top"):
        top = ", ".join(f"{item['domain']} ({item['results']})" for item in domains["top"][:5])
        parts.append(
            f"Domains: {domains.get('unique', 0)} unique across {domains.get('count', 0)} URL(s); top: {top}."
        )
    pages = summary.get("by_input_url") or {}
    if pages:
        parts.append(
            "Showcase pages: "
            + ", ".join(f"{key} ({value})" for key, value in pages.items())
            + "."
        )
    kinds = summary.get("by_kind") or {}
    if kinds:
        parts.append("Kinds: " + ", ".join(f"{key} ({value})" for key, value in kinds.items()) + ".")
    desc = summary.get("description_length") or {}
    if desc.get("present"):
        parts.append(
            f"Description length: mean {desc['mean']}, median {desc['median']}, "
            f"min {desc['min']}, max {desc['max']}."
        )
    if summary.get("missing_fields"):
        fields = ", ".join(f"{key} x{value}" for key, value in summary["missing_fields"].items())
        parts.append(f"Missing values: {fields}.")
    parts.append(f"Actor page: {PRODUCT_URL}")
    return " ".join(parts)


# ---- HTTP layer ----------------------------------------------------------------------------------------------------


class A2AHandler(BaseHTTPRequestHandler):
    server_version = "WordPressShowcaseA2AServer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # never log request paths that could carry tokens
        status = args[1] if len(args) > 1 else ""
        sys.stderr.write(f"[wordpress-showcase-scraper-a2a] {self.command} {status}\n")

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, A2A-Version, A2A-Extensions")

    def _send_json(self, status: int, payload, extra_headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _origin(self) -> str:
        public = (self.server.a2a.public_url or "").strip() if hasattr(self.server, "a2a") else ""
        if public:
            return public.rstrip("/")
        host = self.headers.get("Host") or "127.0.0.1"
        proto = self.headers.get("X-Forwarded-Proto") or (
            "http" if host.startswith(("127.0.0.1", "localhost", "[::1]")) else "https"
        )
        return f"{proto}://{host}"

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlparse(self.path).path
        service: A2AService = self.server.a2a
        if path in ("/.well-known/agent-card.json", "/agent-card.json"):
            card = service.card_for(self._origin())
            body = json.dumps(card, ensure_ascii=False, sort_keys=True).encode("utf-8")
            etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=3600")
                self._cors()
                self.end_headers()
                return
            self._send_json(200, card, {"Cache-Control": "public, max-age=3600", "ETag": etag})
            return
        if path in ("/.well-known/agents.json", "/agents.json"):
            catalog = service.agents_for(self._origin())
            self._send_json(200, catalog, {"Cache-Control": "public, max-age=3600"})
            return
        if path == "/health":
            self._send_json(
                200,
                {"status": "healthy", "service": "wordpress-showcase-scraper-a2a", "a2a_version": A2A_VERSION},
            )
            return
        if path in ("/", ""):
            origin = self._origin()
            self._send_json(
                200,
                {
                    "name": "WordPress Showcase Scraper A2A agent",
                    "protocol": "A2A 1.0 (JSON-RPC 2.0 binding)",
                    "agent_card": origin + "/.well-known/agent-card.json",
                    "agents_catalog": origin + "/.well-known/agents.json",
                    "rpc_endpoint": origin + "/a2a",
                    "product_url": PRODUCT_URL,
                },
            )
            return
        if path == "/a2a":
            self._send_json(405, {"error": "method_not_allowed", "detail": "POST JSON-RPC 2.0 to /a2a"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/a2a", "/"):
            self._send_json(404, {"error": "not_found"})
            return
        service: A2AService = self.server.a2a
        token = service.bearer_token
        if token:
            header = self.headers.get("Authorization") or ""
            expected = "Bearer " + token
            if not hmac.compare_digest(header.encode(), expected.encode()):
                self._send_json(401, {"error": "unauthorized", "detail": "Bearer token required"}, {"WWW-Authenticate": "Bearer"})
                return
        length_header = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_header)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "invalid_body"})
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            self._send_json(200, _rpc_error(None, -32700, "Invalid JSON payload", "JSON_PARSE_ERROR"))
            return
        headers = {k: v for k, v in self.headers.items()}
        if isinstance(payload, list):
            if not payload:
                self._send_json(200, _rpc_error(None, -32600, "Request payload validation error", "INVALID_REQUEST"))
                return
            responses = []
            for item in payload:
                try:
                    response = service.handle_rpc(item, headers)
                except A2AError as exc:
                    response = _rpc_error(item.get("id") if isinstance(item, dict) else None, exc.code, exc.message, exc.reason, exc.metadata)
                if response is not None:
                    responses.append(response)
            if not responses:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers()
                return
            self._send_json(200, responses)
            return
        if not isinstance(payload, dict):
            self._send_json(200, _rpc_error(None, -32600, "Request payload validation error", "INVALID_REQUEST"))
            return
        response = service.handle_rpc(payload, headers)
        if response is None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()
            return
        self._send_json(200, response)


class A2AServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service: A2AService, public_url: str = ""):
        self.a2a = service
        self.a2a.public_url = public_url
        super().__init__(address, A2AHandler)


def load_json(path: pathlib.Path):
    return json.loads(path.read_text(encoding="utf-8"))


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    client: ApifyClient | None = None,
    store: TaskStore | None = None,
    card: dict | None = None,
    agents: list | None = None,
    public_url: str | None = None,
    bearer_token: str | None = None,
) -> A2AServer:
    card_template = card if card is not None else load_json(CARD_PATH)
    agents_template = agents if agents is not None else load_json(AGENTS_PATH)
    service = A2AService(
        card_template,
        agents_template,
        client or ApifyClient(),
        store or TaskStore(),
    )
    service.bearer_token = (bearer_token if bearer_token is not None else os.environ.get("A2A_BEARER_TOKEN", "")).strip()
    resolved_public = public_url if public_url is not None else os.environ.get("A2A_PUBLIC_URL", "")
    return A2AServer((host, port), service, public_url=resolved_public)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A2A v1.0 server for the WordPress Showcase Scraper Apify Actor")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--actor",
        default=None,
        help="Apify Actor id (default benthepythondev~wordpress-showcase-scraper)",
    )
    parser.add_argument("--apify-base", default=None, help="Apify API base URL (default https://api.apify.com)")
    parser.add_argument("--max-run-timeout", type=float, default=None, help="seconds to wait for one Actor run")
    args = parser.parse_args(argv)

    client = ApifyClient(actor=args.actor, base_url=args.apify_base, timeout=args.max_run_timeout)
    httpd = create_server(args.host, args.port, client=client)
    print(f"WordPress Showcase Scraper A2A server on http://{args.host}:{args.port}")
    print(f"Agent Card: http://{args.host}:{args.port}/.well-known/agent-card.json")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
