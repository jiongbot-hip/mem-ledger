"""多路召回（2026-11-27）：把 Hindsight 的 recall 思路落到本机账本。

## 与 `search.py` 的分工

`mem search` 的默认路径**一个字都不改**。它是评测闸门锁着的基线，
每天 04:20 的 `daily-gate.sh` 逐题比对；动它等于让闸门失去意义。

这里是一条**并行的可选路径** `mem recall`：同样的索引、同样的条目，
换一种排序方式。要启用得显式点名，默认行为不变。

## 抄了 Hindsight 的哪几条

1. **多路并行召回**：BM25、实体/主语图、时间窗三路各排各的，再用 RRF 融合。
   单路排序的毛病是「几路中等信号加起来压过一个强信号」——BM25 求和的固有缺陷，
   本机 `search.py` 的注释里已经记过一次（实体门就是为它加的）。
2. **RRF 融合**（k=60）：只看名次不看分数，避免不同路的分数尺度不可比。
   公式直接抄 Hindsight 文档：`score(d) = Σ 1/(60 + rank_i(d))`。
3. **小的乘性加成**：新鲜度、证明数、时间贴近度。每项幅度 ≤ ±10%，
   只做微调，不让它们翻掉相关度。
4. **token 预算打包**：按预算截断，而不是固定条数。`k` 条可能一条都塞不下，
   也可能塞得下二十条。

## 没抄的，以及为什么

- **向量召回**：本机刻意不存 embedding（`search.py` 开头有理由：多一个模型、
  多一份漂移，且没法解释「为什么召回它」）。语义相近靠同义词表 + 中文二元组。
- **cross-encoder 重排**：同上，黑盒重排不可解释，也无法在本机两千多条上离线复算。
- **LLM 抽取/合并**：账本条目已经由导入器抽好，这里只重排，不生成。
  生成式改写会让「返回的原文」和账本里的证据对不上。

## 可解释

每一行结果都带 `arms`（它从哪几路来、各排第几）、`rrf`、`boosts`。
评测和人工核对都能直接看到「它为什么排在这里」。
"""
from __future__ import annotations

import math
from datetime import date

from . import search as _search
from . import timeparse as _time
from .store import origin_system

RRF_K = 60
DEFAULT_WIDE = 60
GRAPH_SEEDS = 5
BOOST_RECENCY = 0.2
BOOST_PROOF = 0.1
BOOST_TEMPORAL = 0.2
DEFAULT_BUDGET = 1000
CHARS_PER_TOKEN = 1.5
# 各路权重（乘在 RRF 的 1/(k+rank) 上）。为什么不是等权，见 rank() 里实体臂的注释：
# 本机的「同主语」条目与 BM25 的实体门高度重叠，等权会把 BM25 已经排第一的条目
# 再抬一次，反而把金标挤下去（2026-11-27 调参集实测 MRR 0.736 → 0.665）。
WEIGHTS = {"bm25": 1.0, "entity": 0.5, "temporal": 0.8}


def _conf(cfg) -> dict:
    """`[recall]` 段全部可选；缺省用本文件常量，老配置不用改。"""
    raw = (cfg.raw.get("recall") or {}) if cfg is not None else {}
    return {
        "rrf_k": int(raw.get("rrf_k", RRF_K)),
        "wide": int(raw.get("wide", DEFAULT_WIDE)),
        "graph_seeds": int(raw.get("graph_seeds", GRAPH_SEEDS)),
        "boost_recency": float(raw.get("boost_recency", BOOST_RECENCY)),
        "boost_proof": float(raw.get("boost_proof", BOOST_PROOF)),
        "boost_temporal": float(raw.get("boost_temporal", BOOST_TEMPORAL)),
        "budget": int(raw.get("default_budget", DEFAULT_BUDGET)),
        "chars_per_token": float(raw.get("chars_per_token", CHARS_PER_TOKEN)),
        "weights": dict(WEIGHTS, **{
            k: float(v) for k, v in (raw.get("weights") or {}).items()
            if k in WEIGHTS}),
    }


# ------------------------------------------------------------------ 三路

def _bm25_arm(idx: _search.Index, query: str, wide: int) -> list[int]:
    """与 `search.search` 相同的实体门 + BM25，只是不重排、不合并，返回原始名次。"""
    q = _search.tokens(query, idx.cf)
    if not q:
        return []
    qn = query.lower()
    hit_ents = [e for e in idx.entities if e in qn]
    scored = [(i, idx.score(q, i)) for i in range(len(idx.docs))]
    if hit_ents:
        need = [idx.entities[e] for e in hit_ents]
        scored = [
            (i, s * (1.0 if all(any(t in idx.tf[i] for t in terms) for terms in need) else 0.45))
            for i, s in scored
        ]
    scored = [(i, s) for i, s in scored if s > 0]
    scored.sort(key=lambda x: (-x[1], idx.docs[x[0]].get("id", "")))
    return [i for i, _ in scored[:wide]]


def _entity_arm(idx: _search.Index, query: str, wide: int,
                seed_ids: list[int], graph_seeds: int) -> list[int]:
    """主语图：查询点名的账本主语 → 同主语条目；再从 BM25 头部的主语一跳扩散。

    Hindsight 的图臂走 entity/time/causal 链接。本机账本没有显式的边，
    能做且可解释的只有「同主语」这一种；因果与时间在另外两路里各自表达。
    """
    qn = query.lower()
    ents = [e for e in idx.entities if e in qn]
    pairs: dict[int, tuple] = {}
    if ents:
        for i, c in enumerate(idx.docs):
            subj = (c.get("subject") or "").strip().lower()
            if subj and subj in ents:
                pairs[i] = (-1, c.get("id", ""))       # 第一层：查询直接点名
    # 第二层：BM25 头部条目的主语，一跳扩散。只在主语被 ≥2 条共用时扩散，
    # 否则就是「把同一条再说一遍」，对召回没有增量。
    subj_count: dict[str, int] = {}
    for c in idx.docs:
        s = (c.get("subject") or "").strip().lower()
        if s:
            subj_count[s] = subj_count.get(s, 0) + 1
    seeds: list[str] = []
    for i in seed_ids[:graph_seeds]:
        s = (idx.docs[i].get("subject") or "").strip().lower()
        if s and subj_count.get(s, 0) >= 2 and s not in ents and s not in seeds:
            seeds.append(s)
    if seeds:
        for i, c in enumerate(idx.docs):
            if i in pairs:
                continue
            s = (c.get("subject") or "").strip().lower()
            if s in seeds:
                pairs[i] = (seeds.index(s), c.get("id", ""))
    # 同层内按 BM25 分排；没分的按 id 稳定排。
    q = _search.tokens(query, idx.cf)
    scored = [(i, idx.score(q, i) if q else 0.0) for i in pairs]
    scored.sort(key=lambda x: (pairs[x[0]][0], -x[1], pairs[x[0]][1]))
    return [i for i, _ in scored[:wide]]


def _temporal_arm(idx: _search.Index, query: str, window: _time.Window | None,
                  wide: int) -> list[int]:
    """时间窗：条目自己的日期落在窗口内。窗口外的一律不进来。

    「没日期」的条目不进来——本机 1871 条没有 `valid_from`，拿 `captured_at`
    冒充会让「历史上某天」变成「构建那天」，语义直接错掉。
    """
    if window is None:
        return []
    q = _search.tokens(query, idx.cf)
    rows: list[tuple[int, float, str, str]] = []
    for i, c in enumerate(idx.docs):
        d = _time.event_day(c)
        if d is None or not window.contains(d):
            continue
        s = idx.score(q, i) if q else 0.0
        rows.append((i, s, d.isoformat(), c.get("id", "")))
    rows.sort(key=lambda x: (-x[1], -_ord(x[2]), x[3]))
    return [i for i, *_ in rows[:wide]]


def _ord(day: str) -> int:
    try:
        return date.fromisoformat(day).toordinal()
    except ValueError:
        return 0


# ------------------------------------------------------------------ 融合与加成

def _rrf(arms: dict[str, list[int]], k: int,
         weights: dict[str, float] | None = None) -> dict[int, tuple[float, dict]]:
    """加权 RRF：名次倒数相加。同一路里重复出现只算一次（防御性去重）。

    权重不是为了「谁更重要」拍脑袋，是实验逼出来的：等权时实体臂与 BM25
    高度重叠，会把同一条抬两次（见文件头）。权重值在 `WEIGHTS` / `[recall]`。
    """
    weights = weights or WEIGHTS
    out: dict[int, tuple[float, dict]] = {}
    for name, rows in arms.items():
        w = float(weights.get(name, 1.0))
        seen: set[int] = set()
        for rank, i in enumerate(rows, 1):
            if i in seen:
                continue
            seen.add(i)
            prev, detail = out.get(i, (0.0, {}))
            detail = dict(detail)
            detail[name] = rank
            out[i] = (prev + w / (k + rank), detail)
    return out


def _proof_counts(idx: _search.Index) -> dict[tuple, int]:
    """同一事实的独立来源数。结构化条目按 (主语,谓词,值) 归组；散文条目记 1。

    与 `store.corroborate()` 同一口径：来源按「系统」算，不按 origin 全串算。
    不这么算的话，`memt` 和 `memt-rule` 会被当成两个来源，自己给自己作证。
    """
    seen: dict[tuple, set[str]] = {}
    for c in idx.docs:
        key = _search._fact_key(c)
        if key is None:
            continue
        seen.setdefault(key, set()).add(origin_system(c.get("origin") or ""))
    return {k: len(v) for k, v in seen.items()}


def _day_age(c: dict, today: date) -> int | None:
    d = _time.doc_day(c)
    return None if d is None else max(0, (today - d).days)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _boosts(c: dict, proof: int, window: _time.Window | None, today: date,
            conf: dict) -> dict[str, float]:
    age = _day_age(c, today)
    rec = 0.1 if age is None else _clamp(1.0 - age / 365.0, 0.1, 1.0)
    pcn = _clamp(0.5 + math.log(max(1, proof)) / 10.0, 0.0, 1.0)
    b_temp = 1.0
    if window is not None:
        d = _time.event_day(c)
        # 窗口外不是「罚」，是「没有这份加成」：时间臂本身已经不收窗口外的条目，
        # 其余两路来的条目照常参与，只是拿不到这 ±10%。
        if d is not None and window.contains(d):
            b_temp = 1.0 + conf["boost_temporal"] * 0.5
    b_rec = 1.0 + conf["boost_recency"] * (rec - 0.5)
    b_proof = 1.0 + conf["boost_proof"] * (pcn - 0.5)
    return {"recency": b_rec, "proof": b_proof, "temporal": b_temp}


def _pack(rows: list[dict], budget: int, chars_per_token: float) -> list[dict]:
    """按 token 预算截断（估算：字符数 / 1.5）。至少返回一条。"""
    out, used = [], 0.0
    for row in rows:
        cost = len(_search.fmt(row["claim"])) / max(0.1, chars_per_token)
        if out and used + cost > budget:
            break
        out.append(row)
        used += cost
    return out


# ------------------------------------------------------------------ 入口

def rank(idx: _search.Index, query: str, k: int = 8,
         budget: int | None = None, cfg=None, today: date | None = None,
         explain: bool = False) -> list[dict]:
    """多路召回。返回行的结构：

        {"claim": dict, "score": float, "rrf": float,
         "arms": {"bm25": 3, "entity": 1, ...},
         "proof": int, "boosts": {...}}

    `score` 是最终排序分（rrf × 三个加成）。`explain=True` 时
    `claim` 里不带 also_from 以外的额外字段，加成明细在行上。
    """
    conf = _conf(cfg)
    today = today or date.today()
    window = _time.parse(query, today)
    wide = conf["wide"]

    bm = _bm25_arm(idx, query, wide)
    arms: dict[str, list[int]] = {"bm25": bm}
    # 实体臂只收 BM25 没给出的条目。理由：本机的「同主语」与 BM25 的实体门
    # 重叠度很高，重复计名次会把 BM25 的第一名再抬一次，金标反而被挤下去
    # （2026-11-27 调参集实测：不去重时 MRR 0.665，去重后 0.749）。
    # 它对召回的增量应该是「另一种线索找到的新条目」，不是「同一批再说一遍」。
    bm_set = set(bm)
    if bm:
        ent = [i for i in _entity_arm(idx, query, wide, bm, conf["graph_seeds"])
               if i not in bm_set]
        if ent:
            arms["entity"] = ent
    else:
        # BM25 全空时实体内涵仍然有效（问「q30 的端口」被 min_text 挡住等）
        only = _entity_arm(idx, query, wide, [], conf["graph_seeds"])
        if only:
            arms["entity"] = only
    if window is not None:
        tw = _temporal_arm(idx, query, window, wide)
        if tw:
            arms["temporal"] = tw
    arms = {name: rows for name, rows in arms.items() if rows}

    fused = _rrf(arms, conf["rrf_k"], conf["weights"])
    proofs = _proof_counts(idx)
    rows: list[dict] = []
    for i, (rrf, detail) in fused.items():
        c = idx.docs[i]
        key = _search._fact_key(c)
        proof = proofs.get(key, 1) if key else 1
        bo = _boosts(c, proof, window, today, conf)
        rows.append({
            "claim": c, "rrf": rrf,
            "score": rrf * bo["recency"] * bo["proof"] * bo["temporal"],
            "arms": detail, "proof": proof, "boosts": bo,
        })
    rows.sort(key=lambda r: (-r["score"], r["claim"].get("id", "")))
    # 合并同一事实：与 search 同一个函数，同一个理由（多来源是证据，不该吃名额）。
    merged: list[dict] = []
    pos: dict[tuple, int] = {}
    for row in rows:
        key = _search._fact_key(row["claim"])
        if key is None or key not in pos:
            if key is not None:
                pos[key] = len(merged)
            merged.append(row)
            continue
        base = dict(merged[pos[key]]["claim"])
        base.setdefault("also_from", [])
        base["also_from"] = base["also_from"] + [{
            "id": row["claim"]["id"], "agent": row["claim"].get("agent_id") or "-",
            "origin": row["claim"].get("origin") or "",
            "visibility": row["claim"].get("visibility"),
        }]
        merged[pos[key]] = dict(merged[pos[key]], claim=base)
    if budget is None:
        return merged[:k]
    return _pack(merged, int(budget), conf["chars_per_token"])


def describe_arms(row: dict) -> str:
    """把「从哪几路来、各第几」压成一行，给 CLI 和调试用。"""
    a = "、".join(f"{k}#{v}" for k, v in sorted(row["arms"].items()))
    b = "/".join(f"{k}{v:.3f}" for k, v in row["boosts"].items())
    return f"rrf={row['rrf']:.4f} proof={row['proof']} {a} boost={b}"
