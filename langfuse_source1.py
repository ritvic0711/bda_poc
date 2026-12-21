"""Pull live turns from Langfuse.

Why the REST API and not the SDK: the Python SDK's read surface has moved
between major versions — in 5.x `client.api.trace` exposes only `delete`, and
listing moved elsewhere. `GET /api/public/traces` has been stable throughout
and is plain HTTP Basic auth, so this keeps working across SDK upgrades.

The contract is identical to the file source: an async iterator of `Turn`,
so nothing downstream changes.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Callable

import httpx

from online_eval.schema import Turn

logger = logging.getLogger(__name__)


@dataclass
class LangfuseConfig:
    host: str = field(default_factory=lambda: os.environ.get(
        "LANGFUSE_HOST", "https://cloud.langfuse.com"))
    public_key: str = field(default_factory=lambda: os.environ.get("LANGFUSE_PUBLIC_KEY", ""))
    secret_key: str = field(default_factory=lambda: os.environ.get("LANGFUSE_SECRET_KEY", ""))
    page_size: int = 50
    timeout_s: float = 30.0
    # The v2 endpoint returns only `core` and `basic` by default — input,
    # output and metadata are NOT included unless asked for. Omitting this is
    # why query/answer/doc_ids come back empty while ids and latency populate.
    fields: str = "core,basic,io,metadata,time,metrics"
    # metadata values over 200 chars are truncated; name keys to get them whole
    expand_metadata: str | None = None
    max_batch: int = 5000      # safety cap on rows collected in one poll

    def validate(self) -> None:
        missing = [n for n, v in (("LANGFUSE_HOST", self.host),
                                  ("LANGFUSE_PUBLIC_KEY", self.public_key),
                                  ("LANGFUSE_SECRET_KEY", self.secret_key)) if not v]
        if missing:
            raise RuntimeError(
                f"Langfuse config incomplete: {', '.join(missing)} not set. "
                "Put them in .env (see .env.example)."
            )
        if "<UPDATE_ME>" in self.host:
            raise RuntimeError(f"LANGFUSE_HOST is still a placeholder: {self.host!r}")


# ---------------------------------------------------------------------------
# The adapter. THIS is the function you edit for your span layout.
# ---------------------------------------------------------------------------
def _as_dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def trace_to_turn(trace: dict) -> Turn:
    """Map one Langfuse trace onto a `Turn`.

    Langfuse puts whatever you logged in `input` / `output` / `metadata`, so
    this is necessarily guesswork until you point it at your own traces. Run
    `--print-trace` once to see the real shape, then edit this.
    """
    inp = _as_dict(trace.get("input"))
    out = _as_dict(trace.get("output"))
    meta = _as_dict(trace.get("metadata"))

    answer = out.get("response") or out.get("final_answer") or out.get("answer")
    if answer is None:
        answer = trace.get("output") if isinstance(trace.get("output"), str) else ""

    query = (inp.get("user_input") or inp.get("query") or inp.get("question") or "")
    if not query and isinstance(trace.get("input"), str):
        query = trace["input"]

    # Langfuse reports latency in seconds on the trace object.
    latency = trace.get("latency")
    latency_ms = float(latency) * 1000 if isinstance(latency, (int, float)) else 0.0

    return Turn(
        turn_id=trace["id"],
        session_id=trace.get("sessionId") or trace.get("session_id") or trace["id"],
        query=str(query),
        answer=str(answer or ""),
        doc_ids=[str(d) for d in (meta.get("doc_ids") or meta.get("res_ids") or [])],
        cited_ids=[str(d) for d in (meta.get("cited_ids") or meta.get("cited_res_ids") or [])],
        latency_ms=latency_ms,
        schema_ok=bool(meta.get("schema_ok", True)),
        metadata={"tags": trace.get("tags", []), "userId": trace.get("userId")},
    )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _text(val: Any) -> str:
    """Coerce an input/output field to text.

    Langfuse stores whatever was logged: a bare string, a dict, or a list of
    chat messages. Handle all three rather than assuming one.
    """
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        for k in ("response", "final_answer", "answer", "content", "output",
                  "user_input", "query", "question", "input", "text"):
            if isinstance(val.get(k), str) and val[k].strip():
                return val[k]
        msgs = val.get("messages")
        if isinstance(msgs, list) and msgs:
            return _text(msgs[-1])
        return ""
    if isinstance(val, list) and val:
        return _text(val[-1])
    return str(val)


def observation_to_turn(obs: dict) -> Turn:
    """Map one root observation onto a `Turn`.

    EDIT THIS for your own traces — run `python inspect_traces.py` against
    `online_results/traces_raw.jsonl` to see where your content actually sits.
    """
    meta = _as_dict(obs.get("metadata"))

    # doc ids: several plausible homes. `ref_id` is a single id, so wrap it.
    docs = (meta.get("doc_ids") or meta.get("res_ids")
            or meta.get("reference_ids") or [])
    if not docs and meta.get("ref_id") not in (None, ""):
        docs = [meta["ref_id"]]
    cited = meta.get("cited_ids") or meta.get("cited_res_ids") or []

    latency = obs.get("latency")          # seconds
    return Turn(
        turn_id=obs.get("traceId") or obs.get("trace_id") or obs["id"],
        session_id=str(obs.get("sessionId") or obs.get("session_id")
                       or meta.get("conversation_id")
                       or obs.get("traceId") or obs["id"]),
        query=_text(obs.get("input")),
        answer=_text(obs.get("output")),
        doc_ids=[str(d) for d in (docs if isinstance(docs, list) else [docs])],
        cited_ids=[str(d) for d in (cited if isinstance(cited, list) else [cited])],
        latency_ms=float(latency) * 1000 if isinstance(latency, (int, float)) else 0.0,
        schema_ok=str(meta.get("schema_ok", "true")).lower() not in ("false", "0"),
        metadata={"tags": obs.get("tags", []), "userId": obs.get("userId"),
                  "observation_id": obs.get("id"), "env": obs.get("environment")},
    )


V2_PATH = "api/public/v2/observations"
LEGACY_PATH = "api/public/traces"


def _ts(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _get(client: httpx.Client, path: str, params: dict) -> httpx.Response:
    r = client.get(path, params=params)
    if r.status_code == 401:
        raise RuntimeError(
            f"Langfuse rejected the credentials (401) at {r.request.url}. "
            "Check LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY and that they belong "
            "to the project on this host."
        )
    return r


def detect_api(client: httpx.Client) -> str:
    """Which read API does this server speak?

    Langfuse server 4.x serves `GET /api/public/v2/observations` (cursor
    paginated) and no longer serves `GET /api/public/traces` — which is
    exactly the 404 older client code hits. Probe once, then stick with it.
    """
    r = _get(client, V2_PATH, {"limit": 1})
    if r.status_code < 400:
        return "v2"
    r2 = _get(client, LEGACY_PATH, {"limit": 1, "page": 1})
    if r2.status_code < 400:
        return "legacy"
    raise RuntimeError(
        f"Neither read API responded on {client.base_url}\n"
        f"  {V2_PATH} -> {r.status_code}\n"
        f"  {LEGACY_PATH} -> {r2.status_code}\n"
        "404 on both almost always means LANGFUSE_HOST is wrong (wrong region, "
        "or a trailing path). Probe: curl -u 'pk:sk' <host>/api/public/health"
    )


def _fetch_v2(client: httpx.Client, cfg: "LangfuseConfig", from_ts: datetime,
              extra: dict) -> list[dict]:
    """Root observations since `from_ts`, returned oldest-first.

    Cursor pagination exposes no page count and no way to walk backwards, so
    the batch is collected then sorted here. Rolling windows mean "the last N
    observations" — feeding them out of order corrupts every aggregate.
    """
    rows: list[dict] = []
    cursor: str | None = None
    while True:
        params = {"limit": cfg.page_size, "isRootObservation": "true",
                  "fromStartTime": _ts(from_ts), "fields": cfg.fields, **extra}
        if cfg.expand_metadata:
            params["expandMetadata"] = cfg.expand_metadata
        if cursor:
            params["cursor"] = cursor
        r = _get(client, V2_PATH, params)
        r.raise_for_status()
        payload = r.json()
        batch = payload.get("data") or []
        rows.extend(batch)
        cursor = (payload.get("meta") or {}).get("cursor")
        if not cursor or not batch or len(rows) >= cfg.max_batch:
            break
    rows.sort(key=lambda o: str(o.get("startTime") or o.get("start_time") or ""))
    return rows


def _fetch_legacy(client: httpx.Client, cfg: "LangfuseConfig", from_ts: datetime,
                  extra: dict) -> list[dict]:
    """Legacy /api/public/traces: page-paginated, newest-first."""
    rows: list[dict] = []
    page = 1
    while True:
        r = _get(client, LEGACY_PATH, {"page": page, "limit": cfg.page_size,
                                       "fromTimestamp": _ts(from_ts), **extra})
        r.raise_for_status()
        payload = r.json()
        batch = payload.get("data") or []
        rows.extend(batch)
        total = (payload.get("meta") or {}).get("totalPages")
        if not batch or total is None or page >= total or len(rows) >= cfg.max_batch:
            break
        page += 1
    rows.sort(key=lambda t: str(t.get("timestamp") or ""))
    return rows


async def stream_langfuse_traces(
    cfg: LangfuseConfig | None = None,
    since_minutes: int = 60,
    limit: int | None = None,
    follow: bool = False,
    poll_s: float = 30.0,
    adapter: Callable[[dict], Turn] | None = None,
    extra_params: dict | None = None,
    on_raw: Callable[[dict], None] | None = None,
) -> AsyncIterator[Turn]:
    """Yield `Turn`s from Langfuse, oldest first.

    Detects the server's read API once, then polls. `follow=True` advances a
    timestamp cursor so each poll pulls only what is new. Dedupes by id,
    because a row written mid-fetch can appear in two polls.
    """
    cfg = cfg or LangfuseConfig()
    cfg.validate()

    seen: deque[str] = deque(maxlen=20_000)
    seen_set: set[str] = set()
    sent = 0
    cursor_ts = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)

    with httpx.Client(base_url=cfg.host.rstrip("/") + "/",
                      auth=(cfg.public_key, cfg.secret_key),
                      timeout=cfg.timeout_s) as client:
        api = await asyncio.to_thread(detect_api, client)
        logger.info("Langfuse read API detected: %s", api)
        fetch = _fetch_v2 if api == "v2" else _fetch_legacy
        convert = adapter or (observation_to_turn if api == "v2" else trace_to_turn)
        time_key = "startTime" if api == "v2" else "timestamp"

        while True:
            try:
                rows = await asyncio.to_thread(fetch, client, cfg, cursor_ts,
                                               extra_params or {})
            except Exception as exc:
                logger.error("Langfuse fetch failed: %s", exc)
                if not follow:
                    raise
                await asyncio.sleep(poll_s)
                continue

            newest = cursor_ts
            for row in rows:
                rid = row.get("id")
                if not rid or rid in seen_set:
                    continue
                seen.append(rid)
                seen_set = set(seen)

                if on_raw is not None:
                    on_raw(row)

                try:
                    turn = convert(row)
                except Exception as exc:
                    logger.warning("Skipping %s: adapter failed: %s", rid, exc)
                    continue

                ts = row.get(time_key)
                if isinstance(ts, str):
                    try:
                        newest = max(newest,
                                     datetime.fromisoformat(ts.replace("Z", "+00:00")))
                    except ValueError:
                        pass

                yield turn
                sent += 1
                if limit is not None and sent >= limit:
                    return
                await asyncio.sleep(0)

            if not follow:
                return
            cursor_ts = newest + timedelta(milliseconds=1)
            await asyncio.sleep(poll_s)
