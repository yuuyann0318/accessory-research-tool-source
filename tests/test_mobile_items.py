"""スマホ版の出品の選び方（仕様書004）"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import build_data  # noqa: E402

NOW = 1_800_000_000


def item(i, end_in):
    return {"id": f"x{i}", "end_at": None if end_in is None else NOW + end_in}


class MobileItemsTest(unittest.TestCase):
    def setUp(self):
        self._limit = build_data.MOBILE_LIMIT
        build_data.MOBILE_LIMIT = 3

    def tearDown(self):
        build_data.MOBILE_LIMIT = self._limit

    def test_newest_kept_and_soon_added_in_order(self):
        items = [
            item(0, 9 * 86400),   # 新着（上限内）
            item(1, None),        # 新着（上限内・終了時刻なし）
            item(2, 5 * 86400),   # 新着（上限内）
            item(3, 3600),        # 上限外・1時間後に終わる → 入る
            item(4, 2 * 86400),   # 上限外・2日後 → 入らない
            item(5, 24 * 3600),   # 上限外・ちょうど24時間 → 入る
            item(6, 24 * 3600 + 1),  # 上限外・24時間を過ぎる → 入らない
            item(7, -60),         # 上限外・終了済み → 入らない
            item(8, None),        # 上限外・終了時刻なし → 入らない
        ]
        got = [it["id"] for it in build_data._mobile_items(items, NOW)]
        self.assertEqual(got, ["x0", "x1", "x2", "x3", "x5"])

    def test_no_duplicates_when_soon_is_also_newest(self):
        items = [item(0, 60), item(1, 60), item(2, 60), item(3, 60)]
        got = [it["id"] for it in build_data._mobile_items(items, NOW)]
        self.assertEqual(got, ["x0", "x1", "x2", "x3"])


if __name__ == "__main__":
    unittest.main()
