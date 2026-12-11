"""build_data.py に足した画像判定の出力（img_*）のテスト。

公開 data.json に出るのは auto モードの成功行のうち 高/中/不一致 だけで、
未判定の item には img_* のキー自体が無いこと（＝サイズ増を判定分だけに留める）を固定する。

実行:
    python3 -I -m unittest discover -s tests -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import build_data  # noqa: E402
import collector  # noqa: E402
import image_judge  # noqa: E402
import soba  # noqa: E402

FUTURE = "2027-01-01T00:00:00+09:00"


class BuildDataJudgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sedori_judge_build_")
        self._db = collector.DB_PATH
        self._web, self._data, self._mobile = (
            build_data.WEB_DIR, build_data.DATA_PATH, build_data.MOBILE_PATH)
        self._status = image_judge.STATUS_PATH
        collector.DB_PATH = os.path.join(self.tmp, "db.sqlite")
        build_data.WEB_DIR = os.path.join(self.tmp, "web")
        build_data.DATA_PATH = os.path.join(build_data.WEB_DIR, "data.json")
        build_data.MOBILE_PATH = os.path.join(build_data.WEB_DIR, "data.mobile.json")
        image_judge.STATUS_PATH = os.path.join(self.tmp, "state", "judge_status.json")
        self._release = image_judge.RELEASE_PATH
        image_judge.RELEASE_PATH = os.path.join(self.tmp, "state",
                                                "judge_release.json")
        # run_judge は見本セットの構築も呼ぶ。既定パスのままだと本番の
        # state/ref_set.json と cache/soba_ref/ を壊す（2026-10-21 に実際に壊した）
        self._ref_set, self._ref_dir = image_judge.REF_SET_PATH, image_judge.REF_DIR
        image_judge.REF_SET_PATH = os.path.join(self.tmp, "state", "ref_set.json")
        image_judge.REF_DIR = os.path.join(self.tmp, "cache", "soba_ref")
        os.makedirs(build_data.WEB_DIR, exist_ok=True)
        collector.init_db()
        self.conn = collector.get_db()
        image_judge.init_tables(self.conn)
        # 既定は非公開（出荷ゲート）。judge_* の出力を見るテストはここで開ける
        image_judge.set_release(True, image_judge.RELEASE_PATH)

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        collector.DB_PATH = self._db
        build_data.WEB_DIR, build_data.DATA_PATH, build_data.MOBILE_PATH = (
            self._web, self._data, self._mobile)
        image_judge.STATUS_PATH = self._status
        image_judge.RELEASE_PATH = self._release
        image_judge.REF_SET_PATH, image_judge.REF_DIR = self._ref_set, self._ref_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_item(self, item_id, title="シルバー ネックレス"):
        self.conn.execute(
            "INSERT OR REPLACE INTO items (id,title,url,image,current_price,keyword,"
            "first_seen,last_seen,end_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (item_id, title, "https://u/%s" % item_id, "https://img/%s.jpg" % item_id,
             1000, "k", "2026-10-19T10:00:00+09:00", "2026-10-19T10:00:00+09:00", FUTURE))
        self.conn.commit()

    def add_judgement(self, item_id, tier="high", line="kiss", mode="auto",
                      status="ok", gemini_line=None, gemini_conf=88,
                      ai_model=None):
        image_judge.save_judgement(self.conn, {
            "id": item_id, "image": "https://img/%s.jpg" % item_id, "mode": mode,
            "judged_at": "2026-10-19T11:00:00+09:00", "final_tier": tier,
            "final_line": line, "status": status,
            "gemini_line": gemini_line if gemini_line is not None else line,
            "gemini_conf": gemini_conf, "gemini_model": image_judge.GEMINI_MODEL,
            "rule_version": image_judge.RULE_VERSION,
            "ai_model": ai_model or image_judge.RELEASE_AI_MODEL})

    def build(self):
        build_data.build(log=lambda *_a: None)
        with open(build_data.DATA_PATH, encoding="utf-8") as f:
            return json.load(f)

    def items_by_id(self, data):
        return {i["id"]: i for i in data["items"]}

    # ── 出力の形 ────────────────────────────────────────────────
    def test_unjudged_item_has_no_img_keys(self):
        self.add_item("u1")
        it = self.items_by_id(self.build())["u1"]
        for key in build_data.JUDGE_FIELDS + build_data.DERIVED_FIELDS:
            self.assertNotIn(key, it)
        self.assertEqual(set(it), set(build_data.BASE_FIELDS))

    def test_high_item_has_img_keys(self):
        self.add_item("h1")
        self.add_judgement("h1", tier="high", line="kiss")
        it = self.items_by_id(self.build())["h1"]
        self.assertEqual(it["img_line"], "kiss")
        self.assertEqual(it["img_tier"], "high")
        self.assertEqual(it["img_price"], "¥8,000〜10,000")
        # 2026-10-20: Vision 廃止で「同じ画像のページ」は出さない
        self.assertNotIn("img_pages", it)
        self.assertNotIn("img_pages", build_data.JUDGE_FIELDS)

    def test_wide_range_family_has_no_price(self):
        # narrow-ring は ¥8,000〜33,000（4.1倍）→ 金額は出さない
        self.add_item("w1")
        self.add_judgement("w1", tier="high", line="narrow-ring")
        it = self.items_by_id(self.build())["w1"]
        self.assertEqual(it["img_tier"], "high")
        self.assertNotIn("img_price", it)

    def test_mid_and_conflict_have_no_price(self):
        self.add_item("m1")
        self.add_item("c1")
        self.add_judgement("m1", tier="mid", line="kiss")
        self.add_judgement("c1", tier="conflict", line=None)
        items = self.items_by_id(self.build())
        self.assertEqual(items["m1"]["img_tier"], "mid")
        self.assertNotIn("img_price", items["m1"])
        self.assertEqual(items["c1"]["img_tier"], "conflict")
        self.assertNotIn("img_line", items["c1"])
        self.assertNotIn("img_price", items["c1"])

    def test_none_error_canary_validate_are_not_published(self):
        for i, (tier, mode, status) in enumerate((
                ("none", "auto", "ok"), ("high", "canary", "ok"),
                ("high", "validate", "ok"), ("high", "auto", "error"))):
            self.add_item("n%d" % i)
            self.add_judgement("n%d" % i, tier=tier, mode=mode, status=status)
        items = self.items_by_id(self.build())
        self.assertEqual(len(items), 4)
        for key in items:
            self.assertNotIn("img_tier", items[key], key)

    def test_img_pages_is_never_emitted(self):
        # 判定行に「同じ画像のページ」が残っていても data.json には出さない
        self.add_item("p1")
        self.add_judgement("p1")
        self.conn.execute("ALTER TABLE image_judgements ADD COLUMN google_pages_json TEXT")
        self.conn.execute("UPDATE image_judgements SET google_pages_json = ?",
                          (json.dumps([["Tiffany", "https://tiffany.com/x"]]),))
        self.conn.commit()
        data = self.build()
        it = self.items_by_id(data)["p1"]
        self.assertNotIn("img_pages", it)
        self.assertEqual(it["img_tier"], "high")
        self.assertNotIn("img_pages", json.dumps(data, ensure_ascii=False))

    # ── 前回 JSON の再利用経路 ──────────────────────────────────
    def _stale_setup(self, prev_items):
        """収集失敗（fetch_ok=0）で前回 data.json を配り直す状況を作る"""
        with open(build_data.DATA_PATH, "w", encoding="utf-8") as f:
            json.dump({"generated_at": "2026-10-20T00:00:00+09:00",
                       "last_run": "2026-10-20T00:00:00+09:00", "warning": "",
                       "keywords": ["k"], "keyword_counts": {"k": 1},
                       "total": len(prev_items), "img_pre": "PRE/", "img_suf": "?SUF",
                       "items": prev_items}, f)
        self.conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES ('fetch_ok','0')")
        self.conn.commit()

    PREV_WITH_BADGE = [{"id": "s1", "keyword": "k", "title": "t",
                        "img_line": "bean", "img_tier": "mid", "img_price": "¥1",
                        "img_pages": [["a", "https://x/y"]]}]

    def test_stale_reuse_respects_the_release_gate(self):
        # 2026-10-21【重大】: 収集失敗時の前回 JSON 再利用がゲートを素通りしていた
        self._stale_setup(self.PREV_WITH_BADGE)
        os.remove(image_judge.RELEASE_PATH)
        logs = []
        build_data.build(log=logs.append)
        with open(build_data.DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            mobile = json.load(f)
        self.assertEqual(data["total"], 1)                  # 前回分は配り直す
        for doc in (data, mobile):
            for key in ("img_line", "img_tier", "img_price", "img_pages"):
                self.assertEqual(sum(1 for i in doc["items"] if key in i), 0, key)
        self.assertTrue(any("出荷ゲート" in m for m in logs), logs)

    def test_stale_reuse_drops_badges_even_when_released(self):
        # 再利用 JSON には rule_version が無く現行ルールか確かめられないので、
        # ゲートが開いていてもバッジは出さない（次の正常 build で復活する）
        self._stale_setup(self.PREV_WITH_BADGE)
        image_judge.set_release(True, image_judge.RELEASE_PATH)
        logs = []
        build_data.build(log=logs.append)
        with open(build_data.DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            mobile = json.load(f)
        self.assertEqual(data["total"], 1)
        for doc in (data, mobile):
            for key in ("img_line", "img_tier", "img_price", "img_pages"):
                self.assertEqual(sum(1 for i in doc["items"] if key in i), 0, key)
        self.assertTrue(any("版を照合できない" in m for m in logs), logs)

    # ── rule_version ────────────────────────────────────────────
    def test_old_rule_version_is_not_published(self):
        self.add_item("rv1")
        image_judge.save_judgement(self.conn, {
            "id": "rv1", "image": "https://img/rv1.jpg", "mode": "auto",
            "judged_at": "2026-10-19T11:00:00+09:00", "final_tier": "high",
            "final_line": "kiss", "status": "ok", "rule_version": "v1"})
        it = self.items_by_id(self.build())["rv1"]
        self.assertNotIn("img_tier", it)
        self.assertEqual(set(it), set(build_data.BASE_FIELDS))

    def test_current_rule_version_is_published(self):
        self.add_item("rv2")
        self.add_judgement("rv2", tier="high", line="kiss")
        self.assertEqual(self.items_by_id(self.build())["rv2"]["img_tier"], "high")

    def test_current_rule_with_unvalidated_backend_is_not_published(self):
        self.add_item("rv3")
        self.add_judgement("rv3", tier="high", line="kiss", ai_model="codex:gpt-5.6-sol")
        self.assertNotIn("img_tier", self.items_by_id(self.build())["rv3"])

    # ── 出荷ゲート（検証合格まで生徒に見せない） ────────────────
    def test_badges_are_hidden_until_released(self):
        # 2026-10-21: 出荷検証に通る前の判定バッジを公開サイトに出さない
        self.add_item("g1")
        self.add_judgement("g1", tier="mid", line="bean")
        os.remove(image_judge.RELEASE_PATH)          # 既定＝ファイル無し
        self.assertFalse(image_judge.release_enabled(image_judge.RELEASE_PATH))
        logs = []
        build_data.build(log=logs.append)
        with open(build_data.DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        it = {i["id"]: i for i in data["items"]}["g1"]
        self.assertEqual(set(it), set(build_data.BASE_FIELDS))
        self.assertEqual(
            sum(1 for i in data["items"] if "img_tier" in i), 0)
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            self.assertEqual(
                sum(1 for i in json.load(f)["items"] if "img_tier" in i), 0)
        self.assertEqual(data["warning"], "")        # 公開文言は増やさない
        self.assertTrue(any("出荷ゲート" in m for m in logs), logs)

    def test_badges_appear_when_released(self):
        self.add_item("g2")
        self.add_judgement("g2", tier="mid", line="bean")
        image_judge.set_release(True, image_judge.RELEASE_PATH)
        it = self.items_by_id(self.build())["g2"]
        self.assertEqual(it["img_tier"], "mid")
        self.assertEqual(it["img_line"], "bean")

    def test_broken_or_false_gate_hides_badges(self):
        self.add_item("g3")
        self.add_judgement("g3", tier="high", line="kiss")
        for bad in ('{"enabled": false}', '{"enabled": "true"}', "{壊れた",
                    "[]", '{"other": 1}'):
            with open(image_judge.RELEASE_PATH, "w", encoding="utf-8") as f:
                f.write(bad)
            self.assertFalse(image_judge.release_enabled(image_judge.RELEASE_PATH), bad)
            it = self.items_by_id(self.build())["g3"]
            self.assertNotIn("img_tier", it, bad)

    def test_release_toggle_is_atomic_and_round_trips(self):
        image_judge.set_release(False, image_judge.RELEASE_PATH)
        self.assertFalse(image_judge.release_enabled(image_judge.RELEASE_PATH))
        image_judge.set_release(True, image_judge.RELEASE_PATH)
        self.assertTrue(image_judge.release_enabled(image_judge.RELEASE_PATH))
        with open(image_judge.RELEASE_PATH, encoding="utf-8") as f:
            self.assertIs(json.load(f)["enabled"], True)
        self.assertFalse(os.path.exists(image_judge.RELEASE_PATH + ".tmp"))

    def test_gate_defaults_to_closed_in_production_paths(self):
        # 本番の既定パスは state/ 配下で、既定（ファイル未作成）は非公開
        self.assertTrue(image_judge.RELEASE_PATH.endswith("judge_release.json"))
        self.assertFalse(image_judge.release_enabled(
            os.path.join(self.tmp, "nope", "judge_release.json")))

    # ── 既存挙動を壊していないこと ──────────────────────────────
    def test_build_survives_init_tables_failure(self):
        # 画像判定テーブルを用意できなくても公開は止めない（従来の15列で書き出す）
        self.add_item("f1")
        orig = image_judge.init_tables
        image_judge.init_tables = lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("移行に失敗"))
        try:
            data = self.build()
        finally:
            image_judge.init_tables = orig
        it = self.items_by_id(data)["f1"]
        self.assertEqual(set(it), set(build_data.BASE_FIELDS))
        # 2026-10-21: 判定系の事情は公開 warning に出さない（内部ログだけ）
        self.assertEqual(data["warning"], "")
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["warning"], "")

    def test_build_survives_unreadable_status(self):
        self.add_item("f2")
        orig = image_judge.warning_text
        image_judge.warning_text = lambda *_a, **_k: (_ for _ in ()).throw(
            image_judge.StateUnreadable("状態が読めない"))
        try:
            data = self.build()
        finally:
            image_judge.warning_text = orig
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["warning"], "")

    def test_build_works_without_judgement_table(self):
        self.add_item("t1")
        self.conn.execute("DROP TABLE image_judgements")
        self.conn.commit()
        it = self.items_by_id(self.build())["t1"]
        self.assertEqual(set(it), set(build_data.BASE_FIELDS))

    def test_mobile_json_matches(self):
        self.add_item("s1")
        self.add_judgement("s1")
        self.build()
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            mobile = json.load(f)
        self.assertEqual(mobile["items"][0]["img_tier"], "high")

    def test_mobile_has_judgement_without_pages(self):
        # PC版・スマホ版とも img_pages は持たない（Vision 廃止後）
        self.add_item("mb1")
        self.add_judgement("mb1", tier="high", line="kiss")
        data = self.build()
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            mobile = json.load(f)
        self.assertNotIn("img_pages", self.items_by_id(data)["mb1"])
        m = {i["id"]: i for i in mobile["items"]}["mb1"]
        self.assertNotIn("img_pages", m)
        self.assertEqual(m["img_tier"], "high")
        self.assertEqual(m["img_price"], "¥8,000〜10,000")

    def test_mobile_item_still_drops_pages_if_they_come_back(self):
        # _mobile_item は将来また重い列を足したときの保険として残している
        self.assertNotIn("img_pages",
                         build_data._mobile_item({"id": "x", "img_pages": [["a", "b"]]}))

    # ── warning に判定系を混ぜない ──────────────────────────────
    def test_paused_judge_is_not_shown_to_readers(self):
        # 判定機能は生徒には見えない機能なので、停止理由も公開しない（内部ログだけ）
        self.add_item("x1")
        image_judge.pause("Gemini API の日次無料枠切れ（HTTP 429）",
                          image_judge.STATUS_PATH)
        logs = []
        build_data.build(log=logs.append)
        with open(build_data.DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        with open(build_data.MOBILE_PATH, encoding="utf-8") as f:
            mobile = json.load(f)
        self.assertEqual(data["warning"], "")
        self.assertEqual(mobile["warning"], "")
        blob = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("Gemini", blob)
        self.assertNotIn("画像判定", blob)
        # 内部ログには残る
        self.assertTrue(any("画像判定の状態" in m and "429" in m for m in logs), logs)

    def test_no_warning_when_not_paused(self):
        self.add_item("y1")
        self.assertEqual(self.build()["warning"], "")

    def test_judge_pause_does_not_trigger_zero_guard(self):
        # 画像判定の停止理由を 0件ガードの判定材料に混ぜない（収集は成功している）
        with open(build_data.DATA_PATH, "w", encoding="utf-8") as f:
            json.dump({"items": [{"id": "old", "keyword": "k"}], "total": 1}, f)
        image_judge.pause("テスト", image_judge.STATUS_PATH)
        data = self.build()
        self.assertEqual(data["total"], 0)          # 前回分を復活させない
        self.assertEqual(data["warning"], "")       # 判定系は公開 warning に出さない

    def test_broken_price_table_does_not_break_build(self):
        # soba.json が壊れていても公開は止めない（img_price を出さないだけ）
        self.add_item("b1")
        self.add_judgement("b1", tier="high", line="kiss")
        orig = image_judge.price_label
        warned = build_data._PRICE_WARNED
        image_judge.price_label = lambda *_a, **_k: (_ for _ in ()).throw(
            ValueError("soba.json が壊れている"))
        build_data._PRICE_WARNED = False
        try:
            it = self.items_by_id(self.build())["b1"]
        finally:
            image_judge.price_label = orig
            build_data._PRICE_WARNED = warned
        self.assertEqual(it["img_tier"], "high")
        self.assertNotIn("img_price", it)

    def test_mixed_family_price_has_note(self):
        self.add_item("mx1")
        self.add_judgement("mx1", tier="high", line="open-heart")
        it = self.items_by_id(self.build())["mx1"]
        self.assertIn("（サイズ要確認）", it["img_price"])

    # ── run_judge は build を止めない ───────────────────────────
    def _with_key(self):
        """キー未配置の環境でも判定経路を通せるようにする"""
        orig = image_judge.read_api_key
        image_judge.read_api_key = lambda *_a, **_k: "TEST-KEY"
        self.addCleanup(lambda: setattr(image_judge, "read_api_key", orig))

    def _patch_run(self, result=None, results=None):
        """image_judge.run を差し替えて、呼ばれた引数を順に記録する"""
        self._with_key()
        calls = []
        orig = image_judge.run

        def fake(conn, **kw):
            calls.append(kw)
            if results:
                return results[min(len(calls) - 1, len(results) - 1)]
            return result or {"status": "ok", "judged": 1}

        image_judge.run = fake
        self.addCleanup(lambda: setattr(image_judge, "run", orig))
        return calls

    def modes(self, calls):
        return [c.get("mode", "auto") for c in calls]

    # ── 本番の state / cache を絶対に触らない（2026-10-21 に実際に壊した） ──
    @staticmethod
    def _snapshot(d):
        """ディレクトリ内の (名前, サイズ, mtime) を採る。無いディレクトリは空"""
        out = {}
        for root, _dirs, files in os.walk(d):
            for n in files:
                p = os.path.join(root, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out[os.path.relpath(p, d)] = (st.st_size, st.st_mtime_ns)
        return out

    def test_production_state_paths_are_redirected(self):
        # テスト中は判定系の書き込み先がすべて一時ディレクトリを指していること。
        # ここが緩むと run_judge が本番の state/ と cache/soba_ref/ を書き換える
        for name in ("STATUS_PATH", "RELEASE_PATH", "REF_SET_PATH", "REF_DIR"):
            path = getattr(image_judge, name)
            self.assertTrue(path.startswith(self.tmp),
                            "%s が本番を指している: %s" % (name, path))

    def test_run_judge_does_not_touch_production_state(self):
        prod_state = os.path.dirname(image_judge.STATE_DIR + os.sep) \
            if False else image_judge.STATE_DIR
        prod_cache = os.path.join(os.path.dirname(image_judge.REF_STATE_PATH),
                                  "..", "cache", "soba_ref")
        before_state = self._snapshot(prod_state)
        before_cache = self._snapshot(os.path.normpath(prod_cache))
        self._patch_run()
        build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        self.assertEqual(self._snapshot(prod_state), before_state,
                         "本番の state/ を書き換えた")
        self.assertEqual(self._snapshot(os.path.normpath(prod_cache)), before_cache,
                         "本番の cache/soba_ref/ を書き換えた")

    def test_total_time_is_shared_by_refs_canary_and_auto(self):
        # 見本づくり・カナリア・auto が与えられた枠を使い切っても、
        # 実経過の合計が --judge-seconds を超えない（1本の締切から配る）
        self._with_key()
        t = [0.0]
        calls, seen = [], []

        def fake_run(conn, **kw):
            calls.append(kw)
            t[0] += float(kw["max_seconds"])      # 枠を使い切る相手を模す
            return {"status": "ok", "judged": 1}

        def fake_refs(conn, **kw):
            seen.append(kw)
            t[0] += float(kw["deadline"].seconds)
            return {"status": "built", "families": {}, "downloaded": 0, "failed": 0}

        orig_run, orig_refs = image_judge.run, image_judge.build_reference_set
        image_judge.run, image_judge.build_reference_set = fake_run, fake_refs
        try:
            build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None,
                                 clock=lambda: t[0])
        finally:
            image_judge.run = orig_run
            image_judge.build_reference_set = orig_refs
        self.assertEqual(self.modes(calls), ["canary", "auto"])
        self.assertLessEqual(t[0], 480, "合計が持ち時間を超えた: %s" % t[0])
        self.assertLessEqual(seen[0]["deadline"].seconds, build_data.REF_SET_SECONDS)
        self.assertGreater(calls[1]["max_seconds"], 0)   # auto にも時間が残る

    def test_build_refs_cli_has_default_caps(self):
        self.assertEqual(build_data.REF_BUILD_MAX, 60)
        self.assertEqual(build_data.REF_BUILD_SECONDS, 600)

    def test_reference_set_is_built_when_due(self):
        # 週1回の見本づくりを judge の先頭で回す（本番 state は触らない）
        self._patch_run()
        seen = []
        orig = image_judge.build_reference_set
        image_judge.build_reference_set = lambda conn, **kw: seen.append(kw) or {
            "status": "built", "families": {}, "downloaded": 0, "failed": 0}
        try:
            build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        finally:
            image_judge.build_reference_set = orig
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["max_downloads"], build_data.REF_SET_MAX_PER_RUN)
        self.assertLessEqual(seen[0]["deadline"].seconds, build_data.REF_SET_SECONDS)

    def test_reference_set_is_skipped_when_fresh(self):
        self._patch_run()
        image_judge.set_release(False, image_judge.RELEASE_PATH)
        image_judge._write_json(image_judge.REF_SET_PATH,
                                {"date": image_judge._now().date().isoformat(),
                                 "complete": True, "families": {"kiss": 1}})
        seen = []
        orig = image_judge.build_reference_set
        image_judge.build_reference_set = lambda conn, **kw: seen.append(kw)
        try:
            build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        finally:
            image_judge.build_reference_set = orig
        self.assertEqual(seen, [])

    def test_reference_set_failure_does_not_stop_judging(self):
        calls = self._patch_run()
        orig = image_judge.build_reference_set
        image_judge.build_reference_set = lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("見本づくり失敗"))
        logs = []
        try:
            build_data.run_judge(15, 480, "sonnet", log=logs.append)
        finally:
            image_judge.build_reference_set = orig
        self.assertEqual(self.modes(calls), ["canary", "auto"])
        self.assertTrue(any("見本セットの構築をスキップ" in m for m in logs), logs)

    def test_canary_runs_before_auto(self):
        # 先に見張りを回す（auto が長引いても見張りが潰れない）
        calls = self._patch_run()
        out = build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        self.assertEqual(self.modes(calls), ["canary", "auto"])
        self.assertIn("canary", out)
        self.assertEqual(calls[0]["max_seconds"], build_data.CANARY_RESERVE_SECONDS)
        self.assertEqual(calls[0]["paths"]["budget"], image_judge.CANARY_BUDGET_PATH)
        self.assertEqual(calls[0]["daily_cap"], image_judge.CANARY_PER_DAY)
        self.assertEqual(calls[0]["max_items"], image_judge.CANARY_PER_RUN)
        self.assertLessEqual(calls[1]["max_seconds"], 480)

    def test_canary_runs_even_if_auto_is_timeboxed_or_capped(self):
        for status in ("timeboxed", "cap", "paused"):
            calls = self._patch_run(result={"status": status})
            build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
            self.assertEqual(self.modes(calls), ["canary", "auto"], status)

    def _consuming(self, ref_seconds=None):
        """枠を使い切る相手を模した (clock, calls, seen, 後始末)"""
        self._with_key()
        t = [0.0]
        calls, seen = [], []

        def fake_run(conn, **kw):
            calls.append(kw)
            t[0] += float(kw["max_seconds"])
            return {"status": "ok", "judged": 1}

        def fake_refs(conn, **kw):
            seen.append(kw)
            t[0] += float(ref_seconds if ref_seconds is not None
                          else kw["deadline"].seconds)
            return {"status": "built", "families": {}, "downloaded": 0, "failed": 0}

        orig_run, orig_refs = image_judge.run, image_judge.build_reference_set
        image_judge.run, image_judge.build_reference_set = fake_run, fake_refs
        self.addCleanup(lambda: setattr(image_judge, "run", orig_run))
        self.addCleanup(lambda: setattr(image_judge, "build_reference_set", orig_refs))
        return t, calls, seen

    def test_auto_is_skipped_when_time_is_already_gone(self):
        # 見本づくりが枠を大きく食み出したら auto は次回に回す（締切を超えない）
        t, calls, _seen = self._consuming(ref_seconds=500)
        out = build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None,
                                   clock=lambda: t[0])
        self.assertEqual(self.modes(calls), [])
        self.assertEqual(out["status"], "timeboxed")

    def test_auto_keeps_a_floor_of_time(self):
        # 短い持ち時間でも auto が0秒にならない（見本・見張りより auto が先）
        calls = self._patch_run()
        build_data.run_judge(15, 120, "sonnet", log=lambda *_a: None)
        self.assertEqual(self.modes(calls), ["auto"])
        self.assertGreaterEqual(calls[0]["max_seconds"],
                                build_data.AUTO_FLOOR_SECONDS - 1)

    def test_child_runs_share_the_parent_deadline(self):
        # 子の run が自前で締切を作ると、準備のぶんだけ枠を食み出す
        calls = self._patch_run()
        build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        for kw in calls:
            self.assertIn("deadline", kw)
            self.assertLessEqual(kw["deadline"].seconds, kw["max_seconds"])

    def test_rounded_child_deadline_never_exceeds_parent_end(self):
        calls = self._patch_run()
        orig_due = image_judge.ref_set_due
        orig_remaining = image_judge.canary_remaining
        image_judge.ref_set_due = lambda: False
        image_judge.canary_remaining = lambda *_a, **_k: 0
        ticks = [0]

        def clock():
            ticks[0] += 1
            return 0.0 if ticks[0] == 1 else 0.4

        try:
            build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None,
                                 clock=clock)
        finally:
            image_judge.ref_set_due = orig_due
            image_judge.canary_remaining = orig_remaining
        self.assertEqual(self.modes(calls), ["auto"])
        self.assertLessEqual(calls[0]["deadline"].end, 480.0)

    def test_no_canary_when_done_for_today(self):
        for i in range(image_judge.CANARY_PER_DAY):
            image_judge.save_judgement(self.conn, {
                "id": "cd%d" % i, "image": "i%d" % i, "mode": "canary",
                "judged_at": image_judge._now().isoformat(), "status": "ok",
                "rule_version": image_judge.RULE_VERSION, "ai_model": "sonnet"})
        calls = self._patch_run()
        build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        self.assertEqual(self.modes(calls), ["auto"])
        self.assertEqual(calls[0]["max_seconds"], 480)   # 時間を取り分けない

    def test_no_key_logs_once_and_skips(self):
        # キー未配置のときはカナリアも auto も呼ばず、ログは1行だけ
        calls = self._patch_run()
        image_judge.read_api_key = lambda *_a, **_k: ""     # _patch_run の stub を上書き
        logs = []
        out = build_data.run_judge(15, 480, "sonnet", log=logs.append)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(calls, [])
        self.assertEqual(logs, [image_judge.UNAVAILABLE_MSG])

    def test_short_budget_does_not_feed_the_canary(self):
        # --judge-seconds 10 では auto の取り分すら足りない＝どちらも回さない
        calls = self._patch_run()
        out = build_data.run_judge(15, 10, "sonnet", log=lambda *_a: None)
        self.assertEqual(self.modes(calls), [])
        self.assertEqual(out["status"], "timeboxed")
        # 通常の持ち時間なら見張りは 90 秒まで
        calls2 = self._patch_run()
        build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None)
        self.assertEqual(calls2[0]["max_seconds"], build_data.CANARY_RESERVE_SECONDS)

    def test_unreadable_key_is_reported_without_secret(self):
        # UTF-8 不正・権限エラーは型名だけ出して build は続ける
        calls = self._patch_run()
        image_judge.read_api_key = lambda *_a, **_k: (_ for _ in ()).throw(
            image_judge.StateUnreadable("APIキーを読めません（UnicodeDecodeError）"))
        logs = []
        out = build_data.run_judge(15, 480, "sonnet", log=logs.append)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(calls, [])
        self.assertEqual(len(logs), 1)
        self.assertIn("キーを読めません", logs[0])
        self.assertIn("StateUnreadable", logs[0])

    def test_blank_key_file_is_unavailable(self):
        calls = self._patch_run()
        image_judge.read_api_key = lambda *_a, **_k: "   "
        logs = []
        out = build_data.run_judge(15, 480, "sonnet", log=logs.append)
        self.assertEqual(out["status"], "unavailable")
        self.assertEqual(calls, [])
        self.assertEqual(logs, [image_judge.UNAVAILABLE_MSG])

    def test_judge_cap_is_passed_through(self):
        calls = self._patch_run()
        build_data.run_judge(15, 480, "sonnet", log=lambda *_a: None, cap=42)
        self.assertEqual(calls[-1].get("mode", "auto"), "auto")
        self.assertEqual(calls[-1]["daily_cap"], 42)

    def test_run_judge_swallows_errors(self):
        # カナリアも auto も同じ例外を出す＝どちらも握りつぶして build を続ける
        self._with_key()
        logs = []
        orig = image_judge.run

        def boom(*_a, **_kw):
            raise RuntimeError("API が死んだ")

        image_judge.run = boom
        try:
            out = build_data.run_judge(1, 480, "sonnet", log=logs.append)
        finally:
            image_judge.run = orig
        self.assertEqual(out["status"], "skipped")
        self.assertTrue(any("カナリアをスキップ" in m for m in logs), logs)
        self.assertTrue(any("画像判定をスキップ" in m for m in logs), logs)

    def test_canary_failure_does_not_stop_auto(self):
        # 見張りが想定外に落ちても auto は走る（別々の try）
        self._with_key()
        logs, calls = [], []
        orig = image_judge.run

        def fake(conn, **kw):
            if kw.get("mode") == "canary":
                raise RuntimeError("見張りが死んだ")
            calls.append(kw)
            return {"status": "ok", "judged": 2}

        image_judge.run = fake
        try:
            out = build_data.run_judge(15, 480, "sonnet", log=logs.append)
        finally:
            image_judge.run = orig
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["canary"]["status"], "skipped")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum("カナリアをスキップ" in m for m in logs), 1)

    def test_auto_failure_keeps_canary_result(self):
        self._with_key()
        logs = []
        orig = image_judge.run

        def fake(conn, **kw):
            if kw.get("mode") == "canary":
                return {"status": "ok", "judged": 3}
            raise RuntimeError("本番判定が死んだ")

        image_judge.run = fake
        try:
            out = build_data.run_judge(15, 480, "sonnet", log=logs.append)
        finally:
            image_judge.run = orig
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(out["canary"]["judged"], 3)
        self.assertEqual(sum("画像判定をスキップ" in m for m in logs), 1)

if __name__ == "__main__":
    unittest.main()
