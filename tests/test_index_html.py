"""web/index.html の静的検査（公開される唯一のフロント）。

ブラウザを起動せずに、XSS 対策（esc / safeUrl）・リンク属性・注記文言・
対応ブラウザを下げる新構文が入っていないことを固定する。
launchd が30分毎にこのファイルをそのまま GitHub Pages へ公開するため、
壊れた状態・危ない状態をコミットさせない見張りとして置く。
"""
import os
import re
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

INDEX = os.path.join(BASE_DIR, "web", "index.html")


class IndexHtmlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX, encoding="utf-8") as f:
            cls.html = f.read()
        m = re.search(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", cls.html)
        cls.js = m.group(1) if m else ""

    # ── 画像で検索（Google レンズ） ──
    def test_lens_url_is_encoded_and_sanitized(self):
        self.assertIn("https://lens.google.com/uploadbyurl?url=", self.js)
        line = [l for l in self.js.split("\n") if "lens.google.com" in l][0]
        self.assertIn("encodeURIComponent(", line)
        self.assertIn("&hl=ja", line)
        anchor = [l for l in self.js.split("\n") if 'class="a-lens"' in l][0]
        self.assertIn("esc(safeUrl(lens))", anchor)
        self.assertIn('rel="noopener"', anchor)
        self.assertIn('target="_blank"', anchor)

    def test_lens_uses_original_size_url(self):
        line = [l for l in self.js.split("\n") if "lens.google.com" in l][0]
        self.assertIn('split("?")[0]', line)

    # ── 画像判定バッジ ──
    def test_badges_for_each_tier(self):
        for needle in ('it.img_tier==="high"', 'it.img_tier==="mid"',
                       'it.img_tier==="conflict"', "sig-img", "sig-imgmid",
                       "画像判定 ", "画像判定候補 ", "⚠ 画像判定 不一致（要確認）",
                       "幅・サイズ要確認"):
            self.assertIn(needle, self.html, needle)

    def test_badge_text_is_escaped(self):
        block = self.js.split("let imgsig=")[1].split("const cls=")[0]
        self.assertIn("esc(name)", block)
        self.assertIn("esc(it.img_price)", block)
        # タイトル判定があるときは画像判定を出さない（二重表示の防止）
        self.assertIn("if(!soba && it.img_tier)", block)

    def test_img_pages_rendering_is_gone(self):
        # Vision 廃止で「同じ画像のページ」は無くなった（CSS も含めて残骸なし）
        self.assertNotIn("img_pages", self.html)
        self.assertNotIn("imgpages", self.html)
        self.assertNotIn("同じ画像のページ", self.html)

    def test_conflict_tooltip_names_both_models(self):
        self.assertNotIn("Googleの検出", self.html)
        self.assertIn("Gemini と Claude の判定が食い違っています", self.js)

    def _removed_test_img_pages_links_are_escaped(self):
        block = self.js.split("const links=")[1].split("imgpages=`")[0]
        self.assertIn("esc(safeUrl(", block)
        self.assertIn("rel=\"noopener\"", block)
        self.assertIn("slice(0,3)", self.js)

    def test_line_name_comes_from_soba_by_id(self):
        self.assertIn("SOBA_BY_ID[it.img_line]", self.js)

    # ── 絞り込み ──
    def test_image_filter_segment_and_state(self):
        self.assertIn('id="segImg"', self.html)
        self.assertIn('state={keyword:""', self.js)
        self.assertIn('img:""', self.js)
        self.assertIn('state.img==="any"', self.js)
        self.assertIn('state.img==="check"', self.js)
        # バッジの表示条件（タイトル判定が無い）と絞り込みを一致させている
        block = self.js.split("if(state.img){")[1].split("return true;")[0]
        self.assertIn("matchSoba(it.title", block)
        self.assertIn('$$("#segImg button")', self.js)

    # ── 相場表パネル ──
    def test_disclaimer_note(self):
        self.assertIn("画像判定は出品画像からのAI推定です。真贋は保証しません。", self.html)

    def test_guide_image_is_fault_tolerant(self):
        row = [l for l in self.js.split("\n") if 'class="grow"' in l][0]
        self.assertIn("onerror=", row)        # gyazo が死んでも壊れ画像を出さない
        self.assertIn('loading="lazy"', row)
        self.assertIn("safeUrl(e.img)", row)

    # ── 互換性・安全 ──
    def test_no_newer_syntax_than_existing(self):
        # 既存は ?? (ES2020) まで。?. や ??= 等を増やさない（古い端末を切り捨てない）
        self.assertNotIn("?.", self.js)
        self.assertNotIn("??=", self.js)
        self.assertNotIn("||=", self.js)
        self.assertNotIn("&&=", self.js)

    def test_no_external_resources(self):
        # 外部CDN・Webフォント・外部JSを増やさない（画像は data/同一ドメインのみ）
        for tag in re.findall(r"<(?:script|link)[^>]*>", self.html):
            m = re.search(r'(?:src|href)="([^"]+)"', tag)
            if m:
                self.assertFalse(m.group(1).startswith("http"), tag)

    # ── 休眠機能を見せない（2026-10-21 監査1） ──────────────────
    def test_judge_filter_and_note_have_ids(self):
        self.assertIn('id="segImg"', self.html)
        self.assertIn('id="imgNote"', self.html)

    def test_judge_ui_is_hidden_without_badges(self):
        # img_tier を持つ item が1件も無ければ、絞り込みも注記も display:none
        self.assertIn("const hasJudge=d.items.some(it=>it.img_tier);", self.js)
        self.assertIn('segImg.style.display=hasJudge?"":"none"', self.js)
        self.assertIn('imgNote.style.display=hasJudge?"":"none"', self.js)

    def test_hidden_judge_filter_is_reset(self):
        # 隠した絞り込みが残って表示0件にならないよう state.img を戻す
        self.assertIn('if(!hasJudge && state.img){', self.js)
        self.assertIn('state.img="";', self.js)
        # 判定の有無を見てから絞り込みをかける（順序が逆だと0件になる）
        self.assertLess(self.js.index("const hasJudge="),
                        self.js.index("RENDERED=filterSort("))

    def test_single_inline_script(self):
        self.assertEqual(len(re.findall(r"<script(?![^>]*\bsrc=)", self.html)), 1)
        self.assertIn('<script src="price_guide.js"></script>', self.html)

    def test_lens_button_is_full_width_row(self):
        # 3列はカード幅(約135px)でラベルが折り返したため、2列＋全幅2段目にしている
        css = self.html.split("<script")[0]
        self.assertIn(".acts{display:grid;grid-template-columns:1fr 1.1fr", css)
        self.assertIn(".acts .a-lens{grid-column:1 / -1}", css)


if __name__ == "__main__":
    unittest.main()
