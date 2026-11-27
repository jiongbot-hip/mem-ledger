"""LLM 派生观察的离线测试：只测可验证的部分，不碰模型与账本（2026-11-27 试点）。

口径：
- 模型只能逐字摘录账本里的「值」或「原话」，改写一律丢；
- 引用不存在的 claim 一律丢；
- 模型不可用/输出不是 JSON 时不出页。

不调模型、不读 ~/记忆，和 test_recall.py 一样用内存假的候选条目。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from memlib import llmobs as L  # noqa: E402


CANDS = [
    {"id": "a1", "predicate": "port", "value": "8085",
     "claim": "qwen3 的 port 为 8085"},
    {"id": "a2", "predicate": "path", "value": "/home/me/Apps/Livelocals/data",
     "claim": "Livelocals 的数据目录在 /home/me/Apps/Livelocals/data"},
]


class VerifyTest(unittest.TestCase):
    def test_verbatim_value_passes(self):
        kept, dropped = L.verify([{"text": "/home/me/Apps/Livelocals/data", "claim_ids": ["a2"]}], CANDS)
        self.assertEqual(len(kept), 1)
        self.assertEqual(sum(dropped.values()), 0)

    def test_verbatim_claim_text_passes(self):
        kept, _ = L.verify([{"text": "qwen3 的 port 为 8085", "claim_ids": ["a1"]}],
                           CANDS)
        self.assertEqual([k["claim_id"] for k in kept], ["a1"])

    def test_paraphrase_dropped(self):
        kept, dropped = L.verify(
            [{"text": "qwen3 监听 8085 端口", "claim_ids": ["a1"]}], CANDS)
        self.assertEqual(kept, [])
        self.assertEqual(dropped["not_verbatim"], 1)

    def test_unknown_claim_dropped(self):
        kept, dropped = L.verify(
            [{"text": "/home/me/Apps/Livelocals/data", "claim_ids": ["a9"]}], CANDS)
        self.assertEqual(kept, [])
        self.assertEqual(dropped["unknown_id"], 1)

    def test_no_ids_dropped(self):
        kept, dropped = L.verify([{"text": "/home/me/Apps/Livelocals/data"}], CANDS)
        self.assertEqual(kept, [])
        self.assertEqual(dropped["no_ids"], 1)

    def test_whitespace_difference_tolerated(self):
        kept, _ = L.verify(
            [{"text": "  qwen3 的 port  为 8085 ", "claim_ids": ["a1"]}], CANDS)
        self.assertEqual(len(kept), 1)

    def test_duplicate_and_too_short(self):
        kept, dropped = L.verify([
            {"text": "qwen3 的 port 为 8085", "claim_ids": ["a1"]},
            {"text": "qwen3 的 port 为 8085", "claim_ids": ["a1"]},
            {"text": "80", "claim_ids": ["a1"]},
        ], CANDS)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped["duplicate"], 1)
        self.assertEqual(dropped["too_short"], 1)


class ParseTest(unittest.TestCase):
    def test_code_fence_and_noise(self):
        bullets, err = L.parse_output(
            '好的，结果如下：\n```json\n{"bullets":[{"text":"8085",'
            '"claim_ids":["a1"]}]}\n```')
        self.assertEqual(err, "")
        self.assertEqual(len(bullets), 1)

    def test_garbage(self):
        bullets, err = L.parse_output("抱歉，我无法完成。")
        self.assertEqual(err, "bad_json")
        self.assertEqual(bullets, [])


class RenderTest(unittest.TestCase):
    def test_candidates_attach_claim_text(self):
        dossier = {
            "subject": "qwen3",
            "predicates": [{
                "predicate": "port", "value": "8085", "claim_id": "a1",
                "variants": [{"value": "8085", "claim_id": "a1"}],
            }],
            "conflicts": [], "history_rows": [],
        }
        cands = L.candidates(dossier, CANDS)
        self.assertTrue(cands)
        self.assertEqual(cands[0]["claim"], "qwen3 的 port 为 8085")

    def test_render_keeps_claim_id(self):
        text = L.render_page(
            "qwen3",
            [{"text": "qwen3 的 port 为 8085", "claim_id": "a1", "predicate": "port"}],
            {"generated_at": "2026-11-27 15:00:00", "model": "m",
             "input_hash": "h", "candidates": 1,
             "dropped_total": 0, "dropped_desc": ""})
        self.assertIn("`a1`", text)
        self.assertIn("没有改写原文", text)


if __name__ == "__main__":
    unittest.main()
