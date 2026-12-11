"""validate_judge.py（出荷前検証の集計とレポート）のテスト。API は呼ばない。

「高」の適合率だけでなく、見本画像の枚数分布・見本0枚による降格件数・
降格前の適合率まで出ることを固定する（REQUIRE_REFS_FOR_HIGH の影響を人が判断できるように）。
"""
import json
import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import image_judge  # noqa: E402
import validate_judge as vj  # noqa: E402


def row(rid, tier, title_line, final_line, refs=2, capped=None, status="ok", conf=90,
        gemini_line=None, gemini_conf=88, gemini_model=None):
    ai = {"is_tiffany": True, "line": final_line or "none", "confidence": conf,
          "refs": refs}
    if capped:
        ai["capped_reason"] = capped
    return {"id": rid, "title_line": title_line, "final_line": final_line,
            "final_tier": tier, "ai_conf": conf, "ai_line": final_line,
            "gemini_line": gemini_line if gemini_line is not None else final_line,
            "gemini_conf": gemini_conf,
            "gemini_is_tiffany": 1,
            "gemini_model": gemini_model or image_judge.GEMINI_MODEL,
            "ai_json": json.dumps(ai), "status": status, "error": None,
            "error_detail": None}


class SummarizeTest(unittest.TestCase):
    def enrich(self, rows):
        """collect_rows と同じ後処理（ai_json の展開）を通す"""
        for r in rows:
            ai = json.loads(r["ai_json"])
            r["refs"] = int(ai.get("refs") or 0)
            r["capped_reason"] = ai.get("capped_reason")
            r["tier_before_cap"] = ("high" if r["capped_reason"] == "no_reference_images"
                                    else r["final_tier"])
        return rows

    def test_precision_counts_only_high(self):
        rows = self.enrich([
            row("a", "high", "kiss", "kiss"),
            row("b", "high", "kiss", "apple"),          # 誤り
            row("c", "mid", "kiss", "kiss"),            # 中は適合率に入れない
        ])
        s = vj.summarize(rows)
        self.assertEqual(len(s["high"]), 2)
        self.assertAlmostEqual(s["precision"], 0.5)
        self.assertEqual(len(s["wrong"]), 1)

    def test_refs_histogram_and_capped(self):
        rows = self.enrich([
            row("a", "mid", "kiss", "kiss", refs=0, capped="no_reference_images"),
            row("b", "mid", "kiss", "apple", refs=0, capped="no_reference_images"),
            row("c", "high", "kiss", "kiss", refs=3),
        ])
        s = vj.summarize(rows)
        self.assertEqual(s["refs_hist"], {0: 2, 3: 1})
        self.assertEqual(len(s["capped"]), 2)
        # 降格前なら「高」は3件で、適合率は 2/3
        self.assertEqual(len(s["pre_high"]), 3)
        self.assertAlmostEqual(s["pre_precision"], 2.0 / 3.0)
        self.assertAlmostEqual(s["precision"], 1.0)      # 降格後の「高」は1件で正解

    def test_errors_are_separated(self):
        rows = self.enrich([row("a", None, "kiss", None, status="error")])
        s = vj.summarize(rows)
        self.assertEqual(len(s["errors"]), 1)
        self.assertEqual(s["ok"], [])
        self.assertIsNone(s["precision"])


class VerdictTest(unittest.TestCase):
    def rows(self, ok_n, err_n, correct=True):
        out = [row("ok%d" % i, "high", "kiss", "kiss" if correct else "apple")
               for i in range(ok_n)]
        out += [row("er%d" % i, None, "kiss", None, status="error")
                for i in range(err_n)]
        return SummarizeTest().enrich(out)

    def test_one_correct_and_99_errors_is_undecidable(self):
        # 1件正解＋99件 error を「合格」と読み違えない
        s = vj.summarize(self.rows(1, 99))
        judge, why = vj.verdict(s, 100)
        self.assertEqual(judge, "判定不能")
        self.assertIn("評価完了", why)

    def test_enough_samples_and_precision_passes(self):
        judge, _ = vj.verdict(vj.summarize(self.rows(60, 0)), 60)
        self.assertEqual(judge, "合格")

    def test_low_precision_is_failure_not_undecidable(self):
        judge, why = vj.verdict(vj.summarize(self.rows(60, 0, correct=False)), 60)
        self.assertEqual(judge, "不合格")
        self.assertIn("適合率", why)

    def test_high_error_rate_is_undecidable(self):
        # 完了60件・エラー40件＝エラー率40%（要求件数は満たす）→ 判定不能
        judge, why = vj.verdict(vj.summarize(self.rows(60, 40)), 60)
        self.assertEqual(judge, "判定不能")
        self.assertIn("エラー率", why)

    def test_too_few_of_requested_is_undecidable(self):
        judge, why = vj.verdict(vj.summarize(self.rows(55, 0)), 100)
        self.assertEqual(judge, "判定不能")
        self.assertIn("要求", why)

    def test_no_high_is_undecidable(self):
        rows = SummarizeTest().enrich(
            [row("m%d" % i, "mid", "kiss", "kiss", refs=0,
                 capped="no_reference_images") for i in range(60)])
        judge, why = vj.verdict(vj.summarize(rows), 60)
        self.assertEqual(judge, "判定不能")
        self.assertIn("「高」が0件", why)

    def test_report_shows_verdict(self):
        s = vj.summarize(self.rows(1, 99))
        text, passed = vj.render_report(s, {"ts": "t", "model": "sonnet", "seed": 1,
                                            "run_id": "r", "requested": 100})
        self.assertFalse(passed)
        self.assertIn("判定不能", text)


class ReportTest(unittest.TestCase):
    def pad(self, rows, total=60):
        """母数の足切り（50件以上）を満たすため、正解の「高」で埋める"""
        rows = list(rows)
        for i in range(total - len(rows)):
            rows.append(row("pad%d" % i, "high", "kiss", "kiss"))
        return rows

    def render(self, rows, requested=60):
        s = vj.summarize(SummarizeTest().enrich(self.pad(rows)))
        return vj.render_report(s, {"ts": "20261019-200000", "model": "sonnet",
                                    "seed": 1, "run_id": "val-test",
                                    "requested": requested})

    def test_pass_when_precision_is_high(self):
        text, passed = self.render([row("a", "high", "kiss", "kiss"),
                                    row("b", "high", "apple", "apple")])
        self.assertTrue(passed)
        self.assertIn("100.0%", text)
        self.assertIn("合格", text)
        self.assertIn("run_id: val-test", text)

    def test_fail_and_show_examples(self):
        text, passed = self.render(
            [row("a", "high", "kiss", "apple")] +
            [row("w%d" % i, "high", "kiss", "apple") for i in range(10)])
        self.assertFalse(passed)
        self.assertIn("不合格", text)
        self.assertIn("| a |", text)       # 誤判定の例が出る

    def test_reports_reference_image_stats(self):
        text, _ = self.render([
            row("a", "mid", "kiss", "kiss", refs=0, capped="no_reference_images"),
            row("b", "high", "kiss", "kiss", refs=4)])
        self.assertIn("見本枚数の分布", text)
        self.assertIn("0枚=1件", text)
        self.assertIn("4枚=1件", text)
        self.assertIn("見本0枚で「高」→「中」に落とした件数: 1", text)
        self.assertIn("降格前の「高」: 60件", text)

    def test_reports_gemini_breakdown(self):
        text, _ = self.render([
            row("a", "high", "kiss", "kiss"),                       # 一致
            row("b", "mid", "kiss", "kiss", gemini_line="apple"),   # 不一致
            row("c", "mid", "kiss", "kiss", gemini_line="none"),    # 棄権
            row("d", "mid", "kiss", "kiss", gemini_conf=30),        # 一致だが確信不足
            row("e", "high", "kiss", "kiss",
                gemini_model=image_judge.GEMINI_FALLBACK_MODEL)])   # 軽いモデル
        self.assertIn("Gemini（第2票・無料枠）", text)
        self.assertIn("不一致 1", text)
        self.assertIn("none 1", text)
        self.assertIn("効かなかった: 1件", text)
        self.assertIn("%s=1件" % image_judge.GEMINI_FALLBACK_MODEL, text)
        self.assertIn("切り替わった件数: 1", text)

    def test_codex_report_names_primary_vote_and_separates_model_provenance(self):
        s = vj.summarize(SummarizeTest().enrich(self.pad([
            row("a", "high", "kiss", "kiss")
        ])))
        text, _ = vj.render_report(s, {
            "ts": "t", "model": "codex:gpt-5.6-sol", "seed": 1,
            "run_id": "val-codex", "requested": 60})
        self.assertIn("主票経路: Codex主票", text)
        self.assertIn("model_requested: gpt-5.6-sol", text)
        self.assertIn("model_observed: 未観測", text)
        self.assertIn("Codex主票 と一致", text)
        self.assertNotIn("Claude と一致", text)

    def test_gemini_stats_counts_votes(self):
        rows = [row("a", "high", "kiss", "kiss"),
                row("b", "high", "kiss", "kiss", gemini_line="apple"),
                row("c", "mid", "kiss", "kiss", gemini_line="none"),
                row("d", None, "kiss", None, status="exhausted")]
        rows[3]["gemini_line"] = None
        g = vj.gemini_stats(rows)
        self.assertEqual((g["voted"], g["agreed"], g["disagreed"], g["abstained"]),
                         (3, 1, 1, 1))
        self.assertEqual(g["exhausted"], 1)

    def test_report_shows_ambiguous_and_switches(self):
        s = vj.summarize(SummarizeTest().enrich(
            [row("a%d" % i, "high", "kiss", "kiss") for i in range(60)]))
        text, _ = vj.render_report(s, {"ts": "t", "model": "sonnet", "seed": 1,
                                       "run_id": "r", "requested": 60,
                                       "ambiguous": 7, "switches": 2,
                                       "gemini_model": "gemini-3.5-flash-lite"})
        self.assertIn("### 正解ラベル", text)
        self.assertIn("母集団から外した件数**: 7", text)
        self.assertIn("この実行でのモデル切替: 2回", text)
        self.assertIn("gemini-3.5-flash-lite", text)

    def test_budget_is_separate_from_auto(self):
        self.assertNotEqual(vj.BUDGET_PATH, image_judge.BUDGET_PATH)
        self.assertIn("validate_budget.json", vj.BUDGET_PATH)

    def test_wrong_table_shows_gemini_columns(self):
        text, _ = self.render([row("a", "high", "kiss", "apple", gemini_line="apple")])
        self.assertIn("| gemini_line | gemini_conf |", text)
        self.assertIn("| a |", text)

    def test_no_key_exits_two(self):
        orig = image_judge.read_api_key
        image_judge.read_api_key = lambda *_a, **_k: ""
        try:
            self.assertEqual(vj.main(["--n", "1"]), 2)
        finally:
            image_judge.read_api_key = orig


if __name__ == "__main__":
    unittest.main()
