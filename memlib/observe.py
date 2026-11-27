"""观察档案（2026-11-27）：按主语把账本条目收成「一个人/一个东西现在是什么样」。

## 对应 Hindsight 的哪一层

Hindsight 的 observations 是后台合并出来的、带证据的信念；mental model 是
预先写好答案的常驻页。本文件是这两者的**确定性版本**：

- `dossier(subject)` ≈ 一条观察：当前值、几个来源在证、有没有冲突、历史怎么变过。
- `page(subject)` ≈ 一页 mental model：同一份数据渲染成 Markdown，读的时候
  不用再检索一遍。

## 为什么不用 LLM 合并

账本里的证据是原话与实测记录。让模型「总结归纳」会把原文改写成看起来更顺、
但没法逐字核对的话——`research` 团队那次编造引文就是这么来的（见
`memory/research-team-memory-poisoning`）。这里只做**分组、计数、排序、渲染**，
每一条都挂着 claim id，能点回原文。

## 只读

不写账本、不写 overrides、不改状态。要改状态仍走 `mem verify/reject/...`，
那里要求写清「凭什么」。
"""
from __future__ import annotations

from . import scope as _scope
from .schema import ACTIVE, EVIDENCE_RANK, norm as _norm
from .store import origin_system
from .text import norm_value


def _day(c: dict) -> str:
    return str(c.get("valid_from") or c.get("captured_at") or "")[:10]


def _best(group: list[dict]) -> dict:
    """一组同值条目里挑代表：证据等级高 → 日期新 → id 稳定。

    与 `store.conflicts()` 的排序同一口径，不另立一套。
    """
    return sorted(group, key=lambda c: (
        EVIDENCE_RANK.get(c.get("evidence"), 0), _day(c), c.get("id", "")),
        reverse=True)[0]


def _value_groups(group: list[dict]) -> list[dict]:
    """同谓词下按归一值分组。每组给出去重后的来源系统数（证明数）。"""
    by_val: dict[str, list[dict]] = {}
    for c in group:
        pred = c.get("predicate") or ""
        by_val.setdefault(norm_value(pred, c.get("value") or ""), []).append(c)
    out = []
    for val, members in by_val.items():
        rep = _best(members)
        origins = sorted({origin_system(c.get("origin") or "") for c in members})
        out.append({
            "value": rep.get("value") or rep.get("claim") or "",
            "claim_id": rep.get("id", ""),
            "evidence": rep.get("evidence", ""),
            "status": rep.get("status", ""),
            "day": _day(rep),
            "proof": len(origins),
            "origins": origins,
            "members": [{"id": c.get("id"), "origin": c.get("origin"),
                         "evidence": c.get("evidence"), "status": c.get("status"),
                         "day": _day(c)} for c in members],
        })
    # 当前值排序：证明多的在前，其次证据等级、日期。
    out.sort(key=lambda g: (-g["proof"], -EVIDENCE_RANK.get(g["evidence"], 0),
                            g["day"], g["claim_id"]))
    return out


def dossier(claims: list[dict], subject: str, reader: str = _scope.READ_ALL) -> dict | None:
    """一个主语的观察档案。`subject` 按归一化精确匹配，不做模糊——模糊匹配
    会让「模型」把全机几十个模型条目混成一堆，看起来像一条观察，其实是噪声。"""
    key = _norm(subject)
    if not key:
        return None
    rows = [c for c in claims if _norm(c.get("subject") or "") == key
            and _scope.visible(c, reader)]
    if not rows:
        return None
    active = [c for c in rows if c.get("status") in ACTIVE]
    hist = [c for c in rows if c.get("status") not in ACTIVE]

    by_pred: dict[str, list[dict]] = {}
    for c in active:
        if c.get("predicate"):
            by_pred.setdefault(c["predicate"], []).append(c)

    predicates = []
    for pred in sorted(by_pred):
        groups = _value_groups(by_pred[pred])
        predicates.append({
            "predicate": pred,
            "value": groups[0]["value"] if groups else "",
            "claim_id": groups[0]["claim_id"] if groups else "",
            "evidence": groups[0]["evidence"] if groups else "",
            "status": groups[0]["status"] if groups else "",
            "day": groups[0]["day"] if groups else "",
            "proof": max((g["proof"] for g in groups), default=0),
            "variants": groups,
        })

    conflicts = [p for p in predicates if len(p["variants"]) > 1]
    origins = sorted({origin_system(c.get("origin") or "") for c in rows
                      if c.get("origin")})
    days = sorted(d for d in (_day(c) for c in rows) if d)
    return {
        "subject": rows[0].get("subject") or subject,
        "total": len(rows), "active": len(active), "history": len(hist),
        "origins": origins, "first_day": days[0] if days else "",
        "last_day": days[-1] if days else "",
        "predicates": predicates,
        "conflicts": [{"predicate": p["predicate"],
                       "variants": [{"value": v["value"], "claim_id": v["claim_id"],
                                     "proof": v["proof"], "evidence": v["evidence"],
                                     "day": v["day"]} for v in p["variants"]]}
                      for p in conflicts],
        "history_rows": sorted(
            ({"id": c.get("id"), "predicate": c.get("predicate"),
              "value": c.get("value") or c.get("claim"),
              "status": c.get("status"), "superseded_by": c.get("superseded_by") or "",
              "day": _day(c)} for c in hist),
            key=lambda r: (r["day"], r["id"] or "")),
    }


def dossiers(claims: list[dict], top: int = 20, min_active: int = 2,
             reader: str = _scope.READ_ALL) -> list[dict]:
    """按活跃条目数挑主语，给出前 `top` 份档案。"""
    counts: dict[str, tuple[str, int]] = {}
    for c in claims:
        if c.get("status") not in ACTIVE or not c.get("subject"):
            continue
        if not _scope.visible(c, reader):
            continue
        k = _norm(c["subject"])
        disp, n = counts.get(k, (c["subject"], 0))
        counts[k] = (disp, n + 1)
    picked = [(k, disp, n) for k, (disp, n) in counts.items() if n >= min_active]
    picked.sort(key=lambda x: (-x[2], x[1]))
    out = []
    for k, disp, _ in picked[:top]:
        d = dossier(claims, disp, reader)
        if d:
            out.append(d)
    return out


def render(d: dict) -> str:
    """把一份档案渲染成 Markdown。只陈述账本里写了什么，不补常识。"""
    L = [f"# {d['subject']}", ""]
    L.append(f"账本投影，只读生成；共 {d['total']} 条主张，"
             f"活跃 {d['active']} 条，历史 {d['history']} 条。")
    span = " / ".join(x for x in (d.get("first_day"), d.get("last_day")) if x)
    if span:
        L.append(f"日期跨度：{span}（没有 valid_from 的条目按构建日算，"
                 f"末尾带 ? 的日期同此）。")
    L.append(f"来源系统：{'、'.join(d['origins']) or '（无）'}")
    L.append("")
    L.append("## 当前值")
    if not d["predicates"]:
        L.append("（没有带谓词的结构化条目。）")
    for p in d["predicates"]:
        L.append(f"### {p['predicate']}")
        L.append(f"- {p['value']}")
        L.append(f"  - 证据 {p['evidence']}，状态 {p['status']}，"
                 f"日期 {p['day'] or '?'}，{p['proof']} 个来源独立说过")
        L.append(f"  - claim `{p['claim_id']}`")
        if len(p["variants"]) > 1:
            L.append("  - 其他说法：")
            for v in p["variants"][1:]:
                L.append(f"    - {v['value']}（{v['evidence']} / {v['day'] or '?'} / "
                         f"{v['proof']} 源，`{v['claim_id']}`）")
        L.append("")
    if d["conflicts"]:
        L.append("## 冲突")
        L.append("同一谓词有多个活跃值。这里只列出来，不裁决；裁决走 "
                 "`mem verify/reject/supersede`。")
        for c in d["conflicts"]:
            L.append(f"- {c['predicate']}")
            for v in c["variants"]:
                L.append(f"  - {v['value']}（{v['evidence']} / {v['day'] or '?'} / "
                         f"{v['proof']} 源，`{v['claim_id']}`）")
        L.append("")
    if d["history_rows"]:
        L.append("## 历史")
        for r in d["history_rows"]:
            tail = f" → 由 `{r['superseded_by']}` 接替" if r["superseded_by"] else ""
            L.append(f"- {r['day'] or '?'} {r['predicate']}：{r['value']}"
                     f"（{r['status']}，`{r['id']}`）{tail}")
        L.append("")
    L.append("## 说明")
    L.append("- 本页由 `mem page` 从账本现算，不落盘、不改账本；每次读都是最新的。")
    L.append("- 「证明数」按来源系统去重计数，与 `store.corroborate()` 同口径。")
    L.append("- 没有日期的条目显示 `?`，不拿构建日冒充事实日期。")
    return "\n".join(L) + "\n"


def summary_line(d: dict) -> str:
    c = len(d["conflicts"])
    return (f"{d['subject']:<24} 活跃 {d['active']:>4}  历史 {d['history']:>3}  "
            f"谓词 {len(d['predicates']):>3}  冲突 {c:>2}  "
            f"来源 {len(d['origins'])}")
