"""collector.parse_items / collect 周辺の回帰テスト（標準ライブラリのみ）

実行:
    python3 -I -m unittest discover -s tests -v

2026-10-14 以降、ヤフオク検索が Next.js 製の新フロントに変わり、
商品データが <script id="__NEXT_DATA__"> の JSON に移った。
その JSON 解析（新経路）と、旧 HTML 解析（legacy フォールバック）の両方を固定する。
また listing には Yahoo!フリマ商品が混ざるが、商品URLが404で入札もできないため除外する。
"""
import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import build_data  # noqa: E402
import collector  # noqa: E402
import image_judge  # noqa: E402

FIXTURE = os.path.join(TESTS_DIR, "fixtures", "search_sample_2026-10-19.html.gz")

# 旧マークアップ（2026-10-14 以前）の最小再現。legacy 経路の回帰用に自作。
LEGACY_HTML = """<ul class="Products__items">
<li class="Product">
  <a class="Product__titleLink" href="https://page.auctions.yahoo.co.jp/jp/auction/x9999999999"
     data-auction-id="x9999999999"
     data-auction-title="&#x30C6;&#x30A3;&#x30D5;&#x30A1;&#x30CB;&#x30FC; &#x30AA;&#x30FC;&#x30D7;&#x30F3;&#x30CF;&#x30FC;&#x30C8; 13&#x53F7; &#x4E2D;&#x53E4;"
     data-auction-img="https://example.invalid/legacy.jpg"
     data-auction-isfreeshipping="">リンク</a>
  <div class="Product__price"><span class="Product__label">現在</span>
    <span class="Product__priceValue u-textRed">3,500円</span></div>
  <div class="Product__price"><span class="Product__label">即決</span>
    <span class="Product__priceValue">9,800円</span></div>
  <dd class="Product__bidWrap">7</dd>
  <dd class="Product__timeWrap">2日10時間</dd>
  <span class="Product__postage">送料 520円</span>
</li>
</ul>"""


def load_fixture():
    if not os.path.isfile(FIXTURE):
        raise unittest.SkipTest("Private live HTML fixture not included in review snapshot")
    with gzip.open(FIXTURE, "rt", encoding="utf-8", errors="ignore") as f:
        return f.read()


def is_fleamarket_raw(raw):
    return bool(raw.get("isFleamarketItem")) or (raw.get("seller") or {}).get(
        "type"
    ) == "FLEAMARKET"


def wrap_next_data(listing_items, featured_items=None):
    """任意の listing を持つ最小の __NEXT_DATA__ ページHTMLを作る（合成テスト用）。"""
    payload = {
        "props": {
            "pageProps": {
                "initialState": {
                    "search": {
                        "items": {
                            "listing": {
                                "items": listing_items,
                                "totalResultsAvailable": len(listing_items),
                            },
                            "featuredListing": {"items": featured_items or []},
                        }
                    }
                }
            }
        }
    }
    return (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></body></html>"
    )


def make_raw(**over):
    """JSON 1件分の最小サンプル（上書き可）。"""
    raw = {
        "auctionId": "a1111111111",
        "title": "テスト商品",
        "imageUrl": "https://example.invalid/i.jpg",
        "price": 1000,
        "buyNowPrice": None,
        "bidCount": 0,
        "leftTime": 3600.0,
        "endTime": "2026-10-22T19:04:43+09:00",
        "isFreeShipping": False,
        "currentPriceShippingFee": 500,
        "itemCondition": "USED20",
        "isFleamarketItem": False,
        "seller": {"isStore": False, "type": "AUC_CONSUMER"},
    }
    raw.update(over)
    return raw


class ParseItemsNextDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = load_fixture()
        cls.items = collector.parse_items(cls.html, "ティファニー オープンハート")
        raw = json.loads(
            re.search(
                r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', cls.html, re.S
            ).group(1)
        )
        search = raw["props"]["pageProps"]["initialState"]["search"]["items"]
        cls.listing = search["listing"]["items"]
        cls.featured = search["featuredListing"]["items"]
        cls.auction_only = [r for r in cls.listing if not is_fleamarket_raw(r)]

    # (a) フリマを除いた78件を解析できる（listing は100件・フリマ22件）
    def test_parses_auction_items_only(self):
        self.assertEqual(len(self.listing), 100, "fixture 側の前提（listing 100件）")
        self.assertEqual(len(self.auction_only), 78, "fixture 側の前提（うちフリマ22件）")
        self.assertEqual(len(self.items), 78)

    # (b) 先頭1件のフィールドが正しくマッピングされている
    def test_first_item_fields(self):
        it = self.items[0]
        self.assertEqual(it["id"], "r1248464187")
        self.assertEqual(it["current_price"], 11000)
        self.assertEqual(it["buynow_price"], 11000)
        self.assertEqual(it["bids"], 0)
        self.assertEqual(it["is_store"], 1)
        self.assertEqual(it["free_shipping"], 0)
        self.assertEqual(it["postage"], 430)
        self.assertEqual(it["condition"], "中古")
        self.assertEqual(it["end_at"], "2026-10-22T19:04:43+09:00")
        self.assertEqual(
            it["url"], "https://page.auctions.yahoo.co.jp/jp/auction/r1248464187"
        )
        self.assertTrue(it["image"].startswith("https://auc-pctr.c.yimg.jp/"))
        self.assertIn("ティファニー", it["title"])
        self.assertEqual(it["keyword"], "ティファニー オープンハート")
        self.assertEqual(it["ring_size"], 9.5)

    # 監査A: 現在価格と即決価格が別値の商品でも取り違えない
    def test_item_with_distinct_current_and_buynow(self):
        it = next(x for x in self.items if x["id"] == "c1248888539")
        self.assertEqual(it["current_price"], 16000)
        self.assertEqual(it["buynow_price"], 18000)
        self.assertNotEqual(it["current_price"], it["buynow_price"])
        self.assertEqual(it["postage"], 980)
        self.assertEqual(it["bids"], 0)
        self.assertEqual(it["is_store"], 0)
        self.assertEqual(it["free_shipping"], 0)
        self.assertEqual(it["condition"], "中古")
        self.assertEqual(it["end_at"], "2026-10-26T21:59:12+09:00")

    # 送料無料かつ新品の商品（free_shipping→postage=0 / NEW→新品・未使用）
    def test_free_shipping_new_item(self):
        it = next(x for x in self.items if x["id"] == "o1248272982")
        self.assertEqual(it["current_price"], 1000)
        self.assertEqual(it["buynow_price"], 3850)
        self.assertEqual(it["free_shipping"], 1)
        self.assertEqual(it["postage"], 0)
        self.assertEqual(it["condition"], "新品・未使用")

    # 送料は currentPriceShippingFee を使う（buyNowPriceShippingFee と取り違えない）
    def test_postage_uses_current_price_shipping_fee(self):
        html_page = wrap_next_data([
            make_raw(currentPriceShippingFee=430, buyNowPriceShippingFee=1200)
        ])
        it = collector.parse_items(html_page, "k")[0]
        self.assertEqual(it["postage"], 430)

    # (c) PR枠(featuredListing)を別枠として取り込んでいない（件数増・重複が無い）
    def test_featured_listing_not_mixed_in(self):
        ids = [it["id"] for it in self.items]
        self.assertEqual(len(ids), len(set(ids)), "重複IDが混ざっている")
        self.assertEqual(len(ids), len(self.auction_only))
        self.assertGreater(len(self.featured), 0, "fixture 側の前提（PR枠あり）")
        for f in self.featured:
            self.assertLessEqual(
                ids.count(f["auctionId"]), 1,
                f"PR枠 {f['auctionId']} が二重に取り込まれている",
            )

    # 契約: 返す dict のキー集合は DB/UPSERT が期待するものと一致する
    def test_keys_contract(self):
        expected = {
            "id", "title", "url", "image", "current_price", "buynow_price",
            "bids", "time_left", "time_minutes", "keyword", "is_store",
            "free_shipping", "postage", "ring_size", "condition",
            "aftermarket", "end_at", "brand_id", "brand_path",
        }
        for it in self.items:
            self.assertEqual(set(it.keys()), expected)

    # 契約: ブランドの手がかり（画像判定の足切りに使う）を JSON から拾う
    def test_brand_id_is_extracted(self):
        ids = [it["brand_id"] for it in self.items]
        self.assertEqual(ids.count(101219), 74)       # 固定サンプル・フリマ除外後
        self.assertTrue(all(v is None or isinstance(v, int) for v in ids))

    def test_brand_path_is_joined_and_capped(self):
        paths = [it["brand_path"] for it in self.items]
        self.assertTrue(all(p is None or isinstance(p, str) for p in paths))
        self.assertTrue(all(len(p) <= collector.BRAND_PATH_MAX
                            for p in paths if p))
        hit = [p for p in paths if p and "ティファニー" in p]
        self.assertEqual(len(hit), 76)
        self.assertIn("/", hit[0])
        self.assertTrue(hit[0].startswith("オークション/"))

    def test_brand_gate_covers_almost_all_of_the_sample(self):
        # brandId か categoryPath のどちらかでティファニーと分かる割合
        ok = [it for it in self.items
              if it["brand_id"] == 101219
              or (it["brand_path"] and "ティファニー" in it["brand_path"])]
        self.assertEqual((len(ok), len(self.items)), (77, 78))

    def test_broken_category_path_is_none(self):
        self.assertIsNone(collector._brand_path(None))
        self.assertIsNone(collector._brand_path([]))
        self.assertIsNone(collector._brand_path("ティファニー"))
        self.assertIsNone(collector._brand_path([{"id": 1}, "x", {"name": "  "}]))
        self.assertEqual(collector._brand_path([{"name": "a"}, {"name": " b\n c "}]),
                         "a/b c")
        long_path = collector._brand_path([{"name": "あ" * 300}])
        self.assertEqual(len(long_path), collector.BRAND_PATH_MAX)

    def test_legacy_upsert_keeps_existing_brand(self):
        # 旧HTML経路（brand を持たない）で再取得しても、既存の brand を消さない
        import sqlite3 as _sq
        import tempfile as _tf
        import shutil as _sh
        tmp = _tf.mkdtemp(prefix="sedori_brand_")
        old = collector.DB_PATH
        collector.DB_PATH = os.path.join(tmp, "db.sqlite")
        try:
            collector.init_db()
            conn = collector.get_db()
            base = {"id": "a1", "title": "t", "url": "u", "image": "i",
                    "current_price": 1, "buynow_price": None, "bids": 0,
                    "time_left": "1分", "time_minutes": 1, "keyword": "k",
                    "is_store": 0, "free_shipping": 0, "postage": 0,
                    "ring_size": None, "condition": "中古", "aftermarket": 0}
            collector.upsert(conn, dict(base, brand_id=101219,
                                        brand_path="オークション/ティファニー"),
                             "2026-10-21T00:00:00+09:00", None)
            collector.upsert(conn, dict(base, brand_id=None, brand_path=None),
                             "2026-10-21T01:00:00+09:00", None)
            conn.commit()
            row = conn.execute(
                "SELECT brand_id, brand_path FROM items WHERE id='a1'").fetchone()
            self.assertEqual(row[0], 101219)
            self.assertEqual(row[1], "オークション/ティファニー")
            # 新しい値が来たときは普通に上書きする
            collector.upsert(conn, dict(base, brand_id=123905, brand_path="他/ブランド"),
                             "2026-10-21T02:00:00+09:00", None)
            conn.commit()
            row = conn.execute(
                "SELECT brand_id, brand_path FROM items WHERE id='a1'").fetchone()
            self.assertEqual(row[0], 123905)
            # brand_id だけ落ちて path が来たときも「組」で入れ替える
            collector.upsert(conn, dict(base, brand_id=None, brand_path="新/経路"),
                             "2026-10-21T03:00:00+09:00", None)
            conn.commit()
            row = conn.execute(
                "SELECT brand_id, brand_path FROM items WHERE id='a1'").fetchone()
            self.assertEqual((row[0], row[1]), (None, "新/経路"))
            # 逆に brand_id だけ来たら path も excluded 側（NULL）になる
            collector.upsert(conn, dict(base, brand_id=101219, brand_path=None),
                             "2026-10-21T04:00:00+09:00", None)
            conn.commit()
            row = conn.execute(
                "SELECT brand_id, brand_path FROM items WHERE id='a1'").fetchone()
            self.assertEqual((row[0], row[1]), (101219, None))
            conn.close()
        finally:
            collector.DB_PATH = old
            _sh.rmtree(tmp, ignore_errors=True)

    def test_legacy_html_items_have_brand_keys(self):
        # 旧HTML経路にもキーがある（upsert の名前付き引数が欠けない）
        legacy = collector._parse_items_legacy(
            '<li class="Product">'
            '<a class="Product__titleLink" data-auction-id="x1234567890" '
            'href="https://page.auctions.yahoo.co.jp/jp/auction/x1234567890">題名</a>'
            '<span class="Product__priceValue">1,000円</span>'
            '</li>', "k")
        for it in legacy:
            self.assertIn("brand_id", it)
            self.assertIn("brand_path", it)
            self.assertIsNone(it["brand_id"])
            self.assertIsNone(it["brand_path"])

    # time_left 文字列と time_minutes が矛盾しない（文字列は分を切り捨てた表示）
    def test_time_left_consistent_with_minutes(self):
        checked = 0
        for it in self.items:
            if it["time_minutes"] is None:
                continue
            back = collector._time_to_minutes(it["time_left"])
            self.assertIsNotNone(back, it["time_left"])
            self.assertLessEqual(back, it["time_minutes"])
            self.assertLess(it["time_minutes"] - back, 60)
            checked += 1
        self.assertEqual(checked, 78)

    # 値域（型）の健全性
    def test_value_ranges(self):
        for it in self.items:
            self.assertRegex(it["id"], r"^[A-Za-z0-9]+$")
            self.assertIsInstance(it["current_price"], int)
            self.assertIn(it["is_store"], (0, 1))
            self.assertIn(it["free_shipping"], (0, 1))
            self.assertIn(it["condition"], ("新品・未使用", "中古", ""))
            self.assertGreaterEqual(it["time_minutes"], 0)
            if it["free_shipping"] == 1:
                self.assertEqual(it["postage"], 0)
            if it["postage"] is not None:
                self.assertIsInstance(it["postage"], int)
            if it["buynow_price"] is not None:
                self.assertIsInstance(it["buynow_price"], int)

    # 新品/中古の判定が itemCondition 由来になっている
    def test_condition_from_item_condition(self):
        by_id = {it["id"]: it for it in self.items}
        for raw in self.auction_only:
            code = raw.get("itemCondition") or ""
            want = "新品・未使用" if code.startswith("NEW") else "中古"
            self.assertEqual(by_id[raw["auctionId"]]["condition"], want)

    # ストア判定が seller.isStore 由来（旧IDヒューリスティックでは全件0になる）
    def test_is_store_from_seller(self):
        by_id = {it["id"]: it for it in self.items}
        stores = 0
        for raw in self.auction_only:
            want = 1 if raw["seller"]["isStore"] else 0
            self.assertEqual(by_id[raw["auctionId"]]["is_store"], want)
            stores += want
        self.assertGreater(stores, 0, "fixture 側の前提（ストア出品あり）")


class FleamarketExclusionTest(unittest.TestCase):
    """Yahoo!フリマ商品の除外（商品URLが404・入札不可のため）"""

    @classmethod
    def setUpClass(cls):
        cls.html = load_fixture()
        cls.items = collector.parse_items(cls.html, "kw")
        raw = json.loads(
            re.search(
                r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', cls.html, re.S
            ).group(1)
        )
        cls.listing = raw["props"]["pageProps"]["initialState"]["search"]["items"][
            "listing"
        ]["items"]

    def test_default_excludes_fleamarket(self):
        self.assertFalse(collector.INCLUDE_FLEAMARKET)

    def test_no_fleamarket_item_in_result(self):
        flea_ids = {r["auctionId"] for r in self.listing if is_fleamarket_raw(r)}
        self.assertEqual(len(flea_ids), 22, "fixture 側の前提（フリマ22件）")
        got = {it["id"] for it in self.items}
        self.assertEqual(got & flea_ids, set())

    def test_no_z_prefixed_ids(self):
        self.assertEqual([it["id"] for it in self.items if it["id"].startswith("z")], [])

    def test_fleamarket_ids_are_all_z_prefixed(self):
        # purge_fleamarket が id LIKE 'z%' で消す根拠（実測）
        for raw in self.listing:
            if is_fleamarket_raw(raw):
                self.assertTrue(raw["auctionId"].startswith("z"), raw["auctionId"])
            else:
                self.assertFalse(raw["auctionId"].startswith("z"), raw["auctionId"])

    def test_seller_type_fleamarket_is_excluded(self):
        html_page = wrap_next_data([
            make_raw(auctionId="z704031630", isFleamarketItem=False,
                     seller={"isStore": False, "type": "FLEAMARKET"}),
            make_raw(auctionId="a2222222222"),
        ])
        ids = [it["id"] for it in collector.parse_items(html_page, "k")]
        self.assertEqual(ids, ["a2222222222"])

    def test_is_fleamarket_flag_is_excluded(self):
        html_page = wrap_next_data([
            make_raw(auctionId="z704031631", isFleamarketItem=True),
            make_raw(auctionId="a3333333333"),
        ])
        ids = [it["id"] for it in collector.parse_items(html_page, "k")]
        self.assertEqual(ids, ["a3333333333"])


class ParsePageTest(unittest.TestCase):
    """parse_page は (items, raw_count) を返す。raw_count は除外前の件数。"""

    def test_fixture_counts(self):
        items, raw_count = collector.parse_page(load_fixture(), "k")
        self.assertEqual(raw_count, 100)   # listing の生件数
        self.assertEqual(len(items), 78)   # フリマ22件を除外

    def test_all_fleamarket_page_reports_raw_count(self):
        raws = [
            make_raw(auctionId=f"z{i:010d}", isFleamarketItem=True)
            for i in range(100)
        ]
        items, raw_count = collector.parse_page(wrap_next_data(raws), "k")
        self.assertEqual(items, [])
        self.assertEqual(raw_count, 100)

    def test_empty_listing(self):
        self.assertEqual(collector.parse_page(wrap_next_data([]), "k"), ([], 0))

    def test_legacy_page_counts(self):
        items, raw_count = collector.parse_page(LEGACY_HTML, "k")
        self.assertEqual(len(items), 1)
        self.assertEqual(raw_count, 1)

    def test_parse_items_is_thin_wrapper(self):
        html_page = wrap_next_data([make_raw()])
        self.assertEqual(
            collector.parse_items(html_page, "k"),
            collector.parse_page(html_page, "k")[0],
        )

    def test_product_shaped_row_without_auction_id_is_parse_failure(self):
        broken = make_raw()
        broken.pop("auctionId")
        stats = {}
        items, raw_count = collector.parse_page(
            wrap_next_data([make_raw(auctionId="a2222222222"), broken]), "k", stats=stats)
        self.assertEqual((raw_count, [x["id"] for x in items]),
                         (2, ["a2222222222"]))
        self.assertEqual(stats["parse_failures"], 1)

    def test_normal_non_item_and_fleamarket_are_not_parse_failures(self):
        stats = {}
        items, raw_count = collector.parse_page(wrap_next_data([
            {},
            make_raw(auctionId="z1234567890", isFleamarketItem=True),
            make_raw(auctionId="a3333333333"),
        ]), "k", stats=stats)
        self.assertEqual((raw_count, [x["id"] for x in items]),
                         (3, ["a3333333333"]))
        self.assertEqual(stats["parse_failures"], 0)
        self.assertEqual((stats["non_items"], stats["excluded"]), (1, 1))


class NormalizeEndTimeTest(unittest.TestCase):
    def test_jst_iso_passthrough(self):
        self.assertEqual(
            collector._normalize_end_time("2026-10-22T19:04:43+09:00"),
            "2026-10-22T19:04:43+09:00",
        )

    def test_utc_z_converted_to_jst(self):
        self.assertEqual(
            collector._normalize_end_time("2026-10-22T10:04:43Z"),
            "2026-10-22T19:04:43+09:00",
        )

    def test_naive_treated_as_jst(self):
        self.assertEqual(
            collector._normalize_end_time("2026-10-22T19:04:43"),
            "2026-10-22T19:04:43+09:00",
        )

    def test_invalid_returns_none(self):
        for bad in ("invalid", "", None, 12345, "2026-13-45T99:99:99+09:00"):
            self.assertIsNone(collector._normalize_end_time(bad), repr(bad))

    def test_datetime_max_overflow_returns_none(self):
        # UTC→JST 変換で datetime.max を超える値（OverflowError）
        self.assertIsNone(collector._normalize_end_time("9999-12-31T23:59:59Z"))

    def test_microseconds_dropped_to_25_chars(self):
        got = collector._normalize_end_time("2026-10-22T19:04:43.123456+09:00")
        self.assertEqual(got, "2026-10-22T19:04:43+09:00")
        self.assertEqual(len(got), 25)

    def test_all_fixture_end_at_are_25_chars(self):
        for it in collector.parse_items(load_fixture(), "k"):
            self.assertEqual(len(it["end_at"]), 25, it["end_at"])

    def test_invalid_end_time_falls_back_to_left_time(self):
        html_page = wrap_next_data([make_raw(endTime="invalid", leftTime=7200.0)])
        it = collector.parse_items(html_page, "k")[0]
        self.assertIsNone(it["end_at"])
        self.assertEqual(it["time_minutes"], 120)

    def test_z_end_time_through_parse_items(self):
        html_page = wrap_next_data([make_raw(endTime="2026-10-22T10:04:43Z")])
        it = collector.parse_items(html_page, "k")[0]
        self.assertEqual(it["end_at"], "2026-10-22T19:04:43+09:00")


class AsIntTest(unittest.TestCase):
    def test_normal_values(self):
        self.assertEqual(collector._as_int(5), 5)
        self.assertEqual(collector._as_int(5.9), 5)
        self.assertEqual(collector._as_int(-3), -3)

    def test_rejected_values(self):
        for bad in (None, True, False, "7", float("nan"), float("inf"),
                    float("-inf"), 2 ** 63, -(2 ** 63) - 1, [1]):
            self.assertIsNone(collector._as_int(bad), repr(bad))

    def test_sqlite_boundaries_kept(self):
        self.assertEqual(collector._as_int(2 ** 63 - 1), 2 ** 63 - 1)
        self.assertEqual(collector._as_int(-(2 ** 63)), -(2 ** 63))

    def test_huge_price_becomes_none(self):
        html_page = wrap_next_data([make_raw(price=1e309, buyNowPrice=1e309)])
        it = collector.parse_items(html_page, "k")[0]
        self.assertIsNone(it["current_price"])
        self.assertIsNone(it["buynow_price"])

    def test_negative_left_time_clamped(self):
        html_page = wrap_next_data([make_raw(leftTime=-5000.0)])
        it = collector.parse_items(html_page, "k")[0]
        self.assertEqual(it["time_minutes"], 0)
        self.assertEqual(it["time_left"], "0分")


class ResolveEndAtTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 19, 12, 0, 0, tzinfo=collector.JST)

    def test_prefers_item_end_at(self):
        item = {"end_at": "2026-10-22T19:04:43+09:00", "time_minutes": 10}
        self.assertEqual(
            collector._resolve_end_at(item, self.now), "2026-10-22T19:04:43+09:00"
        )

    def test_falls_back_to_time_minutes(self):
        item = {"end_at": None, "time_minutes": 90}
        self.assertEqual(
            collector._resolve_end_at(item, self.now),
            (self.now + timedelta(minutes=90)).isoformat(),
        )

    def test_none_when_both_missing(self):
        self.assertIsNone(collector._resolve_end_at({}, self.now))
        self.assertIsNone(
            collector._resolve_end_at({"end_at": None, "time_minutes": None}, self.now)
        )


class CollectIsolatesItemErrorsTest(unittest.TestCase):
    """1件の保存失敗で収集全体を止めない（部分成功を守る）"""

    DEFAULT_PAGE = [
        make_raw(auctionId="a1111111111"),
        make_raw(auctionId="a2222222222"),
        make_raw(auctionId="a3333333333"),
    ]

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sedori_test_")
        self._db, self._kw = collector.DB_PATH, collector.KEYWORDS_PATH
        self._flea = collector.INCLUDE_FLEAMARKET
        collector.DB_PATH = os.path.join(self.tmp, "db.sqlite")
        collector.KEYWORDS_PATH = os.path.join(self.tmp, "keywords.txt")
        with open(collector.KEYWORDS_PATH, "w", encoding="utf-8") as f:
            f.write("テスト語\n")
        self._fetch, self._upsert = collector.fetch, collector.upsert
        self.set_page(self.DEFAULT_PAGE)
        # Synthetic fixture end times are 2026-10-22; freeze only this test clock.
        clock = mock.patch("collector.now_jst", return_value=datetime.fromisoformat(
            "2026-10-22T18:00:00+09:00"))
        self.addCleanup(clock.stop)
        clock.start()
        patcher = mock.patch("collector.time.sleep")
        self.addCleanup(patcher.stop)
        patcher.start()

    def tearDown(self):
        collector.DB_PATH, collector.KEYWORDS_PATH = self._db, self._kw
        collector.fetch, collector.upsert = self._fetch, self._upsert
        collector.INCLUDE_FLEAMARKET = self._flea
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_page(self, raws):
        collector.fetch = lambda kw, start=1, **_k: wrap_next_data(raws)

    def insert_old_row(self, item_id):
        collector.init_db()
        conn = collector.get_db()
        # cleanup() の「end_at不明で1時間以上見かけない行」には引っかからない古さにして、
        # purge_fleamarket が消しているかどうかだけを見る
        old = (collector.now_jst() - timedelta(seconds=60)).isoformat()
        conn.execute(
            "INSERT INTO items (id, title, keyword, last_seen) VALUES (?, ?, ?, ?)",
            (item_id, "旧行", "テスト語", old),
        )
        conn.commit()
        conn.close()

    def db_ids(self):
        conn = collector.get_db()
        ids = sorted(r[0] for r in conn.execute("SELECT id FROM items"))
        conn.close()
        return ids

    def test_one_bad_item_does_not_abort_collection(self):
        def flaky(conn, item, now_iso, end_at):
            if item["id"] == "a2222222222":
                raise OverflowError("int too large to convert to SQLite INTEGER")
            return self._upsert(conn, item, now_iso, end_at)

        collector.upsert = flaky
        logs = []
        total = collector.collect(pages=1, log=logs.append)
        self.assertEqual(total, 2)
        self.assertTrue(any("保存失敗" in m for m in logs), logs)
        self.assertEqual(self.db_ids(), ["a1111111111", "a3333333333"])

    def test_operational_error_propagates(self):
        # DB障害（ディスクフル・ロック等）は握り潰さず落とす
        def broken(conn, item, now_iso, end_at):
            raise sqlite3.OperationalError("database or disk is full")

        collector.upsert = broken
        with self.assertRaises(sqlite3.OperationalError):
            collector.collect(pages=1, log=lambda *_a: None)

    def test_old_fleamarket_rows_purged_on_collect(self):
        self.insert_old_row("z999999999")
        collector.collect(pages=1, log=lambda *_a: None)
        self.assertNotIn("z999999999", self.db_ids())

    def test_z_row_seen_this_run_is_kept(self):
        # 将来ヤフオクが z 始まりのオークションIDを払い出しても消さない
        self.set_page([make_raw(auctionId="z1234567890"), make_raw(auctionId="a1111111111")])
        collector.collect(pages=1, log=lambda *_a: None)
        self.assertEqual(self.db_ids(), ["a1111111111", "z1234567890"])

    def test_purge_skipped_when_fleamarket_included(self):
        collector.INCLUDE_FLEAMARKET = True
        self.insert_old_row("z999999999")
        collector.collect(pages=1, log=lambda *_a: None)
        self.assertIn("z999999999", self.db_ids())

    def test_fetch_ok_meta_is_recorded(self):
        collector.collect(pages=1, log=lambda *_a: None)
        self.assertEqual(self.meta("fetch_ok"), "1")

    def test_fetch_ok_zero_when_all_fetches_fail(self):
        def boom(kw, start=1, **_k):
            raise OSError("nodename nor servname provided, or not known")

        collector.fetch = boom
        collector.collect(pages=1, log=lambda *_a: None)
        self.assertEqual(self.meta("fetch_ok"), "0")

    def test_complete_collection_is_marked_publishable(self):
        total = collector.collect(pages=1, log=lambda *_a: None,
                                  require_complete=True)
        self.assertEqual(total, 3)
        self.assertEqual(self.meta("collect_complete"), "1")
        self.assertEqual(self.meta("collect_failures"), "0")

    def test_required_collection_rejects_fetch_failure(self):
        collector.fetch = lambda *_a, **_k: (_ for _ in ()).throw(OSError("offline"))
        with self.assertRaises(collector.CollectionIncomplete):
            collector.collect(pages=1, log=lambda *_a: None, require_complete=True)
        self.assertEqual(self.meta("collect_complete"), "0")

    def test_required_collection_rejects_partial_save(self):
        def flaky(conn, item, now_iso, end_at):
            if item["id"] == "a2222222222":
                raise ValueError("bad row")
            return self._upsert(conn, item, now_iso, end_at)

        collector.upsert = flaky
        with self.assertRaises(collector.CollectionIncomplete):
            collector.collect(pages=1, log=lambda *_a: None, require_complete=True)
        self.assertEqual(self.meta("collect_complete"), "0")
        self.assertEqual(self.meta("collect_failures"), "1")

    def test_required_collection_rejects_partial_parse_and_preserves_old_rows(self):
        collector.init_db()
        conn = collector.get_db()
        old = (collector.now_jst() - timedelta(days=30)).isoformat()
        conn.execute(
            "INSERT INTO items (id,title,keyword,last_seen,end_at) VALUES (?,?,?,?,?)",
            ("old99999999", "前回の商品", "テスト語", old, old))
        conn.commit()
        conn.close()
        broken = make_raw()
        broken.pop("auctionId")
        self.set_page([make_raw(auctionId="a4444444444"), broken])
        logs = []
        with self.assertRaises(collector.CollectionIncomplete):
            collector.collect(pages=1, log=logs.append, require_complete=True)
        self.assertEqual(self.meta("collect_complete"), "0")
        self.assertEqual(self.meta("collect_failures"), "1")
        self.assertEqual(self.db_ids(), ["a4444444444", "old99999999"])
        self.assertTrue(any("掃除を保留" in x for x in logs), logs)

    def test_all_fleamarket_page_does_not_stop_paging(self):
        # 1ページ目が全部フリマでも2ページ目を読みにいく
        pages_seen = []

        def paged(kw, start=1, **_k):
            pages_seen.append(start)
            if start == 1:
                return wrap_next_data([
                    make_raw(auctionId=f"z00000000{i}", isFleamarketItem=True)
                    for i in range(3)
                ])
            return wrap_next_data([make_raw(auctionId="a4444444444")])

        collector.fetch = paged
        total = collector.collect(pages=2, log=lambda *_a: None)
        self.assertEqual(pages_seen, [1, 101])
        self.assertEqual(total, 1)
        self.assertEqual(self.db_ids(), ["a4444444444"])

    def test_empty_page_stops_paging(self):
        pages_seen = []

        def paged(kw, start=1, **_k):
            pages_seen.append(start)
            return wrap_next_data([])

        collector.fetch = paged
        collector.collect(pages=2, log=lambda *_a: None)
        self.assertEqual(pages_seen, [1])

    def meta(self, key):
        conn = collector.get_db()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        conn.close()
        return row[0] if row else None


class BuildDataZeroGuardTest(unittest.TestCase):
    """0件のとき data.json を空で上書きしない（監査D）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sedori_build_")
        self._db = collector.DB_PATH
        self._web, self._data, self._mobile = (
            build_data.WEB_DIR, build_data.DATA_PATH, build_data.MOBILE_PATH
        )
        self._status = image_judge.STATUS_PATH
        collector.DB_PATH = os.path.join(self.tmp, "db.sqlite")
        build_data.WEB_DIR = os.path.join(self.tmp, "web")
        build_data.DATA_PATH = os.path.join(build_data.WEB_DIR, "data.json")
        build_data.MOBILE_PATH = os.path.join(build_data.WEB_DIR, "data.mobile.json")
        # 本番の state/judge_status.json を読ませない（実運用で一時停止中だと
        # warning に停止理由が混ざって落ちる。2026-10-21 に実際に踏んだ）
        image_judge.STATUS_PATH = os.path.join(self.tmp, "state", "judge_status.json")
        os.makedirs(build_data.WEB_DIR, exist_ok=True)

    def tearDown(self):
        collector.DB_PATH = self._db
        build_data.WEB_DIR, build_data.DATA_PATH, build_data.MOBILE_PATH = (
            self._web, self._data, self._mobile
        )
        image_judge.STATUS_PATH = self._status
        shutil.rmtree(self.tmp, ignore_errors=True)

    PREV = {
        "generated_at": "2026-10-19T11:00:00+09:00",
        "last_run": "2026-10-19T11:00:00+09:00",
        "warning": "",
        "keywords": ["k1", "k2"],
        "keyword_counts": {"k1": 1, "k2": 1},
        "total": 2,
        "img_pre": "PRE/",
        "img_suf": "?SUF",
        "items": [{"id": "r1", "keyword": "k1"}, {"id": "r2", "keyword": "k2"}],
    }

    def write_prev(self):
        with open(build_data.DATA_PATH, "w", encoding="utf-8") as f:
            json.dump(self.PREV, f)

    def set_meta(self, **kv):
        collector.init_db()
        conn = collector.get_db()
        for k, v in kv.items():
            collector.set_meta(conn, k, v)
        conn.commit()
        conn.close()

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    # 取得失敗(fetch_ok=0)で0件 → 前回分を維持し、警告を出し、mobile も再生成
    def test_keeps_previous_data_when_fetch_failed(self):
        self.write_prev()
        self.set_meta(fetch_ok="0", last_run="2026-10-19T11:00:00+09:00",
                      parse_warning="")
        logs = []
        returned = build_data.build(log=logs.append)
        self.assertEqual(returned, 2)
        self.assertTrue(any("前回の data.json を維持" in m for m in logs), logs)
        data = self.read(build_data.DATA_PATH)
        self.assertEqual(data["total"], 2)
        self.assertEqual([i["id"] for i in data["items"]], ["r1", "r2"])
        self.assertIn("前回取得分", data["warning"])
        self.assertIn("11:00", data["warning"])
        self.assertNotEqual(data["generated_at"], self.PREV["generated_at"])
        mobile = self.read(build_data.MOBILE_PATH)
        self.assertEqual(mobile["total"], 2)
        self.assertEqual(mobile["warning"], data["warning"])
        self.assertEqual(mobile["keyword_counts"], {"k1": 1, "k2": 1})
        self.assertEqual(mobile["img_pre"], "PRE/")

    # 解析失敗(parse_warning)で0件 → 維持。警告文は parse_warning を優先
    def test_keeps_previous_data_when_parse_warning(self):
        self.write_prev()
        self.set_meta(fetch_ok="1", last_run="2026-10-19T11:00:00+09:00",
                      parse_warning="解析できませんでした。")
        returned = build_data.build(log=lambda *_a: None)
        self.assertEqual(returned, 2)
        warning = self.read(build_data.DATA_PATH)["warning"]
        self.assertTrue(warning.startswith("解析できませんでした。"), warning)
        self.assertIn("前回取得分", warning)

    # 正常収集の結果が本当に0件なら、0件を書き出す（維持しない）
    def test_writes_zero_when_collection_succeeded(self):
        self.write_prev()
        self.set_meta(fetch_ok="1", last_run="2026-10-19T11:00:00+09:00",
                      parse_warning="")
        returned = build_data.build(log=lambda *_a: None)
        self.assertEqual(returned, 0)
        data = self.read(build_data.DATA_PATH)
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["items"], [])
        self.assertEqual(data["warning"], "")

    def test_writes_when_no_previous_file(self):
        self.set_meta(fetch_ok="0", parse_warning="")
        returned = build_data.build(log=lambda *_a: None)
        self.assertEqual(returned, 0)
        self.assertEqual(self.read(build_data.DATA_PATH)["total"], 0)

    def test_broken_previous_file_is_not_used(self):
        with open(build_data.DATA_PATH, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.set_meta(fetch_ok="0", parse_warning="")
        self.assertIsNone(build_data._load_previous(build_data.DATA_PATH))
        self.assertIsNone(
            build_data._load_previous(os.path.join(self.tmp, "nope.json"))
        )
        returned = build_data.build(log=lambda *_a: None)
        self.assertEqual(returned, 0)
        self.assertEqual(self.read(build_data.DATA_PATH)["total"], 0)

    # スマホ用の keywords は、1,500件から消えた検索語も含めてパソコン用と同じ（仕様書005）
    def test_mobile_keywords_match_full_data(self):
        self.set_meta(fetch_ok="1", parse_warning="")
        conn = collector.get_db()
        conn.executemany(
            "INSERT INTO items (id, title, keyword, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
            [("r1", "t1", "k1", "2026-10-19T11:00:00+09:00", "2026-10-19T11:00:00+09:00"),
             ("r2", "t2", "k2", "2026-10-19T10:00:00+09:00", "2026-10-19T11:00:00+09:00")])
        conn.commit()
        conn.close()
        with mock.patch.object(build_data, "MOBILE_LIMIT", 1):
            self.assertEqual(build_data.build(log=lambda *_a: None), 2)
        mobile = self.read(build_data.MOBILE_PATH)
        self.assertEqual(mobile["total"], 1)
        self.assertEqual(len(mobile["keyword_counts"]), 1)   # 件数は、入っている出品だけで数える
        self.assertEqual(mobile["keywords"], ["k1", "k2"])
        self.assertEqual(mobile["keywords"], self.read(build_data.DATA_PATH)["keywords"])

    def test_mobile_keywords_match_full_data_when_previous_kept(self):
        self.write_prev()
        self.set_meta(fetch_ok="0", parse_warning="")
        with mock.patch.object(build_data, "MOBILE_LIMIT", 1):
            build_data.build(log=lambda *_a: None)
        mobile = self.read(build_data.MOBILE_PATH)
        self.assertEqual(mobile["keyword_counts"], {"k1": 1})
        self.assertEqual(mobile["keywords"], ["k1", "k2"])

    def test_stale_warning_without_last_run(self):
        self.assertIn("前回取得分", build_data._stale_warning("", None))
        self.assertIn("前回取得分", build_data._stale_warning("", "こわれた日付"))


class ParseItemsLegacyTest(unittest.TestCase):
    # (d) 旧HTMLでも legacy 経路で解析できる
    def test_legacy_html_still_parses(self):
        items = collector.parse_items(LEGACY_HTML, "テスト語")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["id"], "x9999999999")
        self.assertEqual(it["current_price"], 3500)
        self.assertEqual(it["buynow_price"], 9800)
        self.assertEqual(it["bids"], 7)
        self.assertEqual(it["time_left"], "2日10時間")
        self.assertEqual(it["time_minutes"], 3480)
        self.assertEqual(it["postage"], 520)
        self.assertEqual(it["free_shipping"], 0)
        self.assertEqual(it["condition"], "中古")
        self.assertEqual(it["ring_size"], 13.0)
        self.assertEqual(it["keyword"], "テスト語")
        self.assertIsNone(it["end_at"])
        self.assertEqual(it["image"], "https://example.invalid/legacy.jpg")

    def test_legacy_called_directly(self):
        self.assertEqual(len(collector._parse_items_legacy(LEGACY_HTML, "k")), 1)

    def test_garbage_html_returns_empty(self):
        self.assertEqual(collector.parse_items("<html>なにもない</html>", "k"), [])

    def test_broken_next_data_falls_back_to_legacy(self):
        broken = '<script id="__NEXT_DATA__" type="application/json">{"props":</script>'
        self.assertEqual(len(collector.parse_items(broken + LEGACY_HTML, "k")), 1)


if __name__ == "__main__":
    unittest.main()
