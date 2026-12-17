#!/usr/bin/env python3
"""
Download Langfuse traces for offline analysis.

Two API modes:
  --api v2  (default)  GET /api/public/v2/observations, cursor pagination.
                       Required on Langfuse Cloud (v1 read endpoints were removed
                       on 2026-11-16) and on self-hosted >= v4.
  --api v1             GET /api/public/traces + /api/public/observations, page-number
                       pagination. Use this for older self-hosted (v3) deployments.

Both modes write the same normalized file:  <out>/traces.jsonl  (one trace per line)

Auth via env vars (same names the Langfuse SDK uses):
  LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY,
  LANGFUSE_HOST or LANGFUSE_BASE_URL   (default https://cloud.langfuse.com)

Example:
  python lf_export.py --from 2026-11-01 --to 2026-12-01 \
      --trace-name askgartner-chat --environment production --out data/
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import requests

V2_DEFAULT_FIELDS = "core,basic,time,io,metadata,model,usage,metrics,trace_context"


# --------------------------------------------------------------------------- utils
def parse_dt(s: str) -> datetime:
    """Accept 2026-11-01, 2026-11-01T10:00, 2026-11-01T10:00:00Z, etc. Naive -> UTC."""
    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ts_ms(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return parse_dt(s).timestamp() * 1000.0
    except ValueError:
        return None


def maybe_json(v: Any) -> Any:
    """v2 returns input/output as raw strings; decode JSON when it is JSON."""
    if isinstance(v, str):
        t = v.strip()
        if t[:1] in "{[\"":
            try:
                return json.loads(t)
            except json.JSONDecodeError:
                return v
    return v


class LangfuseClient:
    def __init__(self, host: str, pk: str, sk: str, timeout: int = 60, max_retries: int = 8):
        self.base = host.rstrip("/") + "/api/public"
        self.s = requests.Session()
        self.s.auth = (pk, sk)
        self.timeout = timeout
        self.max_retries = max_retries

    def get(self, path: str, params: dict | list) -> dict:
        url = self.base + path
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            try:
                r = self.s.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == self.max_retries:
                    raise
                print(f"  network error ({e}); retrying in {delay:.0f}s", file=sys.stderr)
                time.sleep(delay)
                delay = min(delay * 2, 120)
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                wait = float(r.headers.get("Retry-After") or delay)
                print(f"  HTTP {r.status_code}; retrying in {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
                delay = min(delay * 2, 120)
                continue
            raise requests.HTTPError(f"{r.status_code} {url}\n{r.text[:800]}", response=r)
        raise RuntimeError("unreachable")


def windows(start: datetime, end: datetime, hours: float) -> Iterator[tuple[datetime, datetime]]:
    cur = start
    step = timedelta(hours=hours)
    while cur < end:
        nxt = min(cur + step, end)
        yield cur, nxt
        cur = nxt


# --------------------------------------------------------------------------- v2
def load_state(raw_dir: Path, args, host: str) -> tuple[Path, set]:
    """Resume state is tied to the query (host, filters). Changing --trace-name/--environment/host
    invalidates it, so an earlier bad run can't make later windows silently 'already done'."""
    sig = json.dumps({"host": host, "api": args.api, "trace_name": args.trace_name,
                      "env": sorted(args.environment or []), "user": args.user_id,
                      "fields": args.fields}, sort_keys=True)
    state_f = raw_dir / "_done.json"
    if state_f.exists() and not args.fresh:
        st = json.loads(state_f.read_text())
        if isinstance(st, dict) and st.get("sig") == sig:
            return state_f, set(st["done"])
        print("previous download used different settings -> starting fresh")
    for f in list(raw_dir.glob("*.jsonl")) + list(raw_dir.glob("*.tmp")):
        f.unlink()
    state_f.write_text(json.dumps({"sig": sig, "done": []}))
    return state_f, set()


def save_state(state_f: Path, done: set) -> None:
    st = json.loads(state_f.read_text())
    st["done"] = sorted(done)
    state_f.write_text(json.dumps(st))


def fetch_v2(cli: LangfuseClient, args, raw_dir: Path) -> None:
    """Download observation rows window by window into raw_dir/*.jsonl (resumable)."""
    state_f, done = load_state(raw_dir, args, cli.base)
    # one name -> server-side filter; several -> fetch all, filter client-side
    server_trace_filter = bool(args.trace_name) and len(args.trace_name) == 1

    # pad the end so traces that start just before `to` are not cut off
    end = args.to + timedelta(minutes=args.pad_minutes)
    for w0, w1 in windows(args.from_, end, args.chunk_hours):
        key = iso(w0)
        if key in done:
            print(f"[v2] {key}: already downloaded, skipping")
            continue
        out_f = raw_dir / f"obs_{w0.strftime('%Y%m%dT%H%M%S')}.jsonl"
        tmp_f = out_f.with_suffix(".tmp")
        n = 0
        cursor = None
        with tmp_f.open("w") as fh:
            while True:
                params: list[tuple[str, Any]] = [
                    ("fromStartTime", iso(w0)),
                    ("toStartTime", iso(w1)),
                    ("limit", args.page_size),
                    ("fields", args.fields),
                ]
                for env in args.environment or []:
                    params.append(("environment", env))
                if args.user_id:
                    params.append(("userId", args.user_id))
                if server_trace_filter:
                    params.append(("filter", json.dumps([{
                        "type": "string", "column": "traceName",
                        "operator": "=", "value": args.trace_name[0]}])))
                if cursor:
                    params.append(("cursor", cursor))
                try:
                    resp = cli.get("/v2/observations", params)
                except requests.HTTPError as e:
                    if server_trace_filter and e.response is not None and e.response.status_code == 400:
                        print("  server rejected traceName filter -> filtering client-side", file=sys.stderr)
                        server_trace_filter = False
                        continue
                    raise
                for row in resp.get("data", []):
                    fh.write(json.dumps(row) + "\n")
                    n += 1
                cursor = (resp.get("meta") or {}).get("cursor")
                if not cursor:  # empty pages may still carry a cursor -> keep going
                    break
        tmp_f.rename(out_f)
        done.add(key)
        save_state(state_f, done)
        print(f"[v2] {key} -> {iso(w1)}: {n} observations")


def build_traces_v2(raw_dir: Path, args) -> list[dict]:
    by_trace: dict[str, list[dict]] = defaultdict(list)
    seen = set()
    for f in sorted(raw_dir.glob("obs_*.jsonl")):
        for line in f.open():
            row = json.loads(line)
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            by_trace[row["traceId"]].append(row)

    traces, dropped_no_root, dropped_window = [], 0, 0
    for tid, rows in by_trace.items():
        roots = [r for r in rows if r.get("isRootObservation")] or \
                [r for r in rows if not r.get("parentObservationId")]
        if not roots:
            dropped_no_root += 1          # root started before the window -> partial trace
            continue
        root = min(roots, key=lambda r: r["startTime"])
        t0 = min(ts_ms(r["startTime"]) for r in rows)
        if t0 >= args.to.timestamp() * 1000:
            dropped_window += 1           # belongs to the padding zone
            continue
        if args.trace_name and (root.get("traceName") or root.get("name")) not in args.trace_name:
            continue
        ends = [ts_ms(r.get("endTime")) or ts_ms(r["startTime"]) for r in rows]
        t1 = max(ends)
        traces.append(normalize_trace(
            trace_id=tid,
            name=root.get("traceName") or root.get("name"),
            t0=t0, t1=t1,
            user_id=root.get("userId"), session_id=root.get("sessionId"),
            tags=root.get("tags") or [], environment=root.get("environment"),
            release=root.get("release"),
            inp=maybe_json(root.get("input")), out=maybe_json(root.get("output")),
            metadata=maybe_json(root.get("metadata")),
            obs=rows, span_io=args.span_io,
        ))
    if dropped_no_root:
        print(f"dropped {dropped_no_root} partial traces (root outside window)")
    return traces


# --------------------------------------------------------------------------- v1
def fetch_v1(cli: LangfuseClient, args, raw_dir: Path) -> None:
    """Legacy endpoints (self-hosted v3). Traces + observations by time window."""
    state_f, done = load_state(raw_dir, args, cli.base)
    end_obs = args.to + timedelta(minutes=args.pad_minutes)
    for w0, w1 in windows(args.from_, args.to, args.chunk_hours):
        key = iso(w0)
        if key in done:
            print(f"[v1] {key}: already downloaded, skipping")
            continue
        stamp = w0.strftime('%Y%m%dT%H%M%S')
        # traces
        nt = 0
        with (raw_dir / f"traces_{stamp}.jsonl").open("w") as fh:
            page = 1
            while True:
                p = {"page": page, "limit": 100, "fromTimestamp": iso(w0), "toTimestamp": iso(w1)}
                if args.trace_name and len(args.trace_name) == 1:
                    p["name"] = args.trace_name[0]
                if args.user_id:
                    p["userId"] = args.user_id
                if args.environment:
                    p["environment"] = args.environment
                resp = cli.get("/traces", p)
                for t in resp.get("data", []):
                    fh.write(json.dumps(t) + "\n")
                    nt += 1
                meta = resp.get("meta") or {}
                if page >= (meta.get("totalPages") or 0) or not resp.get("data"):
                    break
                page += 1
        # observations (window extended a bit so long traces are complete)
        no = 0
        o_end = min(w1 + timedelta(minutes=args.pad_minutes), end_obs)
        with (raw_dir / f"obs_{stamp}.jsonl").open("w") as fh:
            page = 1
            while True:
                p = {"page": page, "limit": 100, "fromStartTime": iso(w0), "toStartTime": iso(o_end)}
                resp = cli.get("/observations", p)
                for o in resp.get("data", []):
                    fh.write(json.dumps(o) + "\n")
                    no += 1
                meta = resp.get("meta") or {}
                if page >= (meta.get("totalPages") or 0) or not resp.get("data"):
                    break
                page += 1
        done.add(key)
        save_state(state_f, done)
        print(f"[v1] {key}: {nt} traces, {no} observations")


def build_traces_v1(raw_dir: Path, args) -> list[dict]:
    obs_by_trace: dict[str, dict[str, dict]] = defaultdict(dict)
    for f in sorted(raw_dir.glob("obs_*.jsonl")):
        for line in f.open():
            o = json.loads(line)
            obs_by_trace[o["traceId"]][o["id"]] = o
    traces, seen = [], set()
    for f in sorted(raw_dir.glob("traces_*.jsonl")):
        for line in f.open():
            t = json.loads(line)
            if t["id"] in seen or (args.trace_name and t.get("name") not in args.trace_name):
                continue
            seen.add(t["id"])
            rows = list(obs_by_trace.get(t["id"], {}).values())
            t0 = ts_ms(t["timestamp"])
            if rows:
                t0 = min([t0] + [ts_ms(r["startTime"]) for r in rows])
                t1 = max(ts_ms(r.get("endTime")) or ts_ms(r["startTime"]) for r in rows)
            else:
                t1 = t0 + 1000.0 * float(t.get("latency") or 0)
            traces.append(normalize_trace(
                trace_id=t["id"], name=t.get("name"), t0=t0, t1=t1,
                user_id=t.get("userId"), session_id=t.get("sessionId"),
                tags=t.get("tags") or [], environment=t.get("environment"),
                release=t.get("release"),
                inp=t.get("input"), out=t.get("output"), metadata=t.get("metadata"),
                obs=rows, span_io=args.span_io,
            ))
    return traces


# --------------------------------------------------------------------------- normalize
def normalize_trace(*, trace_id, name, t0, t1, user_id, session_id, tags, environment,
                    release, inp, out, metadata, obs, span_io: set | None = None) -> dict:
    spans = []
    has_error = False
    total_cost = 0.0
    for r in sorted(obs, key=lambda r: r["startTime"]):
        s = ts_ms(r["startTime"])
        e = ts_ms(r.get("endTime"))
        cst = ts_ms(r.get("completionStartTime"))
        lvl = r.get("level")
        has_error |= lvl == "ERROR"
        c = r.get("totalCost", r.get("calculatedTotalCost"))
        try:
            total_cost += float(c or 0)
        except (TypeError, ValueError):
            pass
        spans.append({
            "id": r["id"],
            "parent_id": r.get("parentObservationId"),
            "name": r.get("name"),
            "type": r.get("type"),
            "level": lvl,
            "model": r.get("model") or r.get("providedModelName"),
            "start_offset_ms": round(s - t0, 1),
            "duration_ms": round(e - s, 1) if e else None,
            "ttft_ms": round(cst - s, 1) if cst else None,
            "input_tokens": r.get("inputUsage") or (r.get("usageDetails") or {}).get("input"),
            "output_tokens": r.get("outputUsage") or (r.get("usageDetails") or {}).get("output"),
            **({"input": maybe_json(r.get("input")), "output": maybe_json(r.get("output"))}
               if span_io and r.get("name") in span_io else {}),
        })
    return {
        "trace_id": trace_id,
        "trace_name": name,
        "timestamp": datetime.fromtimestamp(t0 / 1000, tz=timezone.utc).isoformat(),
        "latency_ms": round(t1 - t0, 1),
        "user_id": user_id,
        "session_id": session_id,
        "tags": tags,
        "environment": environment,
        "release": release,
        "has_error": has_error,
        "total_cost": round(total_cost, 6),
        "input": inp,
        "output": out,
        "metadata": metadata,
        "spans": spans,
    }


# --------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="from_", required=True, type=parse_dt)
    ap.add_argument("--to", required=True, type=parse_dt)
    ap.add_argument("--out", default="data", type=Path)
    ap.add_argument("--api", choices=["v2", "v1"], default="v2")
    ap.add_argument("--trace-name", type=lambda x: [n.strip() for n in x.split(",") if n.strip()],
                    help="exact trace name(s), comma-separated. Run lf_diagnose.py to list the real names")
    ap.add_argument("--environment", action="append", help="repeatable, e.g. --environment production")
    ap.add_argument("--user-id")
    ap.add_argument("--fields", default=V2_DEFAULT_FIELDS, help="v2 field groups")
    ap.add_argument("--page-size", type=int, default=1000, help="v2 max 1000")
    ap.add_argument("--chunk-hours", type=float, default=24.0,
                    help="time window per request series (smaller = gentler on rate limits)")
    ap.add_argument("--pad-minutes", type=float, default=15.0,
                    help="fetch this much past --to so traces near the edge are complete")
    ap.add_argument("--span-io", type=lambda x: set(filter(None, x.split(","))), default=set(),
                    help="comma list of span names whose input/output to keep, e.g. the "
                         "query-rewriter span if you want to key the cache on the rewritten query")
    ap.add_argument("--fresh", action="store_true", help="ignore previous partial downloads")
    ap.add_argument("--rebuild-only", action="store_true", help="skip download, rebuild traces.jsonl from raw/")
    args = ap.parse_args()

    host = os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
    pk, sk = os.getenv("LANGFUSE_PUBLIC_KEY"), os.getenv("LANGFUSE_SECRET_KEY")
    raw_dir = args.out / f"raw_{args.api}"
    raw_dir.mkdir(parents=True, exist_ok=True)

    if not args.rebuild_only:
        if not (pk and sk):
            sys.exit("Set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
        cli = LangfuseClient(host, pk, sk)
        print(f"Downloading from {host} ({args.api}) {iso(args.from_)} -> {iso(args.to)}")
        (fetch_v2 if args.api == "v2" else fetch_v1)(cli, args, raw_dir)

    traces = (build_traces_v2 if args.api == "v2" else build_traces_v1)(raw_dir, args)
    traces.sort(key=lambda t: t["timestamp"])
    out_f = args.out / "traces.jsonl"
    with out_f.open("w") as fh:
        for t in traces:
            fh.write(json.dumps(t, default=str) + "\n")
    print(f"Wrote {len(traces)} traces -> {out_f}")
    if not traces:
        print("\n0 traces. Most common causes:\n"
              "  1. --trace-name doesn't match exactly (case-sensitive). Run: "
              f"python lf_diagnose.py{' --trace-name ' + repr(args.trace_name[0]) if args.trace_name else ''}\n"
              "  2. Keys belong to a different project, or LANGFUSE_HOST is wrong (self-hosted: your "
              "instance URL; cloud: EU cloud.langfuse.com vs US us.cloud.langfuse.com)\n"
              "  3b. --to is before your recent data (the window is [--from, --to))\n"
              "  3. Date range older than your plan's data retention")


if __name__ == "__main__":
    main()
