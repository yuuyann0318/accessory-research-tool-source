"""web/index.html の静的検査（公開される唯一のフロント）。

ブラウザを起動せずに、XSS 対策（esc / safeUrl）・リンク属性・注記文言・
対応ブラウザを下げる新構文が入っていないことを固定する。
launchd が30分毎にこのファイルをそのまま GitHub Pages へ公開するため、
壊れた状態・危ない状態をコミットさせない見張りとして置く。
画面の仕様は docs/specs/002-ui-redesign-port.md。
"""
import os
import json
import re
import shutil
import subprocess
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
        cls.css = cls.html.split("<script")[0]
        cls.lines = cls.js.split("\n")

    def line_with(self, needle):
        hits = [l for l in self.lines if needle in l]
        self.assertTrue(hits, needle)
        return hits

    # ── エスケープ・リンク ──
    def test_interpolated_data_is_escaped(self):
        # 出品・相場表・データから来る値を ${...} で出すときは、必ず esc() を通す
        fields = (r"\.title\b", r"\.jp\b", r"\.en\b", r"\.price\b", r"\.point\b", r"\.warning\b",
                  r"\.img_price\b", r"\.img_line\b", r"\.condition\b", r"\.keyword\b", r"\.id\b")
        for expr in re.findall(r"\$\{([^{}]*)\}", self.js):
            for f in fields:
                if re.match(r"\s*(o|e|it|x|DATA)" + f + r"\s*$", expr):
                    self.fail("esc() を通さずに出している: ${" + expr + "}")
        # 途中で関数を通す値も、最後に esc() を通す（関数を通しても安全にはならない）
        data_like = re.compile(r"\b(o|e|it|x|DATA)\.(title|jp|en|price|point|warning|img_price|img_line|condition|keyword)\b"
                               r"|cleanTitle\(|lineName\(|\btitle\(\)")
        for expr in re.findall(r"\$\{([^{}]*)\}", self.js):
            e = expr.strip()
            if data_like.search(e) and not e.startswith("esc("):
                self.fail("esc() を通さずに出している: ${" + e + "}")
        for needle in ("esc(o.title)", "esc(DATA.warning)", "esc(cleanTitle(o.title))", "esc(lineName(o))",
                       "<h1>${esc(title())}</h1>", "${esc(c[1])} ×</button>", "<td>${esc(x[1])}</td>"):
            self.assertIn(needle, self.js, needle)

    def test_href_and_src_go_through_safe_url(self):
        found = re.findall(r'(?:href|src)="\$\{([^}]*)\}', self.js)
        self.assertTrue(found)
        for expr in found:
            self.assertTrue(expr.startswith("esc(safeUrl("), expr)
        # 文字列の組み立て以外で、ページの移動や新しい窓を作らない
        for s in ("window.open(", "location.href=", "location.assign(", "location.replace(", ".href=", ".src=",
                  "innerHTML+=", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(s, self.js, s)

    def test_new_tab_links_have_noopener(self):
        tags = [t for t in re.findall(r"<a [^>]*>", self.js) if 'target="_blank"' in t]
        self.assertTrue(tags)
        for tag in tags:
            self.assertIn('rel="noopener"', tag)

    def test_safe_url_only_allows_http(self):
        self.assertIn('function safeUrl(u){return /^https?:\\/\\//i.test(u||"")?u:"#";}', self.js)

    # ── 画像で検索（Google レンズ） ──
    def test_lens_url_is_encoded_and_uses_original_size(self):
        line = self.line_with("lens.google.com")[0]
        self.assertIn("encodeURIComponent(", line)
        self.assertIn('split("?")[0]', line)
        self.assertIn("&hl=ja", line)

    # ── 画像判定（AIの推定） ──
    def test_judge_badges_and_wording(self):
        for needle in ('o.img_tier==="high"', 'o.img_tier==="mid"', 'o.img_tier==="conflict"',
                       "sig-img", "sig-imgmid", "画像判定 ${esc(name)}", "画像判定候補 ${esc(name)}",
                       "参考相場 ${esc(o.img_price)}", "⚠ 画像判定 不一致（要確認）", "幅・サイズ要確認",
                       "Gemini と Claude の判定が食い違っています"):
            self.assertIn(needle, self.js, needle)
        self.assertNotIn("Googleの検出", self.html)
        for s in ("img_pages", "imgpages", "同じ画像のページ"):
            self.assertNotIn(s, self.html, s)

    def test_judge_badge_and_filter_use_same_rule(self):
        # タイトルから相場に当てはまらない出品にだけ出す。カードと絞り込みは同じ関数で決める
        self.assertIn("const judgeShown=o=>!!o.img_tier&&!o._tm;", self.js)
        self.assertIn("o._tm=matchSoba(o.title,o.ring_size!=null);", self.js)
        self.assertIn("if(!judgeShown(o))return", self.js)
        block = self.js.split("if(S.img){")[1].split("\n")[0]
        self.assertIn("judgeShown(o)", block)
        self.assertIn("SOBA_BY_ID[o.img_line]", self.js)

    def test_judge_ui_is_hidden_without_badges(self):
        self.assertIn('id="segImg" ${hasJudge?"":"hidden"}', self.js)
        self.assertIn('id="imgNote"', self.js)
        self.assertIn("画像判定は出品画像からのAI推定です。真贋は保証しません。", self.js)
        self.assertIn("const hasJudge=DATA.items.some(o=>o.img_tier);", self.js)
        # 隠した絞り込みが効いたままで0件にならないよう、絞り込む前に戻す
        reset = 'if(!hasJudge&&S.img)S.img="";'
        self.assertIn(reset, self.js)
        self.assertLess(self.js.index(reset), self.js.index("const both=filteredBoth()"))

    # ── 今の画面から引き継ぐもの（002 の 3.8） ──
    def test_mobile_data_switch(self):
        self.assertIn('const MOBILE=window.matchMedia("(max-width:640px)").matches;', self.js)
        self.assertNotIn("max-width:600px", self.html)   # スマホの境目は 640px にそろえる
        # ヘッダーの「お気に入り」「特集」を隠す幅と、メニュー（≡）を出す幅をそろえる（601〜640pxで両方消えない）
        block = self.css.split("@media(max-width:640px){", 1)[1].split("\n}", 1)[0]
        self.assertIn("#favTop,#featTop{display:none}", block)
        self.assertIn("@media(min-width:641px){.hwrap{display:none}}", self.css)
        self.assertIsNone(re.search(r"min-width:6(0[0-9]|[1-3][0-9])px", self.css))
        self.assertIn('const DATA_URL=MOBILE?"data.mobile.json":"data.json";', self.js)
        self.assertIn("スマホは新着1,500件から表示", self.js)

    def test_favorites_keep_current_storage(self):
        # 今の画面の ☆ をそのまま引き継ぐ（保存先も形も同じ）
        self.assertIn('load(localStorage,"yahoo_fav",{})', self.js)
        self.assertIn('store(localStorage,"yahoo_fav",FAV)', self.js)
        self.assertIn("FAV[id]=true", self.js)

    def test_storage_keys_are_production_names(self):
        self.assertNotIn("proto2_", self.html)
        keys = re.findall(r'(?:localStorage|sessionStorage),"([^"]+)"', self.js)
        self.assertTrue(keys)
        for key in keys:
            self.assertTrue(key.startswith("yahoo_"), key)

    def test_timers_warning_and_load_error(self):
        self.assertIn("setInterval(()=>{if(!document.hidden&&DATA)tickRemaining();},30000);", self.js)
        self.assertIn("setInterval(()=>{if(!document.hidden)refresh();},600000);", self.js)
        self.assertIn("esc(DATA.warning)", self.js)
        self.assertIn("データを読み込めませんでした。ページを開き直してください。", self.js)
        self.assertIn("fmtTime(DATA.generated_at)", self.js)

    def test_unknown_condition_goes_to_used_tab(self):
        self.assertIn('o._used=o.condition!=="新品・未使用";', self.js)
        self.assertIn("状態不明", self.js)

    def test_default_sort_is_new(self):
        self.assertIn('sort:"new",page:1}', self.js)

    # ── 利益の計算は1つ（002 の 3.4） ──
    def test_single_profit_formula(self):
        self.assertIn("const FEE_RATE=0.10, SHIP=180;", self.js)
        self.assertIn("function mercari(sell){const fee=Math.floor(sell*FEE_RATE);return {fee:fee,net:sell-fee-SHIP};}", self.js)
        self.assertEqual(self.js.count("function mercari("), 1)
        self.assertEqual(self.js.count("FEE_RATE"), 2)   # 定義と mercari の中だけ。別の式を作らない
        self.assertIn("mercari(o._range.min).net-o._total", self.js)

    # ── 仮の機能・試作の仕掛けを持ち込まない（002 の 3.7・3.9） ──
    def test_no_provisional_features(self):
        for word in ("講師", "お知らせ", "レベル", "試作", "_fav0", "sprite_index", "lines_index",
                     "lines.jpg", "loom"):
            self.assertNotIn(word, self.html, word)

    def test_search_box_and_ime(self):
        # 日本語入力の確定の Enter で検索しない。条件を変えたら検索窓の文字も合わせる
        self.assertIn("if(e.isComposing||e.keyCode===229)return;", self.js)
        self.assertGreaterEqual(self.js.count('$("#q").value=S.q||"";'), 2)

    def test_reload_keeps_old_data_on_bad_data(self):
        self.assertIn("catch(err){DATA=keep[0];ITEMS=keep[1];BYID=keep[2];throw err;}", self.js)

    def test_load_failure_retries(self):
        # 最初の読み込みに失敗しても、10分ごとに読み直して直る（今の画面と同じ）
        self.assertIn("setInterval(()=>{if(!document.hidden)refresh();},600000);", self.js)

    def test_no_contact_guidance_yet(self):
        # 相談窓口の案内は、窓口を確かめるまで出さない（仕様書002のあとでやること）
        for word in ("LINEで", "個別相談"):
            self.assertNotIn(word, self.html, word)

    def test_detail_cost_is_blank_when_shipping_unknown(self):
        self.assertIn('calcForm("c",sell,o._total==null||o._ship==null?"":o._total,"1000")', self.js)

    def test_search_keeps_current_tab(self):
        self.assertIn("Object.assign(S,BLANK,{lines:[],cond:S.cond},p);", self.js)

    def test_no_names_in_comments(self):
        # 公開されるファイルに、人や他社の名前を含む作業メモを残さない
        # 人の名前に付く「さん」や、作業メモの「FB」が残っていないこと（名前そのものはここにも書かない）
        for word in ("さん", "FB"):
            self.assertNotIn(word, self.html, word)

    # ── 互換性・安全 ──
    def test_no_newer_syntax_than_existing(self):
        # 古い端末を切り捨てない。?. や ??= 等、正規表現の後読み・名前付きグループを使わない
        for s in ("?.", "??=", "||=", "&&=", "(?<", ".at(", "replaceAll(", "structuredClone(", "findLast(",
                  ".hasOwn(", "toSorted(", "catch{"):
            self.assertNotIn(s, self.js, s)

    def test_no_css_that_breaks_old_safari(self):
        css = re.sub(r"@supports[^{]*\{[^{}]*\{[^{}]*\}\s*\}", "", self.css)   # @supports で囲んだものは除く
        for s in (":has(", "aspect-ratio", "inset:", "overflow-x:clip"):
            self.assertNotIn(s, css, s)

    def test_no_external_resources(self):
        # 外部CDN・Webフォント・外部JSを増やさない（外から読むのは画像だけ）
        for tag in re.findall(r"<(?:script|link)[^>]*>", self.html):
            m = re.search(r'(?:src|href)="([^"]+)"', tag)
            if m:
                self.assertFalse(m.group(1).startswith("http"), tag)
        self.assertNotIn("@import", self.css)
        self.assertNotIn("url(http", self.css)

    def test_line_thumbnail_is_fault_tolerant(self):
        line = self.line_with("safeUrl(e.img)")[0]
        self.assertIn("onerror=", line)
        self.assertIn('loading="lazy"', line)
        self.assertIn("esc(safeUrl(e.img))", line)

    def test_line_photo_from_listing_is_safe(self):
        # 仕様書006：ラインの小さい写真に出す出品の写真も、安全な住所だけを読み、読めなければ隠す（読み先は書き換えない）
        line = self.line_with("esc(safeUrl(imgUrl(p)))")[0]
        self.assertIn('loading="lazy"', line)
        self.assertIn("onerror=\"this.style.display='none'\"", line)
        # 左のライン一覧と相場表は、同じ選んだ結果（lineThumb）を使う
        self.assertIn('lineThumb(e.id,"s")', self.js)
        self.assertIn('lineThumb(e.id,"m")', self.js)
        self.assertIn("LINE_PICK=pickLinePhotos(ITEMS);", self.js)

    def test_product_photos_are_lazy(self):
        line = self.line_with("esc(safeUrl(u))")[0]
        self.assertIn('loading="lazy"', line)
        self.assertIn("onerror=", line)

    def test_single_inline_script(self):
        self.assertEqual(len(re.findall(r"<script(?![^>]*\bsrc=)", self.html)), 1)
        self.assertIn('<script src="price_guide.js"></script>', self.html)



@unittest.skipUnless(shutil.which("node"), "node がないので、判定の関数を動かす確認は飛ばす")
class IndexJudgeBehaviorTest(unittest.TestCase):
    """isAcc / unsure を node で実際に動かし、出品タイトルごとの判定を確かめる。"""

    @classmethod
    def setUpClass(cls):
        with open(INDEX, encoding="utf-8") as f:
            js = re.search(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", f.read()).group(1)
        norm = re.search(r"^const norm=.*$", js, re.M).group(0)
        body = js[js.index("/* ── 種類・アクセサリーかどうか"):js.index("/* 画像判定を出す出品")]
        cls.src = norm + "\n" + body

    def run_js(self, expr):
        out = subprocess.run(["node", "-e", self.src + "\nprocess.stdout.write(JSON.stringify(" + expr + "));"],
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def unsure(self, title, cat="ring", jp="サマセット"):
        o = {"title": title, "_soba": {"cat": cat, "jp": jp}, "_range": {"min": 22000, "max": 26000}, "_total": 20000}
        return self.run_js("unsure(%s)" % json.dumps(o, ensure_ascii=False))

    def test_somerset_is_not_bundle(self):
        self.assertEqual(self.unsure("ティファニー サマセット リング シルバー"), "")
        self.assertEqual(self.unsure("ティファニー サマセット リング 1点もの"), "")
        self.assertEqual(self.unsure("ティファニー サマセット リング 1点限り"), "")

    def test_bundles_are_still_caught(self):
        for t in ("ティファニー リング 2点セット", "ティファニー リング ２点", "ティファニー リング 10点",
                  "ティファニー まとめ リング", "ティファニー サマセット リング セット"):
            self.assertEqual(self.unsure(t), "まとめ売り", t)

    def test_review_words(self):
        cases = [
            ("ティファニー オープンハート ネックレス チェーン無し", "necklace", "オープンハート", "チェーンなし"),
            ("ティファニー オープンハート ネックレス チェーン欠品", "necklace", "オープンハート", "チェーンなし"),
            ("ティファニー オープンハート ペンダントのみ", "necklace", "オープンハート", "チェーンなし"),
            ("ティファニー オープンハート ネックレス 18金", "necklace", "オープンハート", "素材が違う可能性"),
            ("ティファニー オープンハート ネックレス Ｋ１８", "necklace", "オープンハート", "素材が違う可能性"),
            ("ティファニー オープンハート ネックレス pt950", "necklace", "オープンハート", "素材が違う可能性"),
            ("ティファニー オープンハート ネックレス 二点", "necklace", "オープンハート", "まとめ売り"),
            ("ﾃｨﾌｧﾆｰ ｻﾏｾｯﾄ ﾘﾝｸﾞ", "ring", "サマセット", ""),
            ("ティファニー シルキー リング", "ring", "サマセット", ""),
        ]
        for word in ("ジャンク", "難あり", "訳あり", "破損", "変形", "チェーン切れ", "修理"):
            cases.append(("ティファニー オープンハート ネックレス " + word, "necklace", "オープンハート", "状態に難あり"))
        for t in ("ティファニー風 オープンハート ネックレス", "Tiffanyタイプ オープンハート ネックレス"):
            cases.append((t, "necklace", "オープンハート", "本物でない可能性"))
        for t, cat, jp, want in cases:
            self.assertEqual(self.unsure(t, cat, jp), want, t)

    def test_fullwidth_and_halfwidth_brand_is_accessory(self):
        for t in ("ＴＩＦＦＡＮＹ オープンハート ネックレス", "ﾃｨﾌｧﾆｰ オープンハート ネックレス",
                  "Tiffany オープンハート ネックレス", "ティファニー オープンハート ネックレス"):
            self.assertTrue(self.run_js("isAcc(%s)" % json.dumps({"title": t}, ensure_ascii=False)), t)
        for t in ("ＴＩＦＦＡＮＹ キーリング", "ブルガリ リング"):
            self.assertFalse(self.run_js("isAcc(%s)" % json.dumps({"title": t}, ensure_ascii=False)), t)


@unittest.skipUnless(shutil.which("node"), "node がないので、出品データを通す確認は飛ばす")
class IndexPrepBehaviorTest(unittest.TestCase):
    """相場表（price_guide.js）と画面の準備処理（prep）を node で動かし、カードの言葉・並び替え・件数を確かめる。"""

    @classmethod
    def setUpClass(cls):
        with open(INDEX, encoding="utf-8") as f:
            js = re.search(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", f.read()).group(1)
        with open(os.path.join(BASE_DIR, "web", "price_guide.js"), encoding="utf-8") as f:
            guide = f.read()

        def cut(start, end):
            i = js.index(start)
            return js[i:js.index(end, i)]
        cls.src = "\n".join([
            guide,
            "let DATA=null, ITEMS=[], BYID={}; let S={sort:'new'}; let FAV={};",
            re.search(r"^const yen=.*$", js, re.M).group(0),
            cut("const FEE_RATE=", "function imgUrl("),
            re.search(r"^function esc\(.*$", js, re.M).group(0),
            re.search(r"^function safeUrl\(.*$", js, re.M).group(0),
            cut("function imgUrl(", "const lineName="),
            cut("function pfText(", "\n}\n") + "\n}",
            cut("function sortItems(", "function title("),
            re.search(r"^const favLive=.*$", js, re.M).group(0),
        ])

    def run_js(self, items, expr):
        data = {"items": items}
        code = self.src + "\nDATA=%s; prep();\nprocess.stdout.write(JSON.stringify(%s));" % (
            json.dumps(data, ensure_ascii=False), expr)
        out = subprocess.run(["node", "-e", code], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr[-800:])
        return json.loads(out.stdout)

    def item(self, i, title, price, **kw):
        o = {"id": "x%d" % i, "title": title, "current_price": price, "free_shipping": True,
             "end_at": 4102444800, "condition": "中古"}   # 2100年に終わる
        o.update(kw)
        return o

    def labels(self, items):
        return self.run_js(items, "ITEMS.map(o=>pfText(o).replace(/<[^>]+>/g,''))")

    def test_profit_label_priority(self):
        oh = "ティファニー オープンハート ネックレス"
        got = self.labels([
            self.item(1, oh, 3000),                                   # 相場の下限（8,000円）の半分未満
            self.item(2, oh + " 2点", 3000),                          # 要確認が先（仕様書002 3.4）
            self.item(3, oh, 9000, free_shipping=False, postage=None),  # 送料未定
            self.item(4, oh + " ジャンク", 9000),                      # 状態に難あり
            self.item(5, "ティファニー風 オープンハート ネックレス", 9000),  # 本物でない可能性
            self.item(6, oh + " チェーン無し", 9000),
            self.item(7, "ブルガリ リング", 9000),
        ])
        self.assertEqual(got[0], "相場より極端に安い・要確認")
        self.assertEqual(got[1:3], ["相場：要確認", "送料未定のため計算なし"])
        self.assertEqual(got[3:7], ["相場：要確認"] * 4)
        reasons = self.run_js([self.item(4, oh + " ジャンク", 9000), self.item(5, "ティファニー風 オープンハート ネックレス", 9000)],
                              "ITEMS.map(o=>o._unsure)")
        self.assertEqual(reasons, ["状態に難あり", "本物でない可能性"])

    def test_profit_sort_and_numbers(self):
        oh = "ティファニー オープンハート ネックレス"
        got = self.run_js([self.item(1, oh, 15000), self.item(2, oh, 9000), self.item(3, "ブルガリ リング", 100)],
                          "(S.sort='profit', sortItems(ITEMS.slice()).map(o=>[o.id,o._profit]))")
        self.assertEqual([g[0] for g in got], ["x2", "x1", "x3"])
        self.assertIsNone(got[2][1])
        self.assertEqual(got[0][1] - got[1][1], 6000)   # 総額の差がそのまま利益の差

    def test_fav_count_skips_ended_and_missing(self):
        oh = "ティファニー オープンハート ネックレス"
        got = self.run_js([self.item(1, oh, 9000), self.item(2, oh, 9000, end_at=1000000000)],
                          "(FAV={x1:true,x2:true,gone:true}, favLive())")
        self.assertEqual(got, 1)

    def test_bag_accessory_words(self):
        got = self.run_js([self.item(1, "ティファニー オープンハート ネックレス ショップバッグ付き", 9000),
                           self.item(2, "ティファニー 保存袋 バッグ", 9000),
                           self.item(3, "ティファニー トートバッグ", 9000)], "ITEMS.map(o=>o._acc)")
        self.assertEqual(got, [True, False, False])

    # ── 仕様書006：ラインの小さい写真に出す出品の選び方 ──
    OH = "ティファニー オープンハート ネックレス"

    def pick(self, items):
        # 逆の順でも渡し、同じ出品が選ばれることを確かめる（「いつも最後（最初）の出品を選ぶ」処理を通さないため）
        expr = "(()=>{const k=Object.keys(LINE_PICK);return k.length?LINE_PICK[k[0]].id:null;})()"
        got = self.run_js(items, expr)
        if len(items) > 1:
            self.assertEqual(self.run_js(items[::-1], expr), got, "渡す順で結果が変わる")
        return got

    def test_line_photo_conditions(self):
        img = {"image": "a.jpg"}
        bad = [
            self.item(1, self.OH, 9000, end_at=1000000000, bids=9, **img),        # 1 終わっている
            self.item(2, "ティファニー ネックレス", 9000, keyword="ティファニー オープンハート", bids=9, **img),  # 2 検索した言葉だけ
            self.item(3, self.OH + " 2点", 9000, bids=9, **img),                  # 3 要確認
            self.item(4, self.OH, 3000, bids=9, **img),                           # 4 極端に安い
            self.item(5, self.OH, 3000, free_shipping=False, postage=None, bids=9, **img),  # 5 送料不明で極端に安い
            self.item(6, "ティファニー オープンハート", 9000, bids=9, **img),        # 6 カテゴリーの言葉がない
            self.item(7, self.OH, 9000, bids=9),                                  # 7 写真がない
        ]
        for o in bad:
            self.assertIsNone(self.pick([o]), o["id"])
        self.assertEqual(self.pick(bad + [self.item(8, self.OH, 9000, bids=0, **img)]), "x8")

    def test_line_photo_skips_other_shapes(self):
        # 条件8：名前の一部が同じだけの、形の違う品は使わない（入札が多くても、ほかに出品がなくても）
        img = {"image": "a.jpg"}
        pre = "ティファニー "
        cases = [   # (外す出品, 使う出品)。タイトルは公開データにあった言い方
            ("ダブルオープンハート ネックレス コンビカラー", "オープンハート ネックレス"),
            ("だぶる オープンハート ネックレス", "オープンハート ネックレス"),
            ("ﾄﾘﾌﾟﾙ オープンハート ネックレス", "オープンハート ネックレス"),
            ("Triple オープンハート ネックレス", "オープンハート ネックレス"),
            ("ティアドロップ スモールクロス ネックレス", "ティアドロップ ネックレス"),
            ("オープン ティアドロップ ネックレス", "ティアドロップ ネックレス"),
            ("ダブルラビングハート ネックレス", "ラビングハート ネックレス"),
            ("オリーブ リーフバンド リング", "リーフ リング"),
            ("エロンデイテッド ティアドロップ ピアス", "ティアドロップ ピアス"),
            ("フルハート ストライプ ネックレス", "フルハート ネックレス"),
            ("サマセット ハート リング", "サマセット リング"),
            ("ラブノット フックアンドアイ リング", "ラブノット リング"),
            ("フック&アイ ラブノット リング", "ラブノット リング"),
            ("ラブノット フック&アイ リング", "ラブノット リング"),
            # 同じ形の品は、カテゴリーが違うラインでも外す（ここから下は、作ったタイトルを含む）
            ("ラビングハート クローバー ネックレス 四つ葉", "ラビングハート ネックレス"),
            ("ラビングハート リング リボンモチーフ", "ラビングハート リング"),
            ("オープンティアドロップ ピアス", "ティアドロップ ピアス"),
            ("オープンティアドロップ リング", "ティアドロップ リング"),
            ("フルハート ストライプ ピアス", "フルハート ピアス"),
            ("ハートビーンズ ピアス", "ビーンズ ピアス"),
            ("ラブノット フック&アイ ブレスレット", "ラブノット ブレスレット"),
            # 空白で区切って書いた言葉と、付属の布ではない「クロス」は、今までどおり外す
            ("ラビング ハート オープンハート ネックレス", "オープンハート ネックレス"),
            ("オープンハート 2 連 ネックレス", "オープンハート ネックレス"),
            ("ティアドロップ シルバークロス ネックレス", "ティアドロップ ネックレス"),
            ("レディース スリー リーフ リング", "リーフ リング"),
        ]
        for bad, good in cases:
            b = self.item(1, pre + bad, 20000, bids=9, **img)
            self.assertIsNone(self.pick([b]), bad)
            self.assertEqual(self.pick([b, self.item(2, pre + good, 20000, **img)]), "x2", bad)
        # ライン名にある言葉と、そのラインではふつうの言い方は外さない
        for ok in ("グルーブド ダブルライン リング", "トリプルスター ネックレス", "Triple Star トリプルスター ネックレス",
                   "インフィニティ クロス ネックレス", "シグネチャー クロス リング", "トリプルラビングハート リング",
                   "1837 インターロッキング ダブルサークル ネックレス", "1837 インターロッキング リング 2連"):
            self.assertEqual(self.pick([self.item(1, pre + ok, 20000, **img)]), "x1", ok)
        # 前後の言葉がつながって別の言葉に見えるだけのものと、お手入れ用の布は外さない
        for ok in ("レディース リーフ リング", "レディースリーフリング", "ティアドロップ マイクロ スモール ネックレス",
                   "ティアドロップ ネックレス シルバークロス付き", "ティアドロップ ネックレス 磨きクロス"):
            self.assertEqual(self.pick([self.item(1, pre + ok, 20000, **img)]), "x1", ok)

    def test_line_shape_words_name_real_lines(self):
        # ライン別の言葉の表が指すラインは、相場表にあるものだけ（打ち間違いだと、黙って効かなくなるため）
        self.assertEqual(self.run_js([], "Object.keys(SHAPE_OK).filter(k=>!SOBA_BY_ID[k])"), [])
        self.assertEqual(self.run_js([], "SHAPE_NG.filter(p=>!Object.values(SOBA_BY_ID).some(e=>p[0].test(norm(e.jp)))).map(p=>String(p[0]))"), [])

    def test_line_photo_order(self):
        img = {"image": "a.jpg"}
        # 中古が先（入札が少なくても）
        self.assertEqual(self.pick([self.item(1, self.OH, 9000, bids=20, condition="新品・未使用", **img),
                                    self.item(2, self.OH, 9000, bids=1, **img)]), "x2")
        # 新品・未使用しかなくても選ぶ（タブに関係なく選ぶ）
        self.assertEqual(self.pick([self.item(1, self.OH, 9000, condition="新品・未使用", **img)]), "x1")
        # 入札の多い順 → 新しく見つかった順 → 番号の順。入札の数・見つかった時刻がないものは0
        self.assertEqual(self.pick([self.item(1, self.OH, 9000, bids=2, **img),
                                    self.item(2, self.OH, 9000, bids=5, **img)]), "x2")
        self.assertEqual(self.pick([self.item(3, self.OH, 9000, bids=3, **img),
                                    self.item(1, self.OH, 9000, bids=3, first_seen=100, **img),
                                    self.item(2, self.OH, 9000, bids=3, first_seen=200, **img)]), "x2")
        self.assertEqual(self.pick([self.item(3, self.OH, 9000, bids=0, **img),
                                    self.item(1, self.OH, 9000, **img)]), "x1")
        # 左のライン一覧と相場表に出る写真は、選んだ出品の写真
        got = self.run_js([self.item(1, self.OH, 9000, image="https://example.com/pick.jpg")],
                          "(()=>{const id=ITEMS[0]._soba.id;return lineThumb(id,'s');})()")
        self.assertIn('src="https://example.com/pick.jpg"', got)
        none = self.run_js([self.item(1, self.OH + " 2点", 9000, image="https://example.com/pick.jpg")],
                           "(()=>{const id=ITEMS[0]._soba.id;return lineThumb(id,'m');})()")
        self.assertNotIn("pick.jpg", none)   # 当てはまる出品がなければ見本写真


if __name__ == "__main__":
    unittest.main()
