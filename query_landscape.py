#!/usr/bin/env python3
"""
Query landscape: is the traffic similar enough to justify a semantic layer
(semantic cache / FAQ layer / semantic router)?

Input : traces.jsonl from lf_export.py
Output: <out>/landscape.md + CSVs + charts

It answers, with numbers:
  1. Redundancy      what % of queries have a semantically equivalent query earlier in time
                     (and how much of that an exact-match cache would already get)
  2. Concentration   do a few intents carry most of the traffic (FAQ head) or is it long tail?
  3. Categories      what the traffic is about, per category: share, redundancy, answer stability,
                     latency, time-sensitivity, personalisation -> per-category cache verdict
  4. Who repeats     are repeats across users (global layer works) or within a user (per-user)?
  5. Stability       do the same intents keep coming back week after week, or is it novel every week?
  6. Answer stability do semantically-equal queries get the same answer today? (if not, caching
                     freezes one of several answers)
  7. Value           which intents burn the most user-waiting time (frequency x latency)
  8. Scorecard       green/amber/red on each decision factor + overall verdict

Example
  python query_landscape.py --traces data/traces.jsonl --out landscape/ \
      --embedder st:BAAI/bge-small-en-v1.5 --threshold 0.90
  # optional: readable category names from an LLM
  python query_landscape.py ... --name-with openai:gpt-4.1-mini
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from analyze import load, md_table, pct  # noqa: E402  (shared loader / helpers)
from sc_embed import EmbeddingCache, embed  # noqa: E402
from sc_graph import cluster_centred, topk_all  # noqa: E402

SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
OTHER, INK, INK2, GRID = "#c9c9c9", "#1f1f1f", "#6b6b6b", "#e6e6e6"
plt.rcParams.update({
    "font.size": 10, "axes.edgecolor": GRID, "axes.labelcolor": INK2, "xtick.color": INK2,
    "ytick.color": INK2, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
    "axes.spines.top": False, "axes.spines.right": False, "axes.titlesize": 11,
    "axes.titlecolor": INK, "legend.frameon": False, "figure.dpi": 130,
})
RAG = {"G": "🟢", "A": "🟠", "R": "🔴", "I": "ℹ️"}


# =============================================================================== prep
def build_unique(df: pd.DataFrame):
    """Work on unique (normalised) queries weighted by frequency: much cheaper, same answers."""
    g = df.groupby("norm", sort=False)
    u = pd.DataFrame({
        "norm": list(g.groups.keys()),
    })
    u["count"] = g.size().reindex(u["norm"]).to_numpy()
    u["text"] = g["query"].agg(lambda s: s.value_counts().index[0]).reindex(u["norm"]).to_numpy()
    u["first_ts"] = g["ts_ms"].min().reindex(u["norm"]).to_numpy()
    df["uid"] = df["norm"].map(pd.Series(np.arange(len(u)), index=u["norm"]))
    return u


def redundancy_curve(df, u, nbr_idx, nbr_sim, thresholds):
    """% of rows that have an earlier row with sim >= t (exact repeats included)."""
    first = u["first_ts"].to_numpy()
    uid, ts = df["uid"].to_numpy(), df["ts_ms"].to_numpy()
    out = {"exact": float((first[uid] < ts).mean() * 100)}
    for t in thresholds:
        m = np.where(nbr_sim >= t, first[np.clip(nbr_idx, 0, None)], np.inf).min(1)
        m = np.minimum(m, first)
        out[t] = float((m[uid] < ts).mean() * 100)
    return out


def coverage(sizes: np.ndarray, tops=(10, 50, 100, 500)) -> dict:
    s = np.sort(sizes)[::-1]
    tot = s.sum()
    d = {f"top{k}_cov_pct": float(s[:k].sum() / tot * 100) for k in tops}
    d["clusters"] = int(len(s))
    d["singleton_traffic_pct"] = float(s[s == 1].sum() / tot * 100)
    d["clusters_for_50pct"] = int(np.searchsorted(np.cumsum(s), tot * 0.5) + 1)
    return d


# =============================================================================== categories
def choose_k(Eu, w, args) -> int:
    from sklearn.cluster import KMeans
    from sklearn.metrics import silhouette_score
    if args.n_categories:
        return args.n_categories
    n = len(Eu)
    cands = [k for k in (6, 8, 10, 12, 15, 20, 25, 30) if k < n / 5]
    if not cands:
        return max(2, min(4, n - 1))
    rng = np.random.default_rng(0)
    samp = rng.choice(n, size=min(4000, n), replace=False, p=w / w.sum()) if n > 4000 else np.arange(n)
    best, best_s = cands[0], -1
    for k in cands:
        km = KMeans(k, n_init=3, random_state=0).fit(Eu, sample_weight=w)
        s = silhouette_score(Eu[samp], km.labels_[samp], metric="cosine")
        if s > best_s:
            best, best_s = k, s
    print(f"auto-selected {best} categories (silhouette {best_s:.3f})")
    return best


def categorise(Eu, u, args):
    from sklearn.cluster import KMeans
    w = u["count"].to_numpy().astype(float)
    k = choose_k(Eu, w, args)
    km = KMeans(k, n_init=5, random_state=0).fit(Eu, sample_weight=w)
    lab = km.labels_
    # order categories by traffic
    tot = np.bincount(lab, weights=w, minlength=k)
    order = np.argsort(-tot)
    rank = np.empty(k, int)
    rank[order] = np.arange(k)
    lab = rank[lab]
    cent = km.cluster_centers_[order]
    return lab, cent


def ctfidf_terms(u, cat, n_terms=6):
    from sklearn.feature_extraction.text import CountVectorizer
    cv = CountVectorizer(stop_words="english", ngram_range=(1, 2), min_df=1,
                         token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9\-]+\b")
    X = cv.fit_transform(u["text"])
    X = X.multiply(u["count"].to_numpy()[:, None]).tocsr()
    k = cat.max() + 1
    import scipy.sparse as sp
    M = sp.csr_matrix((np.ones(len(cat)), (cat, np.arange(len(cat)))), shape=(k, len(cat)))
    tf = np.asarray((M @ X).todense(), dtype=float)
    tf_n = tf / np.maximum(tf.sum(1, keepdims=True), 1)
    A = tf.sum() / k
    idf = np.log(1 + A / np.maximum(tf.sum(0), 1))
    score = tf_n * idf
    vocab = np.array(cv.get_feature_names_out())
    return [", ".join(vocab[np.argsort(-score[c])[:n_terms]]) for c in range(k)]


def llm_names(cat_examples: list[list[str]], terms: list[str], spec: str) -> list[str]:
    kind, _, model = spec.partition(":")
    if kind == "openai":
        from openai import OpenAI
        client = OpenAI()
    else:
        from openai import AzureOpenAI
        client = AzureOpenAI(azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
                             api_key=os.environ["AZURE_OPENAI_API_KEY"],
                             api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2024-10-21"))
    names = []
    for ex, t in zip(cat_examples, terms):
        prompt = ("These user questions to a chatbot were grouped together. Give the group a short "
                  "category name (2-5 words). Reply with the name only.\n"
                  f"Key terms: {t}\nQuestions:\n- " + "\n- ".join(ex[:15]))
        r = client.chat.completions.create(model=model, messages=[{"role": "user", "content": prompt}],
                                           temperature=0, max_tokens=20)
        names.append(r.choices[0].message.content.strip().strip('"'))
    return names


# =============================================================================== answer stability
def answer_stability(df, clusters_top, args, cache):
    """Median answer similarity between random pairs of rows inside each top cluster, and a baseline
    from pairs of answers to the *identical* normalised question."""
    rng = np.random.default_rng(0)
    has_a = ~df["no_answer"].to_numpy() & ~df["has_error"].to_numpy()
    pairs, owner = [], []
    for cid in clusters_top:
        rows = np.flatnonzero((df["cluster"].to_numpy() == cid) & has_a)
        if len(rows) < 2:
            continue
        for _ in range(min(args.pairs_per_cluster, len(rows) * (len(rows) - 1) // 2)):
            i, j = rng.choice(rows, 2, replace=False)
            pairs.append((i, j))
            owner.append(cid)
    base = []
    for _, rows in df[has_a].groupby("norm").groups.items():
        rows = list(rows)
        if len(rows) >= 2:
            base.append((rows[0], rows[-1]))
    if len(base) > 1500:
        base = [base[i] for i in rng.choice(len(base), 1500, replace=False)]
    allp = pairs + base
    if not allp or args.skip_answer_sim:
        return {}, None, None
    need = sorted({x for p in allp for x in p})
    texts = [df.at[i, "answer"][:args.answer_chars] for i in need]
    V = embed(texts, args.embedder, cache)
    pos = {r: k for k, r in enumerate(need)}
    sim = lambda p: float(V[pos[p[0]]] @ V[pos[p[1]]])  # noqa: E731
    per = pd.DataFrame({"cid": owner, "s": [sim(p) for p in pairs]}).groupby("cid")["s"].median().to_dict() \
        if pairs else {}
    bs = np.array([sim(p) for p in base]) if base else np.array([])
    bar = float(np.percentile(bs, 5)) if len(bs) >= 30 else 0.85
    base_med = float(np.median(bs)) if len(bs) else None
    return per, bar, base_med


# =============================================================================== verdicts
def category_verdict(r, args) -> str:
    if r["redundancy_pct"] < 10:
        return "Long tail: don't cache, optimise the pipeline"
    if r["answer_stability"] == r["answer_stability"] and r["answer_stable_pct"] < 50:
        return "Unstable answers: don't cache"
    if r["personal_pct"] >= 30 and r["cross_user_pct"] < 50:
        return "Per-user cache at most"
    if r["time_sensitive_pct"] >= 30:
        return "Cache with short TTL + invalidate on content refresh"
    if r["redundancy_pct"] >= 30:
        return "Cache (global)"
    return "Pilot with strict threshold"


def rag(value, green, amber, higher_is_better=True):
    if value != value:
        return "I"
    if higher_is_better:
        return "G" if value >= green else "A" if value >= amber else "R"
    return "G" if value <= green else "A" if value <= amber else "R"


# =============================================================================== plots
def savefig(fig, path):
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def plots(df, u, red, sens_cov, cats, period_tab, novelty, val, Eu, ucat, cat_names, args, out):
    # 1. redundancy curve
    fig, ax = plt.subplots(figsize=(7, 3.4))
    ts = [t for t in red if t != "exact"]
    ax.plot(ts, [red[t] for t in ts], color=SERIES[0], lw=2, marker="o", ms=4, label="semantic match")
    ax.axhline(red["exact"], color=SERIES[1], lw=1.5, ls="--", label="exact match only")
    ax.set_xlabel("Similarity threshold")
    ax.set_ylabel("% of queries with an earlier match")
    ax.set_title("Redundancy: how often has someone already asked this?")
    ax.set_ylim(0, max(max(red.values()) * 1.15, 5))
    ax.legend(loc="lower left")
    savefig(fig, out / "redundancy_curve.png")

    # 2. concentration (cumulative coverage) per threshold
    fig, ax = plt.subplots(figsize=(7, 3.6))
    for c, (t, sizes) in zip(SERIES, sens_cov.items()):
        s = np.sort(sizes)[::-1]
        y = np.cumsum(s) / s.sum() * 100
        ax.plot(np.arange(1, len(s) + 1), y, color=c, lw=2, label=f"t = {t:.2f}")
    ax.set_xscale("log")
    ax.set_xlabel("Number of intents (paraphrase clusters), largest first")
    ax.set_ylabel("% of traffic covered")
    ax.set_title("Concentration: does a small head of intents carry the traffic?")
    ax.legend(loc="lower right")
    savefig(fig, out / "concentration.png")

    # 3. categories: traffic share with redundancy annotation
    c = cats.sort_values("traffic_pct")
    fig, ax = plt.subplots(figsize=(8, 0.42 * len(c) + 1.3))
    ax.barh(c["label"], c["traffic_pct"], color=SERIES[0], height=0.62)
    for y, (v, r, st) in enumerate(zip(c["traffic_pct"], c["redundancy_pct"], c["answer_stable_pct"])):
        txt = f"  {v:.1f}% · redundant {r:.0f}%"
        if st == st:
            txt += f" · stable answers {st:.0f}%"
        ax.text(v, y, txt, va="center", fontsize=8.5, color=INK2)
    ax.set_xlim(0, c["traffic_pct"].max() * 2.6)
    ax.set_xlabel("% of standalone queries")
    ax.set_title("Categories: size, redundancy and answer stability")
    ax.grid(axis="y", visible=False)
    savefig(fig, out / "categories.png")

    # 4. category share over time (heatmap, one sequential hue)
    if period_tab is not None and period_tab.shape[1] >= 2:
        from matplotlib.colors import LinearSegmentedColormap
        cmap = LinearSegmentedColormap.from_list("blue", ["#f4f8fe", "#84b9f3", "#257de0", "#0e3d7e"])
        fig, ax = plt.subplots(figsize=(min(1.0 * period_tab.shape[1] + 3, 14), 0.38 * len(period_tab) + 1.5))
        im = ax.imshow(period_tab.to_numpy(), aspect="auto", cmap=cmap)
        ax.set_yticks(range(len(period_tab)), period_tab.index, fontsize=8.5)
        ax.set_xticks(range(period_tab.shape[1]), [p.start_time.strftime("%d %b") for p in period_tab.columns],
                      rotation=45, ha="right", fontsize=8)
        ax.grid(False)
        fig.colorbar(im, ax=ax, label="% of period traffic", fraction=0.03)
        ax.set_title("Category mix over time (stable mix = predictable cache)")
        savefig(fig, out / "category_drift.png")

    # 5. novelty over time
    if novelty is not None and len(novelty) >= 2:
        fig, ax = plt.subplots(figsize=(7, 3.2))
        xl = [p.start_time.strftime("%d %b") for p in novelty.index]
        ax.plot(xl, novelty["new_intent_pct"], color=SERIES[0], lw=2, marker="o",
                ms=4, label="new intents")
        ax.plot(xl, novelty["redundant_pct"], color=SERIES[1], lw=2, marker="o",
                ms=4, label="repeat of an earlier intent")
        ax.set_ylabel("% of period traffic")
        ax.set_title("Does the cache warm up? Novel vs repeat intents per period")
        ax.tick_params(axis="x", rotation=45)
        ax.legend(loc="center right")
        savefig(fig, out / "novelty.png")

    # 6. value: where caching pays
    if len(val):
        v = val.head(15).iloc[::-1]
        mins = v["wait_hours"].max() < 2
        x = v["wait_hours"] * (60 if mins else 1)
        unit = "min" if mins else "h"
        fig, ax = plt.subplots(figsize=(8, 0.38 * len(v) + 1.3))
        ax.barh(v["representative"].str[:60], x, color=SERIES[0], height=0.62)
        for y, (h, n) in enumerate(zip(x, v["queries"])):
            ax.text(h, y, f"  {h:.1f} {unit} · {n} queries", va="center", fontsize=8.5, color=INK2)
        ax.set_xlim(0, x.max() * 1.45)
        ax.set_xlabel(f"Total user waiting time ({'minutes' if mins else 'hours'}) = frequency × latency")
        ax.set_title("Intents where a semantic layer pays the most")
        ax.grid(axis="y", visible=False)
        ax.tick_params(axis="y", labelsize=8)
        savefig(fig, out / "value_by_intent.png")

    # 7. 2-D map of the query space
    try:
        from sklearn.decomposition import PCA
        from sklearn.manifold import TSNE
        w = u["count"].to_numpy().astype(float)
        n = min(args.map_points, len(u))
        rng = np.random.default_rng(0)
        s = rng.choice(len(u), size=n, replace=False, p=w / w.sum()) if len(u) > n else np.arange(len(u))
        X = Eu[s]
        if X.shape[1] > 50:
            X = PCA(50, random_state=0).fit_transform(X)
        if len(s) > 30:
            Y = TSNE(2, random_state=0, init="pca", perplexity=min(30, len(s) // 4)).fit_transform(X)
            fig, ax = plt.subplots(figsize=(7.5, 6))
            cs = ucat[s]
            ax.scatter(Y[cs >= 8, 0], Y[cs >= 8, 1], s=6, color=OTHER, label="other categories", lw=0)
            for k in range(min(8, cs.max() + 1)):
                m = cs == k
                ax.scatter(Y[m, 0], Y[m, 1], s=8, color=SERIES[k], label=cat_names[k][:40], lw=0)
            ax.set_xticks([])
            ax.set_yticks([])
            ax.grid(False)
            ax.set_title("Query space (t-SNE): tight blobs = repeatable intents", loc="left")
            ax.legend(loc="upper left", bbox_to_anchor=(1, 1), fontsize=8, markerscale=2)
            savefig(fig, out / "query_map.png")
    except Exception as e:  # map is nice-to-have
        print(f"map skipped: {e}")


# =============================================================================== main
def floats(s):
    return [float(x) for x in s.split(",") if x.strip()]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--traces", type=Path, default=Path("data/traces.jsonl"))
    ap.add_argument("--out", type=Path, default=Path("landscape"))
    ap.add_argument("--trace-name")
    ap.add_argument("--query-path")
    ap.add_argument("--answer-path")
    ap.add_argument("--query-span")
    ap.add_argument("--query-span-field", default="output", choices=["input", "output"])
    ap.add_argument("--embedder", default="st:BAAI/bge-small-en-v1.5")
    ap.add_argument("--threshold", type=float, default=0.90,
                    help="similarity at which two queries count as 'the same intent'")
    ap.add_argument("--thresholds", type=floats, default=floats("0.80,0.85,0.88,0.90,0.92,0.95"))
    ap.add_argument("--n-categories", type=int, help="fix number of categories (default: auto)")
    ap.add_argument("--name-with", help="openai:<model> or azure:<deployment> to name categories")
    ap.add_argument("--scope-key", help="metadata key for tenant/org (e.g. tenant_id) to measure cross-tenant overlap")
    ap.add_argument("--k", type=int, default=100)
    ap.add_argument("--top-clusters", type=int, default=300, help="clusters checked for answer stability")
    ap.add_argument("--pairs-per-cluster", type=int, default=5)
    ap.add_argument("--answer-chars", type=int, default=2000)
    ap.add_argument("--skip-answer-sim", action="store_true")
    ap.add_argument("--map-points", type=int, default=2500)
    args = ap.parse_args()
    if args.threshold not in args.thresholds:
        args.thresholds = sorted(args.thresholds + [args.threshold])
    args.out.mkdir(parents=True, exist_ok=True)
    out = args.out

    la = SimpleNamespace(traces=args.traces, trace_name=args.trace_name, query_span=args.query_span,
                         query_span_field=args.query_span_field, query_path=args.query_path,
                         answer_path=args.answer_path, cache_after_spans=set())
    df_all = load(la)
    n_all = len(df_all)
    fu_pct = df_all["followup"].mean() * 100
    multi_pct = (df_all["turn_idx"] > 0).mean() * 100
    df = df_all[~df_all["followup"]].reset_index(drop=True)   # standalone queries only
    print(f"{n_all} queries, {len(df)} standalone (follow-ups excluded)")

    # ---- embeddings on unique queries
    u = build_unique(df)
    cache = EmbeddingCache(out / "embeddings_cache.npz") if args.embedder != "tfidf" else None
    Eu = embed(u["text"].tolist(), args.embedder, cache)
    w = u["count"].to_numpy().astype(float)
    print(f"{len(u)} unique queries; building similarity graph ...")
    nbr_idx, nbr_sim = topk_all(Eu, k=args.k)

    # ---- 1. redundancy
    red = redundancy_curve(df, u, nbr_idx, nbr_sim, args.thresholds)

    # ---- 2. clustering at each threshold (sensitivity) and at the main one
    sens_rows, sens_cov = [], {}
    for t in args.thresholds:
        lab = cluster_centred(nbr_idx, nbr_sim, w, t, Eu)
        sizes = np.bincount(lab, weights=w)
        cv = coverage(sizes)
        sens_rows.append({"threshold": t, "redundancy_pct": red[t], **cv})
        sens_cov[t] = sizes
        if t == args.threshold:
            ulab = lab
    keep = sorted({args.thresholds[0], args.threshold, args.thresholds[-1],
                   args.thresholds[len(args.thresholds) // 2]})[:4]
    sens_cov = {t: sens_cov[t] for t in keep}
    sens = pd.DataFrame(sens_rows)
    sens.to_csv(out / "threshold_sensitivity.csv", index=False)

    df["cluster"] = ulab[df["uid"].to_numpy()]
    df = df.sort_values("ts_ms", kind="stable").reset_index(drop=True)
    df["repeat"] = df.groupby("cluster").cumcount() > 0
    df["repeat_same_user"] = df.groupby(["cluster", df["user_id"].fillna("__anon__")]).cumcount() > 0
    if args.scope_key:
        df["tenant"] = df["meta"].map(lambda m: str(m.get(args.scope_key)) if isinstance(m, dict) else "None")
        df["repeat_same_tenant"] = df.groupby(["cluster", "tenant"]).cumcount() > 0

    # ---- 3. categories
    ucat, _ = categorise(Eu, u, args)
    df["category"] = ucat[df["uid"].to_numpy()]
    terms = ctfidf_terms(u, ucat)
    ncat = int(ucat.max() + 1)
    examples = []
    for c in range(ncat):
        sub = u[ucat == c].sort_values("count", ascending=False)
        examples.append(sub["text"].head(15).tolist())
    names = terms
    if args.name_with:
        try:
            names = llm_names(examples, terms, args.name_with)
        except Exception as e:
            print(f"LLM naming failed ({e}); using key terms")

    # ---- 6. answer stability per cluster
    csize = df["cluster"].value_counts()
    top = csize[csize >= 2].index[:args.top_clusters].tolist()
    per_cluster_stab, ans_bar, ans_base = answer_stability(df, top, args, cache)

    # ---- cluster table
    g = df.groupby("cluster")
    cl = pd.DataFrame({
        "queries": g.size(),
        "users": g["user_id"].nunique(),
        "phrasings": g["norm"].nunique(),
        "active_days": g["ts"].agg(lambda s: s.dt.date.nunique()),
        "first_seen": g["ts"].min().dt.date, "last_seen": g["ts"].max().dt.date,
        "mean_latency_s": g["latency_ms"].mean() / 1000,
        "wait_hours": g["latency_ms"].sum() / 3.6e6,
        "time_sensitive_pct": g["time_sensitive"].mean() * 100,
        "personal_pct": g["personal"].mean() * 100,
        "category": g["category"].agg(lambda s: s.mode().iloc[0]),
    })
    rep_text = u.assign(cluster=ulab).sort_values("count", ascending=False).groupby("cluster")
    cl["representative"] = rep_text["text"].first()
    cl["other_phrasings"] = rep_text["text"].agg(lambda s: " | ".join(s.iloc[1:4]))
    cl["answer_stability"] = pd.Series(per_cluster_stab)
    cl["category_name"] = cl["category"].map(lambda c: names[c])
    cl = cl.sort_values("queries", ascending=False)
    cl.to_csv(out / "intents.csv", index_label="cluster")

    # ---- category table
    rows = []
    for c in range(ncat):
        d = df[df["category"] == c]
        cc = cl[cl["category"] == c]
        stab = cc["answer_stability"].dropna()
        stab_w = cc.loc[stab.index, "queries"]
        rows.append({
            "category": c, "label": names[c][:45], "key_terms": terms[c],
            "traffic_pct": len(d) / len(df) * 100, "queries": len(d),
            "intents": d["cluster"].nunique(),
            "redundancy_pct": d["repeat"].mean() * 100,
            "top10_intents_cov_pct": cc["queries"].head(10).sum() / max(len(d), 1) * 100,
            "cross_user_pct": (d["repeat"] & ~d["repeat_same_user"]).sum() / max(d["repeat"].sum(), 1) * 100,
            "answer_stability": float(np.average(stab, weights=stab_w)) if len(stab) else np.nan,
            "answer_stable_pct": float(stab_w[stab >= ans_bar].sum() / stab_w.sum() * 100)
            if len(stab) and ans_bar else np.nan,
            "time_sensitive_pct": d["time_sensitive"].mean() * 100,
            "personal_pct": d["personal"].mean() * 100,
            "p50_latency_s": d["latency_ms"].median() / 1000,
            "wait_hours": d["latency_ms"].sum() / 3.6e6,
            "examples": " | ".join(examples[c][:4]),
        })
    cats = pd.DataFrame(rows)
    cats["verdict"] = cats.apply(lambda r: category_verdict(r, args), axis=1)
    cats.to_csv(out / "categories.csv", index=False)

    # ---- 5. temporal
    span_days = (df["ts"].max() - df["ts"].min()).days
    freq = "W" if span_days >= 21 else "D"
    df["period"] = df["ts"].dt.tz_convert(None).dt.to_period(freq)
    first_period = df.groupby("cluster")["period"].transform("min")
    nov = df.assign(new=df["period"] == first_period).groupby("period").agg(
        n=("new", "size"), new_intent_pct=("new", "mean"), redundant_pct=("repeat", "mean"))
    nov[["new_intent_pct", "redundant_pct"]] *= 100
    period_tab = pd.crosstab(df["category"].map(lambda c: names[c][:35]), df["period"], normalize="columns") * 100
    period_tab = period_tab.loc[[names[c][:35] for c in range(ncat) if names[c][:35] in period_tab.index]]
    drift = float(period_tab.std(axis=1).mean()) if period_tab.shape[1] >= 2 else np.nan
    top20 = cl.head(20)
    n_periods = df["period"].nunique()

    # ---- 7. value
    val = cl[cl["queries"] >= 2].sort_values("wait_hours", ascending=False)
    repeat_wait_h = df.loc[df["repeat"], "latency_ms"].sum() / 3.6e6

    # ---- annotated rows
    df.assign(category_name=df["category"].map(lambda c: names[c]))[
        ["trace_id", "ts", "user_id", "session_id", "query", "category", "category_name", "cluster",
         "repeat", "repeat_same_user", "time_sensitive", "personal", "latency_ms"]
    ].to_csv(out / "queries_annotated.csv", index=False)

    # ---- 8. scorecard
    t0 = args.threshold
    cov = sens.set_index("threshold").loc[t0]
    repeats = df["repeat"].sum()
    cross_user = (df["repeat"] & ~df["repeat_same_user"]).sum() / max(repeats, 1) * 100
    stab_all = cl["answer_stability"].dropna()
    stab_cov = float(cl.loc[stab_all.index, "queries"][stab_all >= (ans_bar or 0.85)].sum()
                     / max(cl.loc[stab_all.index, "queries"].sum(), 1) * 100) if len(stab_all) else np.nan
    last_nov = float(nov["new_intent_pct"].iloc[-1]) if n_periods >= 2 else np.nan
    recurring = float((top20["active_days"] >= max(2, span_days * 0.3)).mean() * 100) if span_days >= 2 else np.nan
    score = [
        ("Semantic redundancy", f"{red[t0]:.1f}% of standalone queries repeat an earlier intent (t={t0:.2f})",
         rag(red[t0], 25, 10), "The ceiling on what any semantic layer can serve. <10%: stop here."),
        ("Lift over exact match", f"+{red[t0] - red['exact']:.1f} pts (exact match alone: {red['exact']:.1f}%)",
         "I", "If the lift is small, a plain key-value cache on normalised text does the job; no embeddings needed."),
        ("Head concentration", f"top 100 intents = {cov['top100_cov_pct']:.1f}% of traffic; "
         f"{int(cov['clusters_for_50pct'])} intents cover 50%",
         rag(cov["top100_cov_pct"], 40, 20), "A concentrated head means a curated FAQ layer captures most of the value safely."),
        ("Long tail", f"{cov['singleton_traffic_pct']:.1f}% of traffic is one-off questions",
         rag(cov["singleton_traffic_pct"], 50, 75, higher_is_better=False), "Unreachable by any cache."),
        ("Cross-user repeats", f"{cross_user:.1f}% of repeats come from a different user",
         rag(cross_user, 60, 30), "High: a shared/global layer works. Low: only per-user caching, and per-user hit rates are tiny."),
        *([("Cross-tenant repeats",
            f"{(df['repeat'] & ~df['repeat_same_tenant']).sum() / max(repeats, 1) * 100:.1f}% of repeats "
            f"come from a different {args.scope_key}",
            rag((df['repeat'] & ~df['repeat_same_tenant']).sum() / max(repeats, 1) * 100, 60, 30),
            "If answers depend on the tenant's entitlements, only same-tenant repeats are safely reusable.")]
          if args.scope_key else []),
        ("Answer stability", f"{stab_cov:.1f}% of repeat traffic sits in intents whose answers already agree"
         + (f" (bar {ans_bar:.2f}, identical-question median {ans_base:.2f})" if ans_bar and ans_base else ""),
         rag(stab_cov, 70, 40), "If equivalent questions get different answers today, a cache freezes one of them."),
        ("Context dependence", f"{fu_pct:.1f}% of all queries are follow-ups ({multi_pct:.1f}% not first turn)",
         rag(fu_pct, 15, 35, higher_is_better=False), "Follow-ups need a query-rewrite step before any semantic lookup."),
        ("Time sensitivity", f"{df['time_sensitive'].mean() * 100:.1f}% use time-bound wording",
         rag(df["time_sensitive"].mean() * 100, 10, 30, higher_is_better=False), "Needs short TTLs / invalidation on content refresh."),
        ("Personalisation", f"{df['personal'].mean() * 100:.1f}% use personal wording (my/our/us)",
         rag(df["personal"].mean() * 100, 10, 30, higher_is_better=False), "Risk of serving one user's context to another."),
        ("Recurrence over time", (f"{recurring:.0f}% of the top-20 intents were active on ≥30% of days; "
                                  f"new-intent share last period {last_nov:.0f}%") if recurring == recurring else "window too short",
         rag(recurring, 60, 30), "Intents that keep coming back keep a cache warm; one-off spikes don't."),
        ("Category drift", f"mean std-dev of category share across periods: {drift:.1f} pts" if drift == drift else "n/a",
         rag(drift, 3, 7, higher_is_better=False), "A stable mix means today's analysis holds next month."),
        ("Waiting time in repeats", f"{repeat_wait_h:.1f} user-hours spent waiting on repeat intents in the window",
         "I", "The upper bound on latency a perfect semantic layer could remove."),
    ]
    reds = [s for s in score if s[2] == "R"]
    gate_fail = any(s[0] in ("Semantic redundancy", "Answer stability", "Cross-user repeats") and s[2] == "R"
                    for s in score)
    if gate_fail:
        overall = ("**No-go for a general semantic cache.** At least one gating factor (redundancy, "
                   "answer stability or cross-user overlap) is red. If some categories below are "
                   "marked 'Cache', a narrow FAQ layer for those only is the most you should build.")
    elif len(reds) <= 1 and red[t0] >= 25:
        overall = ("**Go.** The traffic is repetitive, shared across users and answered consistently. "
                   "A semantic layer is justified; scope it per category using the table below and "
                   "validate the threshold with analyze.py + manual labels.")
    else:
        overall = ("**Conditional.** There is a real repeatable head, but enough amber/red factors that "
                   "a blanket cache is risky. Start with the categories marked 'Cache' below, a strict "
                   "threshold and a query-rewrite step for follow-ups.")

    plots(df, u, red, sens_cov, cats, period_tab, nov, val, Eu, ucat, names, args, out)

    # ---- report
    L = ["# Query landscape: is a semantic layer worth it?\n",
         f"{n_all:,} queries ({len(df):,} standalone after removing {n_all - len(df):,} follow-ups), "
         f"{len(u):,} unique phrasings, {df['user_id'].nunique():,} users, "
         f"{df['ts'].min():%Y-%m-%d} → {df['ts'].max():%Y-%m-%d}. Embedder `{args.embedder}`, "
         f"intent threshold **{t0:.2f}**.\n",
         "## Verdict\n", overall + "\n",
         "| | Factor | Measured | Why it matters |", "|---|---|---|---|"]
    for name, meas, r, why in score:
        L.append(f"| {RAG[r]} | {name} | {meas} | {why} |")
    L.append("")
    L += ["## 1. Redundancy\n", "![](redundancy_curve.png)\n",
          md_table(sens[["threshold", "redundancy_pct", "clusters", "top10_cov_pct", "top100_cov_pct",
                         "clusters_for_50pct", "singleton_traffic_pct"]]) + "\n",
          "_Pick the threshold with analyze.py + manual labels; the curve shows how sensitive the opportunity is to it._\n",
          "## 2. Concentration\n", "![](concentration.png)\n",
          "## 3. Categories\n", "![](categories.png)\n"]
    show = cats[["label", "traffic_pct", "intents", "redundancy_pct", "top10_intents_cov_pct", "cross_user_pct",
                 "answer_stable_pct", "time_sensitive_pct", "personal_pct", "p50_latency_s", "verdict"]].copy()
    show["label"] = show["label"].str.replace("|", "/", regex=False)
    L.append(md_table(show) + "\n")
    L.append("Examples per category:\n")
    for _, r in cats.iterrows():
        L.append(f"- **{r['label']}**: " + r["examples"].replace("|", "·")[:300])
    L += ["", "![](query_map.png)\n", "## 4. Over time\n"]
    if (out / "category_drift.png").exists():
        L.append("![](category_drift.png)\n")
    if (out / "novelty.png").exists():
        L.append("![](novelty.png)\n")
        L.append("_The first period is ~100% 'new' by construction (nothing seen yet); judge the trend after it._\n")
    L += ["## 5. Top intents\n", "![](value_by_intent.png)\n"]
    t = cl.head(20)[["representative", "queries", "users", "phrasings", "active_days", "mean_latency_s",
                     "answer_stability", "category_name"]].copy()
    for c_ in ("representative", "category_name"):
        t[c_] = t[c_].astype(str).str[:70].str.replace("|", "/", regex=False)
    t["answer_stability"] = t["answer_stability"].astype(float)
    L.append(md_table(t, ".2f") + "\n")
    L += ["Full lists: `intents.csv`, `categories.csv`, `queries_annotated.csv`, `threshold_sensitivity.csv`.\n",
          "## Notes\n",
          "- Intents = centred paraphrase clusters: every member is ≥ threshold to its centre, so no chaining.",
          "- Categories = k-means on query embeddings, weighted by frequency. k is picked by silhouette "
          "unless --n-categories is set. Labels come from c-TF-IDF terms, or from an LLM with --name-with.",
          "- Answer stability compares answers to *different* queries in the same intent against the spread "
          "of answers to the *identical* question, which is how much the bot naturally varies.",
          "- Follow-ups are excluded from everything except the context-dependence line: they aren't valid "
          "cache keys without a rewrite step (see `--query-span` to analyse rewritten queries instead).",
          "- Use your production embedding model; tfidf is for smoke tests only."]
    (out / "landscape.md").write_text("\n".join(L))
    print(f"\nReport: {out / 'landscape.md'}\n{overall.replace('**', '')}")


if __name__ == "__main__":
    main()
