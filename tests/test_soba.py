"""soba.py（相場表の単一ソース + タイトル照合の Python 版）のテスト（標準ライブラリのみ）

実行:
    python3 -I -m unittest discover -s tests -v

match_soba は web/price_guide.js の matchSoba の逐語移植。ここでは境界条件を固定し、
JS との実測一致は tests/test_soba_parity.py（node）が担保する。
"""
import json
import os
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import soba  # noqa: E402


def _entry(**kw):
    """正常な1件（これ自体は load_soba の検証を通る）。拒否テストでは1項目だけ壊す"""
    e = {"id": "x", "en": "X", "jp": "エックス", "cat": "necklace", "family": "x",
         "aliases": ["X Sample"], "price": "¥1,000", "point": "備考",
         "img": "https://example.invalid/x.jpg"}
    e.update(kw)
    return e


def _write_json(obj):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    return path


class LoadSobaTest(unittest.TestCase):
    def setUp(self):
        self.entries = soba.load_soba()

    def test_actual_table(self):
        # 相場表を増減したときは意図して更新する（勝手に増減していないかの見張り）
        self.assertEqual(len(self.entries), 70)

    def test_required_keys(self):
        for e in self.entries:
            for k in soba.REQUIRED_KEYS:
                self.assertIn(k, e, e.get("id"))
            self.assertTrue(e["id"] and isinstance(e["id"], str))
            self.assertIsInstance(e["aliases"], list)
            self.assertIn(e["cat"], ("necklace", "ring", "bracelet", "earring"))

    def test_ids_unique(self):
        ids = [e["id"] for e in self.entries]
        self.assertEqual(len(ids), len(set(ids)))

    def test_family_points_to_existing_id(self):
        ids = {e["id"] for e in self.entries}
        for e in self.entries:
            self.assertIn(e["family"], ids, e["id"])

    def test_family_merges_known_pairs(self):
        # 画像で見分けられない集合は同じ family（docs/soba_families.md）
        f = {e["id"]: e["family"] for e in self.entries}
        self.assertEqual(f["open-heart"], f["open-heart-xs-11mm"])
        self.assertEqual(f["open-heart"], f["open-heart-xs-7mm"])
        self.assertEqual(f["infinity-narrow"], f["infinity-wide"])
        # 見分けられるものは分ける
        self.assertNotEqual(f["open-heart"], f["open-heart-ring"])
        self.assertNotEqual(f["interlocking"], f["interlocking-triple"])

    def test_cache_reuses_object(self):
        self.assertIs(soba.load_soba(), soba.load_soba())

    def _reject(self, entries, needle):
        """不正な相場表は ValueError。理由（何が悪いか）までを固定する"""
        p = _write_json(entries)
        try:
            with self.assertRaises(ValueError) as cm:
                soba.load_soba(p)
            self.assertIn(needle, str(cm.exception))
        finally:
            os.unlink(p)

    def test_baseline_entry_is_valid(self):
        # 共通 fixture 自体は正常（拒否テストが「壊した項目」で落ちていることの保証）
        p = _write_json([_entry(id="a", family="a")])
        try:
            self.assertEqual(len(soba.load_soba(p)), 1)
        finally:
            os.unlink(p)

    def test_rejects_duplicate_id(self):
        self._reject([_entry(id="a", family="a"), _entry(id="a", family="a")],
                     "id 重複")

    def test_rejects_missing_key(self):
        bad = _entry(id="a", family="a")
        del bad["price"]
        self._reject([bad], "price が無い")

    def test_rejects_unknown_family(self):
        self._reject([_entry(id="a", family="nope")],
                     "family nope が存在しない id を指している")

    def test_rejects_empty_text_fields(self):
        for key in ("en", "jp", "cat", "price", "point", "img"):
            self._reject([_entry(id="a", family="a", **{key: ""})],
                         "%s が空でない文字列でない" % key)

    def test_rejects_non_string_field(self):
        self._reject([_entry(id="a", family="a", price=1000)],
                     "price が空でない文字列でない")

    def test_rejects_unknown_category(self):
        self._reject([_entry(id="a", family="a", cat="watch")], "cat が不正")


class MatchSobaTest(unittest.TestCase):
    def mid(self, title, has_size=False):
        e = soba.match_soba(title, has_size)
        return e["id"] if e else None

    def test_short_words_rejected(self):
        # 「キス」「カデナ」は合計4文字未満 → 誤マッチ防止で不採用
        self.assertIsNone(self.mid("ティファニー キス ネックレス"))
        self.assertIsNone(self.mid("ティファニー カデナ ペンダント"))

    def test_basic_match(self):
        self.assertEqual(self.mid("ティファニー オープンハート ネックレス"), "open-heart")

    def test_longest_match_wins(self):
        self.assertEqual(self.mid("ティファニー オープンハート 11mm"), "open-heart-xs-11mm")
        self.assertEqual(self.mid("ティファニー リターントゥーハート ボールチェーン"),
                         "rtt-heart-ball-chain")

    def test_ring_bonus_with_size(self):
        t = "ティファニー ティアドロップ リング ピアス セット"
        # 号数なし: 同点（どちらも10文字）→ 配列で先に出るリングが勝つ
        self.assertEqual(self.mid(t, False), "teardrop-ring")
        # 号数あり: リングに +100
        self.assertEqual(self.mid(t, True), "teardrop-ring")

    def test_ring_bonus_beats_longer_non_ring(self):
        entries = [
            _entry(id="long-necklace", jp="アイウエオカキクケコ", cat="necklace", family="long-necklace"),
            _entry(id="short-ring", jp="アイウエ", cat="ring", family="short-ring"),
        ]
        t = "アイウエオカキクケコ 12号"
        self.assertEqual(soba.match_soba(t, False, entries)["id"], "long-necklace")
        self.assertEqual(soba.match_soba(t, True, entries)["id"], "short-ring")

    def test_tie_keeps_first_in_array_order(self):
        entries = [
            _entry(id="first", jp="アイウエオ", family="first"),
            _entry(id="second", jp="アイウエオ", family="second"),
        ]
        self.assertEqual(soba.match_soba("アイウエオ", False, entries)["id"], "first")

    def test_whitespace_in_title_is_ignored(self):
        # 語の**途中**に空白を挟む＝除去が効かないと一致しない形で見る（JS の \s 相当）
        for sep in (" ", "\u3000", "\t", "\n", "\u00a0", "\u2009", "\ufeff"):
            t = "ティファニー オープン%sハート 11%smm" % (sep, sep)
            self.assertEqual(self.mid(t), "open-heart-xs-11mm", repr(sep))
        # 対照: 空白でない文字を挟むと一致しない（上が素通りでないことの確認）
        self.assertIsNone(self.mid("ティファニー オープン-ハート 11mm"))

    def test_requires_all_words(self):
        # 「オープンハート 11mm」の全語を含まないと不一致（11mm が無い）
        self.assertEqual(self.mid("ティファニー オープンハート"), "open-heart")
        self.assertIsNone(self.mid("ティファニー 11mm"))

    def test_single_char_word_disables_entry(self):
        # jp に1文字の語があるエントリは候補外（「シグネチャークロス コンビ X」の X）
        self.assertEqual(self.mid("ティファニー シグネチャークロス コンビ X"), "sig-cross-combi")

    def test_empty_and_none_title(self):
        self.assertIsNone(self.mid(""))
        self.assertIsNone(soba.match_soba(None, False))

    def test_no_match(self):
        self.assertIsNone(self.mid("ティファニー 指輪", True))


class FamilyAliasTest(unittest.TestCase):
    def test_family_of(self):
        self.assertEqual(soba.family_of("open-heart-xs-7mm"), soba.family_of("open-heart"))
        self.assertIsNone(soba.family_of("no-such-id"))

    def test_normalize(self):
        self.assertEqual(soba.normalize("Ｔ＆Ｃｏ."), "tandco")
        self.assertEqual(soba.normalize("T & Co"), "tandco")
        self.assertEqual(soba.normalize(" Open  Heart "), "openheart")
        self.assertEqual(soba.normalize("オープンハート　１１ｍｍ"), "オープンハート11mm")
        self.assertEqual(soba.normalize(None), "")
        self.assertEqual(soba.normalize(""), "")

    def test_alias_index_maps_to_family(self):
        idx = soba.alias_index()
        self.assertEqual(idx[soba.normalize("Elsa Peretti Open Heart")],
                         soba.family_of("open-heart"))
        # 表記ゆれ（全角・空白・大小文字）でも同じキーに寄る
        self.assertEqual(idx[soba.normalize("elsa  peretti　open heart")],
                         soba.family_of("open-heart"))
        # en / jp も別名として引ける
        self.assertEqual(idx[soba.normalize("Hook & Eye Ring")],
                         soba.family_of("hook-and-eye-ring"))

    def test_alias_index_drops_ambiguous(self):
        entries = [
            _entry(id="a", en="A", jp="エーエー", family="a", aliases=["Return to Tiffany"]),
            _entry(id="b", en="B", jp="ビービー", family="b", aliases=["return  to  tiffany"]),
        ]
        idx = soba.alias_index(entries)
        self.assertNotIn(soba.normalize("Return to Tiffany"), idx)
        self.assertEqual(idx[soba.normalize("A")], "a")

    def test_real_table_has_no_ambiguous_alias(self):
        entries = soba.load_soba()
        buckets = {}
        for e in entries:
            for raw in [e["en"], e["jp"]] + e["aliases"]:
                buckets.setdefault(soba.normalize(raw), set()).add(e["family"])
        bad = {k: sorted(v) for k, v in buckets.items() if len(v) > 1}
        self.assertEqual(bad, {}, "複数 family に割れる別名は family 固有に書き換える")


if __name__ == "__main__":
    unittest.main()
