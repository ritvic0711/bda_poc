"""Push scores back onto their Langfuse traces.

Why bother: without this the eval lives in a parallel JSONL store that nobody
opens. Pushed back, a score is attached to the trace that produced it — open
the trace in the Langfuse UI and the relevance score and the judge's
justification are right there, and traces become filterable by score.

Ingestion is `POST /api/public/scores` with a JSON array, so scores batch
natively. Score ids are deterministic (`sha1(turn_id:name)`), which makes the
whole pipeline idempotent: re-running over the same window updates the same
scores instead of creating duplicates.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import json

import httpx

from online_eval.schema import NA_SCORE, Score
from online_eval.sources.langfuse_source import LangfuseConfig

logger = logging.getLogger(__name__)

SCORES_PATH = "api/public/scores"
INGESTION_PATH = "api/public/ingestion"


@dataclass
class SinkStats:
    queued: int = 0
    pushed: int = 0
    skipped_na: int = 0
    failed: int = 0
    batches: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"queued": self.queued, "pushed": self.pushed,
                "skipped_na": self.skipped_na, "failed": self.failed,
                "batches": self.batches}


def _score_id(turn_id: str, name: str) -> str:
    return hashlib.sha1(f"{turn_id}:{name}".encode()).hexdigest()[:32]


@dataclass
class LangfuseScoreSink:
    """Buffers scores and posts them in batches. Never raises into the eval path."""

    cfg: LangfuseConfig = field(default_factory=LangfuseConfig)
    batch_size: int = 100
    flush_interval_s: float = 30.0
    skip_na: bool = True
    mode: str | None = None        # bulk | single | ingestion; auto-detected
    stats: SinkStats = field(default_factory=SinkStats)

    _buf: list[dict] = field(default_factory=list, init=False)
    _last_flush: float = field(default_factory=time.time, init=False)
    _client: httpx.Client | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.cfg.validate()
        self._client = httpx.Client(
            base_url=self.cfg.host.rstrip("/") + "/",
            auth=(self.cfg.public_key, self.cfg.secret_key),
            timeout=self.cfg.timeout_s,
        )

    def add(self, score: Score) -> None:
        """Queue one score. `turn_id` must be the Langfuse trace id."""
        if self.skip_na and score.value == NA_SCORE:
            # Publishing "could not be scored" as a number would drag down
            # every aggregate in the Langfuse UI. judge_error records it.
            self.stats.skipped_na += 1
            return

        self._buf.append({
            "id": _score_id(score.turn_id, score.name),
            "traceId": score.turn_id,
            "name": score.name,
            "value": float(score.value),
            "dataType": "NUMERIC",
            "timestamp": datetime.fromtimestamp(score.ts, timezone.utc)
                                 .isoformat().replace("+00:00", "Z"),
        })
        if score.comment:
            # omit rather than send null — some servers reject null comment
            self._buf[-1]["comment"] = score.comment
        self.stats.queued += 1

    def due(self) -> bool:
        return bool(self._buf) and (
            len(self._buf) >= self.batch_size
            or (time.time() - self._last_flush) >= self.flush_interval_s
        )

    # Score ingestion has three shapes across Langfuse versions, and a server
    # that does not speak the one you send answers 400 with no hint. Try them
    # in order once, then remember which worked.
    #   bulk       POST /api/public/scores        [ {...}, {...} ]
    #   single     POST /api/public/scores        {...}            (one per call)
    #   ingestion  POST /api/public/ingestion     {"batch":[{type:"score-create",body:{...}}]}
    def _try(self, mode: str, batch: list[dict]) -> httpx.Response:
        assert self._client is not None
        if mode == "bulk":
            return self._client.post(SCORES_PATH, json=batch)
        if mode == "single":
            last = None
            for item in batch:
                last = self._client.post(SCORES_PATH, json=item)
                if last.status_code >= 400:
                    return last
            return last  # type: ignore[return-value]
        return self._client.post(INGESTION_PATH, json={"batch": [
            {"id": f"{it['id']}-ev", "type": "score-create",
             "timestamp": it["timestamp"], "body": it}
            for it in batch
        ]})

    def _post(self, batch: list[dict]) -> None:
        modes = [self.mode] if self.mode else ["bulk", "single", "ingestion"]
        errors = []
        for mode in modes:
            r = self._try(mode, batch)
            if r.status_code == 401:
                raise RuntimeError(
                    "Langfuse rejected the credentials (401) on score ingest.")
            if r.status_code < 400:
                if self.mode != mode:
                    logger.info("Langfuse score ingestion mode: %s", mode)
                    self.mode = mode
                self._count(r, batch)
                return
            errors.append(f"{mode}: {r.status_code} {r.text[:200]}")

        raise RuntimeError(
            "Score push rejected in every known format.\n  "
            + "\n  ".join(errors)
            + f"\n  first item sent: {json.dumps(batch[0])[:400]}"
        )

    def _count(self, r: httpx.Response, batch: list[dict]) -> None:
        try:
            body = r.json()
        except Exception:
            self.stats.pushed += len(batch)
            return
        errors = (body or {}).get("errors") or []
        if errors:
            logger.warning("Langfuse rejected %d of %d scores; first: %s",
                           len(errors), len(batch), str(errors[0])[:200])
            self.stats.failed += len(errors)
            self.stats.pushed += len(batch) - len(errors)
        else:
            self.stats.pushed += len(batch)

    async def flush(self) -> None:
        """Push everything buffered. Failures are logged and counted, never raised."""
        while self._buf:
            batch, self._buf = self._buf[:self.batch_size], self._buf[self.batch_size:]
            try:
                await asyncio.to_thread(self._post, batch)
                self.stats.batches += 1
            except Exception as exc:
                self.stats.failed += len(batch)
                logger.error("Score push failed for %d scores: %s", len(batch), exc)
            self._last_flush = time.time()

    async def maybe_flush(self) -> None:
        if self.due():
            await self.flush()

    async def close(self) -> dict:
        await self.flush()
        self.stats_mode = self.mode
        if self._client is not None:
            self._client.close()
        out = self.stats.to_dict()
        out["mode"] = self.mode
        return out
