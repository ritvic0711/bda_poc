#!/usr/bin/env python3
"""Show where the content actually lives in your traces.

    python inspect_traces.py                       # reads online_results/traces_raw.jsonl

Flattens every row to dotted key paths and reports, per path, how often it is
populated and a sample value. Use it to fill in `observation_to_turn`.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path


def flatten(obj, prefix="", out=None, depth=0):
    out = {} if out is None else out
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            flatten(v, f"{prefix}.{k}" if prefix else k, out, depth + 1)
    elif isinstance(obj, list):
        out[f"{prefix}[]"] = obj
        if obj and isinstance(obj[0], (dict, list)):
            flatten(obj[0], f"{prefix}[0]", out, depth + 1)
    else:
        out[prefix] = obj
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="online_results/traces_raw.jsonl")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--show-empty", action="store_true")
    a = ap.parse_args()

    rows = []
    with Path(a.file).open(encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            if i >= a.limit:
                break
            if line.strip():
                rows.append(json.loads(line))
    if not rows:
        print(f"No rows in {a.file}")
        return

    populated: dict[str, int] = defaultdict(int)
    sample: dict[str, object] = {}
    for r in rows:
        for path, val in flatten(r).items():
            empty = val is None or val == "" or val == [] or val == {}
            if not empty:
                populated[path] += 1
                if path not in sample:
                    sample[path] = val
            elif path not in sample:
                sample.setdefault(path, val)

    print(f"{len(rows)} traces from {a.file}\n")
    paths = sorted(set(list(populated) + list(sample)),
                   key=lambda p: (-populated.get(p, 0), p))
    print(f"{'field':<46} {'filled':>8}  sample")
    print("-" * 110)
    for p in paths:
        n = populated.get(p, 0)
        if n == 0 and not a.show_empty:
            continue
        s = sample.get(p)
        s = json.dumps(s, default=str)
        print(f"{p:<46} {n:>4}/{len(rows):<4} {s[:52]}")

    if not a.show_empty:
        blank = [p for p in paths if populated.get(p, 0) == 0]
        if blank:
            print(f"\n{len(blank)} always-empty fields hidden (--show-empty to see them)")

    print("\nLikely candidates for Turn fields:")
    for label, hints in (("query",  ("input", "question", "user", "prompt")),
                         ("answer", ("output", "response", "answer", "completion")),
                         ("doc_ids", ("doc", "res_id", "source", "context", "retriev"))):
        hits = [p for p in paths if populated.get(p, 0)
                and any(h in p.lower() for h in hints)]
        print(f"  {label:<8} -> {', '.join(hits[:6]) or '(nothing matched — check --show-empty)'}")


if __name__ == "__main__":
    main()
