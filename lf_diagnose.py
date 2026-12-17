#!/usr/bin/env python3
"""
Why is lf_export.py returning 0 observations? Run this first.

  python lf_diagnose.py                     # what's in the project at all
  python lf_diagnose.py --trace-name sm     # does this exact trace name exist?

It checks: which host/project your keys hit, the server version, whether the v2
endpoint works, which trace names / environments actually exist recently, and
whether your --trace-name matches one of them (it is an exact, case-sensitive match).
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests

from lf_export import LangfuseClient, iso


def try_get(cli, path, params=None):
    try:
        return cli.get(path, params or {}), None
    except requests.HTTPError as e:
        return None, str(e).splitlines()[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace-name")
    ap.add_argument("--days", type=int, default=7, help="look-back window for the sample")
    args = ap.parse_args()

    host = os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
    pk, sk = os.getenv("LANGFUSE_PUBLIC_KEY"), os.getenv("LANGFUSE_SECRET_KEY")
    print(f"host        : {host}")
    if not (pk and sk):
        sys.exit("LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY not set in this shell")
    print(f"public key  : {pk[:12]}...")
    cli = LangfuseClient(host, pk, sk, max_retries=2)

    h, err = try_get(cli, "/health")
    print(f"server      : {h if h else err}")
    p, err = try_get(cli, "/projects")
    if p:
        names = [x.get("name") for x in p.get("data", [])]
        print(f"project     : {names}  <- the keys belong to this project; is it the chatbot's?")
    else:
        print(f"project     : could not read ({err})")

    now = datetime.now(timezone.utc)
    rows, window = [], None
    for days in (args.days, 30, 90, 365):
        params = {"fromStartTime": iso(now - timedelta(days=days)), "toStartTime": iso(now),
                  "limit": 1000, "fields": "core,basic,trace_context"}
        resp, err = try_get(cli, "/v2/observations", params)
        if resp is None:
            print(f"\nv2 endpoint FAILED: {err}")
            print("-> self-hosted Langfuse older than v4? Use: python lf_export.py --api v1 ...")
            return
        rows = resp.get("data", [])
        window = days
        if rows:
            break
    if not rows:
        print("\nNo observations at all in the last 365 days for these keys.")
        print("-> wrong project keys, wrong region host (EU: https://cloud.langfuse.com, "
              "US: https://us.cloud.langfuse.com), or nothing is being traced.")
        return

    ts = sorted(r["startTime"] for r in rows)
    print(f"\nsample      : {len(rows)} most recent observations within {window} days "
          f"({ts[0]} -> {ts[-1]})")
    tn = Counter(r.get("traceName") for r in rows)
    env = Counter(r.get("environment") for r in rows)
    roots = Counter(r.get("name") for r in rows if not r.get("parentObservationId"))
    print("\ntrace names (use one of these EXACTLY for --trace-name):")
    for k, v in tn.most_common(20):
        print(f"  {v:5d}  {k!r}")
    print("\nenvironments:", dict(env.most_common()))
    print("root observation names:", dict(roots.most_common(10)))

    if args.trace_name:
        print(f"\n--trace-name {args.trace_name!r}: ", end="")
        if args.trace_name in tn:
            print("found in the sample.")
        else:
            close = difflib.get_close_matches(args.trace_name, [k for k in tn if k], n=5, cutoff=0.3)
            print("NOT in the sample. " + (f"Did you mean: {close}" if close else
                                           "Pick a name from the list above."))
        flt = json.dumps([{"type": "string", "column": "traceName", "operator": "=", "value": args.trace_name}])
        resp, err = try_get(cli, "/v2/observations", {
            "fromStartTime": iso(now - timedelta(days=365)), "toStartTime": iso(now),
            "limit": 5, "fields": "core,basic,trace_context", "filter": flt})
        if resp is None:
            print(f"server-side traceName filter error: {err}")
        else:
            d = resp.get("data", [])
            print(f"server-side filter, last 365 days: {'has data, newest ' + d[0]['startTime'] if d else 'ZERO rows'}")

    print("\nNote: windows older than your Langfuse plan's data retention come back empty; "
          "that is expected, not a bug.")


if __name__ == "__main__":
    main()
