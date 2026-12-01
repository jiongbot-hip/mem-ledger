#!/usr/bin/env python3
"""记忆系统统一入口。

    mem build   [--report] [--strict]     重建账本（写路径唯一提交者）
    mem search  <问题> [-k 8] [--as AGENT] 检索（影子实现，只读）
    mem recall  <问题> [-k 8] [--budget N]  多路召回：BM25+主语图+时间窗，加权 RRF
    mem observe [主语] [--top N]            观察档案：当前值/证明数/冲突（只读）
    mem observe --llm [--top N] [--dry-run]  试点：本地模型逐字摘录一页派生观察
    mem page    <主语> [--out FILE]         把一份观察渲染成 Markdown 常驻页
    mem eval    --out FILE [--qs 题库] [--mode search|recall]  吐预测供闸门打分
    mem stats                               账本统计
    mem query   <关键词>                     子串查（不是检索，只是翻）
    mem gaps                                三张缺口清单
    mem report  [--out FILE] [--all]        冲突报告
    mem rules   <verify|conflicts|promote|list>
    mem verify  <id> --basis …              记一条裁决（人做）
    mem supersede <old> --by <new> --reason …
    mem reject  <id> --why …                这条主张被判定为错的
    mem stale   <id> --why …                曾经对、现在无法确认
    mem chain   [id] [--strict]             取代链检查 / 查一条链
    mem forgetting                          遗忘台账：被撤下检索的条目与最近裁决（只读）
    mem forget  <id或词> [--wide]           硬删前扫描：这个值在哪些副本里还留着（只读）
    mem review  [--sample N]                抽样复核队列：按风险挑待裁决条目（只读）
    mem propose --claim … [--as AGENT] [--visibility V]
    mem config  [--check]                   看当前配置
    mem guard   [--update]                  脚本快照：查「覆盖式改写」把文件吃掉
    mem api     [--port 18092] [--tokens FILE]  只读 HTTP API（别的 agent 查账本）
    mem self-test                           全部自检

**所有命令都从 `memlib/config.py` 读路径**，没有硬编码。
`--config` 可以指定另一份 config.toml（测试或多实例用）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from memlib import build as _build, config as _config, report as _report  # noqa: E402
from memlib import search as _search, store as _store                      # noqa: E402
from memlib.schema import EVIDENCE_RANK, norm as _norm, norm_date           # noqa: E402
from memlib.scope import MEMORY_ADMIN, valid_agent_id, valid_visibility    # noqa: E402

CFG: _config.Config | None = None


def cfg() -> _config.Config:
    global CFG
    if CFG is None:
        CFG = _config.load(getattr(cfg, "path", None))
    return CFG


# ---------- 命令 ----------

def cmd_build(a) -> int:
    return _build.build(cfg(), with_report=a.report, strict=a.strict)


def cmd_search(a) -> int:
    cf = _search.SearchConf(cfg())
    docs = _search.load_all(cf, not a.no_rules)
    if getattr(a, "as_of", ""):
        day = norm_date(a.as_of)
        if not day:
            print(f"--as-of 认不出：{a.as_of!r}（要 YYYY-MM-DD）", file=sys.stderr)
            return 2
        docs, st = _search.as_of_filter(docs, day)
        print("截至 {0}：保留 {1} 条（尚未成立 {2} / 已失效 {3} / 当时已作废 {4} / "
              "日期不明 {5}）".format(day, st["保留"], st["排除_尚未成立"],
                                    st["排除_已经失效"], st["排除_当时已作废"],
                                    st["日期不明"]), file=sys.stderr)
        if st["日期不明"]:
            print("  其中「日期不明」= 没有 valid_from 也没状态变更时间，"
                  "**没法判断那天成不成立**，按保留处理——别把它当成证据。",
                  file=sys.stderr)
    idx = _search.Index(docs, cf, a.as_agent)
    if idx.dropped_scope:
        print(f"（作用域过滤掉 {idx.dropped_scope} 条，reader={a.as_agent}）", file=sys.stderr)
    res = _search.search(idx, " ".join(a.words), a.k)
    if not res:
        print("（无结果）")
        return 0
    for c, s in res:
        print(f"{s:.3f}  {_search.fmt(c)[:300]}")
    return 0


def cmd_recall(a) -> int:
    """多路召回（BM25 + 主语图 + 时间窗，RRF 融合）。默认检索路径不变。"""
    from memlib import recall as _recall

    cf = _search.SearchConf(cfg())
    docs = _search.load_all(cf, not a.no_rules)
    if getattr(a, "as_of", ""):
        day = norm_date(a.as_of)
        if not day:
            print(f"--as-of 认不出：{a.as_of!r}（要 YYYY-MM-DD）", file=sys.stderr)
            return 2
        docs, st = _search.as_of_filter(docs, day)
        print(f"截至 {day}：保留 {st['保留']} 条（日期不明 {st['日期不明']}）",
              file=sys.stderr)
    idx = _search.Index(docs, cf, a.as_agent)
    query = " ".join(a.words)
    rows = _recall.rank(idx, query, a.k, budget=a.budget, cfg=cfg(),
                        explain=True)
    if not rows:
        print("（无结果）")
        return 0
    from memlib import timeparse as _time
    w = _time.parse(query)
    if w:
        print(f"时间窗：{_time.describe(w)}", file=sys.stderr)
    for r in rows:
        print(f"{r['score']:.4f}  {_recall.describe_arms(r)}")
        print(f"        {_search.fmt(r['claim'])[:300]}")
    return 0


def _cmd_observe_llm(a, claims) -> int:
    """`mem observe --llm`：抽取式派生观察，只写派生目录（2026-11-27 试点）。"""
    from memlib import llmobs as _llmobs
    from memlib import observe as _observe

    out_dir = (Path(a.out).expanduser() if a.out
               else cfg().path_of("memory_root") / "系统/derived/observations")
    if a.subject:
        d = _observe.dossier(claims, " ".join(a.subject), a.as_agent)
        items = [d] if d else []
        if not items:
            print("（没有这个主语，或该 reader 读不到）")
            return 0
    else:
        items = _observe.dossiers(claims, top=a.top or 5, min_active=a.min_active,
                                  reader=a.as_agent)
        if not items:
            print("（没有活跃条目 ≥%d 的主语）" % a.min_active)
            return 0
    ok = 0
    for d in items:
        meta = _llmobs.run_one(d, out_dir, dry_run=a.dry_run, claims=claims)
        tail = f"  -> {meta['path']}" if meta.get("path") else ""
        print(f"{meta['subject']:<24} {meta['status']:<24} 保留 {meta['kept']:>2}"
              f" 丢弃 {meta['dropped_total']:>2}{tail}")
        if a.dry_run and meta.get("preview"):
            print(meta["preview"])
        if meta["status"] == "ok":
            ok += 1
    print(f"共 {len(items)} 个主语，成功 {ok} 个；"
          f"产物目录 {out_dir}" + ("（dry-run，未落盘）" if a.dry_run else ""))
    return 0 if ok else 1


def cmd_observe(a) -> int:
    """按主语列出观察档案（只读）。不传主语则列活跃条目最多的前 N 个。

    `--llm` 是 2026-11-27 的试点：只把档案交给本地模型做抽取式整理（逐字摘录），
    产物写派生目录，不写账本、不进默认检索；模型不可用或摘录对不上原文就不出页。
    """
    from memlib import observe as _observe

    cf = _search.SearchConf(cfg())
    claims = _search.load_claims(cf)
    if a.llm:
        return _cmd_observe_llm(a, claims)
    if a.subject:
        d = _observe.dossier(claims, " ".join(a.subject), a.as_agent)
        if not d:
            print("（没有这个主语，或该 reader 读不到）")
            return 0
        print(_observe.render(d))
        return 0
    rows = _observe.dossiers(claims, top=a.top or 20, min_active=a.min_active,
                             reader=a.as_agent)
    if not rows:
        print("（没有活跃条目 ≥%d 的主语）" % a.min_active)
        return 0
    for d in rows:
        print(_observe.summary_line(d))
    return 0


def cmd_page(a) -> int:
    """一页常驻档案：同一份观察渲染成 Markdown，可落盘给别的 Agent 读。"""
    from memlib import observe as _observe

    cf = _search.SearchConf(cfg())
    d = _observe.dossier(_search.load_claims(cf), " ".join(a.subject), a.as_agent)
    if not d:
        print("（没有这个主语，或该 reader 读不到）", file=sys.stderr)
        return 2
    text = _observe.render(d)
    if a.out:
        out = Path(a.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"写出 {out}（{len(text)} 字节）")
    else:
        print(text)
    return 0


def cmd_eval(a) -> int:
    from memlib import recall as _recall

    cf = _search.SearchConf(cfg())
    docs = _search.load_all(cf, not a.no_rules, not a.no_heldout)
    idx = _search.Index(docs, cf, a.as_agent)
    print(f"索引 {len(idx.docs)} 条，模式 {a.mode}", file=sys.stderr)
    qfile = Path(a.qs) if a.qs else Path(cfg().path_of("evaluation")) / "questions.jsonl"
    out = Path(a.out)
    lines = []
    for line in qfile.read_text().splitlines():
        if not line.strip():
            continue
        q = json.loads(line)
        if a.mode == "recall":
            rows = _recall.rank(idx, q["question"], a.k, cfg=cfg())
            res = [(r["claim"], r["score"]) for r in rows]
        else:
            res = _search.search(idx, q["question"], a.k)
        lines.append(json.dumps({
            "id": q["id"],
            "answers": [{"text": _search.fmt(c), "claim_id": c["id"],
                         # 合并同一事实后的其他成员 id。判分时要一并认作命中：
                         # 合并没丢信息，只是把四条说同一件事的输成一行；
                         # 若只认首个 id，目标恰好是第二个来源时会被判成漏答——
                         # 那是**合并的副作用**，不是检索退步。
                         "also_ids": [x["id"] for x in (c.get("also_from") or [])],
                         "origin": c.get("layer") or "claims",
                         "evidence": c["evidence"]} for c, _ in res],
        }, ensure_ascii=False))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"写出 {len(lines)} 题预测 -> {out}")
    return 0


def cmd_stats(a) -> int:
    claims = _build.read_claims(cfg())
    print(f"账本 {len(claims)} 条")
    print("来源：", dict(Counter(c["origin"].split(":")[0] for c in claims)))
    print("状态：", dict(Counter(c["status"] for c in claims)))
    print("证据：", dict(Counter(c["evidence"] for c in claims)))
    print("作用域：", dict(Counter(c["scope"] for c in claims)))
    print(f"结构化：{sum(1 for c in claims if c['subject'] and c['predicate'])} 条")
    return 0


def cmd_forgetting(a) -> int:
    """遗忘台账：账本里被撤下检索的那部分，最近忘了什么、为什么。

    只读。数字来自 claims 现状 + overrides.jsonl 的裁决历史 + proposals + TTL。
    没有裁决不是错误，可能只是没人复核——所以输出里把「0 条」和
    「最近没有裁决」都写出来，不粉饰。
    """
    from memlib import forget as _forget
    from memlib import ttl as _ttl
    claims = _build.read_claims(cfg())
    overrides = _forget.read_jsonl(cfg().path_of("overrides"))
    proposals = _forget.read_jsonl(cfg().path_of("proposals"))
    due = 0
    tm = cfg().ttl()
    if tm:
        d = _ttl.due(claims, tm, derived_prefixes=cfg().ttl_derived_origins())
        due = len(d.get("已过期") or [])
    s = _forget.forgetting_summary(claims, overrides, proposals, ttl_due=due, days=a.days)
    print(f"遗忘台账（检索层不再返回：{' / '.join(_forget.FORGOTTEN)}）")
    print(f"  账本 {s['total']} 条：" +
          " / ".join(f"{k} {v}" for k, v in s["forgotten"].items()))
    pp = f"待处理提案 {s['pending_proposals']} 条"
    if s.get("pending_records", 0) > s["pending_proposals"]:
        pp += f"（文件里另有 {s['pending_records'] - s['pending_proposals']} 条 pending 已失效）"
    print(f"  最近 {s['recent_days']} 天裁决 {len(s['recent'])} 条；"
          f"{pp}；TTL 到期 {s['ttl_due']} 条")
    if not s["recent"]:
        print("  （最近没有裁决。不是错误：可能这段时间没忘东西，也可能没人复核。）")
    for o in s["recent"][:a.limit]:
        why = (o.get("basis") or o.get("reason") or "").strip().replace("\n", " ")
        tgt = o.get("target") or ""
        by = o.get("by") or ""
        tail = f" -> {by}" if by else ""
        print(f"    {str(o.get('at') or '')[:16]:<16} {str(o.get('action')):<10} "
              f"{tgt}{tail}  {why[:80]}")
    return 0


def cmd_forget(a) -> int:
    """硬删前的全副本扫描。只读，不删任何东西。

    值只显示掩码：查密钥不能把密钥又打回终端。压缩副本与 VPS 副本单独列为
    「未扫」，不假装干净。真删要按计划里的五级口径走，每次单独点头。
    """
    from memlib import forget as _forget
    hits = _forget.scan_copies(cfg(), a.term, wide=a.wide)
    shown = _forget.masked(a.term)
    print(f"副本扫描：{shown}" + ("（--wide，含会话转录）" if a.wide else ""))
    if not hits:
        print("  本机核心副本里没有命中。")
        print("  注意：这只说明 claims/分片/overrides/proposals/报告/memt facts 没有；"
              "压缩备份与 VPS 副本不在默认扫描面，加 --wide 看清单。")
        return 0
    total = 0
    for h in hits:
        if h["hits"] < 0:
            print(f"  [未扫] {h['path']}  {h.get('note','')}")
            continue
        total += h["hits"]
        ids = ("  ids=" + ",".join(h["ids"][:5])) if h.get("ids") else ""
        print(f"  {h['hits']:>4} 处  {h['path']}{ids}"
              + (f"  （{h['note']}）" if h.get("note") else ""))
    print(f"  合计 {total} 处命中。删除前请按五级口径确认：F4 替换值 / F5 物理删除 + 墓碑。")
    return 0


def cmd_review(a) -> int:
    """抽样复核队列：按风险挑待裁决条目，附机器可跑的复核命令。只读。

    按风险不按热度：没人问的东西可能是下个月要用的；但端口/路径写错会让人
    照着做错事，是当下风险。实时派生条目（registry:/systemd:）不进队列，
    它们每次 build 重读，复核靠 build/probe。
    """
    from memlib import forget as _forget
    claims = _build.read_claims(cfg())
    rows = _forget.review_sample(claims, n=a.sample)
    if not rows:
        print("没有待裁决的结构化条目。")
        return 0
    print(f"抽样复核队列（{len(rows)} 条，按风险排序；全部 status=proposed）")
    for i, r in enumerate(rows, 1):
        c = r["claim"]
        print(f"\n{i}. {c['id']}  risk={r['risk']}  {c.get('scope')}  "
              f"{c.get('subject')} | {c.get('predicate')} = {(c.get('value') or '')[:60]}")
        print(f"   主张：{(c.get('claim') or '')[:100]}")
        refs = c.get("source_refs") or []
        src = ""
        for x in refs:
            src = x.get("path") or x.get("session") or x.get("id") or ""
            if src:
                break
        print(f"   出处：{c.get('origin')}" + (f"  {src}" if src else ""))
        if r["cmd"]:
            print(f"   复核：{r['cmd']}")
        print(f"   裁决：mem verify {c['id']} --basis '…'  /  "
              f"mem stale {c['id']} --why '…'  /  mem reject {c['id']} --why '…'")
    return 0


def cmd_shard(a) -> int:
    """把「结案且够老」的条目挪进年度分片。默认 dry-run，`--apply` 还要 `--yes`。

    为什么默认不动手：这是在挪主账本的行。虽然分片仍被检索读到、也能并回去，
    但「一条主张今天还在主文件、明天不见了」必须是人点头的动作，不能是每天 04:20
    顺手做的事。判据：`status` 不在 ACTIVE 里（rejected/superseded/stale），
    且 `captured_at` 早于阈值天数——`proposed` 一条都不动，那是还没裁决的工作量。
    """
    from datetime import timedelta

    from memlib import atomic as _atomic
    from memlib import schema as _schema
    from memlib.store import read_jsonl, shard_files

    ledger = cfg().path_of("ledger")
    claims_path = cfg().path_of("claims")
    rows = read_jsonl(claims_path)
    cutoff = datetime.now() - timedelta(days=a.days)

    def age_ok(c) -> bool:
        ts = str(c.get("captured_at") or c.get("valid_from") or "")[:10]
        try:
            return datetime.fromisoformat(ts) < cutoff
        except Exception:                     # noqa: BLE001
            return False                       # 日期不认识就不动它

    moved = [c for c in rows
             if c.get("status") not in _schema.ACTIVE and age_ok(c)]
    by_year: dict[str, list[dict]] = {}
    for c in moved:
        y = str(c.get("captured_at") or c.get("valid_from") or "")[:4] or "unknown"
        by_year.setdefault(y, []).append(c)

    print(f"主账本 {len(rows)} 条，其中结案且早于 {a.days} 天：{len(moved)} 条"
          f"（阈值 {cutoff:%Y-%m-%d}）")
    for y, cs in sorted(by_year.items()):
        print(f"  {y}: {len(cs)} 条 -> claims-archive-{y}.jsonl"
              f"  状态 {dict(Counter(c['status'] for c in cs))}")
    if not moved:
        print("没有可挪的。现有条目的 capture 时间都还在阈值内——这不是错误。")
        return 0
    print("模式：" + ("APPLY（先写分片，再原子替换主账本）" if a.apply else "dry-run（只打印）"))
    if not a.apply:
        print("\n未动任何文件。确认后加 --apply --yes。")
        return 0
    if not a.yes:
        print("\n--apply 需要 --yes。回滚：把分片并回主账本再 build。")
        return 1

    ids = {c["id"] for c in moved}
    for y, cs in sorted(by_year.items()):
        p = ledger / f"claims-archive-{y}.jsonl"
        # 只追加：重复写同一行由读取端按 id 去重
        _atomic.append_jsonl(p, cs)
        print(f"  写入分片 {p}（{len(cs)} 条）")

    kept = [c for c in rows if c["id"] not in ids]
    _atomic.write_jsonl(claims_path, kept)
    print(f"主账本 {len(rows)} -> {len(kept)} 条（挪走 {len(moved)} 条，"
          f"分片文件 {len(shard_files(ledger))} 个，检索仍能查到）")
    return 0


def cmd_query(a) -> int:
    q = _norm(" ".join(a.words))
    if not q:
        print("给个关键词")
        return 2
    hits = []
    for c in _build.read_claims(cfg()):
        blob = _norm(" ".join([c["subject"], c["predicate"], c["value"], c["claim"], c["scope"]]))
        if q in blob:
            hits.append(c)
    hits.sort(key=lambda c: (c["status"] != "verified", -EVIDENCE_RANK.get(c["evidence"], 0)))
    for c in hits[:30]:
        print(f"[{c['status']}/{c['evidence']}] {c['id']} {c['scope']} :: "
              f"{(c['subject'] + ' · ' + c['predicate']) if c['subject'] else ''} {c['value'][:120]}")
    print(f"\n{len(hits)} 条")
    return 0


def cmd_gaps(a) -> int:
    claims = _build.read_claims(cfg())
    if not claims:
        print("账本为空，先跑 build", file=sys.stderr)
        return 1
    g = _store.gaps(claims)
    out = cfg().path_of("reports") / f"缺口清单-{date.today().isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    L = [f"# 记忆缺口清单（{date.today().isoformat()}）", "",
         "> 由 `mem gaps` 生成。这些清单都是**事实**，不是建议：",
         "> 它们描述账本现在缺什么，怎么补要人判断。", "",
         "> 前三条是**该修**的；最后一条是**已知限制**（导入器无法记录身份），",
         "> 分开列是因为那条的条数远大于真缺口，混在一起会把它们淹掉。", ""]
    for name, rows in g.items():
        L += [f"## {name}：{len(rows)} 条", ""]
        if name == "身份为推导":
            # 2123 条逐条列没有信息量，按来源汇总即可。
            if rows:
                L += ["这些条目来自定时抽取，不是「某个 Agent 在写」，身份只能从 origin 反推。",
                      "分层办法 §7 P0 已明确：硬编一个身份是假的，所以这是设计，不是缺陷。", "",
                      "| 来源 | 条数 |", "|---|---|"]
                for k, v in Counter(x.get("origin", "").split(":")[0]
                                    for x in rows).most_common():
                    L.append(f"| {k} | {v} |")
            L.append("")
            continue
        if not rows:
            L.append("无。")
            L.append("")
            continue
        L += ["| id | 主体 | 值 | 来源 |", "|---|---|---|---|"]
        for c in rows[:a.limit]:
            L.append(f"| `{c['id']}` | {c.get('subject') or '—'} | "
                     f"{(c.get('value') or '')[:60]} | {c.get('origin')} |")
        if len(rows) > a.limit:
            L.append(f"| …… | 另有 {len(rows) - a.limit} 条 | | |")
        L.append("")
    out.write_text("\n".join(L), encoding="utf-8")
    print(f"缺口清单 -> {out}")
    for k, v in g.items():
        print(f"  {k:<8} {len(v):>5} 条")
    return 0


def cmd_ttl(a) -> int:
    """复核周期：哪些主张该重新核实了（分层办法 §5）。

    **默认只报告**：列出已过期 / 将到期 / 日期不明，不自动改状态。
    写操作要人显式打开 `[ttl.meta] auto_mark`——因为 `stale` 意味着
    检索时不再出现，机器不该替人决定撤下哪些内容。
    """
    from memlib import ttl as _ttl
    claims = _build.read_claims(cfg())
    if not claims:
        print("账本为空，先跑 build", file=sys.stderr)
        return 1
    tm = cfg().ttl()
    if not tm:
        print("配置里没有 [ttl] 段，没有谓词参与复核。", file=sys.stderr)
        return 0
    derived = cfg().ttl_derived_origins()
    d = _ttl.due(claims, tm, derived_prefixes=derived)
    print("复核周期检查（谓词类型 → 天数）：")
    for p, n in sorted(tm.items()):
        print(f"  {p:<8} {n:>4} 天")
    print()
    for k, rows in d.items():
        print(f"  {k:<6} {len(rows):>4} 条")
    if d["已过期"]:
        print("\n已过期（最久没核实的在前）：")
        for x in d["已过期"][:a.limit]:
            c = x["claim"]
            print(f"  {c['id']} {x['predicate']} 超期 {x['over']} 天 | "
                  f"{(c.get('value') or '')[:50]}")
            print(f"     复核后：`mem verify {c['id']} --basis …` / "
                  f"`mem stale {c['id']} --why …`")
    if d["将到期"]:
        print("\n快到期（还剩 1/4 周期以内）：")
        for x in d["将到期"][:a.limit]:
            c = x["claim"]
            print(f"  {c['id']} {x['predicate']} 还剩 {x['left']} 天 | "
                  f"{(c.get('value') or '')[:50]}")
    if d["日期不明"]:
        print("\n日期不明（有复核周期但算不出日期，**没法判断**，别当成没问题）：")
        for x in d["日期不明"][:a.limit]:
            c = x["claim"]
            print(f"  {c['id']} {x['predicate']} {c.get('origin')} "
                  f"valid_from={c.get('valid_from')!r}")
    if d["实时派生"]:
        who = {}
        for x in d["实时派生"]:
            who[x["claim"].get("origin", "")] = who.get(x["claim"].get("origin", ""), 0) + 1
        print(f"\n实时派生（{len(d['实时派生'])} 条，TTL 不适用）："
              + "、".join(f"{k} {n}" for k, n in sorted(who.items())))
        print("  这些值每次 build 从配置/命令输出重读，重读就是复核。"
              "它们证明「配置这么写」，不证明「机器实际如此」——后者跑 `mem probe`。")
    if a.mark:
        if not cfg().ttl_auto_mark():
            print("\n[ttl.meta] auto_mark = false，未写任何裁决。"
                  "要自动标 stale 先把配置改成 true。", file=sys.stderr)
            return 2
        n = 0
        for x in d["已过期"]:
            c = x["claim"]
            _append_override({"action": "stale", "target": c["id"],
                              "basis": f"复核周期到期：{x['predicate']} 超期 {x['over']} 天",
                              "actor": MEMORY_ADMIN})
            n += 1
        print(f"\n已追加 {n} 条 stale 裁决；跑 build 生效。")
    return 0


def cmd_dream(a) -> int:
    """记忆整合：把报告里的候选变成**待你点头的裁决草案**（2026-11-16）。

    **一条都不自动写。** 本机的规矩是「Agent 只许 propose」，
    整合自动应用裁决等于把这条作废；而且分不清 `overrides.jsonl` 里
    哪条是人判的、哪条是脚本猜的。

    参考的三个项目（`agent-memory` 的 T1 提案层 / `MemoryOS` 的分层 /
    `mem0` 的操作集）里，只抄了「把复核成本降下来」这一条，
    没抄「让模型在写入路径上判该删什么」。
    """
    from memlib import dream as _dream
    claims = _build.read_claims(cfg())
    if not claims:
        print("账本为空，先跑 build", file=sys.stderr)
        return 1
    path = cfg().path_of("proposals")

    if a.accept or a.reject:
        pid = a.accept or a.reject
        p = _dream.by_id(path, pid)
        if not p:
            print(f"没有这条提案：{pid}（先跑 `mem dream --record`）", file=sys.stderr)
            return 2
        if p.get("status") != "pending":
            print(f"{pid} 已经是 {p.get('status')}，不重复处理。", file=sys.stderr)
            return 2
        if a.reject:
            why = (a.why or "").strip()
            if not why:
                print("--reject 必须写 --why：一条被否掉的提案若没写为什么，"
                      "下次整合还会再提一遍。", file=sys.stderr)
                return 2
            _dream.mark(path, pid, "rejected", why)
            print(f"已记为 rejected：{pid}（{why}）")
            return 0
        act = p["action"]
        if act == "supersede":
            print("supersede 提案不能一键接受：它必须带 --by 指向真实后任。\n"
                  f"  → 先 `mem propose` 写入现行值，再 `mem supersede {p['target']} --by <新 id>`",
                  file=sys.stderr)
            return 2
        _append_override({"action": act, "target": p["target"], "basis": p.get("why", ""),
                          "evidence": "user" if act == "verify" else "inferred",
                          "actor": MEMORY_ADMIN})
        _dream.mark(path, pid, "accepted", "由 me 接受")
        print(f"已追加 {act} 裁决：{p['target']}；跑 build 生效。")
        return 0

    ps = _dream.pending(claims, path)
    if a.record:
        n = _dream.record(path, ps)
        print(f"已记录 {n} 条新提案 -> {path}（其余 {len(ps) - n} 条此前已记录）")
        return 0
    if not ps:
        print("没有待处理的整合提案。")
        return 0
    print(f"待处理整合提案 {len(ps)} 条（**没有任何一条被自动应用**）：")
    for p in ps[:a.limit]:
        print(f"\n  {p['id']}  [{p['kind']}] → {p['action']} {p['target']}")
        print(f"    {p['why']}")
        if p.get("basis"):
            print(f"    依据：{p['basis']}")
    print(f"\n接受：`mem dream --accept <id>`   否掉：`mem dream --reject <id> --why …`")
    print("先 `mem dream --record` 落盘，才能 accept/reject（提案也要留痕）。")
    return 0


def cmd_probe(a) -> int:
    """探活：配置里说 `state: up` 的模型，端口上真有东西吗（2026-11-16）。

    这是 TTL 管不到的那一半：`registry:*` 的值每次 build 从 `models.yaml` 重读，
    重读只证明「配置这么写」。配置写 `up`、进程早死了，构建一辈子发现不了。

    **只读**：TCP 连一下 + 一条 `GET /props`，不启动不重启不写裁决。
    判定按 `state` 分档（见 `memlib/probe.py` 的表），不是「端口没人就是错」——
    65 个模型里只有十几个常驻，不分档的话每天 40 条红字，等于没有检查。
    """
    from memlib import probe as _probe
    d = _probe.run(cfg())
    order = ("在线", "配置说常驻但没起", "在跑但配置说没起", "上下文不符",
             "按需/下线（符合配置）")
    print("探活（配置 → 实际）：")
    for k in order:
        print(f"  {k:<16} {len(d.get(k, [])):>3} 个")
    bad = d.get("配置说常驻但没起") or []
    if bad and not a.quiet:
        print("\n配置说常驻、端口上没人（这才是要动手的）：")
        for x in bad[:a.limit]:
            svc = f" / {x['service']}" if x.get("service") else ""
            print(f"  {x['model']:<24} :{x['port']}{svc}")
        print("  → 起服务：`systemctl --user start <unit>`；"
              "确实下线了就改 models.yaml 的 `state`。")
    drift = d.get("上下文不符") or []
    if drift and not a.quiet:
        print("\n上下文不符（配置 vs 实际 n_ctx）：")
        for x in drift[:a.limit]:
            print(f"  {x['model']:<24} :{x['port']} 配置 {x['配置']} / 实际 {x['实际']}")
    weird = d.get("在跑但配置说没起") or []
    if weird and not a.quiet:
        print("\n在跑但配置说没起（可能刚起，也可能配置该更新）：")
        for x in weird[:a.limit]:
            print(f"  {x['model']:<24} :{x['port']} state={x['state'] or '未写'}")
    # 和 `mem chain` / `mem ttl` 同一个规矩：报告不是闸门。
    # 配置与实际不一致要人决定是起服务还是改配置，挂成失败只会天天红。
    return 0


def cmd_chain(a) -> int:
    """取代链的检查与查询（2026-11-15）。

    `superseded_by` 以前是只写不读的字段：记下了「被谁取代」，却没有任何代码
    回答过这个问题。而分层办法 §8 的验收第 1 条明确要求能答出来。
    一个只写不读的字段不是记录，是装饰。
    """
    claims = _build.read_claims(cfg())
    if not claims:
        print("账本为空，先跑 build", file=sys.stderr)
        return 1

    if a.id:
        path = _store.chain_of(claims, a.id)
        by_id = {c["id"]: c for c in claims}
        print(f"取代链：{' -> '.join(path)}")
        for cid in path:
            c = by_id.get(cid)
            if not c:
                print(f"  {cid}（不在 claims 里，可能是规矩 id）")
                continue
            hist = c.get("state_history") or []
            why = next((h.get("basis") for h in reversed(hist) if h.get("basis")), "")
            print(f"  {cid} [{c['status']}] {c.get('subject') or c.get('claim', '')[:40]}")
            if why:
                print(f"    因为：{why[:100]}")
        return 0

    rule_ids = set()
    rp = cfg().path_of("rules")
    if rp.exists():
        for ln in rp.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rule_ids.add(json.loads(ln)["id"])
    p = _store.chain_problems(claims, rule_ids)
    print("取代链检查：")
    for k, v in p.items():
        print(f"  {k:<8} {len(v):>4} 条")
    # 「多重活跃」是设计冲突的显影，不是数据坏了；不计入失败。
    bad = sum(len(v) for k, v in p.items() if k != "多重活跃")
    if p["缺后任"]:
        print("\n缺后任（superseded 但没写被谁取代，答案只能是散文）：")
        for c in p["缺后任"][:10]:
            ref = c.get("state_history") or [{}]
            print(f"  {c['id']} {c.get('subject') or ''} —— {str(ref[-1].get('basis'))[:60]}")
    if p["指向不存在"]:
        print("\n指向不存在的 id：")
        for c in p["指向不存在"][:10]:
            print(f"  {c['id']} -> {c.get('superseded_by')}")
    if p["成环"]:
        print("\n成环：")
        for c in p["成环"][:10]:
            print(f"  {c['id']} -> {c.get('superseded_by')}")
    if p["残留旧值"]:
        print("\n残留旧值（已判死值仍被其他 active 条目断言）：")
        for x in p["残留旧值"][:15]:
            print(f"  {x['id']} [{x['status']}] 仍说 {x['dead_value'][:60]}"
                  f"\n      （源于已作废的 {x['superseded_id']}）")
    print(f"\n链本身的问题 {bad} 条。"
          "「多重活跃」单列——那是跨源互证**本来就会**产生的多来源条目（§8 已在 2026-11-16 "
          "改成与之匹配的措辞），不是数据坏了；检索时已在 `merge_same_fact` 里合并且保留来源，"
          "所以账本里这 8 组照旧存在是**预期**的。见 `memlib/store.py: chain_problems`。")
    # 默认像 `mem gaps` 一样返回 0：这是**报告**，不是闸门。
    # 挂进每日重建的检查必须「平时是绿的」，否则它会天天红，
    # 红到没人再看——那等于没检查。--strict 留给手动把关用。
    return (1 if bad else 0) if a.strict else 0


def _ref_excerpt(ref: dict, width: int = 3) -> str:
    """按 source_ref 的行号从原文件取几行做旁证。读不到就如实说。"""
    p = ref.get("path") or ""
    if not p:
        return ""
    path = Path(str(p)).expanduser()
    if not path.is_file():
        return "（原文件不在了，跨度留着但读不到）"
    ln = ref.get("line")
    rng = ref.get("lines")
    a = ln or (rng[0] if isinstance(rng, list) and rng else None)
    if not a:
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return "（原文件读不了）"
    out = []
    for i in range(a, min(a + width, len(lines) + 1)):
        out.append(f"    {i:>5} | {lines[i - 1][:200]}")
    return "\n".join(out)


def cmd_show(a) -> int:
    """看一条主张的全貌与证据跨度（只读）。

    证据跨度就是 `source_refs` 里的 `path` + `line` / `lines`：前者指文件，
    后者指行。给了行号就顺手从原文件取几行出来，当场能核对；读不到只说读不到，
    不假装跨度不存在。行号缺省说明这个来源导入时没记跨度（老条目或命令类来源）。
    """
    claims = _build.read_claims(cfg())
    c = next((x for x in claims if x.get("id") == a.id), None)
    if not c:
        print(f"账本里没有 {a.id}（id 写错，或已被 shard 挪走）", file=sys.stderr)
        return 1
    print(f"{c['id']}  [{c.get('status')}]  evidence={c.get('evidence')}  "
          f"confidence={c.get('confidence')}")
    if c.get("subject") or c.get("predicate"):
        print(f"  {c.get('subject')} | {c.get('predicate')} = {c.get('value')}")
    print(f"  主张：{(c.get('claim') or '')[:240]}")
    print(f"  来源：{c.get('origin')}  出处：{c.get('origin_ref')}")
    if c.get("valid_from") or c.get("revalidate_after"):
        print(f"  生效：{c.get('valid_from') or '未记'}  复核到期：{c.get('revalidate_after') or '—'}")
    if c.get("note"):
        print(f"  备注：{c.get('note')[:160]}")
    refs = c.get("source_refs") or []
    if not refs:
        print("  证据：无 source_refs（推断条目，无可回溯出处）")
    else:
        print("  证据跨度：")
        for i, ref in enumerate(refs, 1):
            head = " ".join(f"{k}={ref[k]}" for k in
                            ("kind", "path", "id", "heading", "lines", "line", "session")
                            if ref.get(k) not in (None, "", []))
            print(f"   {i}. {head or ref}")
            ex = _ref_excerpt(ref)
            if ex:
                print(ex)
    return 0


def cmd_report(a) -> int:
    claims = _build.read_claims(cfg())
    if not claims:
        print("账本为空，先跑 build。")
        return 2
    default_dir = cfg().path_of("reports")
    out = Path(a.out) if a.out else default_dir / f"冲突报告-{date.today().isoformat()}.md"
    nc, structured = _report.write_report(claims, {}, out,
                                          limit=100000 if a.all else 80)
    print(f"{nc} 组冲突，结构化 {structured} 条 -> {out}")
    return 0


def cmd_rules(a) -> int:
    import importlib.util
    p = Path(__file__).resolve().parent / "bin" / "rules.py"
    if not p.exists():
        print(f"规矩工具不存在：{p}（命令 {a.rules_cmd} 需要它）", file=sys.stderr)
        return 2
    spec = importlib.util.spec_from_file_location("rules", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.main([str(p), a.rules_cmd] + list(a.rest))


def _append_override(o: dict) -> None:
    ledger = cfg().path_of("ledger")
    ledger.mkdir(parents=True, exist_ok=True)
    o.setdefault("at", datetime.now().isoformat(timespec="seconds"))
    o.setdefault("actor", "me")
    with cfg().path_of("overrides").open("a", encoding="utf-8") as f:
        f.write(json.dumps(o, ensure_ascii=False) + "\n")


def cmd_verify(a) -> int:
    # 复核即「今天确认过」（2026-11-16）：verify 顺带盖 `valid_from`，
    # TTL 的「日期不明」才有出口——否则那些条目只能永远报「没法判断」。
    # 默认今天，`--valid-from` 可回溯（"我 11-10 核过，今天补记"）。
    vf = (getattr(a, "valid_from", "") or "").strip() or date.today().isoformat()
    nf = norm_date(vf)
    if not nf:
        print(f"--valid-from 认不出：{vf!r}（要 YYYY-MM-DD）", file=sys.stderr)
        return 2
    _append_override({"action": "verify", "target": a.id, "valid_from": nf,
                      "basis": a.basis, "evidence": a.evidence})
    print(f"已记裁决：verify {a.id}（自 {nf} 起成立）；跑 build 生效。")
    return 0


def cmd_supersede(a) -> int:
    """记一条取代裁决。

    `--by` 允许写 claim id、规矩 id，或一句解释（旧数据里就有「见 models.yaml
    file 字段」这种）。但**如果它看起来像 id，就必须真的存在**——写成
    `cl_xxx` 却打错一个字符，`superseded_by` 就永久悬空，
    而 `mem chain` 也只能替你记下这个问题，答不出「被谁取代」。
    """
    by = (a.by or "").strip()
    if not by:
        print("supersede 必须写 --by：后任的 claim id / 规矩 id / 或一句说明。",
              file=sys.stderr)
        return 2
    if re.match(r"^(cl|rule)_", by):
        known = set()
        cl = cfg().path_of("claims")
        if cl.exists():
            for ln in cl.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.strip():
                    try:
                        known.add(json.loads(ln)["id"])
                    except json.JSONDecodeError:
                        pass
        rp = cfg().path_of("rules")
        if rp.exists():
            for ln in rp.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.strip():
                    try:
                        known.add(json.loads(ln)["id"])
                    except json.JSONDecodeError:
                        pass
        if known and by not in known:
            print(f"--by {by} 在 claims 和 rules 里都不存在。"
                  "要么 id 写错了，要么后任还没进账本——悬空的后任比没有后任更难查。",
                  file=sys.stderr)
            return 2
    _append_override({"action": "supersede", "target": a.old, "by": by,
                      "basis": a.reason})
    print(f"已记裁决：supersede {a.old} by {by}；跑 build 生效。")
    return 0


def _state_change(action: str, target: str, why: str, as_agent: str, **extra) -> int:
    """`reject` / `stale` 的共同入口。

    两者都是**状态变更，不删条目**（总则 §「不用删解决矛盾」）。区别在语义：

      - `reject`  这条主张被判定为**错的**（证据推翻它）
      - `stale`   这条主张曾经对，**现在无法确认**（路径没了、版本变了、端口不通）

    分开是因为处理方式不同：rejected 不该再被检索到，stale 该被复核。
    合成一个「无效」会丢掉这个区别。

    `--why` 必填：一条被否掉的主张如果没写为什么被否，下一个人只能重新怀疑一遍。
    """
    target = (target or "").strip()
    if not target:
        print(f"{action} 需要目标 claim id（先用 `mem search` 或 `mem query` 找到它）",
              file=sys.stderr)
        return 2
    why = (why or "").strip()
    if not why:
        print(f"{action} 必须写 --why：为什么不成立 / 为什么没法确认。"
              "没有理由的裁决等于下一个人要重做一遍判断。", file=sys.stderr)
        return 2
    aid = (as_agent or "").strip() or MEMORY_ADMIN
    # 先确认目标真的存在：往 overrides 里追加一个指向不存在 id 的裁决，
    # build 时只会打印一行「目标不存在，已跳过」——等于什么都没发生，却写进了
    # 只追加的日志，永远躺在那儿。宁可在这里失败。
    cl = cfg().path_of("claims")
    if cl.exists():
        found = False
        with cl.open(encoding="utf-8", errors="ignore") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    if json.loads(ln).get("id") == target:
                        found = True
                        break
                except json.JSONDecodeError:
                    continue
        if not found:
            print(f"账本里没有 {target}。先 `mem build` 再查一遍 id 是否写错；"
                  "不存在的目标不写进裁决日志。", file=sys.stderr)
            return 2
    else:
        print(f"账本还不存在（{cl}），先跑 `mem build`。", file=sys.stderr)
        return 2
    _append_override({"action": action, "target": target,
                      "basis": why, "actor": aid, **extra})
    print(f"已记裁决：{action} {target}（actor={aid}）；跑 build 生效。")
    return 0


def cmd_reject(a) -> int:
    return _state_change("reject", a.id, a.why, a.as_agent)


def cmd_stale(a) -> int:
    return _state_change("stale", a.id, a.why, a.as_agent)


def cmd_propose(a) -> int:
    # 2026-11-15：写入端开始记录身份。不传 --as 时退回 `me`（人），
    # 但那样写出来的仍然是"推导不出来的身份"，所以默认会给个明显提醒。
    aid = (a.as_agent or "").strip()
    vis = (a.visibility or "").strip()
    if aid and not valid_agent_id(aid):
        print(f"agent_id 不合法：{aid!r}（形如 claude-code:main / dsh:tauri / me，"
              "不许空白、不超过两段）", file=sys.stderr)
        return 2
    if vis and not valid_visibility(vis):
        print(f"visibility 不合法：{vis!r}（private / shared / global / team:<名字>）",
              file=sys.stderr)
        return 2
    # §2：Agent 自己写不了 global（global 只由记忆管理员确认）。
    if aid and aid != MEMORY_ADMIN and vis == "global":
        print("Agent 不能直接把主张写成 global（§2：global 只由记忆管理员确认）。"
              "先写 shared 或 private，需要全局可见就走 verify 由人确认。", file=sys.stderr)
        return 2
    if not aid:
        aid = MEMORY_ADMIN
        print("提示：没传 --as，按记忆管理员 me 记账，但这条的 agent_basis 会记成 "
              "unrecorded——**没人记录过它到底是谁写的**，它会出现在 `mem gaps` "
              "的「身份未记录」里。Agent 写入请显式传 --as <agent_id>。",
              file=sys.stderr)
    # 日期（2026-11-16）：人工写入的主张**自己就有日期**——写下它的那天。
    # 不写这一项，TTL 对这些条目只能报「日期不明」，而它们恰恰是证据最强的一类
    # （人当场核过）。默认当天，可用 --valid-from 回溯。
    vf = (a.valid_from or "").strip() or date.today().isoformat()
    nf = norm_date(vf)
    if not nf:
        print(f"--valid-from 认不出：{vf!r}（要 YYYY-MM-DD / YYYY/MM/DD / 时间戳）",
              file=sys.stderr)
        return 2
    o = {"action": "propose", "claim": a.claim, "scope": a.scope,
         "subject": a.subject or "", "predicate": a.predicate or "",
         "value": a.value or a.claim, "evidence": a.evidence,
         "owner": a.owner or "me",
         "agent_id": aid, "valid_from": nf,
         "visibility": vis or cfg().identity("new_write_visibility")}
    _append_override(o)
    print(f"已追加 propose（agent={aid} visibility={o['visibility']} "
          f"valid_from={nf}）；跑 build 后进账本。")
    return 0


def cmd_config(a) -> int:
    c = cfg()
    print(f"配置文件：{c.path}")
    for k, v in c.paths().items():
        print(f"  paths.{k:<10} {v}")
    print("导入器：", ", ".join(c.importers()))
    print(f"检索：k1={c.search('k1')} b={c.search('b')} 重排={c.rerank_weights()}")
    if a.check:
        bad = c.check()
        print("配置自检：", "无问题" if not bad else "")
        for x in bad:
            print("  ✗", x)
        return 0 if not bad else 1
    return 0


def cmd_api(a) -> int:
    """只读 HTTP API（2026-11-16）。写端点**一个都没有**，理由见 `memlib/api.py` 头注释。"""
    from memlib import api as _api
    return _api.serve(cfg(), host=a.host, port=a.port, tokens_path=a.tokens,
                      quiet=a.quiet)


def cmd_guard(a) -> int:
    """脚本快照：`--update` 刷新基线，否则只比对。

    本发行版不带 `memlib/guard.py`（它绑死本机的脚本目录布局）。
    装了的话这个命令照常可用；没装就说清楚，别装作成功。
    """
    try:
        from memlib import guard as _guard
    except ImportError:
        print("本发行版没有 memlib/guard.py（脚本快照是可选组件）。",
              file=sys.stderr)
        return 2
    if a.update:
        return _guard.update(cfg())
    return 1 if _guard.check(cfg()) else 0


def cmd_self_test(a) -> int:
    """跑全部自检。任何一个不过就返回非 0。

    账本与检索两套断言在进程内跑（`memlib/selftest.py`）；
    评测工具的自测仍各自是独立脚本——它们要验的是「另一份数据 + 另一条链路」，
    同进程跑反而会把两边的模块状态搅在一起。

    项数以实际输出为准：配置里没有对应来源的断言会被跳过并打印出来，
    跳过的项不进分子分母。看到「跳过」不等于看到「通过」。
    """
    import subprocess
    eval_bin = cfg().path_of("evaluation") / "bin"
    rc = 0

    from memlib import selftest as _st
    for label, fn in (("mem-ledger", _st.ledger), ("memory-search", _st.search)):
        try:
            bad = fn(cfg())
        except Exception as e:                                  # noqa: BLE001
            print(f"  ✗ {label:<24} 崩了：{e}")
            rc = 1
            continue
        if bad:
            rc = 1

    # 脚本快照：可选组件，本发行版不带就是跳过（不是"通过"）
    try:
        from memlib import guard as _guard
    except ImportError:
        print("  跳过（本发行版没有 memlib/guard.py）脚本快照")
    else:
        if _guard.self_test():      # 先验检查本身有效（含 3 条负向）
            rc = 1
        if _guard.check(cfg()):
            rc = 1

    for name, args in (("gate.py", ["--selftest"]),
                       ("split-eval.py", ["--selftest"]),
                       ("test-scope-gate.py", []),
                       ("test-memredact.py", [])):
        path = eval_bin / name
        if not path.exists():
            print(f"  跳过（不存在）{path}")
            continue
        r = subprocess.run([sys.executable, "-I", str(path)] + args,
                           capture_output=True, text=True)
        last = (r.stdout.strip().splitlines() or ["(无输出)"])[-1]
        print(f"  {'✓' if r.returncode == 0 else '✗'} {name:<24} {last}")
        rc = rc or (r.returncode != 0)

    # 备份自测：含一条**必须失败**的负向演练（关键文件缺失不得产出空包）。
    bk = cfg().path_of("claims").parent.parent / "系统" / "bin" / "test-backup.sh"
    if bk.exists():
        r = subprocess.run(["bash", str(bk)], capture_output=True, text=True)
        last = (r.stdout.strip().splitlines() or ["(无输出)"])[-1]
        print(f"  {'✓' if r.returncode == 0 else '✗'} {'test-backup.sh':<24} {last}")
        rc = rc or (r.returncode != 0)
    else:
        print(f"  跳过（不存在）{bk}")

    # 遗忘面：台账、副本扫描、抽样复核（只读夹具，不碰真账本）
    fg = cfg().path_of("claims").parent.parent / "系统" / "bin" / "test-forget.py"
    if fg.exists():
        r = subprocess.run([sys.executable, "-I", str(fg)], capture_output=True, text=True)
        last = (r.stdout.strip().splitlines() or ["(无输出)"])[-1]
        print(f"  {'✓' if r.returncode == 0 else '✗'} {'test-forget.py':<24} {last}")
        rc = rc or (r.returncode != 0)
    else:
        print(f"  跳过（不存在）{fg}")

    # reject/stale 的端到端：验的是 CLI 入口（必填、退出码、不往只追加日志写垃圾）
    sc = cfg().path_of("claims").parent.parent / "系统" / "bin" / "test-state-cmds.py"
    if sc.exists():
        r = subprocess.run([sys.executable, "-I", str(sc)], capture_output=True, text=True)
        last = (r.stdout.strip().splitlines() or ["(无输出)"])[-1]
        print(f"  {'✓' if r.returncode == 0 else '✗'} {'test-state-cmds.py':<24} {last}")
        rc = rc or (r.returncode != 0)
    else:
        print(f"  跳过（不存在）{sc}")
    return 1 if rc else 0


# ---------- 解析 ----------

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="mem", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="另一份 config.toml（默认 系统/config.toml）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build"); b.add_argument("--report", action="store_true")
    b.add_argument("--strict", action="store_true"); b.set_defaults(fn=cmd_build)

    s = sub.add_parser("search"); s.add_argument("words", nargs="+")
    s.add_argument("-k", "--k", dest="k", type=int, default=8)
    s.add_argument("--as", dest="as_agent", default="all")
    s.add_argument("--as-of", dest="as_of", default="",
                   help="按某天（YYYY-MM-DD）的账本状态检索：那天还没成立/已失效的不出现")
    s.add_argument("--no-rules", action="store_true"); s.set_defaults(fn=cmd_search)

    r = sub.add_parser("recall", help="多路召回：BM25 + 主语图 + 时间窗，RRF 融合")
    r.add_argument("words", nargs="+")
    r.add_argument("-k", "--k", dest="k", type=int, default=8)
    r.add_argument("--budget", type=int, default=None,
                   help="token 预算（估算按 1 token≈1.5 字符）；给了就按预算截断")
    r.add_argument("--as", dest="as_agent", default="all")
    r.add_argument("--as-of", dest="as_of", default="")
    r.add_argument("--no-rules", action="store_true"); r.set_defaults(fn=cmd_recall)

    ob = sub.add_parser("observe", help="观察档案：按主语看当前值/证明数/冲突（只读）")
    ob.add_argument("subject", nargs="*")
    # 缺省：普通观察列 20 个主语；--llm 每次要调一次模型，缺省只跑 5 个
    ob.add_argument("--top", type=int, default=None)
    ob.add_argument("--min-active", type=int, default=2)
    ob.add_argument("--llm", action="store_true",
                    help="试点：让本地模型从条目里逐字摘录一页派生观察，"
                         "只写 derived/observations，不动账本")
    ob.add_argument("--out", default="",
                    help="--llm 的产物目录（缺省 ~/记忆/系统/derived/observations）")
    ob.add_argument("--dry-run", action="store_true", help="--llm 只打印不落盘")
    ob.add_argument("--as", dest="as_agent", default="all"); ob.set_defaults(fn=cmd_observe)

    pg = sub.add_parser("page", help="常驻档案：把一个主语渲染成 Markdown")
    pg.add_argument("subject", nargs="+")
    pg.add_argument("--out", default="")
    pg.add_argument("--as", dest="as_agent", default="all"); pg.set_defaults(fn=cmd_page)

    e = sub.add_parser("eval"); e.add_argument("--out", required=True)
    e.add_argument("--qs", default="")
    e.add_argument("-k", "--k", dest="k", type=int, default=8)   # 旧的 `--k` 也认
    e.add_argument("--as", dest="as_agent", default="all")
    e.add_argument("--mode", choices=("search", "recall"), default="search",
                   help="用哪条检索路径出预测（默认 search，闸门基线不动）")
    e.add_argument("--no-rules", action="store_true")
    e.add_argument("--no-heldout", action="store_true"); e.set_defaults(fn=cmd_eval)

    st = sub.add_parser("stats"); st.set_defaults(fn=cmd_stats)
    sh = sub.add_parser("shard", help="结案且够老的条目挪进年度分片（默认 dry-run）")
    sh.add_argument("--days", type=int, default=30)
    sh.add_argument("--apply", action="store_true")
    sh.add_argument("--yes", action="store_true")
    sh.set_defaults(fn=cmd_shard)
    q = sub.add_parser("query"); q.add_argument("words", nargs="+"); q.set_defaults(fn=cmd_query)
    g = sub.add_parser("gaps"); g.add_argument("--limit", type=int, default=40)
    g.set_defaults(fn=cmd_gaps)
    rp = sub.add_parser("report"); rp.add_argument("--out"); rp.add_argument("--all", action="store_true")
    rp.set_defaults(fn=cmd_report)

    r = sub.add_parser("rules"); r.add_argument("rules_cmd")
    r.add_argument("rest", nargs=argparse.REMAINDER); r.set_defaults(fn=cmd_rules)

    v = sub.add_parser("verify"); v.add_argument("id"); v.add_argument("--basis", required=True)
    v.add_argument("--valid-from", default="", help="实际核实的日期，默认当天")
    v.add_argument("--evidence", default="user"); v.set_defaults(fn=cmd_verify)

    sp = sub.add_parser("supersede"); sp.add_argument("old"); sp.add_argument("--by", required=True)
    sp.add_argument("--reason", default=""); sp.set_defaults(fn=cmd_supersede)

    # 状态变更，不删条目。`--why` 必填，`--as` 记谁做的裁决。
    rj = sub.add_parser("reject", help="这条主张被判定为错的（证据推翻它）")
    rj.add_argument("id"); rj.add_argument("--why", required=True)
    rj.add_argument("--as", dest="as_agent", default=""); rj.set_defaults(fn=cmd_reject)

    st = sub.add_parser("stale", help="曾经对、现在无法确认（路径没了/版本变了/端口不通）")
    st.add_argument("id"); st.add_argument("--why", required=True)
    st.add_argument("--as", dest="as_agent", default=""); st.set_defaults(fn=cmd_stale)

    fg = sub.add_parser("forgetting",
                        help="遗忘台账：被撤下检索的条目与最近裁决（只读）")
    fg.add_argument("--days", type=int, default=30)
    fg.add_argument("--limit", type=int, default=20)
    fg.set_defaults(fn=cmd_forgetting)

    fo = sub.add_parser("forget",
                        help="硬删前扫描：这个值在哪些副本里还留着（只读，不删）")
    fo.add_argument("term", help="claim id（cl_…/rule_…）或一个词")
    fo.add_argument("--wide", action="store_true", help="加扫会话转录与压缩副本清单")
    fo.set_defaults(fn=cmd_forget)

    rv = sub.add_parser("review", help="抽样复核队列：按风险挑待裁决条目（只读）")
    rv.add_argument("--sample", type=int, default=10)
    rv.set_defaults(fn=cmd_review)

    pr = sub.add_parser("propose"); pr.add_argument("--claim", required=True)
    pr.add_argument("--scope", default="global"); pr.add_argument("--subject")
    pr.add_argument("--predicate"); pr.add_argument("--value")
    pr.add_argument("--evidence", default="extracted"); pr.add_argument("--owner")
    pr.add_argument("--as", dest="as_agent", default="")
    pr.add_argument("--valid-from", default="",
                    help="这条事实自哪天起成立（YYYY-MM-DD），默认写当天")
    pr.add_argument("--visibility", default=""); pr.set_defaults(fn=cmd_propose)

    c = sub.add_parser("config"); c.add_argument("--check", action="store_true")
    c.set_defaults(fn=cmd_config)

    tt = sub.add_parser("ttl", help="复核周期：哪些主张该重新核实了")
    tt.add_argument("--limit", type=int, default=20)
    tt.add_argument("--mark", action="store_true",
                    help="把已过期的写成 stale 裁决（需 [ttl.meta] auto_mark=true）")
    tt.set_defaults(fn=cmd_ttl)

    dr = sub.add_parser("dream", help="记忆整合：从报告生成待你点头的裁决草案（不自动写）")
    dr.add_argument("--record", action="store_true", help="把待处理提案追加进 proposals.jsonl")
    dr.add_argument("--accept", default="", metavar="ID", help="接受一条提案，落成裁决")
    dr.add_argument("--reject", default="", metavar="ID", help="否掉一条提案（须 --why）")
    dr.add_argument("--why", default="")
    dr.add_argument("--limit", type=int, default=20)
    dr.set_defaults(fn=cmd_dream)

    pb = sub.add_parser("probe", help="探活：配置说常驻的模型，实际起没起")
    pb.add_argument("--limit", type=int, default=20)
    pb.add_argument("--quiet", action="store_true", help="只打汇总，不列明细")
    pb.set_defaults(fn=cmd_probe)

    ch = sub.add_parser("chain", help="取代链：不带参数做检查，带 id 查一条链")
    ch.add_argument("id", nargs="?", default="")
    ch.add_argument("--strict", action="store_true", help="有问题就返回非 0（默认只报告）")
    ch.set_defaults(fn=cmd_chain)

    sw = sub.add_parser("show", help="看一条主张的全部字段与证据跨度（只读）")
    sw.add_argument("id")
    sw.set_defaults(fn=cmd_show)

    gd = sub.add_parser("guard", help="脚本快照（覆盖式改写防护）")
    gd.add_argument("--update", action="store_true", help="确认无误后刷新基线")
    gd.set_defaults(fn=cmd_guard)

    api = sub.add_parser("api", help="只读 HTTP API：别的 agent 查账本，不需要 import memlib")
    api.add_argument("--host", default="127.0.0.1", help="只接受回环地址")
    api.add_argument("--port", type=int, default=18092)
    api.add_argument("--tokens", default="",
                     help="token 表（默认 ~/.config/mem-api/tokens.toml，**不在 ~/记忆 里**）")
    api.add_argument("--quiet", action="store_true")
    api.set_defaults(fn=cmd_api)

    sl = sub.add_parser("self-test"); sl.set_defaults(fn=cmd_self_test)

    a = ap.parse_args(argv[1:])
    if getattr(a, "config", None):
        cfg.path = a.config
    return a.fn(a)


def entry() -> int:
    """`pip install` 装出来的 `mem` 命令入口。

    控制台脚本调用**不带参数**，而 `main(argv)` 要的是含程序名的完整 argv。
    直接把 `cli:main` 当入口会在 `main() missing 1 required positional argument: 'argv'`
    上炸——装完第一次运行就撞，而且看着像打包问题，其实是签名对不上。
    """
    return main(sys.argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
