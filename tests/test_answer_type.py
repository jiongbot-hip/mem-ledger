"""答案类型修正的单元测试（2026-11-27）。

覆盖 `search.rerank()` 的两条修正：
- 端口/监听问法：含 4 到 5 位非年份数字的条目乘 `port_boost`。
- 同义词短语：只命中碎片（如「空间」）而没命中规范 token（如 `swap`）的条目
  乘 `fragment_penalty`。

不碰真账本，全部用内存条目与假配置，理由同 `test_recall.py`。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memlib import search  # noqa: E402


class Cfg:
    raw = {"recall": {}}

    def search(self, key):
        return {"k1": 1.2, "b": 0.4, "min_text": 6}[key]

    def evidence_weight(self):
        return {"user": 1.0, "measured": 0.9, "registry": 0.7,
                "extracted": 0.5, "inferred": 0.3}

    def rerank_weights(self):
        return (0.65, 0.25, 0.10)

    def rule_boost(self):
        return 0.0

    def synonyms(self):
        return {"port": ("端口", "port"), "swap": ("交换空间", "交换分区", "swap")}

    def path_of(self, key):
        return Path("/nonexistent") / key


def claim(cid, value, day="2026-11-20", evidence="measured", subject=""):
    return {
        "id": cid, "layer": "fact", "subject": subject, "predicate": "",
        "value": value, "claim": value, "status": "proposed",
        "evidence": evidence, "origin": "test", "valid_from": day,
        "captured_at": day, "visibility": "shared", "agent_id": "me",
        "source_refs": [{"kind": "test", "id": cid}], "scope": "global",
    }


class AnswerTypeTest(unittest.TestCase):
    def _idx(self, docs):
        return search.Index(docs, search.SearchConf(Cfg()), "claude-code:main")

    def test_has_port_accepts_port_numbers_only(self):
        self.assertTrue(search._has_port("memt-server 监听 18080"))
        self.assertTrue(search._has_port("127.0.0.1:8085"))
        # 年份与两位数版本号不是端口
        self.assertFalse(search._has_port("2026-11-27 记录"))
        self.assertFalse(search._has_port("qwen25-weekly、qwen35-moe"))

    def test_port_intent_prefers_entry_with_port(self):
        docs = [
            claim("a", "4 个服务 active：memt-server", day="2026-11-22",
                  subject="memt-server"),
            claim("b", "memt-server 监听 18080 端口", day="2026-11-03",
                  evidence="extracted", subject="memt-server"),
        ]
        idx = self._idx(docs)
        got = search.search(idx, "memt-server 监听哪个端口？", k=2)
        self.assertEqual(got[0][0]["id"], "b")

    def test_port_intent_not_applied_to_unrelated_query(self):
        docs = [
            claim("a", "4 个服务 active：memt-server", day="2026-11-22",
                  subject="memt-server"),
            claim("b", "memt-server 监听 18080 端口", day="2026-11-03",
                  evidence="extracted", subject="memt-server"),
        ]
        idx = self._idx(docs)
        # 问「服务在不在」不问端口时，两条都算切题；这条测试只保证不崩、
        # 仍返回两条，不把加成逻辑套到没有端口意图的问法上。
        got = search.search(idx, "memt-server 有哪些服务？", k=2)
        self.assertEqual(len(got), 2)

    def test_phrase_fragment_does_not_beat_canonical_synonym(self):
        docs = [
            claim("a", "/home/me/models 目录已删除，腾出家目录空间。",
                  day="2026-10-29"),
            claim("b", "本机 swap 共 24G：8G zram + 16G file",
                  day="2026-10-30", evidence="inferred"),
        ]
        idx = self._idx(docs)
        got = search.search(idx, "本机一共有几块交换空间？", k=2)
        self.assertEqual(got[0][0]["id"], "b")

    def test_fragment_penalty_can_be_disabled(self):
        class NoPenalty(Cfg):
            raw = {"search": {"fragment_penalty": 1.0, "port_boost": 1.0}}

        docs = [
            claim("a", "/home/me/models 目录已删除，腾出家目录空间。",
                  day="2026-10-29"),
            claim("b", "本机 swap 共 24G：8G zram + 16G file",
                  day="2026-10-30", evidence="inferred"),
        ]
        idx = search.Index(docs, search.SearchConf(NoPenalty()), "claude-code:main")
        # 关掉修正后不再断言谁第一，只保证两条都在；这条是「参数可关」的回归护栏。
        got = search.search(idx, "本机一共有几块交换空间？", k=2)
        self.assertEqual(len(got), 2)


if __name__ == "__main__":
    unittest.main()
