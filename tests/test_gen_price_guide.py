"""web/price_guide.js が web/soba.json の生成物のままかを固定する。

price_guide.js を手で直すと soba.json（Python 側の入力）とズレるため、
`gen_price_guide.py --check` が 0 を返すことをテストで見張る。

実行:
    python3 -I -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import gen_price_guide  # noqa: E402
import soba  # noqa: E402

GEN_PY = os.path.join(BASE_DIR, "gen_price_guide.py")
PRICE_GUIDE_JS = os.path.join(BASE_DIR, "web", "price_guide.js")


class GenPriceGuideTest(unittest.TestCase):
    def test_check_matches_committed_file(self):
        proc = subprocess.run([sys.executable, "-I", GEN_PY, "--check"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         "web/price_guide.js が soba.json の生成物とズレている:\n"
                         + proc.stderr.decode("utf-8", "replace")[:2000])

    def test_render_is_deterministic(self):
        entries = soba.load_soba()
        self.assertEqual(gen_price_guide.render(entries), gen_price_guide.render(entries))

    def test_render_equals_live_file(self):
        with open(PRICE_GUIDE_JS, encoding="utf-8") as f:
            live = f.read()
        self.assertEqual(gen_price_guide.render(soba.load_soba()), live)

    def test_match_soba_function_is_untouched(self):
        # フロントの判定ロジックは生成テンプレート側に文字どおり持っている
        with open(PRICE_GUIDE_JS, encoding="utf-8") as f:
            live = f.read()
        for needle in ("function matchSoba(title, hasSize){",
                       'const t=(title||"").replace(/\\s+/g,"");',
                       'const bonus=(hasSize && e.cat==="ring")?100:0;',
                       "if(score>bestLen){ bestLen=score; best=e; }",
                       "function sobaRange(s){",
                       "const CAT_LABEL = {necklace:"):
            self.assertIn(needle, live)
            self.assertIn(needle, gen_price_guide.TAIL + gen_price_guide.HEADER)

    def test_generated_js_exposes_ids(self):
        with open(PRICE_GUIDE_JS, encoding="utf-8") as f:
            live = f.read()
        self.assertIn("const SOBA_BY_ID = Object.fromEntries(SOBA.map(e=>[e.id,e]));", live)
        self.assertIn("自動生成", live.split("\n", 3)[2])

    def _reject(self, entries):
        """不正な soba.json からは price_guide.js を生成しない（fail-closed）"""
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False)
        out = os.path.join(tempfile.mkdtemp(prefix="gen_reject_"), "price_guide.js")
        try:
            proc = subprocess.run([sys.executable, "-I", GEN_PY, "--soba", path,
                                   "--out", out],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=60)
            self.assertEqual(proc.returncode, 1, proc.stdout.decode("utf-8", "replace"))
            self.assertFalse(os.path.exists(out), "不正な入力から生成してしまった")
        finally:
            os.unlink(path)

    def _entry(self, **kw):
        e = {"id": "a", "en": "A", "jp": "エーエーエー", "cat": "necklace", "family": "a",
             "aliases": [], "price": "¥1,000", "point": "x", "img": "https://x/a.jpg"}
        e.update(kw)
        return e

    def test_rejects_non_string_field(self):
        # jp が null の相場表からは生成しない（ブラウザ側 matchSoba が例外で止まるため）
        self._reject([self._entry(jp=None)])
        self._reject([self._entry(price=1000)])
        self._reject([self._entry(img="")])

    def test_rejects_unknown_category(self):
        self._reject([self._entry(cat="watch")])

    def test_rejects_duplicate_id(self):
        self._reject([self._entry(), self._entry()])

    def test_out_option_does_not_touch_live_file(self):
        with open(PRICE_GUIDE_JS, "rb") as f:
            before = f.read()
        tmpdir = tempfile.mkdtemp(prefix="gen_price_guide_")
        try:
            out = os.path.join(tmpdir, "price_guide.js")
            self.assertEqual(gen_price_guide.main(["--out", out]), 0)
            with open(out, "rb") as f:
                self.assertEqual(f.read(), before)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        with open(PRICE_GUIDE_JS, "rb") as f:
            self.assertEqual(f.read(), before)


if __name__ == "__main__":
    unittest.main()
