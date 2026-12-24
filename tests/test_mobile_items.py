"""スマホ版の出品の選び方（仕様書004）"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_data  # noqa: E402
import collector  # noqa: E402
import test_build_data_judge as _bdj  # noqa: E402  （組ごと読み込むと同じテストが2回数えられる）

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
            item(5, 26 * 3600),   # 上限外・ちょうど26時間（24時間＋余裕2時間） → 入る
            item(6, 26 * 3600 + 1),  # 上限外・26時間を過ぎる → 入らない
            item(7, -60),         # 上限外・終了済み → 入らない
            item(8, None),        # 上限外・終了時刻なし → 入らない
        ]
        got = [it["id"] for it in build_data._mobile_items(items, NOW)]
        self.assertEqual(got, ["x0", "x1", "x2", "x3", "x5"])

    def test_soon_on_screen_is_covered_for_two_hours_after_build(self):
        # 画面は見ている時刻から24時間で数える（web/index.html の remain()）。
        # データを作って2時間後までは、その時点で残り24時間以内の出品がすべて入っている
        items = [item(i, 9 * 86400) for i in range(3)]
        items += [item(100 + m, m * 60) for m in range(1, 30 * 60)]
        got = {it["id"] for it in build_data._mobile_items(items, NOW)}
        for passed in (0, 10 * 60, 30 * 60, 2 * 3600):
            viewed = NOW + passed
            soon = {it["id"] for it in items if viewed < it["end_at"] < viewed + 24 * 3600}
            self.assertEqual(soon - got, set(), f"{passed}秒後")

    def test_no_duplicates_when_soon_is_also_newest(self):
        items = [item(0, 60), item(1, 60), item(2, 60), item(3, 60)]
        got = [it["id"] for it in build_data._mobile_items(items, NOW)]
        self.assertEqual(got, ["x0", "x1", "x2", "x3"])


class MobileBuildPathTest(unittest.TestCase):
    """build() の2つの経路（通常・前回の使い回し）が _mobile_items を通ること。"""

    setUp = _bdj.BuildDataJudgeTest.setUp
    tearDown = _bdj.BuildDataJudgeTest.tearDown
    _stale_setup = _bdj.BuildDataJudgeTest._stale_setup

    def _mobile_ids(self):
        import json
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            return [i["id"] for i in json.load(f)["items"]]

    def _with_limit(self, n):
        old = build_data.MOBILE_LIMIT
        build_data.MOBILE_LIMIT = n
        self.addCleanup(setattr, build_data, "MOBILE_LIMIT", old)

    def test_normal_path_adds_ending_soon(self):
        from datetime import timedelta
        now = collector.now_jst()
        rows = [  # id, 見つかった時刻（新しい順）, 終了までの時間
            ("n1", now - timedelta(minutes=1), timedelta(days=5)),
            ("o1", now - timedelta(days=3), timedelta(hours=2)),
            ("o2", now - timedelta(days=4), timedelta(days=3)),
        ]
        for i, seen, left in rows:
            self.conn.execute(
                "INSERT INTO items (id,title,url,image,current_price,keyword,first_seen,last_seen,end_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (i, "t", "https://u/" + i, "https://img/" + i, 1000, "k",
                 seen.isoformat(), seen.isoformat(), (now + left).isoformat()))
        self.conn.commit()
        self._with_limit(1)
        build_data.build(log=lambda *_a: None)
        self.assertEqual(self._mobile_ids(), ["n1", "o1"])

    def test_reuse_path_adds_ending_soon(self):
        now = collector.now_jst().timestamp()
        prev = [{"id": "p1", "keyword": "k", "title": "t", "end_at": int(now + 5 * 86400)},
                {"id": "p2", "keyword": "k", "title": "t", "end_at": int(now + 3600)},
                {"id": "p3", "keyword": "k", "title": "t", "end_at": int(now + 3 * 86400)}]
        self._stale_setup(prev)
        self._with_limit(1)
        build_data.build(log=lambda *_a: None)
        self.assertEqual(self._mobile_ids(), ["p1", "p2"])


if __name__ == "__main__":
    unittest.main()
