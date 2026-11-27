"""多路召回 / 时间解析 / 观察档案的单元测试（2026-11-27）。

不碰 `~/记忆`：全部用内存里的假条目与假配置。真账本只读测试在部署侧另跑，
这两层分开的理由和 `delete-test-isolation` 一样——单元测试不该有副作用。
"""
from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memlib import observe, recall, search, timeparse  # noqa: E402


class Cfg:
    """只提供检索要用的那几项，不读磁盘。"""

    raw = {"recall": {"graph_seeds": 5}}

    def search(self, key):
        return {"k1": 1.2, "b": 0.4, "min_text": 6}[key]

    def evidence_weight(self):
        return {"user": 1.0, "measured": 0.9, "registry": 0.7,
                "extracted": 0.5, "inferred": 0.3}

    def rerank_weights(self):
        return (0.65, 0.25, 0.10)

    def rule_boost(self):
        return 0.03

    def synonyms(self):
        return {"port": ("端口", "port")}

    def path_of(self, key):
        # SearchConf 构造时会记下 claims/rules 路径，但本组测试不读盘。
        return Path("/nonexistent") / key


def claim(cid, subj, pred, value, origin="memt:a", status="proposed",
          evidence="measured", day="2026-11-20", **kw):
    d = {"id": cid, "layer": "fact", "subject": subj, "predicate": pred,
         "value": value, "claim": f"{subj} 的 {pred} 是 {value}",
         "status": status, "evidence": evidence, "origin": origin,
         "valid_from": day, "captured_at": day, "visibility": "shared",
         "agent_id": "me", "source_refs": [{"kind": "test", "id": cid}],
         "scope": "global"}
    d.update(kw)
    return d


class TimeParseTest(unittest.TestCase):
    TODAY = dt.date(2026, 11, 27)

    def test_relative_and_calendar(self):
        cases = {
            "上个月": (dt.date(2026, 10, 1), dt.date(2026, 10, 31)),
            "去年12月": (dt.date(2025, 12, 1), dt.date(2025, 12, 31)),
            "最近三天": (dt.date(2026, 11, 25), dt.date(2026, 11, 27)),
            "2025年6月1日": (dt.date(2025, 6, 1), dt.date(2025, 6, 1)),
            "2026年11月": (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
            "Q2": (dt.date(2026, 4, 1), dt.date(2026, 6, 30)),
        }
        for text, (start, end) in cases.items():
            w = timeparse.parse(text, self.TODAY)
            self.assertIsNotNone(w, text)
            self.assertEqual((w.start, w.end), (start, end), text)

    def test_unknown_returns_none(self):
        self.assertIsNone(timeparse.parse("随便问点什么", self.TODAY))

    def test_captured_at_is_not_event_day(self):
        c = claim("cl_x", "a", "p", "v", day="")
        c["captured_at"] = "2026-11-27"
        self.assertIsNone(timeparse.event_day(c))
        self.assertEqual(timeparse.doc_day(c), dt.date(2026, 11, 27))


class RrfTest(unittest.TestCase):
    def test_weighted_math(self):
        rows = {1: 0.0, 2: 0.0}
        # 1 在 A 路第 1、B 路第 1；2 在 A 路第 2
        out = recall._rrf({"a": [1, 2], "b": [1]}, 60, {"a": 1.0, "b": 0.5})
        self.assertAlmostEqual(out[1][0], 1 / 61 + 0.5 / 61)
        self.assertAlmostEqual(out[2][0], 1 / 62)
        self.assertEqual(out[1][1], {"a": 1, "b": 1})


class ObserveTest(unittest.TestCase):
    def test_proof_conflict_and_history(self):
        rows = [
            claim("cl_1", "alpha", "port", "8080", origin="memt:a"),
            claim("cl_2", "alpha", "port", "8080", origin="docs:b"),
            claim("cl_3", "alpha", "port", "9090", origin="registry:c"),
            claim("cl_4", "alpha", "port", "7070", origin="manual:x",
                  status="superseded", superseded_by="cl_1"),
        ]
        d = observe.dossier(rows, "alpha")
        self.assertEqual(d["total"], 4)
        self.assertEqual(d["active"], 3)
        self.assertEqual(d["history"], 1)
        p = d["predicates"][0]
        self.assertEqual(p["value"], "8080")
        self.assertEqual(p["proof"], 2)          # memt + docs，registry 说的是另一个值
        self.assertEqual(len(d["conflicts"]), 1)
        self.assertIn("7070", [v["value"] for v in d["history_rows"]])

    def test_missing_subject(self):
        self.assertIsNone(observe.dossier([claim("cl_1", "alpha", "p", "v")], "beta"))


class RecallRankTest(unittest.TestCase):
    def _index(self):
        docs = [
            claim("cl_a", "alpha", "端口", "8080", day="2026-10-05"),
            claim("cl_b", "alpha", "用途", "判官", day="2026-10-06"),
            claim("cl_c", "beta", "端口", "9090", day="2026-11-20"),
        ]
        cf = search.SearchConf(Cfg())
        return search.Index(docs, cf, "all")

    def test_bm25_arm_and_explain(self):
        idx = self._index()
        rows = recall.rank(idx, "alpha 端口", k=3, cfg=Cfg(),
                           today=dt.date(2026, 11, 27))
        self.assertTrue(rows)
        self.assertEqual(rows[0]["claim"]["subject"], "alpha")
        self.assertIn("bm25", rows[0]["arms"])
        self.assertGreater(rows[0]["score"], 0)

    def test_temporal_arm_only_uses_valid_from(self):
        idx = self._index()
        rows = recall.rank(idx, "2026年10月 端口", k=5, cfg=Cfg(),
                           today=dt.date(2026, 11, 27))
        self.assertTrue(any("temporal" in r["arms"] for r in rows))
        for r in rows:
            if "temporal" in r["arms"]:
                self.assertEqual(r["claim"]["valid_from"][:7], "2026-10")

    def test_entity_arm_excludes_bm25_duplicates(self):
        idx = self._index()
        rows = recall.rank(idx, "alpha", k=5, cfg=Cfg(),
                           today=dt.date(2026, 11, 27))
        for r in rows:
            arms = r["arms"]
            self.assertFalse("bm25" in arms and "entity" in arms,
                             "同一条不该在两路里各算一次名次")


if __name__ == "__main__":
    unittest.main()
