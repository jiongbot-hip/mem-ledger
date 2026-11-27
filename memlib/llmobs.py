"""LLM 派生观察（2026-11-27 试点，只读账本、只写派生目录）。

## 这是哪一层

Hindsight 的 observations 是后台 LLM 合并出来的、带证据的信念；mental model 是
预先写好答案的常驻页。本文件只取「预先整理一页给人翻」这件事，**不取改写**：

- 模型只能从账本条目的原文里**逐字摘录**，并按重要性挑 3 到 8 条；
- 每条摘录必须能在它引用的 claim 的 value 里找到（忽略空白差异），找不到就丢；
- 产物写 `~/记忆/系统/derived/observations/<主语>.md`，带输入哈希与 claim id，
  不写 claims.jsonl、不写 overrides、不参与默认检索与闸门。

## 为什么是抽取式

账本的价值在每个字都能点回原文。让模型「总结归纳」等于把可核对的事实换成
看起来更顺的转述，`research` 团队编造引文那次就是这么来的（[[research-team-memory-poisoning]]）；
11-27 的模型代判实验里，有出处的 27B 判价值只有 0.492 正确率，也说明模型
不该在事实的写法上做主。抽取式把模型的作用限制在**挑选与排序**，可验证。

## 失败怎么办

模型不可用、输出不是 JSON、摘录对不上原文，都只影响这一页：写不出来就少一页，
或者整页不写。删 `derived/observations/` 即回滚，账本没有任何变化。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime
from pathlib import Path

DEFAULT_BASE = os.environ.get("MEM_LLM_BASE", "http://127.0.0.1:8085")
DEFAULT_MODEL = os.environ.get("MEM_LLM_MODEL", "qwen3.8-27b")
DEFAULT_TIMEOUT = int(os.environ.get("MEM_LLM_TIMEOUT", "600"))
MAX_CANDIDATES = 40
VALUE_PROMPT_CHARS = 400
MIN_QUOTE_CHARS = 6
MAX_BULLETS = 8

SYS_PROMPT = (
    "你在整理一本中文事实账本的派生观察页。规则只有一条：只许逐字摘录，不许改写。\n"
    "- 从下面给出的条目里挑 3 到 8 条最重要的，按重要性和时间排列；\n"
    "- 每条输出 {\"text\": \"...\", \"claim_ids\": [\"...\"]}；\n"
    "- text 必须是所引 claim 的「值」或「原话」里**连续出现的原文片段**（可以截取，"
    "不能换词、不能改标点、不能合并两条）；\n"
    "- 「值」只有端口号、数字这类短词时，摘「原话」那一句，别只摘一个光秃秃的值；\n"
    "- 同一条只出现一次；不要写引言、不要解释、不要补充常识；\n"
    "- 只输出 JSON：{\"bullets\": [...]}。"
)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _sha1(lines: list[str]) -> str:
    h = hashlib.sha1()
    for line in sorted(lines):
        h.update(line.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def candidates(dossier: dict, claims: list[dict] | None = None) -> list[dict]:
    """从观察档案里取出可摘录的候选：当前值、其他说法、历史。

    `claims` 传进来时顺带带上条目原话（claim 字段）：结构化条目的 value 常常
    只有一个端口号，让模型只能摘「8085」没什么用；原话才是能读的句子。
    两处都是账本原文，摘哪边都算逐字。
    """
    out: list[dict] = []
    seen: set[str] = set()
    texts = {str(c.get("id") or ""): str(c.get("claim") or "") for c in claims or []}

    def push(cid: str, pred: str, value: str) -> None:
        cid = str(cid or "")
        value = str(value or "")
        if not cid or not value.strip() or cid in seen:
            return
        seen.add(cid)
        out.append({"id": cid, "predicate": pred, "value": value,
                    "claim": texts.get(cid, "")})

    for p in dossier.get("predicates") or []:
        push(p.get("claim_id"), p.get("predicate") or "", p.get("value") or "")
        for v in p.get("variants") or []:
            push(v.get("claim_id"), p.get("predicate") or "", v.get("value") or "")
    for c in dossier.get("conflicts") or []:
        for v in c.get("variants") or []:
            push(v.get("claim_id"), c.get("predicate") or "", v.get("value") or "")
    for r in dossier.get("history_rows") or []:
        push(r.get("id"), r.get("predicate") or "", r.get("value") or "")
    return out[:MAX_CANDIDATES]


def build_prompt(subject: str, cands: list[dict]) -> str:
    lines = [f"主语：{subject}", "", "条目（每条两类原文：值 / 原话，摘哪个都行）："]
    for c in cands:
        value = c["value"]
        if len(value) > VALUE_PROMPT_CHARS:
            value = value[:VALUE_PROMPT_CHARS] + "…"
        claim = c.get("claim") or ""
        if len(claim) > VALUE_PROMPT_CHARS:
            claim = claim[:VALUE_PROMPT_CHARS] + "…"
        line = f"- claim {c['id']}｜{c['predicate'] or '（无谓词）'}｜值：{value}"
        if claim and claim != value:
            line += f"｜原话：{claim}"
        lines.append(line)
    lines.append("")
    lines.append("按系统提示输出 JSON。")
    return "\n".join(lines)


def call_model(prompt: str, base: str = "", model: str = "", timeout: int = 0) -> str:
    base = (base or DEFAULT_BASE).rstrip("/")
    model = model or DEFAULT_MODEL
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": SYS_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        # 2026-11-27 实测：qwen3.8-27b 是思考模型，开着思考时 1200 token 会全花在
        # reasoning 上、正文为空（3/5 个主语 bad_json）。模板认 enable_thinking=false，
        # 关掉后同一提示直接出 720 字符的合法 JSON。模板不认这个参数的模型会忽略它。
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout or DEFAULT_TIMEOUT) as r:
        body = json.load(r)
    return str((body.get("choices") or [{}])[0].get("message", {}).get("content") or "")


def parse_output(text: str) -> tuple[list[dict], str]:
    """从模型输出里取 bullets；容忍 ```json 包裹和前后废话。"""
    raw = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    if not raw.startswith("{"):
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return [], "bad_json"
    bullets = data.get("bullets")
    if not isinstance(bullets, list):
        return [], "no_bullets"
    return [b for b in bullets if isinstance(b, dict)], ""


def verify(bullets: list[dict], cands: list[dict]) -> tuple[list[dict], dict]:
    """逐条核对：引用的 claim 必须存在，摘录必须是该 claim 原文的连续片段。"""
    by_id = {c["id"]: c for c in cands}
    kept: list[dict] = []
    dropped = {"no_ids": 0, "unknown_id": 0, "too_short": 0,
               "not_verbatim": 0, "duplicate": 0}
    seen: set[str] = set()
    for b in bullets:
        text = str(b.get("text") or "").strip()
        ids = b.get("claim_ids")
        if isinstance(ids, str):
            ids = [ids]
        ids = [str(x) for x in (ids or []) if str(x).strip()]
        if not ids:
            dropped["no_ids"] += 1
            continue
        if any(i not in by_id for i in ids):
            dropped["unknown_id"] += 1
            continue
        if len(_norm_ws(text)) < MIN_QUOTE_CHARS:
            dropped["too_short"] += 1
            continue
        nt = _norm_ws(text)
        hit = None
        for i in ids:
            c = by_id[i]
            if nt in _norm_ws(c["value"]) or (c.get("claim") and nt in _norm_ws(c["claim"])):
                hit = c
                break
        if hit is None:
            dropped["not_verbatim"] += 1
            continue
        key = nt
        if key in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(key)
        kept.append({"text": text, "claim_id": hit["id"],
                     "predicate": hit["predicate"]})
        if len(kept) >= MAX_BULLETS:
            break
    return kept, dropped


def render_page(subject: str, kept: list[dict], meta: dict) -> str:
    L = [f"# {subject}（LLM 派生观察，试点）", ""]
    L.append(f"- 生成：{meta['generated_at']}")
    L.append(f"- 模型：{meta['model']}；输入哈希：`{meta['input_hash']}`；"
             f"候选 {meta['candidates']} 条")
    L.append(f"- 保留 {len(kept)} 条摘录，丢弃 {meta['dropped_total']} 条"
             f"（{meta['dropped_desc'] or '无'}）")
    L.append("")
    L.append("> 本页由本地模型从账本条目里逐字摘录并排序，没有改写原文。"
             "每条后面是可点回的 claim id。账本本身不改；"
             "要确定性的完整档案看 `mem page <主语>`。")
    L.append("")
    for k in kept:
        L.append(f"- {k['text']}（`{k['claim_id']}`）")
    return "\n".join(L) + "\n"


def _safe_name(subject: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\s]+", "_", subject).strip("_")
    return (name or "subject")[:60]


def run_one(dossier: dict, out_dir: Path, base: str = "", model: str = "",
            timeout: int = 0, dry_run: bool = False,
            claims: list[dict] | None = None) -> dict:
    subject = str(dossier.get("subject") or "")
    cands = candidates(dossier, claims)
    meta = {"subject": subject, "model": model or DEFAULT_MODEL,
            "candidates": len(cands), "kept": 0, "dropped_total": 0,
            "dropped_desc": "", "input_hash": _sha1(
                [f"{c['id']}\t{c['predicate']}\t{c['value']}" for c in cands]),
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "status": ""}
    if not cands:
        meta["status"] = "no_candidates"
        return meta
    bullets: list[dict] = []
    err = ""
    raw = ""
    # 模型偶尔吐空或吐半截 JSON（实例正忙时），重试一次再判失败
    for attempt in range(2):
        try:
            raw = call_model(build_prompt(subject, cands), base, model, timeout)
        except (OSError, ValueError) as exc:
            meta["status"] = f"model_error: {exc}"[:200]
            return meta
        bullets, err = parse_output(raw)
        if not err:
            break
        meta["raw_snippet"] = raw[:200]
    if err:
        meta["status"] = err
        return meta
    kept, dropped = verify(bullets, cands)
    meta["kept"] = len(kept)
    meta["dropped_total"] = sum(dropped.values())
    meta["dropped_desc"] = "，".join(f"{k} {v}" for k, v in dropped.items() if v)
    if not kept:
        meta["status"] = "nothing_verified"
        return meta
    text = render_page(subject, kept, meta)
    meta["status"] = "ok"
    if dry_run:
        meta["preview"] = text
        return meta
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{_safe_name(subject)}.md"
    path.write_text(text, encoding="utf-8")
    meta["path"] = str(path)
    with (out_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({k: meta.get(k) for k in
                             ("subject", "path", "generated_at", "model",
                              "input_hash", "kept", "dropped_total", "status")},
                            ensure_ascii=False) + "\n")
    return meta
