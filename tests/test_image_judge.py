"""image_judge.py（出品画像のライン判定）のテスト。ネットも claude も呼ばない。

opener（HTTP＝Gemini と画像）・runner（claude）・clock（時刻）を差し替えて、
ブランド足切り・2モデル合議・モデル切替・予算・fail-closed・ジェイルの後始末まで
を実測で固定する。

実行:
    python3 -I -m unittest discover -s tests -v
"""
import base64
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import collector  # noqa: E402
import image_judge as ij  # noqa: E402
import soba  # noqa: E402

FIXTURES = os.path.join(TESTS_DIR, "fixtures")
JPEG = b"\xff\xd8\xff" + b"\x00" * 64
# 見本画像は出品画像と別物にする（同じバイト列は「自分の写真」として除外されるため）
REF_JPEG = b"\xff\xd8\xff" + b"\x11" * 64
NOW = datetime(2026, 10, 19, 12, 0, 0, tzinfo=ij.JST)


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


GEMINI_PREFIX = ij.GEMINI_URL_TEMPLATE.split("%s")[0]


def http_error(url, code, payload):
    """本文（JSON）つきの HTTPError。_error_body が読めるよう fp を持たせる"""
    body = payload if isinstance(payload, bytes) else json.dumps(
        payload, ensure_ascii=False).encode("utf-8")
    return urllib.error.HTTPError(url, code, "boom", {}, io.BytesIO(body))


class FakeResponse(object):
    """本物の HTTP 応答に合わせたストリーム（読み切ったら b"" を返す）"""

    def __init__(self, data, ctype="image/jpeg", on_chunk=None):
        self._data = data
        self._pos = 0
        self.headers = {"Content-Type": ctype}
        self.on_chunk = on_chunk        # チャンクごとに時間を消費させる（締切の検証用）

    def read(self, n=-1):
        if self._pos >= len(self._data):
            return b""
        if n is None or n < 0:
            n = len(self._data)
        part = self._data[self._pos:self._pos + n]
        self._pos += len(part)
        if self.on_chunk:
            self.on_chunk(len(part))
        return part

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Read1Response(FakeResponse):
    """read1 が「1回の recv 分」だけ返す本物寄りの応答"""

    def __init__(self, data, ctype="image/jpeg", on_chunk=None, piece=7):
        FakeResponse.__init__(self, data, ctype, on_chunk)
        self.piece = piece
        self.read1_calls = 0

    def read1(self, n=-1):
        self.read1_calls += 1
        return FakeResponse.read(self, min(self.piece, n if n and n > 0 else self.piece))


class FakeSock(object):
    def __init__(self):
        self.timeouts = []

    def settimeout(self, v):
        self.timeouts.append(v)


class SocketResponse(Read1Response):
    """res.fp.raw._sock が取れる応答（チャンクごとの timeout 設定を見る）"""

    def __init__(self, data, **kw):
        Read1Response.__init__(self, data, **kw)
        self.sock = FakeSock()
        self.fp = type("fp", (), {"raw": type("raw", (), {"_sock": self.sock})()})()


class FakeOpener(object):
    """urlopen の代わり。Gemini は JSON、それ以外（出品画像・見本画像）は画像を返す。

    gemini_errors に HTTP コードを並べると、その順に HTTPError を投げる
    （429 → flash-lite へ切替 → ... の検証用）。models に呼ばれたモデル名が残る。
    """

    def __init__(self, gemini="gemini_result_high.json", image=JPEG, gemini_errors=None,
                 consume=None, chunk_seconds=0.0, error_payload=None, ref_image=None):
        self.gemini_payload = fixture(gemini) if isinstance(gemini, str) else gemini
        self.image = image
        # 見本画像（i.gyazo.com）だけ別の中身を返したいとき用。
        # 2026-10-19 実測で gyazo は 503 を返すので「見本0枚」の再現に使う
        self.ref_image = ref_image
        self.gemini_errors = list(gemini_errors or [])   # 先頭から順に HTTP コードを投げる
        self.error_payload = error_payload
        self.requests = []
        self.models = []                # 呼ばれた Gemini のモデル名（順番）
        self.timeouts = []
        self.consume = consume          # 指定 timeout を使い切る挙動（締切の検証用）
        self.chunk_seconds = chunk_seconds   # 本文を小分けで遅延配信する

    def __call__(self, request, timeout=None):
        # 本物の urllib は str の POST 本文を TypeError で弾く。ダミーも同じ契約にする
        # （2026-10-21: 再試行時にリクエスト本文の変数が上書きされる退行を素通りさせた）
        if request.data is not None and not isinstance(request.data, bytes):
            raise TypeError("POST data should be bytes, not %s"
                            % type(request.data).__name__)
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.consume and timeout:
            self.consume(timeout)
        if request.full_url.startswith(GEMINI_PREFIX):
            self.models.append(request.full_url[len(GEMINI_PREFIX):].split(":")[0])
            if self.gemini_errors:
                code = self.gemini_errors.pop(0)
                payload = (self.error_payload if self.error_payload is not None
                           else {"error": {"code": code, "message": "boom"}})
                raise http_error(request.full_url, code, payload)
            body = json.dumps(self.gemini_payload).encode("utf-8")
            return FakeResponse(body, "application/json", on_chunk=self._tick)
        if self.ref_image is not None and "img.invalid" not in request.full_url:
            return FakeResponse(self.ref_image, "image/jpeg", on_chunk=self._tick)
        return FakeResponse(self.image, "image/jpeg", on_chunk=self._tick)

    def _tick(self, _n):
        if self.chunk_seconds and self.consume:
            self.consume(self.chunk_seconds)


class FakeRunner(object):
    """claude サブプロセスの代わり。呼ばれた引数を覚える。"""

    def __init__(self, stdout=None, returncode=0, stderr="", consume=None):
        self.stdout = stdout if stdout is not None else json.dumps(
            fixture("claude_result_high.json"))
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []
        self.consume = consume

    def __call__(self, argv, cwd, timeout, env):
        self.calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout,
                           "env": dict(env)})
        if self.consume and timeout:
            self.consume(timeout)
        return self.returncode, self.stdout, self.stderr


class FakeCodexRunner(object):
    """codex subprocessの代わり。-o のJSONを作り、stdin promptも記録する。"""

    def __init__(self, payload=None, returncode=0, stderr=""):
        self.payload = payload if payload is not None else dict(
            fixture("claude_result_high.json")["structured_output"])
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, argv, cwd, timeout, env, prompt):
        self.calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout,
                           "env": dict(env), "prompt": prompt})
        if self.returncode == 0:
            out = argv[argv.index("-o") + 1]
            with open(out, "w", encoding="utf-8") as f:
                json.dump(self.payload, f, ensure_ascii=False)
        return self.returncode, "", self.stderr


class TempEnv(unittest.TestCase):
    """state / cache / DB を全部一時ディレクトリに逃がす（本番の state を汚さない）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="judge_test_")
        self._db = collector.DB_PATH
        # 本番の state/ を一切見ない・作らない（実運用で一時停止中でもテストが
        # 揺れないように。2026-10-21 に本物の 429 停止で2件落ちた）
        self._status_path = ij.STATUS_PATH
        self._validate_status_path = ij.VALIDATE_STATUS_PATH
        ij.reset_gemini_pacing()    # 12秒間隔の記憶を持ち越さない（テストを待たせない）
        ij.STATUS_PATH = os.path.join(self.tmp, "prod_state", "judge_status.json")
        ij.VALIDATE_STATUS_PATH = os.path.join(self.tmp, "prod_state",
                                               "validate_status.json")
        collector.DB_PATH = os.path.join(self.tmp, "db.sqlite")
        collector.init_db()
        self.conn = collector.get_db()
        ij.init_tables(self.conn)
        self.paths = {
            "status": os.path.join(self.tmp, "state", "judge_status.json"),
            "budget": os.path.join(self.tmp, "state", "image_judge_budget.json"),
            "canary": os.path.join(self.tmp, "state", "canary.jsonl"),
            "ref_dir": os.path.join(self.tmp, "cache", "soba_ref"),
            "jail_root": os.path.join(self.tmp, "cache", "jail"),
            "secret": os.path.join(self.tmp, "secrets", "gemini_api_key.txt"),
            "ref_state": os.path.join(self.tmp, "state", "ref_fetch.json"),
            "web_ref_dir": os.path.join(self.tmp, "web", "img", "soba"),
            "gemini_model": os.path.join(self.tmp, "state", "gemini_model.json"),
        }
        self.entries = soba.load_soba()

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        collector.DB_PATH = self._db
        ij.STATUS_PATH = self._status_path
        ij.VALIDATE_STATUS_PATH = self._validate_status_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_item(self, item_id, title, image="https://img.invalid/%s.jpg",
                 ring_size=None, end_at=None, first_seen="2026-10-19T11:00:00+09:00",
                 brand_id=ij.TIFFANY_BRAND_ID, brand_path=None):
        """既定はブランド足切りに通る出品（brandId=101219）。

        足切り側を試すテストだけ brand_id / brand_path を明示する。
        """
        self.conn.execute(
            "INSERT OR REPLACE INTO items (id,title,url,image,current_price,keyword,"
            "first_seen,last_seen,end_at,ring_size,brand_id,brand_path) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, title, "https://u/%s" % item_id, image % item_id if "%s" in image
             else image, 1000, "k", first_seen, first_seen,
             end_at or "2026-10-25T00:00:00+09:00", ring_size, brand_id, brand_path))
        self.conn.commit()

    def judgements(self):
        cur = self.conn.execute("SELECT * FROM image_judgements ORDER BY id")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# ── Gemini 呼び出し ─────────────────────────────────────────────
class GeminiRequestTest(TempEnv):
    """リクエストの形（キーの置き場・画像・スキーマ）と 429/403/5xx の扱い"""

    def candidates(self):
        return ij.family_candidates(self.entries)      # 第1段＝全 family

    def classify(self, op, **kw):
        kw.setdefault("api_key", "K")
        kw.setdefault("sleeper", lambda _s: None)
        kw.setdefault("clock", lambda: NOW)
        kw.setdefault("model_state_path", self.paths["gemini_model"])
        cands = kw.pop("candidates", None) or self.candidates()
        return ij.gemini_classify(JPEG, cands, kw.pop("refs", None), opener=op, **kw)

    def body_of(self, op, index=0):
        return json.loads(op.requests[index].data.decode("utf-8"))

    def test_key_goes_to_header_not_url(self):
        op = FakeOpener()
        out = self.classify(op, api_key="SECRET-KEY")
        self.assertEqual(out["line"], "open-heart")
        req = op.requests[0]
        self.assertNotIn("SECRET-KEY", req.full_url)
        self.assertEqual(req.get_header("X-goog-api-key"), "SECRET-KEY")
        self.assertTrue(req.full_url.endswith(":generateContent"), req.full_url)

    def test_missing_key(self):
        with self.assertRaises(ij.JudgeError):
            self.classify(FakeOpener(), api_key="")

    def test_no_candidates(self):
        with self.assertRaises(ij.JudgeError):
            ij.gemini_classify(JPEG, [], None, api_key="K", opener=FakeOpener())

    def test_default_model_is_flash(self):
        op = FakeOpener()
        out = self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL])
        self.assertEqual(out["model"], ij.GEMINI_MODEL)
        self.assertFalse(out["switched"])

    def test_body_carries_item_image_and_schema(self):
        op = FakeOpener()
        self.classify(op)
        body = self.body_of(op)
        parts = body["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(parts[1]["inline_data"]["data"]), JPEG)
        gen = body["generationConfig"]
        self.assertEqual(gen["temperature"], 0)
        self.assertEqual(gen["response_mime_type"], "application/json")
        enum = gen["response_schema"]["properties"]["line"]["enum"]
        self.assertIn("none", enum)
        self.assertEqual(len(enum), len(self.candidates()) + 1)
        self.assertEqual(sorted(gen["response_schema"]["required"]),
                         ["alternates", "category", "confidence", "is_tiffany",
                          "line", "reason"])

    def test_stage1_offers_every_family(self):
        # 10-20 の失敗（正解が選択肢に無い）を二度と起こさないための固定
        op = FakeOpener()
        self.classify(op)
        enum = self.body_of(op)["generationConfig"][
            "response_schema"]["properties"]["line"]["enum"]
        fams = {e["family"] for e in self.entries}
        self.assertEqual(len(fams), 61)
        self.assertTrue(fams <= set(enum), fams - set(enum))
        # 10-20/10-21 のカナリアで正解だった family が全部入っていること
        for fam in ("atlas-ring", "narrow-ring", "interlocking", "apple",
                    "open-heart-earrings", "grooved-ring"):
            self.assertIn(fam, enum, fam)

    def test_stage1_prompt_has_no_reference_column(self):
        op = FakeOpener()
        self.classify(op)
        prompt = self.body_of(op)["contents"][0]["parts"][-1]["text"]
        self.assertIn("見本画像はありません", prompt)
        self.assertNotIn("見本画像: あり", prompt)
        self.assertIn("alternates", prompt)
        # 1枚目の出品画像だけ（見本は添付しない）
        self.assertEqual(
            len([p for p in self.body_of(op)["contents"][0]["parts"]
                 if "inline_data" in p]), 1)

    def test_title_is_not_sent(self):
        op = FakeOpener()
        self.classify(op)
        blob = json.dumps(self.body_of(op), ensure_ascii=False)
        self.assertNotIn("ティファニー オープンハート ネックレス 美品", blob)

    def test_reference_images_are_attached(self):
        ref = os.path.join(self.tmp, "ref.jpg")
        with open(ref, "wb") as f:
            f.write(JPEG)
        cands = self.candidates()[:ij.MAX_STAGE2_CANDIDATES]
        op = FakeOpener()
        self.classify(op, refs={cands[0]["id"]: ref}, candidates=cands, stage=2)
        parts = self.body_of(op)["contents"][0]["parts"]
        inlines = [p for p in parts if "inline_data" in p]
        self.assertEqual(len(inlines), 2)            # 出品1枚＋見本1枚
        prompt = parts[-1]["text"]
        self.assertIn("%s / " % cands[0]["id"], prompt)
        self.assertIn("見本画像: あり", prompt)
        self.assertIn("見本画像: なし", prompt)      # 残りの候補は「なし」

    def test_unreadable_reference_is_skipped(self):
        cands = self.candidates()[:ij.MAX_STAGE2_CANDIDATES]
        op = FakeOpener()
        out = self.classify(op, refs={cands[0]["id"]: "/does/not/exist.jpg"},
                            candidates=cands, stage=2)
        parts = self.body_of(op)["contents"][0]["parts"]
        self.assertEqual(len([p for p in parts if "inline_data" in p]), 1)
        self.assertNotIn("見本画像: あり", parts[-1]["text"])
        self.assertEqual(out["line"], "open-heart")

    def test_stage2_attaches_at_most_six_references(self):
        # 見本画像の添付枚数の上限＝第2段の閉集合の大きさ
        ref = os.path.join(self.tmp, "ref6.jpg")
        with open(ref, "wb") as f:
            f.write(JPEG)
        cands = self.candidates()[:ij.MAX_STAGE2_CANDIDATES]
        op = FakeOpener()
        self.classify(op, refs={c["id"]: ref for c in cands}, candidates=cands, stage=2)
        inlines = [p for p in self.body_of(op)["contents"][0]["parts"]
                   if "inline_data" in p]
        self.assertEqual(len(inlines), ij.MAX_STAGE2_CANDIDATES + 1)

    def test_403_is_auth_error(self):
        op = FakeOpener(gemini_errors=[403],
                        error_payload=fixture("gemini_result_403.json"))
        with self.assertRaises(ij.GeminiAuthError):
            self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL])     # 切り替えずに即止める

    def test_429_waits_and_retries_the_same_model_first(self):
        # 2026-10-21 実測: 6リクエスト/1分未満で 429 → まず毎分制限を疑って待つ
        op = FakeOpener(gemini_errors=[429],
                        error_payload=fixture("gemini_result_429.json"))
        slept = []
        out = self.classify(op, sleeper=slept.append)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL])
        self.assertFalse(out["switched"])
        self.assertIn(27.0, slept)          # RetryInfo の retryDelay="27s" に従う
        self.assertIsNone(ij._read_json(self.paths["gemini_model"], None))

    def test_429_without_retry_info_waits_the_default(self):
        op = FakeOpener(gemini_errors=[429],
                        error_payload={"error": {"code": 429, "message": "quota"}})
        slept = []
        self.classify(op, sleeper=slept.append)
        self.assertIn(float(ij.GEMINI_RATE_WAIT), [float(s) for s in slept])

    def test_retry_delay_is_capped(self):
        op = FakeOpener(gemini_errors=[429], error_payload={"error": {
            "code": 429, "message": "quota",
            "details": [{"@type": "google.rpc.RetryInfo", "retryDelay": "900s"}]}})
        slept = []
        self.classify(op, sleeper=slept.append)
        self.assertIn(float(ij.GEMINI_RATE_WAIT_MAX), [float(s) for s in slept])

    def test_429_twice_switches_to_lite(self):
        op = FakeOpener(gemini_errors=[429, 429],
                        error_payload=fixture("gemini_result_429.json"))
        out = self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL,
                                     ij.GEMINI_FALLBACK_MODEL])
        self.assertTrue(out["switched"])
        self.assertEqual(out["model"], ij.GEMINI_FALLBACK_MODEL)
        # 同じ日はもう flash を叩かない
        self.assertEqual(
            ij.current_gemini_model(self.paths["gemini_model"], lambda: NOW),
            ij.GEMINI_FALLBACK_MODEL)

    def test_429_three_times_per_minute_is_ratelimited_not_daily(self):
        # 毎分制限なら当日停止しない（run を終えるだけ）
        op = FakeOpener(gemini_errors=[429, 429, 429],
                        error_payload=fixture("gemini_result_429.json"))
        with self.assertRaises(ij.GeminiRateLimited) as cm:
            self.classify(op)
        self.assertNotIsInstance(cm.exception, ij.GeminiExhausted)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL,
                                     ij.GEMINI_FALLBACK_MODEL])

    def test_429_three_times_per_day_is_exhausted(self):
        # 本文に PerDay があるときだけ日次枠切れ扱い
        op = FakeOpener(gemini_errors=[429, 429, 429],
                        error_payload=fixture("gemini_result_429_daily.json"))
        with self.assertRaises(ij.GeminiExhausted):
            self.classify(op)

    def test_429_on_lite_retries_once_then_gives_up(self):
        ij.set_gemini_model(ij.GEMINI_FALLBACK_MODEL, self.paths["gemini_model"],
                            lambda: NOW)
        op = FakeOpener(gemini_errors=[429, 429],
                        error_payload=fixture("gemini_result_429.json"))
        with self.assertRaises(ij.GeminiRateLimited):
            self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_FALLBACK_MODEL,
                                     ij.GEMINI_FALLBACK_MODEL])

    def test_calls_are_paced(self):
        # 連続呼び出しは GEMINI_MIN_INTERVAL 秒以上空ける（5 RPM 相当）
        t = [0.0]
        slept = []

        def sleeper(sec):
            slept.append(float(sec))
            t[0] += float(sec)

        ij.reset_gemini_pacing()
        for _ in range(2):
            self.classify(FakeOpener(), sleeper=sleeper,
                          deadline=ij.Deadline(600, monotonic=lambda: t[0]))
        self.assertTrue(slept, "2回目の呼び出しで待っていない")
        self.assertGreaterEqual(max(slept), ij.GEMINI_MIN_INTERVAL - 1)

    def test_model_state_resets_next_day(self):
        ij.set_gemini_model(ij.GEMINI_FALLBACK_MODEL, self.paths["gemini_model"],
                            lambda: NOW)
        tomorrow = NOW + timedelta(days=1)
        self.assertEqual(
            ij.current_gemini_model(self.paths["gemini_model"], lambda: tomorrow),
            ij.GEMINI_MODEL)

    def test_unknown_model_state_falls_back_to_default(self):
        ij._write_json(self.paths["gemini_model"],
                       {"date": NOW.date().isoformat(), "model": "gpt-9"})
        self.assertEqual(
            ij.current_gemini_model(self.paths["gemini_model"], lambda: NOW),
            ij.GEMINI_MODEL)
        self.assertFalse(ij.set_gemini_model("gpt-9", self.paths["gemini_model"],
                                             lambda: NOW))

    def test_broken_model_state_falls_back_to_default(self):
        os.makedirs(os.path.dirname(self.paths["gemini_model"]), exist_ok=True)
        with open(self.paths["gemini_model"], "w", encoding="utf-8") as f:
            f.write("{壊れた")
        self.assertEqual(
            ij.current_gemini_model(self.paths["gemini_model"], lambda: NOW),
            ij.GEMINI_MODEL)

    def test_500_retries_once_with_same_model(self):
        op = FakeOpener(gemini_errors=[503])
        out = self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL])
        self.assertFalse(out["switched"])

    def test_500_twice_is_item_error(self):
        op = FakeOpener(gemini_errors=[503, 503])
        with self.assertRaises(ij.JudgeError) as cm:
            self.classify(op)
        self.assertNotIsInstance(cm.exception, ij.GeminiExhausted)
        self.assertNotIsInstance(cm.exception, ij.GeminiAuthError)

    def test_429_after_5xx_keeps_its_own_retry_budget(self):
        # 2026-10-21 実機で踏んだ退行: 503 の再試行が 429 の枠を食い潰していた。
        # 503 →（同モデル再試行）→ 429 →（待って同モデル再試行）→ 成功
        op = FakeOpener(gemini_errors=[503, 429],
                        error_payload=fixture("gemini_result_429.json"))
        out = self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL] * 3)
        self.assertFalse(out["switched"])

    def test_429_after_5xx_can_still_reach_lite(self):
        op = FakeOpener(gemini_errors=[503, 429, 429],
                        error_payload=fixture("gemini_result_429.json"))
        out = self.classify(op)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL,
                                     ij.GEMINI_MODEL, ij.GEMINI_FALLBACK_MODEL])
        self.assertTrue(out["switched"])
        self.assertEqual(
            ij.current_gemini_model(self.paths["gemini_model"], lambda: NOW),
            ij.GEMINI_FALLBACK_MODEL)

    def test_5xx_retry_budget_is_only_one(self):
        # 5xx が2回続いたらモデルを変えずに item エラー（無限リトライしない）
        op = FakeOpener(gemini_errors=[503, 503])
        with self.assertRaises(ij.JudgeError) as cm:
            self.classify(op)
        self.assertNotIsInstance(cm.exception, ij.GeminiExhausted)
        self.assertEqual(op.models, [ij.GEMINI_MODEL, ij.GEMINI_MODEL])

    def test_attempts_are_bounded(self):
        op = FakeOpener(gemini_errors=[503, 429, 503, 503, 503])
        with self.assertRaises(ij.JudgeError):
            self.classify(op)
        self.assertLessEqual(len(op.models), ij.GEMINI_MAX_ATTEMPTS)

    def test_retry_sends_the_same_bytes_body(self):
        # 2026-10-21 実機の退行: 再試行で本文がエラー文字列に差し替わっていた
        op = FakeOpener(gemini_errors=[503, 429],
                        error_payload=fixture("gemini_result_429.json"))
        self.classify(op)
        bodies = [q.data for q in op.requests]
        self.assertEqual(len(bodies), 3)
        self.assertTrue(all(isinstance(b, bytes) for b in bodies))
        self.assertEqual(len(set(bodies)), 1)      # 毎回まったく同じ本文を送る

    def test_attached_reference_count_is_actual(self):
        # 読めない見本は数に入れない（「高」の条件に効くので実数であること）
        ok = os.path.join(self.tmp, "ok.jpg")
        with open(ok, "wb") as f:
            f.write(JPEG)
        cands = self.candidates()[:3]
        out = self.classify(FakeOpener(), candidates=cands, stage=2,
                            refs={cands[0]["id"]: ok,
                                  cands[1]["id"]: "/does/not/exist.jpg"})
        self.assertEqual(out["refs"], 1)

    def test_pacing_that_cannot_fit_the_deadline_does_not_send(self):
        # 締切で待ちを削って送ると自分で 429 を誘発する。送らずに時間切れにする
        t = [0.0]
        ij.reset_gemini_pacing()
        op = FakeOpener()
        self.classify(op, deadline=ij.Deadline(600, monotonic=lambda: t[0]))
        self.assertEqual(len(op.requests), 1)
        short = ij.Deadline(5, monotonic=lambda: t[0])     # 12秒を待てない
        with self.assertRaises(ij.DeadlineExceeded):
            self.classify(op, deadline=short)
        self.assertEqual(len(op.requests), 1)              # 2本目を送っていない

    def test_retry_wait_that_cannot_fit_the_deadline_does_not_send(self):
        t = [0.0]
        ij.reset_gemini_pacing()
        op = FakeOpener(gemini_errors=[429],
                        error_payload=fixture("gemini_result_429.json"))
        with self.assertRaises(ij.DeadlineExceeded):
            self.classify(op, deadline=ij.Deadline(20, monotonic=lambda: t[0]))
        self.assertEqual(len(op.requests), 1)   # retryDelay 27秒を待てないので送らない

    def test_error_body_is_chunk_read_and_capped(self):
        huge = b"x" * (ij.MAX_ERROR_BODY * 2)
        e = http_error("https://x/y", 500, huge)
        self.assertLessEqual(len(ij._error_body(e)), ij.MAX_ERROR_BODY + 1)

    def test_error_body_respects_the_deadline(self):
        t = [0.0]
        e = http_error("https://x/y", 500, b"y" * (ij.READ_CHUNK * 8))
        e.read1 = lambda n=-1: (t.__setitem__(0, t[0] + 5) or b"y" * min(n, 16))
        dl = ij.Deadline(10, monotonic=lambda: t[0])
        out = ij._error_body(e, deadline=dl)     # 締切でも例外を外に出さない
        self.assertIsInstance(out, str)
        self.assertLessEqual(t[0], 15)

    def test_three_blind_429s_stop_for_the_day(self):
        # 本文が毎回空で毎分か日次か分からない → 安全側＝当日停止
        op = FakeOpener(gemini_errors=[429, 429, 429], error_payload=b"")
        with self.assertRaises(ij.GeminiExhausted) as cm:
            self.classify(op)
        self.assertIn("本文なし", str(cm.exception))

    def test_exception_carries_model_and_switch(self):
        op = FakeOpener(gemini_errors=[429, 429, 429], error_payload=b"")
        with self.assertRaises(ij.GeminiExhausted) as cm:
            self.classify(op)
        self.assertTrue(getattr(cm.exception, "switched", False))
        self.assertEqual(cm.exception.model, ij.GEMINI_FALLBACK_MODEL)

    def test_rate_limit_hint_reads_quota_and_delay(self):
        delay, daily = ij._rate_limit_hint(
            json.dumps(fixture("gemini_result_429.json")))
        self.assertEqual((delay, daily), (27.0, False))
        delay, daily = ij._rate_limit_hint(
            json.dumps(fixture("gemini_result_429_daily.json")))
        self.assertEqual((delay, daily), (41.0, True))
        self.assertEqual(ij._rate_limit_hint("not json"), (None, False))

    def test_400_is_item_error_without_retry(self):
        op = FakeOpener(gemini_errors=[400])
        with self.assertRaises(ij.JudgeError) as cm:
            self.classify(op)
        self.assertNotIsInstance(cm.exception, ij.GeminiAuthError)
        self.assertEqual(op.models, [ij.GEMINI_MODEL])


class GeminiParseTest(unittest.TestCase):
    """応答の検証（schema で効かない範囲・enum 外・安全ブロック・思考パート）"""

    def setUp(self):
        self.entries = soba.load_soba()
        self.cands = ij.family_candidates(self.entries)

    def parse(self, payload):
        if isinstance(payload, str):
            payload = fixture(payload)
        return ij.parse_gemini_output(payload, self.cands, "K")

    def wrap(self, obj, finish="STOP"):
        return {"candidates": [{"content": {"parts": [
            {"text": json.dumps(obj, ensure_ascii=False)}]}, "finishReason": finish}]}

    def test_high_fixture(self):
        out = self.parse("gemini_result_high.json")
        self.assertEqual((out["line"], out["confidence"], out["is_tiffany"]),
                         ("open-heart", 88, True))

    def test_none_fixture(self):
        self.assertEqual(self.parse("gemini_result_none.json")["line"], "none")

    def test_out_of_range_confidence_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse("gemini_result_invalid.json")

    def test_line_outside_candidates_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse(self.wrap({"is_tiffany": True, "line": "not-a-real-line",
                                  "confidence": 90, "category": "ring", "reason": "x"}))

    def test_alternates_are_cleaned(self):
        out = self.parse(self.wrap({
            "is_tiffany": True, "line": "open-heart", "confidence": 90,
            "category": "necklace", "reason": "x",
            "alternates": ["loving-heart", "open-heart", "none", "loving-heart",
                           "not-a-real-line", "apple", "kiss", "bean"]}))
        # 本命と同じ・候補外・"none"・重複を落とし、最大 MAX_ALTERNATES 件
        self.assertEqual(out["alternates"], ["loving-heart", "apple", "kiss"])

    def test_reason_is_redacted_and_capped(self):
        key = "AIzaSyTOPSECRETKEY123456"
        out = ij.parse_gemini_output(self.wrap({
            "is_tiffany": True, "line": "open-heart", "confidence": 90,
            "category": "necklace",
            "reason": "key=%s\n  改行と  空白 %s" % (key, "x" * 900)}),
            self.cands, key)
        self.assertNotIn(key, out["reason"])
        self.assertIn("***", out["reason"])
        self.assertNotIn("\n", out["reason"])
        self.assertLessEqual(len(out["reason"]), ij.DETAIL_LIMIT)

    def test_non_integer_error_code_is_ignored(self):
        # code が int でなければ認証・枠切れに誤分類しない
        for bad in ("403", {"v": 429}, None, True, 403.0):
            with self.assertRaises(ij.JudgeError, msg=repr(bad)) as cm:
                self.parse({"error": {"code": bad, "message": "x"}})
            self.assertNotIsInstance(cm.exception, ij.GeminiAuthError)
            self.assertNotIsInstance(cm.exception, ij.GeminiExhausted)
            self.assertNotIsInstance(cm.exception, ij.GeminiRateLimited)

    def test_alternates_may_be_missing(self):
        out = self.parse(self.wrap({"is_tiffany": True, "line": "open-heart",
                                    "confidence": 90, "category": "necklace",
                                    "reason": "x"}))
        self.assertEqual(out["alternates"], [])

    def test_alternates_of_wrong_type_is_empty(self):
        out = self.parse(self.wrap({"is_tiffany": True, "line": "open-heart",
                                    "confidence": 90, "category": "necklace",
                                    "reason": "x", "alternates": "kiss"}))
        self.assertEqual(out["alternates"], [])

    def test_bad_category_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse(self.wrap({"is_tiffany": True, "line": "open-heart",
                                  "confidence": 90, "category": "watch", "reason": "x"}))

    def test_non_boolean_is_tiffany_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse(self.wrap({"is_tiffany": "yes", "line": "open-heart",
                                  "confidence": 90, "category": "necklace",
                                  "reason": "x"}))

    def test_non_json_text_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse({"candidates": [{"content": {"parts": [{"text": "わかりません"}]},
                                        "finishReason": "STOP"}]})

    def test_empty_body_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.parse({"candidates": [{"content": {"parts": []},
                                        "finishReason": "STOP"}]})

    def test_thought_parts_are_ignored(self):
        payload = {"candidates": [{"content": {"parts": [
            {"text": "内部の思考", "thought": True},
            {"text": json.dumps({"is_tiffany": True, "line": "open-heart",
                                 "confidence": 80, "category": "necklace",
                                 "reason": "r"})}]}, "finishReason": "STOP"}]}
        self.assertEqual(self.parse(payload)["confidence"], 80)

    def test_safety_block_is_error(self):
        with self.assertRaises(ij.JudgeError) as cm:
            self.parse({"promptFeedback": {"blockReason": "SAFETY"}})
        self.assertNotIsInstance(cm.exception, ij.GeminiAuthError)

    def test_truncated_answer_is_error(self):
        with self.assertRaises(ij.JudgeError):
            self.parse({"candidates": [{"content": {"parts": [
                {"text": '{"is_tiffany":'}]}, "finishReason": "MAX_TOKENS"}]})

    def test_error_payload_is_classified(self):
        with self.assertRaises(ij.GeminiAuthError):
            self.parse({"error": {"code": 403, "message": "nope"}})
        # 本文に PerDay 等が無ければ毎分制限（当日停止しない）
        with self.assertRaises(ij.GeminiRateLimited) as cm:
            self.parse({"error": {"code": 429, "message": "quota"}})
        self.assertNotIsInstance(cm.exception, ij.GeminiExhausted)
        with self.assertRaises(ij.GeminiExhausted):
            self.parse(fixture("gemini_result_429_daily.json"))
        with self.assertRaises(ij.JudgeError) as cm:
            self.parse({"error": {"code": 400, "message": "bad"}})
        self.assertNotIsInstance(cm.exception, ij.GeminiAuthError)
        self.assertNotIsInstance(cm.exception, ij.GeminiRateLimited)


# ── 画像の取得 ──────────────────────────────────────────────────
class FetchImageTest(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    WEBP = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 32

    def fetch(self, data):
        return ij.fetch_image("https://img.invalid/a.jpg?pri=l",
                              opener=FakeOpener(image=data))

    def test_jpeg_png_webp_are_accepted(self):
        self.assertEqual(self.fetch(JPEG)[1], ".jpg")
        self.assertEqual(self.fetch(self.PNG)[1], ".png")
        self.assertEqual(self.fetch(self.WEBP)[1], ".webp")

    def test_html_is_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.fetch(b"<html>not an image")

    def test_thumbnail_size_is_requested(self):
        op = FakeOpener()
        ij.fetch_image("https://img.invalid/a.jpg?pri=l&w=300&h=300", opener=op)
        self.assertEqual(op.requests[0].full_url, "https://img.invalid/a.jpg?w=600&h=600")


class ChunkedReadTest(TempEnv):
    """本文が少しずつ届く相手でも締切を超えない（HTTP timeout では防げない）"""

    def slow_env(self, body_bytes, chunk_seconds, seconds):
        t = [0.0]

        def consume(sec):
            t[0] += float(sec)

        op = FakeOpener(image=body_bytes, consume=consume,
                        chunk_seconds=chunk_seconds)
        return t, op, ij.Deadline(seconds, monotonic=lambda: t[0])

    def test_slow_body_hits_deadline(self):
        big = b"\xff\xd8\xff" + b"\x00" * (ij.READ_CHUNK * 20)
        t, op, dl = self.slow_env(big, chunk_seconds=5, seconds=40)
        with self.assertRaises(ij.DeadlineExceeded):
            ij.fetch_image("https://img.invalid/a.jpg", opener=op, deadline=dl)
        self.assertLessEqual(t[0], 45, "締切を超えて受信し続けた: %.1f秒" % t[0])

    def test_fast_body_completes(self):
        small = b"\xff\xd8\xff" + b"\x00" * 100
        t, op, dl = self.slow_env(small, chunk_seconds=1, seconds=40)
        data, ext = ij.fetch_image("https://img.invalid/a.jpg", opener=op, deadline=dl)
        self.assertEqual(ext, ".jpg")
        self.assertLess(t[0], 40)

    def test_gemini_body_is_chunk_read(self):
        t = [0.0]

        def consume(sec):
            t[0] += float(sec)

        op = FakeOpener(consume=consume, chunk_seconds=30)
        dl = ij.Deadline(20, monotonic=lambda: t[0])
        with self.assertRaises(ij.DeadlineExceeded):
            ij.gemini_classify(JPEG, ij.build_candidates({}, self.entries), None,
                               api_key="k", opener=op, deadline=dl,
                               sleeper=lambda _s: None, clock=lambda: NOW,
                               model_state_path=self.paths["gemini_model"])
        self.assertLessEqual(t[0], 25)

    def test_oversized_body_is_rejected(self):
        huge = b"\xff\xd8\xff" + b"\x00" * (ij.MAX_IMAGE_BYTES + 10)
        with self.assertRaises(ij.JudgeError) as cm:
            ij.fetch_image("https://img.invalid/a.jpg", opener=FakeOpener(image=huge))
        self.assertIn("大きすぎ", str(cm.exception))

    def test_deadline_is_not_converted_before_retry(self):
        # 429 の再試行前に締切に達したら DeadlineExceeded のまま上げる（JudgeError に丸めない）
        t = [0.0]
        op = FakeOpener(gemini_errors=[429],
                        error_payload=fixture("gemini_result_429.json"),
                        consume=lambda s: t.__setitem__(0, t[0] + s))
        dl = ij.Deadline(3, monotonic=lambda: t[0])
        with self.assertRaises(ij.DeadlineExceeded):
            ij.gemini_classify(JPEG, ij.build_candidates({}, self.entries), None,
                               api_key="k", opener=op, deadline=dl, clock=lambda: NOW,
                               model_state_path=self.paths["gemini_model"],
                               sleeper=lambda s: t.__setitem__(0, t[0] + 10))


class ReadLimitedTest(unittest.TestCase):
    """本文の読み方（read1 優先・上限・締切・ソケット timeout）"""

    BODY = b"\xff\xd8\xff" + bytes(range(256)) * 10

    def test_read1_is_preferred_and_reassembles(self):
        res = Read1Response(self.BODY, piece=5)
        out = ij._read_limited(res, ij.MAX_IMAGE_BYTES)
        self.assertEqual(out, self.BODY)
        self.assertGreater(res.read1_calls, 1)      # 細切れで読んでいる

    def test_falls_back_to_read_without_read1(self):
        res = FakeResponse(self.BODY)
        self.assertFalse(hasattr(res, "read1"))
        self.assertEqual(ij._read_limited(res, ij.MAX_IMAGE_BYTES, chunk=8), self.BODY)

    def test_limit_is_enforced_on_both_paths(self):
        for res in (Read1Response(self.BODY, piece=5), FakeResponse(self.BODY)):
            out = ij._read_limited(res, 10, chunk=8)
            self.assertGreater(len(out), 10)        # 上限超過を検知できる長さで止める
            self.assertLess(len(out), len(self.BODY))

    def test_deadline_checked_every_chunk(self):
        t = [0.0]
        res = Read1Response(self.BODY, piece=5,
                            on_chunk=lambda n: t.__setitem__(0, t[0] + 3))
        dl = ij.Deadline(10, monotonic=lambda: t[0])
        with self.assertRaises(ij.DeadlineExceeded):
            ij._read_limited(res, ij.MAX_IMAGE_BYTES, dl)
        self.assertLessEqual(t[0], 15)

    def test_socket_timeout_is_capped_per_chunk(self):
        t = [0.0]
        res = SocketResponse(self.BODY, piece=500,
                             on_chunk=lambda n: t.__setitem__(0, t[0] + 1))
        dl = ij.Deadline(100, monotonic=lambda: t[0])
        ij._read_limited(res, ij.MAX_IMAGE_BYTES, dl)
        self.assertTrue(res.sock.timeouts)
        self.assertTrue(all(v <= ij.SOCKET_CHUNK_TIMEOUT for v in res.sock.timeouts))

    def test_socket_timeout_follows_remaining_time(self):
        t = [0.0]
        res = SocketResponse(self.BODY, piece=500,
                             on_chunk=lambda n: t.__setitem__(0, t[0] + 1))
        dl = ij.Deadline(5, monotonic=lambda: t[0])
        try:
            ij._read_limited(res, ij.MAX_IMAGE_BYTES, dl)
        except ij.DeadlineExceeded:
            pass
        self.assertTrue(all(v <= 5 for v in res.sock.timeouts), res.sock.timeouts)

    def test_missing_socket_is_tolerated(self):
        self.assertFalse(ij._set_socket_timeout(FakeResponse(b"x"), 5))

    def test_socket_timeout_through_http_error(self):
        # HTTPError は本体を fp に持つ。そこを辿って実ソケットに timeout を設定する
        sock = FakeSock()
        inner = SocketResponse(b"\xff\xd8\xffxx")
        inner.sock = sock
        inner.fp = type("fp", (), {"raw": type("raw", (), {"_sock": sock})()})()
        err = urllib.error.HTTPError("https://x/y", 500, "boom", {}, None)
        err.fp = inner
        self.assertTrue(ij._set_socket_timeout(err, 7))
        self.assertEqual(sock.timeouts, [7.0])

    def test_socket_timeout_gives_up_when_unreachable(self):
        err = urllib.error.HTTPError("https://x/y", 500, "boom", {}, None)
        err.fp = object()
        self.assertFalse(ij._set_socket_timeout(err, 7))


class ClippedTimeoutTest(TempEnv):
    """締切で縮めた timeout による打ち切りは「時間切れ」、既定 timeout なら「失敗」"""

    def opener_raising(self, exc):
        def op(request, timeout=None):
            raise exc
        return op

    def test_image_timeout_with_clipped_deadline(self):
        dl = ij.Deadline(5, monotonic=lambda: 0.0)          # 20秒より短い＝縮めている
        with self.assertRaises(ij.DeadlineExceeded):
            ij.fetch_image("https://img.invalid/a.jpg",
                           opener=self.opener_raising(socket.timeout()), deadline=dl)

    def test_image_timeout_without_clipping_is_error(self):
        dl = ij.Deadline(600, monotonic=lambda: 0.0)        # 既定 cap のまま
        with self.assertRaises(ij.JudgeError) as cm:
            ij.fetch_image("https://img.invalid/a.jpg",
                           opener=self.opener_raising(socket.timeout()), deadline=dl)
        self.assertNotIsInstance(cm.exception, ij.DeadlineExceeded)

    def test_gemini_timeout_with_clipped_deadline(self):
        dl = ij.Deadline(5, monotonic=lambda: 0.0)
        with self.assertRaises(ij.DeadlineExceeded):
            ij.gemini_classify(JPEG, ij.build_candidates({}, self.entries), None,
                               api_key="k", clock=lambda: NOW,
                               model_state_path=self.paths["gemini_model"],
                               opener=self.opener_raising(socket.timeout()), deadline=dl)

    def test_gemini_timeout_without_clipping_is_error(self):
        dl = ij.Deadline(600, monotonic=lambda: 0.0)
        with self.assertRaises(ij.JudgeError) as cm:
            ij.gemini_classify(JPEG, ij.build_candidates({}, self.entries), None,
                               api_key="k", clock=lambda: NOW,
                               model_state_path=self.paths["gemini_model"],
                               opener=self.opener_raising(socket.timeout()), deadline=dl)
        self.assertNotIsInstance(cm.exception, ij.DeadlineExceeded)

    def _claude(self, seconds):
        def runner(argv, cwd, timeout, env):
            raise subprocess.TimeoutExpired(argv, timeout)
        return ij.ai_classify(
            JPEG, [e for e in self.entries if e["id"] == "kiss"], runner=runner,
            claude_bin="/usr/bin/true", jail_root=self.paths["jail_root"],
            ref_dir=self.paths["ref_dir"], web_ref_dir=self.paths["web_ref_dir"],
            ref_state_path=self.paths["ref_state"], opener=FakeOpener(),
            sleeper=lambda _s: None, deadline=ij.Deadline(seconds, monotonic=lambda: 0.0))

    def test_claude_timeout_with_clipped_deadline(self):
        with self.assertRaises(ij.DeadlineExceeded):
            self._claude(30)                 # AI_TIMEOUT(120) より短い＝縮めている

    def test_claude_timeout_without_clipping_is_error(self):
        with self.assertRaises(ij.JudgeError) as cm:
            self._claude(600)
        self.assertNotIsInstance(cm.exception, ij.DeadlineExceeded)

    def _codex(self, seconds):
        def runner(argv, cwd, timeout, env, prompt):
            raise ij.CodexTimeout("codex timeout", "partial_stdout=turn.started")
        return ij.ai_classify(
            JPEG, [e for e in self.entries if e["id"] == "kiss"],
            model="codex:gpt-5.6-sol", codex_bin="/usr/bin/true",
            codex_runner=runner, jail_root=self.paths["jail_root"], refs={}, stage=1,
            deadline=ij.Deadline(seconds, monotonic=lambda: 0.0))

    def test_codex_timeout_with_clipped_deadline_is_timeboxed(self):
        with self.assertRaises(ij.DeadlineExceeded):
            self._codex(30)

    def test_codex_timeout_without_clipping_is_primary_error(self):
        with self.assertRaises(ij.CodexTimeout) as cm:
            self._codex(600)
        self.assertIn("turn.started", cm.exception.detail)


class RedactionTest(TempEnv):
    """外部が返した文面とAPIキーを、停止理由・公開warning・DB・ログに漏らさない"""

    KEY = "AIzaSyTOPSECRETKEY123456"

    def error_payload(self):
        return {"error": {
            "code": 403, "status": "PERMISSION_DENIED",
            "message": "API key not valid: key=%s project=foo" % self.KEY}}

    def classify(self, op):
        return ij.gemini_classify(JPEG, ij.build_candidates({}, self.entries), None,
                                  api_key=self.KEY, opener=op, clock=lambda: NOW,
                                  sleeper=lambda _s: None,
                                  model_state_path=self.paths["gemini_model"])

    def test_exception_message_is_fixed_label(self):
        op = FakeOpener(gemini_errors=[403], error_payload=self.error_payload())
        with self.assertRaises(ij.GeminiAuthError) as cm:
            self.classify(op)
        e = cm.exception
        self.assertEqual(str(e), "Gemini API 認証エラー（HTTP 403）")
        self.assertNotIn(self.KEY, str(e))
        self.assertIn("***", e.detail)
        self.assertNotIn(self.KEY, e.detail)
        self.assertNotIn(self.KEY, ij.error_text(e))

    def test_key_is_not_in_request_url(self):
        op = FakeOpener()
        self.classify(op)
        self.assertNotIn(self.KEY, op.requests[0].full_url)

    def test_key_never_reaches_db_log_or_warning(self):
        self.add_item("rd1", "シルバー ネックレス")
        logs = []
        ij.run(self.conn, api_key=self.KEY, paths=self.paths, clock=lambda: NOW,
               log=logs.append, runner=FakeRunner(),
               opener=FakeOpener(gemini_errors=[403],
                                 error_payload=self.error_payload()),
               claude_bin="/usr/bin/true", entries=self.entries,
               sleeper=lambda _s: None)
        row = self.judgements()[0]
        blob = json.dumps(row, ensure_ascii=False, default=str)
        self.assertNotIn(self.KEY, blob)
        self.assertIn("***", row["error"])
        self.assertNotIn(self.KEY, " ".join(logs))
        status = ij.load_status(self.paths["status"])
        self.assertEqual(status["reason"], "Gemini API 認証エラー（HTTP 403）")
        self.assertNotIn(self.KEY, json.dumps(status, ensure_ascii=False))
        warn = ij.warning_text(self.paths["status"], lambda: NOW)
        self.assertNotIn(self.KEY, warn)
        self.assertNotIn("PERMISSION_DENIED", warn)     # 外部文面も公開しない

    def test_redact_helper(self):
        self.assertEqual(ij.redact("a %s b" % self.KEY, self.KEY), "a *** b")
        self.assertEqual(ij.redact("line1\n  line2", None), "line1 line2")
        self.assertEqual(len(ij.redact("x" * 1000, None)), ij.DETAIL_LIMIT)
        self.assertEqual(ij.DETAIL_LIMIT, 600)   # quotaId / retryDelay が読める長さ
        self.assertEqual(ij.redact("abc", "short"), "abc")   # 短すぎる鍵は置換しない


class DecideTest(unittest.TestCase):
    """合議の4分岐（高／中／不一致／該当なし）と境界"""

    def setUp(self):
        self.entries = soba.load_soba()
        self.OH = soba.family_of("open-heart")

    def ai(self, line="open-heart", conf=92, is_t=True, cat="necklace", refs=3):
        """Claude（主票）"""
        return {"is_tiffany": is_t, "line": line, "confidence": conf,
                "category": cat, "reason": "", "refs": refs}

    def gem(self, line="open-heart", conf=88, is_t=True, refs=3):
        """Gemini（第2票）"""
        return {"is_tiffany": is_t, "line": line, "confidence": conf,
                "category": "necklace", "reason": "", "model": ij.GEMINI_MODEL,
                "switched": False, "refs": refs}

    # ── 高 ──────────────────────────────────────────────────────
    def test_high_needs_both_votes(self):
        self.assertEqual(ij.decide(self.gem(), self.ai(), self.entries),
                         ("high", self.OH))

    def test_high_accepts_same_family_different_id(self):
        # 7mm は open-heart と同じ family（画像では見分けられない）
        self.assertEqual(ij.decide(self.gem(line="open-heart-xs-7mm"), self.ai(),
                                   self.entries), ("high", self.OH))

    def test_claude_confidence_boundaries(self):
        # 85 ちょうどは「高」、84 は「中」、70 ちょうどは「中」、69 は「該当なし」
        for conf, want in ((85, "high"), (84, "mid"), (70, "mid"), (69, "none")):
            self.assertEqual(ij.decide(self.gem(), self.ai(conf=conf),
                                       self.entries)[0], want, conf)

    def test_gemini_confidence_boundary(self):
        self.assertEqual(ij.decide(self.gem(conf=70), self.ai(), self.entries)[0],
                         "high")
        self.assertEqual(ij.decide(self.gem(conf=69), self.ai(), self.entries)[0],
                         "mid")

    # ── 中 ──────────────────────────────────────────────────────
    def test_mid_when_gemini_abstains(self):
        self.assertEqual(ij.decide(self.gem(line="none", is_t=False, conf=5),
                                   self.ai(), self.entries), ("mid", self.OH))

    def test_mid_when_gemini_has_no_vote(self):
        # 枠切れ等で第2票が無いときは Claude 単独＝「中」止まり
        self.assertEqual(ij.decide(None, self.ai(), self.entries), ("mid", self.OH))
        self.assertEqual(ij.decide({}, self.ai(), self.entries), ("mid", self.OH))

    def test_mid_when_gemini_is_unsure_about_same_family(self):
        self.assertEqual(ij.decide(self.gem(conf=40), self.ai(conf=95),
                                   self.entries), ("mid", self.OH))

    # ── 不一致 ──────────────────────────────────────────────────
    def test_conflict_when_families_differ(self):
        self.assertEqual(ij.decide(self.gem(line="loving-heart"), self.ai(),
                                   self.entries), ("conflict", None))

    def test_conflict_even_when_gemini_is_unsure(self):
        # 確信が低くても「違う形だ」と言っているなら人に渡す
        self.assertEqual(ij.decide(self.gem(line="loving-heart", conf=20), self.ai(),
                                   self.entries)[0], "conflict")

    def test_conflict_when_claude_says_not_tiffany(self):
        self.assertEqual(ij.decide(self.gem(), self.ai(is_t=False), self.entries),
                         ("conflict", None))

    # ── 該当なし ────────────────────────────────────────────────
    def test_none_when_both_say_none(self):
        self.assertEqual(ij.decide(self.gem(line="none", is_t=False),
                                   self.ai(line="none", is_t=False, conf=10),
                                   self.entries), ("none", None))

    def test_none_when_claude_confidence_is_low(self):
        self.assertEqual(ij.decide(self.gem(), self.ai(conf=50), self.entries),
                         ("none", None))

    def test_gemini_alone_is_not_enough(self):
        # Claude が「どれでもない」なら、Gemini がいくら確信しても採らない
        self.assertEqual(ij.decide(self.gem(conf=99), self.ai(line="none", conf=99),
                                   self.entries), ("none", None))

    def test_no_ai_vote_is_none(self):
        self.assertEqual(ij.decide(self.gem(), None, self.entries), ("none", None))

    # ── 見本画像が無いときの格下げ ──────────────────────────────
    def test_no_reference_images_caps_high_to_mid(self):
        tier, line, reason = ij.decide_detail(self.gem(), self.ai(refs=0), self.entries)
        self.assertEqual((tier, reason), ("mid", "no_reference_images"))
        self.assertEqual(line, self.OH)

    def test_reference_images_keep_high(self):
        self.assertEqual(ij.decide_detail(self.gem(), self.ai(refs=1),
                                          self.entries)[:1], ("high",))

    def test_high_needs_references_on_both_models(self):
        # 片方でも見本0枚なら「高」にしない（見比べていない票だから）
        self.assertEqual(ij.decide_detail(self.gem(refs=0), self.ai(refs=3),
                                          self.entries)[::2],
                         ("mid", "no_reference_images"))
        self.assertEqual(ij.decide_detail(self.gem(refs=3), self.ai(refs=0),
                                          self.entries)[::2],
                         ("mid", "no_reference_images"))
        self.assertEqual(ij.decide_detail(self.gem(refs=1), self.ai(refs=1),
                                          self.entries)[0], "high")

    def test_gemini_denial_with_a_line_is_conflict(self):
        # Gemini が「ティファニーではない」かつ**別のラインを指している**なら不一致
        self.assertEqual(
            ij.decide(self.gem(line="loving-heart", is_t=False, conf=70), self.ai(),
                      self.entries), ("conflict", None))

    def test_gemini_denial_without_a_line_is_abstention(self):
        # line=none の否定は「分からない＝棄権」。Claude 単独票として中に流す
        for conf in (70, 95):
            self.assertEqual(
                ij.decide(self.gem(line="none", is_t=False, conf=conf), self.ai(),
                          self.entries), ("mid", self.OH), conf)
        # 確信が足りないときも従来どおり中
        self.assertEqual(
            ij.decide(self.gem(line="none", is_t=False, conf=69), self.ai(),
                      self.entries)[0], "mid")

    def test_claude_denial_is_conflict_symmetrically(self):
        # Claude が否定し、Gemini が具体的なラインを指しているときだけ不一致
        self.assertEqual(ij.decide(self.gem(), self.ai(is_t=False, conf=70),
                                   self.entries), ("conflict", None))
        self.assertEqual(ij.decide(self.gem(), self.ai(is_t=False, conf=69),
                                   self.entries)[0], "none")

    def test_claude_denial_against_an_abstaining_gemini_is_none(self):
        self.assertEqual(
            ij.decide(self.gem(line="none", is_t=False, conf=95),
                      self.ai(is_t=False, conf=95), self.entries), ("none", None))

    def test_cap_can_be_turned_off(self):
        orig = ij.REQUIRE_REFS_FOR_HIGH
        ij.REQUIRE_REFS_FOR_HIGH = False
        try:
            self.assertEqual(ij.decide(self.gem(), self.ai(refs=0), self.entries)[0],
                             "high")
        finally:
            ij.REQUIRE_REFS_FOR_HIGH = orig

    def test_cap_does_not_touch_mid_or_conflict(self):
        self.assertIsNone(ij.decide_detail(None, self.ai(conf=75, refs=0),
                                           self.entries)[2])
        self.assertIsNone(ij.decide_detail(self.gem(refs=0), self.ai(conf=75, refs=0),
                                           self.entries)[2])
        self.assertEqual(ij.decide_detail(self.gem(line="loving-heart"),
                                          self.ai(refs=0), self.entries)[0], "conflict")

    # ── 参考相場 ────────────────────────────────────────────────
    def test_price_label_marks_mixed_family(self):
        # サイズ違いが混ざる族は金額に注記を付ける（open-heart = 無印/11mm/7mm）
        self.assertIn("（サイズ要確認）", ij.price_label("open-heart"))
        self.assertNotIn("（サイズ要確認）", ij.price_label("kiss"))

    def test_price_label_hides_wide_range(self):
        self.assertIsNone(ij.price_label("narrow-ring"))         # ¥8,000〜33,000（4.1倍）
        self.assertEqual(ij.price_label("kiss"), "¥8,000〜10,000")
        self.assertFalse(ij.range_ok("narrow-ring"))
        self.assertTrue(ij.range_ok("kiss"))


# ── Claude 呼び出し ─────────────────────────────────────────────
class AiClassifyTest(TempEnv):
    def candidates(self):
        return [e for e in self.entries if e["family"] == soba.family_of("open-heart")]

    def classify(self, runner, **kw):
        kw.setdefault("opener", FakeOpener())
        kw.setdefault("stage", 2)        # 見本画像を見せる段（既定は第2段）
        return ij.ai_classify(JPEG, self.candidates(), runner=runner,
                              claude_bin="/usr/bin/true",
                              jail_root=self.paths["jail_root"],
                              ref_dir=self.paths["ref_dir"],
                              web_ref_dir=self.paths["web_ref_dir"],
                              ref_state_path=self.paths["ref_state"],
                              sleeper=lambda _s: None, **kw)

    def test_parses_structured_output(self):
        r = FakeRunner()
        out = self.classify(r)
        self.assertEqual(out["line"], "open-heart")
        self.assertEqual(out["confidence"], 92)
        self.assertTrue(out["is_tiffany"])

    def test_codex_route_uses_isolated_chatgpt_cli_and_validates_json(self):
        r = FakeCodexRunner()
        out = ij.ai_classify(
            JPEG, self.candidates(), model="codex:gpt-5.6-sol",
            codex_bin="/usr/bin/true", codex_runner=r,
            jail_root=self.paths["jail_root"], refs={}, stage=1)
        self.assertEqual((out["engine"], out["model"]),
                         ("codex", "gpt-5.6-sol"))
        self.assertEqual((out["line"], out["confidence"]), ("open-heart", 92))
        call = r.calls[0]
        argv = call["argv"]
        for flag in ("--ignore-user-config", "--strict-config", "--ephemeral",
                     "--output-schema", "--sandbox", "-i", "-o"):
            self.assertIn(flag, argv)
        self.assertNotIn("--ignore-rules", argv)
        disabled = [argv[i + 1] for i, v in enumerate(argv[:-1]) if v == "--disable"]
        self.assertEqual(disabled, list(ij.CODEX_DISABLED_FEATURES))
        self.assertNotIn("web_search_request", disabled)
        configs = [argv[i + 1] for i, v in enumerate(argv[:-1]) if v == "-c"]
        self.assertIn('web_search="disabled"', configs)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5.6-sol")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn("OPENAI_API_KEY", call["env"])
        self.assertNotIn("ティファニー オープンハート ネックレス 美品",
                         call["prompt"])
        self.assertIn("外部検索やツールは使わない", call["prompt"])
        self.assertFalse(os.path.exists(call["cwd"]))

    def test_codex_route_rejects_invalid_result(self):
        bad = dict(fixture("claude_result_high.json")["structured_output"],
                   confidence=101)
        with self.assertRaises(ij.JudgeError):
            ij.ai_classify(
                JPEG, self.candidates(), model="codex:gpt-5.6-sol",
                codex_bin="/usr/bin/true", codex_runner=FakeCodexRunner(bad),
                jail_root=self.paths["jail_root"], refs={}, stage=1)

    def _fake_nodewrapper(self, name, source):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        return path

    def _wait_pid_gone(self, pid, seconds=3):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def _term_ignoring_child_wrapper(self, name, exit_quickly):
        info = os.path.join(self.tmp, name + ".child")
        marker = os.path.join(self.tmp, name + ".late")
        child = (
            "import os,signal,sys,time;"
            "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
            "dev=os.open(os.devnull,os.O_RDWR);"
            "os.dup2(dev,0);os.dup2(dev,1);os.dup2(dev,2);"
            "time.sleep(1.0);"
            "open(sys.argv[1],'w').write('late')"
        )
        source = "\n".join([
            "import os, subprocess, sys, time",
            "p = subprocess.Popen([sys.executable, '-c', %r, sys.argv[2]])" % child,
            "open(sys.argv[1], 'w').write('%d %d' % (p.pid, os.getpgid(p.pid)))",
            "print('{\"type\":\"turn.started\"}', flush=True)",
            "print('auth=sk-SUPERSECRET123', file=sys.stderr, flush=True)",
            "sys.exit(0)" if exit_quickly else "time.sleep(30)",
            "",
        ])
        wrapper = self._fake_nodewrapper(name + ".py", source)
        return [sys.executable, wrapper, info, marker], info, marker

    def test_codex_timeout_kills_term_ignoring_child_and_keeps_diagnostics(self):
        argv, info, marker = self._term_ignoring_child_wrapper("timeout", False)
        with self.assertRaises(ij.CodexTimeout) as cm:
            ij.default_codex_runner(argv, self.tmp, 0.25, dict(os.environ), "prompt")
        self.assertIn("turn.started", cm.exception.detail)
        self.assertIn("***", cm.exception.detail)
        self.assertNotIn("sk-SUPERSECRET123", cm.exception.detail)
        for token in ("confirmed=1", "owned=1", "term=1", "kill=1",
                      "gone=1", "reaped=1"):
            self.assertIn(token, cm.exception.detail)
        with open(info) as f:
            pid, pgid = [int(x) for x in f.read().split()]
        self.assertNotEqual(pid, os.getpid())
        self.assertNotEqual(pgid, os.getpgrp())
        self.assertTrue(self._wait_pid_gone(pid), "TERM無視childが残った")
        time.sleep(1.05)
        self.assertFalse(os.path.exists(marker), "停止後にchildが遅延書込した")

    def test_codex_normal_exit_without_child_has_no_residual_group(self):
        wrapper = self._fake_nodewrapper(
            "normal.py", "import sys\nsys.stdin.read()\nprint('ok')\n")
        code, out, err = ij.default_codex_runner(
            [sys.executable, wrapper], self.tmp, 3, dict(os.environ), "prompt")
        self.assertEqual(code, 0)
        self.assertIn("ok", out)
        self.assertEqual(err, "")

    def test_codex_success_with_delayed_child_is_reaped_as_single_error(self):
        argv, info, marker = self._term_ignoring_child_wrapper("success_orphan", True)
        with self.assertRaises(ij.CodexError) as cm:
            ij.default_codex_runner(argv, self.tmp, 3, dict(os.environ), "prompt")
        self.assertNotIsInstance(cm.exception, ij.CodexCleanupError)
        self.assertIn("終了後に子プロセス", str(cm.exception))
        for token in ("confirmed=1", "owned=1", "term=1", "kill=1",
                      "gone=1", "reaped=1"):
            self.assertIn(token, cm.exception.detail)
        with open(info) as f:
            pid, _pgid = [int(x) for x in f.read().split()]
        self.assertTrue(self._wait_pid_gone(pid), "正常終了後のchildが残った")
        time.sleep(1.05)
        self.assertFalse(os.path.exists(marker), "正常終了後のchildが遅延書込した")

    def test_ai_model_name_keeps_codex_route_prefix(self):
        self.assertEqual(ij.ai_model_name("codex:gpt-5.6-sol"),
                         "codex:gpt-5.6-sol")
        self.assertEqual(ij.ai_model_name("sonnet"), "sonnet")

    def test_records_how_many_reference_images_were_available(self):
        # 見本画像が1枚も取れなかった（gyazo 503 等）ことを後から追えるようにする
        r = FakeRunner()
        out = self.classify(r)
        self.assertEqual(out["refs"], len(self.candidates()))
        self.assertEqual(out["candidates"], len(self.candidates()))
        # 見本が1枚も取れないとき（gyazo 503 等）は refs=0 で、プロンプトにもそう書く
        r2 = FakeRunner()
        broken = ij.ai_classify(
            JPEG, self.candidates(), runner=r2, claude_bin="/usr/bin/true",
            jail_root=self.paths["jail_root"], ref_dir=self.paths["ref_dir"] + "2",
            web_ref_dir=self.paths["web_ref_dir"],
            ref_state_path=self.paths["ref_state"] + "2", stage=2,
            opener=FakeOpener(image=b"<html>503"), sleeper=lambda _s: None)
        self.assertEqual(broken["refs"], 0)
        self.assertIn("見本画像は使えません", r2.calls[0]["argv"][-1])

    def test_prompt_is_last_argument(self):
        r = FakeRunner()
        self.classify(r)
        argv = r.calls[0]["argv"]
        self.assertEqual(argv[-2], "-p")
        self.assertNotIn("--", argv[-1][:2])
        self.assertIn("--json-schema", argv)
        self.assertIn("--max-budget-usd", argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertTrue(argv[argv.index("--allowedTools") + 1].startswith("Read("))

    def test_title_is_not_in_prompt(self):
        r = FakeRunner()
        self.classify(r)
        prompt = r.calls[0]["argv"][-1]
        self.assertIn("item.jpg", prompt)
        self.assertNotIn("ティファニー オープンハート ネックレス 美品", prompt)

    def test_jail_is_removed(self):
        r = FakeRunner()
        self.classify(r)
        jail = r.calls[0]["cwd"]
        self.assertFalse(os.path.exists(jail), jail)

    def test_jail_is_removed_even_on_failure(self):
        r = FakeRunner(stdout="not json")
        with self.assertRaises(ij.JudgeError):
            self.classify(r)
        self.assertFalse(os.path.exists(r.calls[0]["cwd"]))

    def test_out_of_range_confidence_rejected(self):
        r = FakeRunner(stdout=json.dumps(fixture("claude_result_invalid.json")))
        with self.assertRaises(ij.JudgeError):
            self.classify(r)

    def test_missing_structured_output_rejected(self):
        r = FakeRunner(stdout=json.dumps({"type": "result", "is_error": False,
                                          "result": "ok"}))
        with self.assertRaises(ij.JudgeError):
            self.classify(r)

    def test_line_outside_candidates_rejected(self):
        env = dict(fixture("claude_result_high.json"))
        env["structured_output"] = dict(env["structured_output"], line="zigzag-ring")
        with self.assertRaises(ij.JudgeError):
            self.classify(FakeRunner(stdout=json.dumps(env)))

    def test_bad_category_rejected(self):
        env = dict(fixture("claude_result_high.json"))
        env["structured_output"] = dict(env["structured_output"], category="watch")
        with self.assertRaises(ij.JudgeError):
            self.classify(FakeRunner(stdout=json.dumps(env)))

    def test_nonzero_exit_rejected(self):
        with self.assertRaises(ij.JudgeError):
            self.classify(FakeRunner(returncode=1, stderr="boom"))

    def test_schema_enum_contains_none(self):
        schema = ij.build_schema(self.candidates())
        self.assertIn("none", schema["properties"]["line"]["enum"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(sorted(schema["required"]),
                         ["alternates", "category", "confidence", "is_tiffany",
                          "line", "reason"])
        self.assertEqual(schema["properties"]["alternates"]["maxItems"],
                         ij.MAX_ALTERNATES)
        self.assertNotIn("none",
                         schema["properties"]["alternates"]["items"]["enum"])

    def test_stage1_prompt_lists_names_without_references(self):
        r = FakeRunner()
        ij.ai_classify(JPEG, self.candidates(), runner=r, claude_bin="/usr/bin/true",
                       jail_root=self.paths["jail_root"], ref_dir=self.paths["ref_dir"],
                       web_ref_dir=self.paths["web_ref_dir"],
                       ref_state_path=self.paths["ref_state"], stage=1,
                       opener=FakeOpener(), sleeper=lambda _s: None, refs={})
        prompt = r.calls[0]["argv"][-1]
        self.assertIn("見本画像はありません", prompt)
        self.assertNotIn("ref_", prompt)
        self.assertIn("alternates", prompt)

    def test_env_is_minimal(self):
        r = FakeRunner()
        self.classify(r)
        self.assertTrue(set(r.calls[0]["env"]).issubset(set(ij.ENV_PASSTHROUGH)))

    def test_given_refs_are_used_without_fetching(self):
        # Gemini と同じ見本画像を使い回す（取得は1回だけにする）
        ref = os.path.join(self.tmp, "given_ref.jpg")
        with open(ref, "wb") as f:
            f.write(JPEG)
        cands = self.candidates()
        op = FakeOpener()
        r = FakeRunner()
        out = ij.ai_classify(JPEG, cands, runner=r, claude_bin="/usr/bin/true",
                             jail_root=self.paths["jail_root"],
                             ref_dir=self.paths["ref_dir"],
                             web_ref_dir=self.paths["web_ref_dir"],
                             ref_state_path=self.paths["ref_state"], opener=op,
                             sleeper=lambda _s: None, stage=2,
                             refs={cands[0]["id"]: ref})
        self.assertEqual(out["refs"], 1)
        self.assertEqual(op.requests, [])        # 見本の取得に行っていない
        self.assertIn("ref_%s_1.jpg" % cands[0]["id"], r.calls[0]["argv"][-1])

    def test_empty_refs_means_no_reference_images(self):
        r = FakeRunner()
        out = ij.ai_classify(JPEG, self.candidates(), runner=r,
                             claude_bin="/usr/bin/true",
                             jail_root=self.paths["jail_root"],
                             ref_dir=self.paths["ref_dir"],
                             web_ref_dir=self.paths["web_ref_dir"],
                             ref_state_path=self.paths["ref_state"], stage=2,
                             opener=FakeOpener(), sleeper=lambda _s: None, refs={})
        self.assertEqual(out["refs"], 0)
        self.assertIn("見本画像は使えません", r.calls[0]["argv"][-1])

    def test_collect_refs_returns_paths(self):
        refs = ij.collect_refs(self.candidates(), opener=FakeOpener(),
                               ref_dir=self.paths["ref_dir"],
                               web_ref_dir=self.paths["web_ref_dir"],
                               ref_state_path=self.paths["ref_state"],
                               sleeper=lambda _s: None, clock=lambda: NOW)
        self.assertEqual(len(refs), len(self.candidates()))
        for paths in refs.values():
            self.assertIsInstance(paths, list)
            self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_collect_refs_prefers_the_family_set_and_skips_the_item_itself(self):
        # cache/soba_ref/<family>/<item_id>.jpg を使う。判定中の出品は見本にしない
        cand = self.candidates()[0]
        fam_dir = ij.family_ref_dir(cand["family"], self.paths["ref_dir"])
        os.makedirs(fam_dir, exist_ok=True)
        for name in ("aaa111.jpg", "zzz999.jpg"):
            with open(os.path.join(fam_dir, name), "wb") as f:
                f.write(JPEG)
        op = FakeOpener()
        refs = ij.collect_refs([cand], opener=op, ref_dir=self.paths["ref_dir"],
                               web_ref_dir=self.paths["web_ref_dir"],
                               ref_state_path=self.paths["ref_state"],
                               sleeper=lambda _s: None, clock=lambda: NOW)
        self.assertEqual([os.path.basename(p) for p in refs[cand["id"]]],
                         ["zzz999.jpg", "aaa111.jpg"])     # 新しい順・gyazo に行かない
        self.assertEqual(op.requests, [])
        skipped = ij.collect_refs([cand], opener=FakeOpener(),
                                  ref_dir=self.paths["ref_dir"],
                                  web_ref_dir=self.paths["web_ref_dir"],
                                  ref_state_path=self.paths["ref_state"],
                                  sleeper=lambda _s: None, clock=lambda: NOW,
                                  exclude_item_id="zzz999")
        self.assertEqual([os.path.basename(p) for p in skipped[cand["id"]]],
                         ["aaa111.jpg"])

    def test_collect_refs_excludes_the_same_image_url(self):
        # 同じ出品者が同じ写真で別IDに再出品する。IDだけでは自己参照を防げない
        cand = self.candidates()[0]
        fam_dir = ij.family_ref_dir(cand["family"], self.paths["ref_dir"])
        os.makedirs(fam_dir, exist_ok=True)
        for name in ("aaa111.jpg", "bbb222.jpg"):
            with open(os.path.join(fam_dir, name), "wb") as f:
                f.write(JPEG if name == "aaa111.jpg" else JPEG + b"x")
        meta = {cand["family"]: {
            "aaa111.jpg": {"item_id": "aaa111",
                           "url": "https://img.invalid/same.jpg",
                           "sha256": ij.sha256_bytes(JPEG)},
            "bbb222.jpg": {"item_id": "bbb222",
                           "url": "https://img.invalid/other.jpg",
                           "sha256": ij.sha256_bytes(JPEG + b"x")}}}
        got = ij.collect_refs(
            [cand], opener=FakeOpener(image=b"<html>503"),
            ref_dir=self.paths["ref_dir"], web_ref_dir=self.paths["web_ref_dir"],
            ref_state_path=self.paths["ref_state"], sleeper=lambda _s: None,
            clock=lambda: NOW, ref_meta=meta,
            exclude_image_url="https://img.invalid/same.jpg?w=600&h=600")
        self.assertEqual([os.path.basename(p) for p in got[cand["id"]]],
                         ["bbb222.jpg"])

    def test_collect_refs_excludes_the_same_bytes(self):
        # URL が違っても中身が同じ写真なら見本にしない
        cand = self.candidates()[0]
        fam_dir = ij.family_ref_dir(cand["family"], self.paths["ref_dir"])
        os.makedirs(fam_dir, exist_ok=True)
        with open(os.path.join(fam_dir, "ccc333.jpg"), "wb") as f:
            f.write(JPEG)
        got = ij.collect_refs(
            [cand], opener=FakeOpener(image=b"<html>503"),
            ref_dir=self.paths["ref_dir"], web_ref_dir=self.paths["web_ref_dir"],
            ref_state_path=self.paths["ref_state"], sleeper=lambda _s: None,
            clock=lambda: NOW, ref_meta={},        # 記録が無くても実ファイルから算出
            exclude_sha256=ij.sha256_bytes(JPEG))
        self.assertEqual(got, {})

    def test_symlinked_ref_paths_are_refused(self):
        base = self.paths["ref_dir"]
        os.makedirs(os.path.join(base, "real"), exist_ok=True)
        link = os.path.join(base, "linked")
        os.symlink(os.path.join(base, "real"), link)
        self.assertIsNone(ij.family_ref_dir("linked", base))     # symlink の家は使わない
        outside = os.path.join(self.tmp, "outside.jpg")
        with open(outside, "wb") as f:
            f.write(JPEG)
        flink = os.path.join(base, "real", "a1.jpg")
        os.symlink(outside, flink)
        self.assertIsNone(ij.ref_file_path("real", "a1", ".jpg", base))

    def test_hosted_reference_is_skipped_when_identical(self):
        # 自前見本（web/img/soba）にも「判定中の写真と同じなら渡さない」を効かせる
        cand = self.candidates()[0]
        os.makedirs(self.paths["web_ref_dir"], exist_ok=True)
        hosted = os.path.join(self.paths["web_ref_dir"], cand["id"] + ".jpg")
        with open(hosted, "wb") as f:
            f.write(JPEG)
        got = ij.collect_refs([cand], opener=FakeOpener(image=b"<html>503"),
                              ref_dir=self.paths["ref_dir"] + "_z",
                              web_ref_dir=self.paths["web_ref_dir"],
                              ref_state_path=self.paths["ref_state"] + "_z",
                              sleeper=lambda _s: None, clock=lambda: NOW,
                              exclude_sha256=ij.sha256_bytes(JPEG))
        self.assertEqual(got, {})
        keep = ij.collect_refs([cand], opener=FakeOpener(image=b"<html>503"),
                               ref_dir=self.paths["ref_dir"] + "_z",
                               web_ref_dir=self.paths["web_ref_dir"],
                               ref_state_path=self.paths["ref_state"] + "_z2",
                               sleeper=lambda _s: None, clock=lambda: NOW,
                               exclude_sha256=ij.sha256_bytes(b"other"))
        self.assertEqual([os.path.basename(p) for p in keep[cand["id"]]],
                         [cand["id"] + ".jpg"])

    def test_unsafe_names_are_refused(self):
        self.assertIsNone(ij.family_ref_dir("../../etc"))
        self.assertIsNone(ij.family_ref_dir("fam/sub"))
        self.assertIsNone(ij.ref_file_path("ok", "../x", ".jpg",
                                           self.paths["ref_dir"]))
        self.assertIsNone(ij.ref_file_path("ok", "id", ".exe",
                                           self.paths["ref_dir"]))
        good = ij.ref_file_path("open-heart", "a1", ".jpg", self.paths["ref_dir"])
        self.assertTrue(good.startswith(os.path.abspath(self.paths["ref_dir"])))
        self.assertTrue(ij.safe_name("a1-B_2"))
        self.assertFalse(ij.safe_name("a 1"))
        self.assertFalse(ij.safe_name(""))

    def test_collect_refs_caps_per_family(self):
        cand = self.candidates()[0]
        fam_dir = ij.family_ref_dir(cand["family"], self.paths["ref_dir"])
        os.makedirs(fam_dir, exist_ok=True)
        for i in range(6):
            with open(os.path.join(fam_dir, "i%d.jpg" % i), "wb") as f:
                f.write(JPEG)
        refs = ij.collect_refs([cand], opener=FakeOpener(),
                               ref_dir=self.paths["ref_dir"],
                               web_ref_dir=self.paths["web_ref_dir"],
                               ref_state_path=self.paths["ref_state"],
                               sleeper=lambda _s: None, clock=lambda: NOW)
        self.assertEqual(len(refs[cand["id"]]), ij.MAX_REFS_PER_FAMILY)

    def test_stage2_attachment_is_capped_overall(self):
        # family 2枚 × 候補多数でも、合計 MAX_STAGE2_REFS 枚で打ち止め
        ref = os.path.join(self.tmp, "cap.jpg")
        with open(ref, "wb") as f:
            f.write(JPEG)
        cands = ij.family_candidates(self.entries)[:10]
        refs = {c["id"]: [ref, ref] for c in cands}
        r = FakeRunner()
        out = ij.ai_classify(JPEG, cands, runner=r, claude_bin="/usr/bin/true",
                             jail_root=self.paths["jail_root"],
                             ref_dir=self.paths["ref_dir"],
                             web_ref_dir=self.paths["web_ref_dir"],
                             ref_state_path=self.paths["ref_state"], stage=2,
                             opener=FakeOpener(), sleeper=lambda _s: None, refs=refs)
        self.assertEqual(out["refs"], ij.MAX_STAGE2_REFS)


# ── 対象の選び方 ────────────────────────────────────────────────
class SelectTargetsTest(TempEnv):
    def test_auto_skips_title_matchable(self):
        self.add_item("a1", "ティファニー オープンハート ネックレス")     # タイトルで判る
        self.add_item("a2", "ティファニー シルバー ネックレス 美品")      # 判らない
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["a2"])

    def test_auto_skips_already_judged_id_and_image(self):
        self.add_item("b1", "シルバー ネックレス", image="https://img/same.jpg")
        self.add_item("b2", "シルバー リング", image="https://img/same.jpg")
        self.add_item("b3", "シルバー ピアス", image="https://img/other.jpg")
        ij.save_judgement(self.conn, {"id": "b1", "image": "https://img/same.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "ok",
                                      "rule_version": ij.RULE_VERSION})
        got = [t["id"] for t in ij.select_targets(self.conn, 10, "auto",
                                                  clock=lambda: NOW,
                                                  entries=self.entries)]
        self.assertEqual(got, ["b3"])     # b2 は同じ画像なので除外

    def test_auto_skips_ended_and_imageless(self):
        self.add_item("c1", "シルバー ネックレス", end_at="2026-10-01T00:00:00+09:00")
        self.conn.execute("INSERT INTO items (id,title,image) VALUES ('c2','シルバー 指輪',NULL)")
        self.conn.commit()
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual(got, [])

    def test_errored_today_is_not_retried(self):
        self.add_item("d1", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "d1", "image": "https://img.invalid/d1.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "error", "error": "x",
                                      "rule_version": ij.RULE_VERSION})
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_errored_item_is_retried_after_three_days(self):
        self.add_item("d2", "シルバー ネックレス")
        old = (NOW - timedelta(days=ij.ERROR_RETRY_DAYS + 1)).isoformat()
        ij.save_judgement(self.conn, {"id": "d2", "image": "https://img.invalid/d2.jpg",
                                      "mode": "auto", "judged_at": old,
                                      "status": "error", "error": "一時的な通信失敗"})
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["d2"])

    def test_successful_judgement_is_never_retried(self):
        self.add_item("d3", "シルバー ネックレス")
        old = (NOW - timedelta(days=90)).isoformat()
        ij.save_judgement(self.conn, {"id": "d3", "image": "https://img.invalid/d3.jpg",
                                      "mode": "auto", "judged_at": old, "status": "ok",
                                      "rule_version": ij.RULE_VERSION})
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_canary_picks_title_known_items(self):
        for i in range(5):
            self.add_item("e%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        self.add_item("x1", "シルバー ネックレス")
        got = ij.select_targets(self.conn, 10, "canary", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual(len(got), 5)
        self.assertNotIn("x1", [t["id"] for t in got])
        self.assertTrue(all(t["title_line"] == soba.family_of("open-heart") for t in got))

    def test_canary_is_capped_at_ten_per_day(self):
        for i in range(14):
            self.add_item("f%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        # すでに8件やった日は残り2件しか採らない
        for i in range(8):
            ij.save_judgement(self.conn, {"id": "done%d" % i, "image": "i%d" % i,
                                          "mode": "canary",
                                          "judged_at": NOW.isoformat(), "status": "ok"})
        got = ij.select_targets(self.conn, 3, "canary", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual(len(got), 2)
        # 10件に達したら0件
        for i in range(2):
            ij.save_judgement(self.conn, {"id": "more%d" % i, "image": "m%d" % i,
                                          "mode": "canary",
                                          "judged_at": NOW.isoformat(), "status": "ok"})
        self.assertEqual(ij.select_targets(self.conn, 3, "canary", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_canary_per_run_is_three(self):
        for i in range(9):
            self.add_item("g%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        got = ij.select_targets(self.conn, ij.CANARY_PER_RUN, "canary",
                                clock=lambda: NOW, entries=self.entries)
        self.assertEqual(len(got), 3)

    def test_validate_is_deterministic_by_seed(self):
        for i in range(8):
            self.add_item("g%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        a = [t["id"] for t in ij.select_targets(self.conn, 3, "validate",
                                                clock=lambda: NOW, entries=self.entries,
                                                seed=7)]
        b = [t["id"] for t in ij.select_targets(self.conn, 3, "validate",
                                                clock=lambda: NOW, entries=self.entries,
                                                seed=7)]
        self.assertEqual(a, b)
        self.assertEqual(len(a), 3)

    def test_exclusion_is_per_mode(self):
        # canary 行があっても auto の対象から外れない（逆も同じ）
        self.add_item("pm1", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "pm1", "image": "https://img.invalid/pm1.jpg",
                                      "mode": "canary", "judged_at": NOW.isoformat(),
                                      "status": "ok"})
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["pm1"])

    def test_validate_excludes_only_same_run(self):
        self.add_item("vr1", "ティファニー オープンハート ネックレス")
        ij.save_judgement(self.conn, {"id": "vr1", "image": "https://img.invalid/vr1.jpg",
                                      "mode": "validate", "judged_at": NOW.isoformat(),
                                      "status": "ok", "run_id": "run-A",
                                      "rule_version": ij.RULE_VERSION})
        same = ij.select_targets(self.conn, 10, "validate", clock=lambda: NOW,
                                 entries=self.entries, seed=1, run_id="run-A")
        other = ij.select_targets(self.conn, 10, "validate", clock=lambda: NOW,
                                  entries=self.entries, seed=1, run_id="run-B")
        self.assertEqual(same, [])                      # 同じ run_id では重複しない
        self.assertEqual([t["id"] for t in other], ["vr1"])   # 別 run では再評価できる

    def test_blind_candidates_cover_all_categories(self):
        # Google 無回答のときに特定カテゴリ（ピアス）が丸ごと落ちないこと
        cands = ij.build_candidates({}, self.entries)
        cats = [c["cat"] for c in cands]
        self.assertEqual(len(cands), ij.MAX_CANDIDATES)
        for cat in ("necklace", "ring", "bracelet", "earring"):
            self.assertEqual(cats.count(cat), 2, cat)
        self.assertEqual(len({c["family"] for c in cands}), len(cands))

    def test_canary_remaining(self):
        self.assertEqual(ij.canary_remaining(self.conn, lambda: NOW),
                         ij.CANARY_PER_DAY)
        for i in range(4):
            ij.save_judgement(self.conn, {"id": "cr%d" % i, "image": "i%d" % i,
                                          "mode": "canary",
                                          "judged_at": NOW.isoformat(), "status": "ok"})
        self.assertEqual(ij.canary_remaining(self.conn, lambda: NOW),
                         ij.CANARY_PER_DAY - 4)

    def test_bundles_are_excluded_from_every_mode(self):
        # 1枚に複数商品＝判定も正解ラベルも成立しない
        self.add_item("bd1", "ティファニー オープンハート ネックレス 3点セット")
        self.add_item("bd2", "ティファニー シルバー ネックレス まとめ")
        stats = {}
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries, stats=stats), [])
        self.assertEqual(stats["bundles"], 2)
        self.assertEqual(ij.select_targets(self.conn, 10, "canary", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_ambiguous_truth_labels_are_excluded_from_canary(self):
        # 正解を決められない出品でカナリアの正解率を測らない
        self.add_item("amb1", "ティファニー シグネチャー クロス イヤリング K18")
        self.add_item("ok1", "ティファニー オープンハート ネックレス")
        stats = {}
        got = ij.select_targets(self.conn, 10, "canary", clock=lambda: NOW,
                                entries=self.entries, stats=stats)
        self.assertEqual([t["id"] for t in got], ["ok1"])
        self.assertEqual(stats["ambiguous"], 1)
        self.assertEqual(got[0]["truth_source"], "title")

    def test_ambiguous_items_are_also_out_of_validate(self):
        self.add_item("amb2", "ティファニー シグネチャー クロス イヤリング K18")
        stats = {}
        got = ij.select_targets(self.conn, 10, "validate", clock=lambda: NOW,
                                entries=self.entries, seed=1, stats=stats)
        self.assertEqual(got, [])
        self.assertEqual(stats["ambiguous"], 1)

    def test_auto_still_uses_match_soba(self):
        # auto は「タイトルで判定できない出品」。曖昧ラベルの出品は auto にも入らない
        self.add_item("amb3", "ティファニー シグネチャー クロス イヤリング K18")
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_brand_gate_skips_other_brands(self):
        # brandId が別ブランド／手がかり無しの出品は「判定対象外」（記録も作らない）
        self.add_item("bg1", "シルバー ネックレス", brand_id=123905)
        self.add_item("bg2", "シルバー リング", brand_id=None)
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_brand_gate_accepts_brand_id(self):
        self.add_item("bg3", "シルバー ネックレス", brand_id=ij.TIFFANY_BRAND_ID)
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["bg3"])

    def test_brand_gate_accepts_category_path(self):
        # brandId が別でも categoryPath のブランド節が「ティファニー」なら通す
        self.add_item("bg4", "シルバー ネックレス", brand_id=999,
                      brand_path="オークション/アクセサリー、時計/ブランドアクセサリー/"
                                 "ティファニー/ネックレス")
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["bg4"])

    def test_brand_gate_applies_to_canary_and_validate(self):
        self.add_item("bg5", "ティファニー オープンハート ネックレス", brand_id=777)
        self.assertEqual(ij.select_targets(self.conn, 10, "canary", clock=lambda: NOW,
                                           entries=self.entries), [])
        self.assertEqual(ij.select_targets(self.conn, 10, "validate", clock=lambda: NOW,
                                           entries=self.entries, seed=1), [])

    def test_missing_brand_columns_stops_selection(self):
        # 足切りの材料が無いまま全件に API を使ってしまわないよう、止める
        self.conn.execute("DROP TABLE items")
        self.conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, title TEXT, "
                          "image TEXT, ring_size REAL, end_at TEXT, first_seen TEXT)")
        self.conn.commit()
        with self.assertRaises(ij.StateUnreadable):
            ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                              entries=self.entries)

    def test_null_rule_version_is_rejudged(self):
        # 版が分からない行は「旧版」とみなして再判定する（公開もされない死に行を作らない）
        self.add_item("rvn", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "rvn", "image": "https://img.invalid/rvn.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "ok"})      # rule_version なし
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["rvn"])

    def test_old_rule_version_is_rejudged(self):
        # 判定ルールが変わったら、過去の ok 行は「未判定」に戻す
        self.add_item("rv1", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "rv1", "image": "https://img.invalid/rv1.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "ok", "rule_version": "v1"})
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["rv1"])

    def test_current_rule_version_is_not_rejudged(self):
        self.add_item("rv2", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "rv2", "image": "https://img.invalid/rv2.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "ok",
                                      "rule_version": ij.RULE_VERSION})
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])

    def test_current_rule_other_backend_is_rejudged_for_requested_model(self):
        self.add_item("rv-model", "シルバー ネックレス")
        ij.save_judgement(self.conn, {
            "id": "rv-model", "image": "https://img.invalid/rv-model.jpg",
            "mode": "auto", "judged_at": NOW.isoformat(), "status": "ok",
            "rule_version": ij.RULE_VERSION, "ai_model": "codex:gpt-5.6-sol"})
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries, ai_model=ij.RELEASE_AI_MODEL)
        self.assertEqual([t["id"] for t in got], ["rv-model"])
        self.assertEqual(ij.select_targets(
            self.conn, 10, "auto", clock=lambda: NOW, entries=self.entries,
            ai_model="codex:gpt-5.6-sol"), [])

    def test_voided_rows_are_rejudged(self):
        self.add_item("vd1", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "vd1", "image": "https://img.invalid/vd1.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "error", "error": "バグ由来",
                                      "rule_version": ij.RULE_VERSION})
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])
        n = ij.void_errors(self.conn, NOW.date().isoformat())
        self.assertEqual(n, 1)
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["vd1"])

    def test_void_errors_lowers_the_error_rate(self):
        for i in range(4):
            ij.save_judgement(self.conn, {"id": "ve%d" % i, "image": "i%d" % i,
                                          "mode": "auto", "judged_at": NOW.isoformat(),
                                          "status": "error", "error": "x"})
        ij.save_judgement(self.conn, {"id": "veok", "image": "iok", "mode": "auto",
                                      "judged_at": NOW.isoformat(), "status": "ok"})
        self.assertEqual(ij.error_rate_today(self.conn, lambda: NOW), (0.8, 5))
        self.assertEqual(ij.void_errors(self.conn, NOW.date().isoformat()), 4)
        self.assertEqual(ij.error_rate_today(self.conn, lambda: NOW), (0.0, 1))

    def test_void_errors_rejects_bad_dates(self):
        for bad in ("2026-13-99", "きょう", "", "2026-1-01"):
            with self.assertRaises(ij.StateUnreadable, msg=bad):
                ij.void_errors(self.conn, bad)

    def test_discovery_is_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            ij.select_targets(self.conn, 1, "discovery", clock=lambda: NOW)


# ── 実行・予算・fail-closed ─────────────────────────────────────
class StateFileTest(TempEnv):
    def test_missing_files_are_initial_state(self):
        self.assertEqual(ij.load_status(self.paths["status"], strict=True), {})
        self.assertEqual(ij._budget(lambda: NOW, self.paths["budget"],
                                    strict=True)["count"], 0)
        self.assertEqual(ij.canary_rate(self.paths["canary"], lambda: NOW), (1.0, 0))

    def _corrupt(self, key):
        os.makedirs(os.path.dirname(self.paths[key]), exist_ok=True)
        with open(self.paths[key], "w", encoding="utf-8") as f:
            f.write("{壊れた JSON")

    def test_corrupt_budget_raises(self):
        self._corrupt("budget")
        with self.assertRaises(ij.StateUnreadable):
            ij._budget(lambda: NOW, self.paths["budget"], strict=True)

    def test_corrupt_status_raises(self):
        self._corrupt("status")
        with self.assertRaises(ij.StateUnreadable):
            ij.load_status(self.paths["status"], strict=True)

    def test_run_stops_when_state_is_unreadable(self):
        self.add_item("s1", "シルバー ネックレス")
        self._corrupt("budget")
        logs = []
        s = ij.run(self.conn, api_key="K", paths=self.paths, clock=lambda: NOW,
                   log=logs.append, runner=FakeRunner(), opener=FakeOpener(),
                   claude_bin="/usr/bin/true", entries=self.entries)
        self.assertEqual(s["status"], "state_unreadable")
        self.assertEqual(self.judgements(), [])
        self.assertTrue(any("状態ファイル" in m for m in logs), logs)

    def test_broken_canary_line_stops_the_run(self):
        # 壊れた行を読み飛ばして「母数0」で回さない（見張りが効かなくなるため）
        os.makedirs(os.path.dirname(self.paths["canary"]), exist_ok=True)
        ij.append_canary({"date": NOW.date().isoformat(), "id": "c1",
                          "title_family": "kiss", "final_family": "kiss",
                          "tier": "high", "agree": True}, self.paths["canary"])
        with open(self.paths["canary"], "a", encoding="utf-8") as f:
            f.write("{これは壊れた行\n")
        with self.assertRaises(ij.StateUnreadable):
            ij.validate_canary_file(self.paths["canary"])
        self.add_item("bc1", "シルバー ネックレス")
        logs = []
        s = ij.run(self.conn, api_key="K", paths=self.paths, clock=lambda: NOW,
                   log=logs.append, runner=FakeRunner(), opener=FakeOpener(),
                   claude_bin="/usr/bin/true", entries=self.entries)
        self.assertEqual(s["status"], "state_unreadable")
        self.assertEqual(self.judgements(), [])

    def test_canary_line_missing_keys_stops_the_run(self):
        ij.append_canary({"date": NOW.date().isoformat(), "id": "c1", "tier": "high"},
                         self.paths["canary"])
        with self.assertRaises(ij.StateUnreadable) as cm:
            ij.validate_canary_file(self.paths["canary"])
        self.assertIn("title_family", str(cm.exception))

    def test_valid_canary_file_passes(self):
        for i in range(3):
            ij.append_canary({"date": NOW.date().isoformat(), "id": "c%d" % i,
                              "title_family": "kiss", "final_family": "kiss",
                              "tier": "high", "agree": True}, self.paths["canary"])
        self.assertEqual(ij.validate_canary_file(self.paths["canary"]), 3)

    def test_canary_record_types_are_checked(self):
        base = {"date": NOW.date().isoformat(), "id": "c1", "title_family": "kiss",
                "final_family": "kiss", "tier": "high"}
        bads = [
            ("date", dict(base, date=None)),
            ("date", dict(base, date="2026-99-99")),
            ("date", dict(base, date=20261019)),
            ("tier", dict(base, tier="とても高い")),
            ("tier", dict(base, tier=None)),
            ("title_family", dict(base, title_family="")),
            ("final_family", dict(base, final_family=None)),
            ("id", dict(base, id="   ")),
        ]
        for what, rec in bads:
            os.remove(self.paths["canary"]) if os.path.exists(self.paths["canary"]) else None
            ij.append_canary(rec, self.paths["canary"])
            with self.assertRaises(ij.StateUnreadable, msg=repr(rec)) as cm:
                ij.validate_canary_file(self.paths["canary"])
            self.assertIn(what, str(cm.exception))

    def test_agree_is_computed_not_trusted(self):
        # 文字列 "false" を真と読まない＝保存値を使わず family から計算する
        rec = {"date": NOW.date().isoformat(), "id": "c1", "title_family": "kiss",
               "final_family": "apple", "tier": "high", "agree": "false"}
        self.assertFalse(ij.canary_agrees(rec))
        self.assertTrue(ij.canary_agrees(dict(rec, final_family="kiss")))
        self.assertFalse(ij.canary_agrees(dict(rec, final_family=ij.NO_FAMILY,
                                               title_family=ij.NO_FAMILY)))
        ij.append_canary(rec, self.paths["canary"])
        rate, n = ij.canary_rate(self.paths["canary"], lambda: NOW)
        self.assertEqual((rate, n), (0.0, 1))       # "false" に引きずられない

    def test_dates_must_be_zero_padded_and_real(self):
        for bad in ("2026-2-01", "2026-99-99", "26-10-19", "2026/10/19", ""):
            ij._write_json(self.paths["budget"], {"date": bad, "count": 1})
            with self.assertRaises(ij.StateUnreadable, msg=bad):
                ij._budget(lambda: NOW, self.paths["budget"], strict=True)
            if os.path.exists(self.paths["canary"]):
                os.remove(self.paths["canary"])
            ij.append_canary({"date": bad, "id": "c1", "title_family": "kiss",
                              "final_family": "kiss", "tier": "high"},
                             self.paths["canary"])
            with self.assertRaises(ij.StateUnreadable, msg=bad):
                ij.validate_canary_file(self.paths["canary"])

    def test_canary_window_uses_dates_not_strings(self):
        # 7日の境界を文字列比較ではなく date で判定する
        inside = (NOW - timedelta(days=3)).date().isoformat()
        outside = (NOW - timedelta(days=9)).date().isoformat()
        for day, agree in ((inside, False), (outside, False)):
            ij.append_canary({"date": day, "id": "c-%s" % day, "title_family": "kiss",
                              "final_family": "apple", "tier": "high"},
                             self.paths["canary"])
        rate, n = ij.canary_rate(self.paths["canary"], lambda: NOW)
        self.assertEqual(n, 1)                      # 9日前は窓の外

    def test_canary_rate_filters_rule_and_backend_when_requested(self):
        base = {"date": NOW.date().isoformat(), "title_family": "kiss",
                "final_family": "kiss", "tier": "high"}
        ij.append_canary(dict(base, id="old-rule", rule_version="v2",
                              ai_model=ij.RELEASE_AI_MODEL), self.paths["canary"])
        ij.append_canary(dict(base, id="old-model", rule_version=ij.RULE_VERSION,
                              ai_model="codex:gpt-5.6-sol"), self.paths["canary"])
        ij.append_canary(dict(base, id="current", rule_version=ij.RULE_VERSION,
                              ai_model=ij.RELEASE_AI_MODEL), self.paths["canary"])
        rate, n = ij.canary_rate(
            self.paths["canary"], lambda: NOW, rule_version=ij.RULE_VERSION,
            ai_model=ij.RELEASE_AI_MODEL)
        self.assertEqual((rate, n), (1.0, 1))

    def test_budget_date_must_be_real(self):
        ij._write_json(self.paths["budget"], {"date": "2026-99-99", "count": 3})
        with self.assertRaises(ij.StateUnreadable) as cm:
            ij._budget(lambda: NOW, self.paths["budget"], strict=True)
        self.assertIn("実在しない日付", str(cm.exception))

    def test_budget_shape_is_checked(self):
        os.makedirs(os.path.dirname(self.paths["budget"]), exist_ok=True)
        for bad in ({}, {"date": "きょう", "count": 1},
                    {"date": NOW.date().isoformat(), "count": -1},
                    {"date": NOW.date().isoformat(), "count": "5"},
                    {"date": NOW.date().isoformat(), "count": True},
                    {"count": 1}, [1, 2, 3]):
            ij._write_json(self.paths["budget"], bad)
            with self.assertRaises(ij.StateUnreadable, msg=repr(bad)):
                ij._budget(lambda: NOW, self.paths["budget"], strict=True)

    def test_valid_budget_is_accepted(self):
        ij._write_json(self.paths["budget"], {"date": NOW.date().isoformat(),
                                              "count": 7})
        self.assertEqual(ij._budget(lambda: NOW, self.paths["budget"],
                                    strict=True)["count"], 7)

    def test_api_key_is_read_safely(self):
        path = self.paths["secret"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.assertEqual(ij.read_api_key(path), "")             # 未配置
        with open(path, "w", encoding="utf-8") as f:
            f.write("  \n")
        self.assertEqual(ij.read_api_key(path), "")             # 空白のみ＝未設定
        with open(path, "w", encoding="utf-8") as f:
            f.write("  SECRET-123\n")
        self.assertEqual(ij.read_api_key(path), "SECRET-123")   # strip される
        with open(path, "wb") as f:
            f.write(b"\xff\xfe not utf-8 \x80\x81")
        with self.assertRaises(ij.StateUnreadable) as cm:
            ij.read_api_key(path)
        self.assertIn("UnicodeDecodeError", str(cm.exception))
        self.assertNotIn("SECRET", str(cm.exception))           # 秘密値を出さない

    def test_unreadable_key_stops_run_without_touching_db(self):
        self.add_item("k1", "シルバー ネックレス")
        os.makedirs(os.path.dirname(self.paths["secret"]), exist_ok=True)
        with open(self.paths["secret"], "wb") as f:
            f.write(b"\xff\xfe\x80")
        logs = []
        s = ij.run(self.conn, paths=self.paths, clock=lambda: NOW, log=logs.append,
                   runner=FakeRunner(), opener=FakeOpener(), claude_bin="/usr/bin/true",
                   entries=self.entries)
        self.assertEqual(s["status"], "state_unreadable")
        self.assertEqual(self.judgements(), [])
        self.assertTrue(any("APIキーを読めません" in m for m in logs), logs)

    def test_missing_canary_file_is_logged(self):
        logs = []
        rate, n = ij.canary_rate(self.paths["canary"], lambda: NOW, log=logs.append)
        self.assertEqual((rate, n), (1.0, 0))
        self.assertTrue(any("カナリア" in m for m in logs), logs)


class TruthFamilyTest(unittest.TestCase):
    """カナリア／検証の正解ラベル（match_soba のカテゴリ無視を補正する）"""

    def setUp(self):
        self.entries = soba.load_soba()

    def test_matching_category_is_kept(self):
        for title, want in (
                ("ティファニー オープンハート ネックレス", "open-heart"),
                ("ティファニー オープンハート ピアス", "open-heart-earrings"),
                ("TIFFANY 1837 ナロー リング 10号", "narrow-ring")):
            fam, src = ij.truth_family(title, False, self.entries)
            self.assertEqual((fam, src), (want, "title"), title)

    def test_mismatched_category_without_a_match_is_excluded(self):
        # 2026-10-22 実測: 「シグネチャークロス イヤリング」を ring 族と誤ラベルしていた
        fam, src = ij.truth_family(
            "ティファニー シグネチャー クロス イヤリング K18", False, self.entries)
        self.assertEqual((fam, src), (None, "ambiguous"))

    def test_mismatched_category_is_corrected_when_possible(self):
        # ライン名が同じで矛盾しない族があれば付け替える（除外せず拾い直す）
        fam, src = ij.truth_family("ティファニー ラビングハート 指輪", True,
                                   self.entries)
        self.assertEqual(src, "category")
        self.assertEqual(fam, soba.family_of("loving-heart-ring"))
        # 付け替え先の族のカテゴリは、タイトルのカテゴリ語と一致している
        rep = [e for e in self.entries if e["family"] == fam][0]
        self.assertEqual(rep["cat"], "ring")

    def test_no_title_match_is_none(self):
        self.assertEqual(ij.truth_family("ただのシルバー ネックレス", False,
                                         self.entries), (None, "none"))

    def test_pierced_is_not_an_earring_word(self):
        # 「ピアスド/ピアスト」は加工名。耳物と数えない
        self.assertEqual(ij.category_hint("アトラス ピアスド リング"), "ring")
        self.assertEqual(ij.category_hint("アトラス ピアスト リング"), "ring")
        self.assertEqual(ij.category_hint("アトラス ピアス"), "earring")
        fam, src = ij.truth_family("ティファニー アトラス ピアスド リング 7号", True,
                                   self.entries)
        self.assertEqual((fam, src), ("atlas-ring", "title"))

    def test_ring_size_implies_ring(self):
        self.assertEqual(ij.category_hint("ティファニー 美品", None, True), "ring")
        self.assertIsNone(ij.category_hint("ティファニー 美品", None, False))
        # 語が先、categoryPath が次、号数は最後
        self.assertEqual(ij.category_hint("ネックレス", "…/指輪", True), "necklace")
        self.assertEqual(ij.category_hint("ティファニー", "…/指輪", False), "ring")

    def test_reassignment_picks_the_most_specific_family(self):
        # 先頭語だけだと「インターロッキング 3連」が素の族に落ちる
        fam, src = ij.truth_family(
            "ティファニー インターロッキング 3連 リング ネックレス", False,
            self.entries)
        self.assertEqual(src, "category")
        self.assertEqual(fam, soba.family_of("interlocking-triple"))

    def test_bundles_have_no_truth_label(self):
        for t in ("ティファニー オープンハート まとめ", "オープンハート 3点セット",
                  "おまとめ ティファニー ネックレス"):
            self.assertEqual(ij.truth_family(t, False, self.entries)[1], "bundle", t)

    def test_somerset_is_not_a_bundle(self):
        self.assertFalse(ij.is_bundle("ティファニー サマセット リング"))
        self.assertEqual(
            ij.truth_family("ティファニー サマセット リング", True, self.entries),
            ("somerset-ring", "title"))

    def test_alias_keeps_narrow_bar_specificity(self):
        fam, src = ij.truth_family(
            "ティファニー ナローバー イヤリング", False, self.entries)
        self.assertEqual((fam, src), ("narrow-bar-hook", "category"))

    def test_sterling_material_does_not_override_category_path(self):
        fam, src = ij.truth_family(
            "ティファニー ティアドロップ スターリングシルバー",
            False, self.entries, "アクセサリー/ネックレス")
        self.assertEqual((fam, src), ("teardrop", "title"))

    def test_non_jewelry_item_is_not_a_truth_label(self):
        fam, src = ij.truth_family(
            "ティファニー スターリングシルバー オープンハート スプーン",
            False, self.entries, "キッチン、食器/ブランド別/ティファニー")
        self.assertEqual((fam, src), (None, "none"))

    def test_category_hint_prefers_earring_over_ring(self):
        # 「イヤリング」は「リング」を含む。耳物を先に見る
        self.assertEqual(ij.category_hint("シルバー イヤリング"), "earring")
        self.assertEqual(ij.category_hint("シルバー リング"), "ring")
        self.assertEqual(ij.category_hint("ペンダント トップ"), "necklace")
        self.assertEqual(ij.category_hint("バングル"), "bracelet")
        self.assertIsNone(ij.category_hint("ティファニー 美品"))
        self.assertEqual(ij.category_hint(None, "オークション/.../ピアス"), "earring")


class ReferenceSetTest(TempEnv):
    """出品写真から family ごとの見本セットを作る（gyazo 待ちをなくす）"""

    def paths_kw(self, **kw):
        kw.setdefault("ref_dir", self.paths["ref_dir"])
        kw.setdefault("state_path", os.path.join(self.tmp, "state", "ref_set.json"))
        kw.setdefault("clock", lambda: NOW)
        kw.setdefault("sleeper", lambda _s: None)
        kw.setdefault("entries", self.entries)
        return kw

    def test_picks_title_confirmed_items_per_family(self):
        for i in range(4):
            self.add_item("oh%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        for i in range(2):
            self.add_item("lh%d" % i, "ティファニー ラビングハート ネックレス %d" % i)
        self.add_item("unk1", "ティファニー シルバー ネックレス")   # family 不明＝使わない
        self.add_item("other", "ティファニー オープンハート 別ブランド", brand_id=999)
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        oh = soba.family_of("open-heart")
        lh = soba.family_of("loving-heart")
        self.assertEqual(r["families"].get(oh), ij.REF_SET_PER_FAMILY)   # 上限3件
        self.assertEqual(r["families"].get(lh), 2)
        self.assertNotIn(None, r["families"])
        got = sorted(os.listdir(ij.family_ref_dir(oh, self.paths["ref_dir"])))
        self.assertEqual(len(got), ij.REF_SET_PER_FAMILY)
        self.assertTrue(all(n.endswith(".jpg") for n in got), got)
        # 足切りに落ちた出品は見本にしない
        self.assertNotIn("other.jpg", got)

    def test_is_weekly(self):
        self.add_item("w1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        first = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(first["status"], "built")
        again = ij.build_reference_set(self.conn, opener=FakeOpener(), **kw)
        self.assertEqual(again["status"], "fresh")       # 7日未満は作り直さない
        self.assertEqual(again["downloaded"], 0)
        self.assertFalse(ij.ref_set_due(kw["state_path"], lambda: NOW))
        later = NOW + timedelta(days=ij.REF_SET_INTERVAL_DAYS)
        self.assertTrue(ij.ref_set_due(kw["state_path"], lambda: later))
        forced = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(forced["status"], "built")

    def test_all_failures_do_not_mark_complete(self):
        # 1枚も取れず失敗だけの回を「完了」にしない（次の run で再試行する）
        self.add_item("af1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(image=b"<html>"),
                                   force=True, **kw)
        self.assertEqual((r["downloaded"], r["failed"]), (0, 1))
        self.assertEqual(r["status"], "partial")
        self.assertTrue(ij.ref_set_due(kw["state_path"], lambda: NOW))

    def test_records_url_and_hash_for_each_sample(self):
        self.add_item("mt1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        info = r["samples"][fam]["mt1.jpg"]
        self.assertEqual(info["item_id"], "mt1")
        self.assertEqual(info["url"], "https://img.invalid/mt1.jpg")
        self.assertEqual(info["sha256"], ij.sha256_bytes(JPEG))
        saved = ij._read_json(kw["state_path"], {})
        self.assertEqual(saved["samples"][fam]["mt1.jpg"]["sha256"], info["sha256"])

    def _bulk(self, n=ij.REF_SET_MIN_ELIGIBLE):
        """床ガード（対象出品 %d 件以上）を超える母集団を作る""" % ij.REF_SET_MIN_ELIGIBLE
        for i in range(n):
            self.add_item("bulk%05d" % i, "ティファニー キス ネックレス %d" % i,
                          first_seen="2026-10-01T00:00:00+09:00")

    def test_brand_mismatch_is_dropped_when_refilled(self):
        # 足切り不合格になった見本は、同じ run で補充できたときだけ消す
        self._bulk()
        self.add_item("el1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "el1.jpg")
        self.assertTrue(os.path.exists(path))
        self.add_item("el2", "ティファニー オープンハート ネックレス 2")
        self.conn.execute("UPDATE items SET brand_id=999, brand_path=NULL "
                          "WHERE id='el1'")
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(r["drop_reasons"].get("brand"), 1)
        self.assertFalse(os.path.exists(path))
        self.assertIn(fam, r["families"])          # 補充された

    def test_disqualified_sample_is_kept_when_refill_fails(self):
        # 補充できないなら、古い見本でも無いよりまし＝残す
        self._bulk()
        self.add_item("kp1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "kp1.jpg")
        self.conn.execute("UPDATE items SET brand_id=999, brand_path=NULL "
                          "WHERE id='kp1'")
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(r["dropped"], 0)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(r["families"].get(fam), 1)

    def test_sample_survives_when_the_listing_disappears(self):
        # 2026-10-22 の行き過ぎ: 終了して DB から消えただけで見本を捨てていた
        self._bulk()
        self.add_item("gone1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "gone1.jpg")
        self.conn.execute("DELETE FROM items WHERE id='gone1'")
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(r["drop_reasons"], {})
        self.assertEqual(r["families"].get(fam), 1)

    def test_floor_guard_skips_requalification(self):
        # 収集が崩れて items が激減した回に、見本を巻き添えで消さない
        self.add_item("fg1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "fg1.jpg")
        self.conn.execute("UPDATE items SET brand_id=999, brand_path=NULL "
                          "WHERE id='fg1'")
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertFalse(r["strict"])
        self.assertEqual(r["dropped"], 0)
        self.assertTrue(os.path.exists(path))

    def test_stale_samples_are_replaced(self):
        self._bulk()
        self.add_item("st1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "st1.jpg")
        old = (NOW - timedelta(days=ij.REF_MAX_AGE_DAYS + 1)).timestamp()
        os.utime(path, (old, old))
        self.add_item("st2", "ティファニー オープンハート ネックレス 2")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(r["drop_reasons"].get("stale"), 1)
        self.assertFalse(os.path.exists(path))

    def test_bundles_are_never_samples(self):
        self._bulk()
        self.add_item("bd1", "ティファニー オープンハート ネックレス 3点セット")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        self.assertNotIn(soba.family_of("open-heart"), r["families"])

    def test_bundle_samples_are_dropped_even_without_a_refill(self):
        # まとめ売りの写真は1枚に複数商品＝見本として「無いより悪い」。
        # 補充できなくても必ず消す（2026-10-22 本人判断）
        self._bulk()
        self.add_item("bz1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "bz1.jpg")
        self.assertTrue(os.path.exists(path))
        # 題名がまとめ売りに変わり、代わりの候補は無い
        self.conn.execute("UPDATE items SET title=? WHERE id='bz1'",
                          ("ティファニー オープンハート ネックレス 3点セット",))
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(r["downloaded"], 0)             # 補充できていない
        self.assertEqual(r["drop_reasons"].get("bundle"), 1)
        self.assertFalse(os.path.exists(path))           # それでも消す
        self.assertNotIn(fam, r["families"])

    def test_samples_follow_truth_family(self):
        # 見本の振り分けも正解ラベルと同じ基準（match_soba ではなく truth_family）
        self._bulk()
        self.add_item("tf1", "ティファニー ラビングハート 指輪 9号", ring_size=9.0)
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        self.assertIn(soba.family_of("loving-heart-ring"), r["families"])
        self.assertNotIn(soba.family_of("loving-heart"), r["families"])

    def test_ambiguous_titles_are_not_samples(self):
        self._bulk()
        self.add_item("am1", "ティファニー シグネチャー クロス イヤリング K18")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        self.assertNotIn(soba.family_of("sig-cross-ring"), r["families"])

    def test_existing_sample_that_becomes_unclassified_is_removed(self):
        self._bulk()
        self.add_item("uc1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(ij.family_ref_dir(fam, self.paths["ref_dir"]), "uc1.jpg")
        self.conn.execute("UPDATE items SET title=? WHERE id='uc1'",
                          ("ティファニー シルバー ネックレス",))
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(r["drop_reasons"].get("unclassified"), 1)
        self.assertNotIn(fam, r["families"])

    def test_misfiled_sample_moves_without_remaining_in_old_family(self):
        self._bulk()
        self.add_item("mv1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        old_fam = soba.family_of("open-heart")
        new_fam = soba.family_of("loving-heart")
        old_path = os.path.join(
            ij.family_ref_dir(old_fam, self.paths["ref_dir"]), "mv1.jpg")
        self.conn.execute("UPDATE items SET title=? WHERE id='mv1'",
                          ("ティファニー ラビングハート ネックレス",))
        self.conn.commit()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        new_path = os.path.join(
            ij.family_ref_dir(new_fam, self.paths["ref_dir"]), "mv1.jpg")
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(new_path))
        self.assertEqual(r["drop_reasons"].get("misfiled"), 1)
        self.assertNotIn("mv1.jpg", r["samples"].get(old_fam, {}))
        self.assertIn("mv1.jpg", r["samples"].get(new_fam, {}))

    def test_stale_sample_replaced_at_same_path_is_not_deleted(self):
        self._bulk()
        self.add_item("same1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        path = os.path.join(
            ij.family_ref_dir(fam, self.paths["ref_dir"]), "same1.jpg")
        old = (NOW - timedelta(days=ij.REF_MAX_AGE_DAYS + 1)).timestamp()
        os.utime(path, (old, old))
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertTrue(os.path.isfile(path))
        self.assertIn("same1.jpg", r["samples"].get(fam, {}))
        self.assertEqual(r["families"].get(fam), 1)

    def test_predictable_tmp_symlink_cannot_overwrite_outside(self):
        self._bulk()
        self.add_item("sym1", "ティファニー オープンハート ネックレス")
        fam = soba.family_of("open-heart")
        base = ij.family_ref_dir(fam, self.paths["ref_dir"])
        os.makedirs(base, exist_ok=True)
        dst = os.path.join(base, "sym1.jpg")
        outside = os.path.join(self.tmp, "outside.bin")
        with open(outside, "wb") as f:
            f.write(b"DO-NOT-TOUCH")
        os.symlink(outside, dst + ".tmp")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        with open(outside, "rb") as f:
            self.assertEqual(f.read(), b"DO-NOT-TOUCH")
        self.assertTrue(os.path.isfile(dst))
        self.assertFalse(os.path.islink(dst))
        self.assertIn("sym1.jpg", r["samples"].get(fam, {}))

    def test_fleamarket_items_are_never_samples(self):
        self.add_item("z1234567", "ティファニー オープンハート ネックレス")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   **self.paths_kw())
        self.assertEqual(r["downloaded"], 0)
        self.assertEqual(r["families"], {})

    def test_download_loop_rechecks_the_per_family_count(self):
        # 既存2枚＋新着3件でも合計3枚で止まる
        for i in range(2):
            self.add_item("ex%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        for i in range(3):
            self.add_item("nw%d" % i, "ティファニー オープンハート ネックレス 新%d" % i,
                          first_seen="2026-10-19T23:00:00+09:00")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        fam = soba.family_of("open-heart")
        self.assertEqual(
            len(os.listdir(ij.family_ref_dir(fam, self.paths["ref_dir"]))),
            ij.REF_SET_PER_FAMILY)
        self.assertEqual(r["families"][fam], ij.REF_SET_PER_FAMILY)

    def test_interval_is_kept_even_on_failure(self):
        # 失敗しても間隔を空ける（落ちている相手に連打しない）
        for i in range(2):
            self.add_item("fl%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        slept = []
        kw = self.paths_kw(sleeper=slept.append)
        ij.build_reference_set(self.conn, opener=FakeOpener(image=b"<html>"),
                               force=True, **kw)
        self.assertGreaterEqual(len(slept), 2)
        self.assertTrue(all(s == ij.REF_FETCH_INTERVAL for s in slept), slept)

    def test_tries_per_family_are_capped(self):
        for i in range(ij.REF_SET_MAX_TRIES_PER_FAMILY + 4):
            self.add_item("tc%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        op = FakeOpener(image=b"<html>")
        r = ij.build_reference_set(self.conn, opener=op, force=True,
                                   per_family=20, **self.paths_kw())
        self.assertLessEqual(r["failed"], ij.REF_SET_MAX_TRIES_PER_FAMILY)

    def test_breadth_first_across_families(self):
        # 上限で打ち切られても「一部 family だけ3枚・残り0枚」にならない
        for i in range(3):
            self.add_item("oh%d" % i, "ティファニー オープンハート ネックレス %d" % i)
            self.add_item("lh%d" % i, "ティファニー ラビングハート ネックレス %d" % i)
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   max_downloads=2, **self.paths_kw())
        self.assertEqual(sorted(r["families"].values()), [1, 1])   # 1枚ずつ
        self.assertEqual(len(r["families"]), 2)

    def test_max_downloads_stops_and_marks_incomplete(self):
        for i in range(5):
            self.add_item("md%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        kw = self.paths_kw()
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                   max_downloads=2, **kw)
        self.assertEqual(r["downloaded"], 2)
        self.assertEqual(r["status"], "partial")
        self.assertTrue(ij.ref_set_due(kw["state_path"], lambda: NOW))   # 続きをやる
        # 上限0なら1枚も取らずに「いま何枚あるか」だけ数え直せる
        census = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                                        max_downloads=0, **kw)
        self.assertEqual(census["downloaded"], 0)
        self.assertEqual(sum(census["families"].values()), 2)

    def test_satisfied_families_are_not_chased(self):
        # 「最新3件」を毎回追いかけると新着のたびに再取得してキャッシュが膨らむ。
        # per_family 枚そろった family は触らない（2026-10-22 実測で 6枚/family まで増えた）
        for i in range(ij.REF_SET_PER_FAMILY):
            self.add_item("s%d" % i, "ティファニー オープンハート ネックレス %d" % i)
        kw = self.paths_kw()
        first = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertEqual(first["downloaded"], ij.REF_SET_PER_FAMILY)
        # もっと新しい出品が増えても、そろっている family は追加取得しない
        for i in range(3):
            self.add_item("new%d" % i, "ティファニー オープンハート ネックレス 新%d" % i,
                          first_seen="2026-10-20T23:00:00+09:00")
        op = FakeOpener()
        again = ij.build_reference_set(self.conn, opener=op, force=True, **kw)
        self.assertEqual(again["downloaded"], 0)
        self.assertEqual(op.requests, [])
        fam = soba.family_of("open-heart")
        self.assertEqual(
            len(os.listdir(ij.family_ref_dir(fam, self.paths["ref_dir"]))),
            ij.REF_SET_PER_FAMILY)
        self.assertEqual(again["families"][fam], ij.REF_SET_PER_FAMILY)
        self.assertEqual(again["status"], "built")

    def test_short_families_are_topped_up(self):
        self.add_item("t0", "ティファニー オープンハート ネックレス 0")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True,
                               max_downloads=1, **kw)
        self.add_item("t1", "ティファニー オープンハート ネックレス 1")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        self.assertGreaterEqual(r["downloaded"], 1)   # 足りない分だけ補充する
        fam = soba.family_of("open-heart")
        self.assertLessEqual(
            len(os.listdir(ij.family_ref_dir(fam, self.paths["ref_dir"]))),
            ij.REF_SET_PER_FAMILY)

    def test_existing_files_are_not_refetched(self):
        self.add_item("rf1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        op = FakeOpener()
        r = ij.build_reference_set(self.conn, opener=op, force=True, **kw)
        self.assertEqual(r["downloaded"], 0)
        self.assertEqual(op.requests, [])
        self.assertEqual(r["families"][soba.family_of("open-heart")], 1)

    def test_broken_image_is_counted_as_failure(self):
        self.add_item("bf1", "ティファニー オープンハート ネックレス")
        r = ij.build_reference_set(self.conn, opener=FakeOpener(image=b"<html>"),
                                   force=True, **self.paths_kw())
        self.assertEqual(r["downloaded"], 0)
        self.assertEqual(r["failed"], 1)

    def test_canary_never_sees_its_own_photo(self):
        # 自分の写真が見本に混ざるとカナリアの正解率が無意味に上がる
        self.add_item("self1", "ティファニー オープンハート ネックレス")
        kw = self.paths_kw()
        ij.build_reference_set(self.conn, opener=FakeOpener(), force=True, **kw)
        cand = [c for c in ij.family_candidates(self.entries)
                if c["family"] == soba.family_of("open-heart")][0]
        own = os.path.join(ij.family_ref_dir(cand["family"], self.paths["ref_dir"]),
                           "self1.jpg")
        self.assertTrue(os.path.exists(own))   # 見本セットには入っている
        # 見本セットしか無い状態（gyazo も落ちる）で、自分の写真は渡らない
        refs = ij.collect_refs([cand], opener=FakeOpener(image=b"<html>503"),
                               ref_dir=self.paths["ref_dir"] + "_x",
                               web_ref_dir=self.paths["web_ref_dir"],
                               ref_state_path=self.paths["ref_state"] + "_x",
                               sleeper=lambda _s: None, clock=lambda: NOW)
        self.assertEqual(refs, {})
        refs2 = ij.collect_refs([cand], opener=FakeOpener(image=b"<html>503"),
                                ref_dir=self.paths["ref_dir"],
                                web_ref_dir=self.paths["web_ref_dir"],
                                ref_state_path=self.paths["ref_state"] + "_y",
                                sleeper=lambda _s: None, clock=lambda: NOW,
                                exclude_item_id="self1")
        self.assertNotIn(own, [p for ps in refs2.values() for p in ps])


class SchemaTest(TempEnv):
    def test_primary_key_is_id_and_mode(self):
        self.assertEqual(ij._pk_columns(self.conn), ["id", "mode"])

    def test_validate_row_does_not_overwrite_auto_row(self):
        for mode in ("auto", "validate", "canary"):
            ij.save_judgement(self.conn, {"id": "same", "image": "i", "mode": mode,
                                          "judged_at": NOW.isoformat(), "status": "ok",
                                          "final_tier": "high", "final_line": "kiss"})
        rows = self.judgements()
        self.assertEqual(sorted(r["mode"] for r in rows), ["auto", "canary", "validate"])

    def test_old_schema_is_migrated(self):
        self.conn.execute("DROP TABLE image_judgements")
        self.conn.execute("CREATE TABLE image_judgements (id TEXT PRIMARY KEY, "
                          "image TEXT, mode TEXT, judged_at TEXT, status TEXT)")
        self.conn.execute("INSERT INTO image_judgements VALUES "
                          "('old1','i','auto','2026-10-18T00:00:00+09:00','ok')")
        self.conn.commit()
        old = ij.init_tables(self.conn, clock=lambda: NOW)
        self.assertTrue(old and old.startswith("image_judgements_v1_"))
        self.assertEqual(ij._pk_columns(self.conn), ["id", "mode"])
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT id, mode FROM image_judgements")], [("old1", "auto")])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM %s" % old).fetchone()[0], 1)   # 旧表は残す

    def test_failed_migration_rolls_back(self):
        self.conn.execute("DROP TABLE image_judgements")
        self.conn.execute("CREATE TABLE image_judgements (id TEXT PRIMARY KEY, "
                          "image TEXT, mode TEXT, judged_at TEXT, status TEXT)")
        self.conn.execute("INSERT INTO image_judgements VALUES "
                          "('keep','i','auto','2026-10-18T00:00:00+09:00','ok')")
        self.conn.commit()
        orig = ij.CREATE_SQL
        ij.CREATE_SQL = "CREATE TABLE image_judgements (これは壊れたSQL"
        try:
            with self.assertRaises(Exception):
                ij.init_tables(self.conn, clock=lambda: NOW)
        finally:
            ij.CREATE_SQL = orig
        # 旧表のまま・データも残っている（空の新表が残らない）
        self.assertEqual(ij._pk_columns(self.conn), ["id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM image_judgements").fetchone()[0], 1)
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name LIKE 'image_judgements%'")], ["image_judgements"])

    def test_vision_era_table_gains_gemini_columns(self):
        self.conn.execute("DROP TABLE image_judgements")
        self.conn.execute(
            "CREATE TABLE image_judgements (id TEXT, image TEXT, mode TEXT, "
            "judged_at TEXT, google_json TEXT, google_line TEXT, google_evidence TEXT, "
            "google_pages_json TEXT, ai_json TEXT, ai_line TEXT, ai_conf INTEGER, "
            "ai_is_tiffany INTEGER, ai_model TEXT, final_line TEXT, final_tier TEXT, "
            "title_line TEXT, range_ok INTEGER, status TEXT, error TEXT, "
            "rule_version TEXT, run_id TEXT, PRIMARY KEY (id, mode))")
        self.conn.execute("INSERT INTO image_judgements (id,mode,status) "
                          "VALUES ('v1','auto','ok')")
        self.conn.commit()
        self.assertIsNone(ij.init_tables(self.conn, clock=lambda: NOW))  # PK は同じ
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(image_judgements)")}
        self.assertTrue({"gemini_json", "gemini_line", "gemini_conf",
                         "gemini_is_tiffany", "gemini_model",
                         "error_detail"} <= cols, cols)
        self.assertIn("google_line", cols)      # 旧列は消さない（既存データを壊さない）
        ij.save_judgement(self.conn, {"id": "v2", "image": "i", "mode": "auto",
                                      "judged_at": NOW.isoformat(), "status": "ok",
                                      "gemini_line": "kiss", "gemini_conf": 80})
        row = [r for r in self.judgements() if r["id"] == "v2"][0]
        self.assertEqual((row["gemini_line"], row["gemini_conf"]), ("kiss", 80))

    def test_old_pk_migration_drops_vision_only_columns(self):
        self.conn.execute("DROP TABLE image_judgements")
        self.conn.execute("CREATE TABLE image_judgements (id TEXT PRIMARY KEY, "
                          "image TEXT, mode TEXT, judged_at TEXT, status TEXT, "
                          "google_pages_json TEXT)")
        self.conn.execute("INSERT INTO image_judgements VALUES "
                          "('o1','i','auto','2026-10-18T00:00:00+09:00','ok','[]')")
        self.conn.commit()
        old = ij.init_tables(self.conn, clock=lambda: NOW)
        self.assertTrue(old and old.startswith("image_judgements_v1_"))
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(image_judgements)")}
        self.assertNotIn("google_pages_json", cols)     # 新表に無い列は写さない
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT id, mode FROM image_judgements")], [("o1", "auto")])

    def test_init_tables_is_idempotent(self):
        self.assertIsNone(ij.init_tables(self.conn))
        self.assertIsNone(ij.init_tables(self.conn))


class RunTest(TempEnv):
    def run_judge(self, **kw):
        kw.setdefault("runner", FakeRunner())
        kw.setdefault("opener", FakeOpener(ref_image=REF_JPEG))
        kw.setdefault("clock", lambda: NOW)
        kw.setdefault("api_key", "K")
        kw.setdefault("claude_bin", "/usr/bin/true")
        kw.setdefault("sleeper", lambda _s: None)   # 見本画像の取得間隔で待たない
        kw.setdefault("paths", self.paths)
        kw.setdefault("entries", self.entries)
        kw.setdefault("log", lambda *_a: None)
        return ij.run(self.conn, **kw)

    def exhausted_opener(self):
        """待ち再試行 → flash-lite → なお 429 で、本文が PerDay（＝日次枠切れ）"""
        return FakeOpener(gemini_errors=[429, 429, 429],
                          error_payload=fixture("gemini_result_429_daily.json"))

    def ratelimited_opener(self):
        """同じ3連 429 でも本文が PerMinute（＝毎分制限。当日は止めない）"""
        return FakeOpener(gemini_errors=[429, 429, 429],
                          error_payload=fixture("gemini_result_429.json"))

    def no_ref_opener(self, **kw):
        """見本画像（i.gyazo.com）だけ落ちる＝第2段に進まない今の本番と同じ状態"""
        return FakeOpener(ref_image=b"<html>503", **kw)

    def test_unavailable_without_key_touches_nothing(self):
        self.add_item("n1", "シルバー ネックレス")
        conn2 = collector.get_db()          # テーブルを作る前の素の DB を模す
        conn2.execute("DROP TABLE IF EXISTS image_judgements")
        conn2.commit()
        s = ij.run(conn2, api_key=None, paths=self.paths, clock=lambda: NOW,
                   log=lambda *_a: None)
        self.assertEqual(s["status"], "unavailable")
        self.assertEqual(conn2.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='image_judgements'"
        ).fetchone()[0], 0)
        self.assertFalse(os.path.exists(self.paths["status"]))
        self.assertFalse(os.path.exists(self.paths["budget"]))
        self.assertFalse(os.path.exists(self.paths["gemini_model"]))
        conn2.close()

    def test_happy_path_saves_high(self):
        self.add_item("h1", "シルバー ネックレス 925")
        s = self.run_judge()
        self.assertEqual(s["judged"], 1)
        self.assertEqual(s["high"], 1)
        self.assertEqual(s["gemini_votes"], 2)   # 第1段＋第2段で2票
        self.assertEqual(s["model_switches"], 0)
        row = self.judgements()[0]
        self.assertEqual(row["final_tier"], "high")
        self.assertEqual(row["final_line"], soba.family_of("open-heart"))
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["mode"], "auto")
        self.assertEqual(row["rule_version"], ij.RULE_VERSION)
        self.assertEqual(row["range_ok"], 1)
        # 両票が列に残る
        self.assertEqual(row["ai_line"], "open-heart")
        self.assertEqual(row["ai_conf"], 92)
        self.assertEqual(row["gemini_line"], "open-heart")
        self.assertEqual(row["gemini_conf"], 88)
        self.assertEqual(row["gemini_is_tiffany"], 1)
        self.assertEqual(row["gemini_model"], ij.GEMINI_MODEL)
        gem = json.loads(row["gemini_json"])
        self.assertEqual((gem["model"], gem["switched"]), (ij.GEMINI_MODEL, False))
        self.assertGreater(gem["refs"], 0)
        # 予算を1件分使っている
        with open(self.paths["budget"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["count"], 1)

    def test_codex_route_saves_the_actual_model_and_engine(self):
        self.add_item("cx1", "シルバー ネックレス")
        r = FakeCodexRunner()
        s = self.run_judge(model="codex:gpt-5.6-sol",
                           codex_bin="/usr/bin/true", codex_runner=r)
        self.assertEqual(s["judged"], 1)
        row = self.judgements()[0]
        self.assertEqual(row["ai_model"], "codex:gpt-5.6-sol")
        ai = json.loads(row["ai_json"])
        self.assertEqual((ai["engine"], ai["model"]),
                         ("codex", "gpt-5.6-sol"))
        self.assertEqual(ai["model_requested"], "gpt-5.6-sol")
        self.assertIsNone(ai["model_observed"])
        self.assertEqual(len(r.calls), 2)  # 第1段と、見本つき第2段

    def test_codex_route_stops_after_three_consecutive_primary_failures(self):
        for i in range(5):
            self.add_item("cxf%d" % i, "シルバー ネックレス %d" % i)
        bad = FakeCodexRunner(returncode=1)
        s = self.run_judge(max_items=5, model="codex:gpt-5.6-sol",
                           codex_bin="/usr/bin/true", codex_runner=bad)
        self.assertEqual(s["status"], "primary_failed")
        self.assertEqual(s["error"], ij.CODEX_CONSECUTIVE_ERROR_LIMIT)
        self.assertEqual(len(self.judgements()), ij.CODEX_CONSECUTIVE_ERROR_LIMIT)

    def test_unconfirmed_codex_cleanup_stops_immediately_and_pauses_next_run(self):
        for i in range(3):
            self.add_item("cxc%d" % i, "シルバー ネックレス %d" % i)

        class CleanupFailRunner(object):
            def __init__(self):
                self.calls = 0

            def __call__(self, *_args, **_kwargs):
                self.calls += 1
                raise ij.CodexCleanupError(
                    "codex 子プロセスの終了を確認できませんでした",
                    'timeout_cleanup={"confirmed":false}')

        runner = CleanupFailRunner()
        first = self.run_judge(max_items=3, model="codex:gpt-5.6-sol",
                               codex_bin="/usr/bin/true", codex_runner=runner)
        self.assertEqual(first["status"], "primary_failed")
        self.assertEqual(first["error"], 1)
        self.assertEqual(runner.calls, 1)
        self.assertTrue(ij.is_paused(self.paths["status"]))
        second = self.run_judge(max_items=3, model="codex:gpt-5.6-sol",
                                codex_bin="/usr/bin/true", codex_runner=runner)
        self.assertEqual(second["status"], "paused")
        self.assertEqual(runner.calls, 1)

    def test_confirmed_real_cleanup_uses_three_failure_breaker_without_pause(self):
        for i in range(4):
            self.add_item("cxr%d" % i, "シルバー ネックレス %d" % i)

        calls = os.path.join(self.tmp, "confirmed-cleanup.calls")
        marker = os.path.join(self.tmp, "confirmed-cleanup.late")
        child = (
            "import os,signal,sys,time;"
            "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
            "dev=os.open(os.devnull,os.O_RDWR);"
            "os.dup2(dev,0);os.dup2(dev,1);os.dup2(dev,2);"
            "time.sleep(1.0);open(sys.argv[1],'w').write('late')"
        )
        codex_bin = os.path.join(self.tmp, "fake-codex")
        source = "\n".join([
            "#!/usr/bin/env python3",
            "import os, subprocess, sys",
            "p = subprocess.Popen([sys.executable, '-c', %r, %r])" % (child, marker),
            "with open(%r, 'a') as f: f.write('%%d %%d\\n' %% (p.pid, os.getpgid(p.pid)))" % calls,
            "print('{\"type\":\"turn.started\"}', flush=True)",
            "",
        ])
        with open(codex_bin, "w", encoding="utf-8") as f:
            f.write(source)
        os.chmod(codex_bin, 0o700)

        first = self.run_judge(max_items=4, model="codex:gpt-5.6-sol",
                               codex_bin=codex_bin)
        self.assertEqual(first["status"], "primary_failed")
        self.assertEqual(first["error"], ij.CODEX_CONSECUTIVE_ERROR_LIMIT)
        self.assertFalse(os.path.exists(self.paths["status"]))
        with open(calls) as f:
            pids = [int(line.split()[0]) for line in f if line.strip()]
        self.assertEqual(len(pids), ij.CODEX_CONSECUTIVE_ERROR_LIMIT)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

        # 期限なしpauseではないので、次runは未処理の4件目を1回だけ試せる。
        second = self.run_judge(max_items=4, model="codex:gpt-5.6-sol",
                                codex_bin=codex_bin)
        self.assertEqual(second["error"], 1)
        self.assertNotEqual(second["status"], "paused")
        with open(calls) as f:
            all_pids = [int(line.split()[0]) for line in f if line.strip()]
        self.assertEqual(len(all_pids), 4)
        for pid in all_pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        time.sleep(1.05)
        self.assertFalse(os.path.exists(marker), "回収後にchildが遅延書込した")

    def test_codex_timeout_keeps_full_diagnostic_after_db_reload_and_in_report(self):
        """短いerrorと分けて、200字より後ろのtimeout診断を永続化する。"""
        import validate_judge as vj

        self.add_item("cxd1", "ティファニー オープンハート ネックレス")
        marker = "TAIL-MARKER-557"
        label = "partial_stdout="
        secret = "sk-SUPERSECRET123"
        # secret は伏字後に "*** " の4字になる。伏字後の診断を557字へ合わせる。
        fill = 557 - len(label) - len("*** ") - len(marker)
        partial = (secret + " " + "x" * fill + marker).encode("utf-8")
        detail = ij.redact_codex_detail(("partial_stdout", partial))

        def timeout(*_args, **_kwargs):
            raise ij.CodexTimeout("codex が 120 秒で返しませんでした", detail)

        result = self.run_judge(
            mode="validate", run_id="diag-run", max_items=1,
            model="codex:gpt-5.6-sol", codex_bin="/usr/bin/true",
            codex_runner=timeout)

        self.assertEqual(result["error"], 1)
        saved = self.judgements()[0]
        self.assertLessEqual(len(saved["error"]), 200)
        self.assertNotIn(marker, saved["error"])
        self.assertEqual(len(saved["error_detail"]), 557)
        self.assertIn(marker, saved["error_detail"])
        self.assertNotIn(secret, saved["error_detail"])
        self.assertIn("***", saved["error_detail"])

        # 別connectionでDBを再読込し、その行から作るreportにも後半markerが残る。
        reloaded = sqlite3.connect(collector.DB_PATH)
        try:
            rows = vj.collect_rows(reloaded, "diag-run")
        finally:
            reloaded.close()
        self.assertEqual(rows[0]["error_detail"], saved["error_detail"])
        report, _passed = vj.render_report(vj.summarize(rows), {
            "ts": "t", "model": "codex:gpt-5.6-sol", "seed": 1,
            "run_id": "diag-run", "requested": 1})
        self.assertIn(marker, report)

    def test_missing_codex_stops_before_gemini_or_budget(self):
        self.add_item("cxm1", "シルバー ネックレス")
        original = ij.find_codex_bin
        ij.find_codex_bin = lambda: ""
        op = FakeOpener()
        try:
            s = self.run_judge(model="codex:gpt-5.6-sol", opener=op)
        finally:
            ij.find_codex_bin = original
        self.assertEqual(s["status"], "primary_failed")
        self.assertEqual(s["primary_error"], "codex_not_found")
        self.assertFalse(os.path.exists(self.paths["budget"]))
        self.assertEqual([q for q in op.requests
                          if q.full_url.startswith(GEMINI_PREFIX)], [])
        self.assertEqual(self.judgements(), [])

    def test_img_pages_column_is_gone(self):
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(image_judgements)")}
        self.assertNotIn("google_pages_json", cols)
        self.assertNotIn("google_line", cols)

    def test_stage1_uses_every_family_and_stage2_narrows(self):
        self.add_item("st1", "シルバー ネックレス")
        op, r = FakeOpener(ref_image=REF_JPEG), FakeRunner()
        s = self.run_judge(opener=op, runner=r)
        self.assertEqual(s["stage2"], 1)
        enums = [json.loads(q.data.decode("utf-8"))["generationConfig"]
                 ["response_schema"]["properties"]["line"]["enum"]
                 for q in op.requests if q.full_url.startswith(GEMINI_PREFIX)]
        self.assertEqual(len(enums), 2)
        self.assertEqual(len(enums[0]), len(ij.family_candidates(self.entries)) + 1)
        self.assertLessEqual(len(enums[1]), ij.MAX_STAGE2_CANDIDATES + 1)
        row = self.judgements()[0]
        ai = json.loads(row["ai_json"])
        gem = json.loads(row["gemini_json"])
        self.assertEqual((ai["stage"], gem["stage"]), (2, 2))
        self.assertEqual(ai["stage1"]["stage"], 1)       # 第1段の生結果も残す
        self.assertEqual(gem["stage1"]["stage"], 1)
        self.assertGreater(ai["refs"], 0)

    def test_stage1_result_is_used_when_no_reference_images(self):
        self.add_item("st2", "シルバー ネックレス")
        s = self.run_judge(opener=self.no_ref_opener())
        self.assertEqual(s["stage2"], 0)
        row = self.judgements()[0]
        ai = json.loads(row["ai_json"])
        self.assertEqual(ai["stage"], 1)
        self.assertNotIn("stage1", ai)                   # 1段で終わったので入れ子なし
        self.assertEqual(ai["refs"], 0)
        # 見本0枚なので「高」は出ない（REQUIRE_REFS_FOR_HIGH）
        self.assertNotEqual(row["final_tier"], "high")

    def test_stage2_candidates_come_from_both_votes(self):
        self.add_item("st3", "シルバー ネックレス")
        op = FakeOpener(gemini="gemini_result_conflict.json",
                        ref_image=REF_JPEG)                     # Gemini は別の族
        self.run_judge(opener=op)
        bodies = [json.loads(q.data.decode("utf-8")) for q in op.requests
                  if q.full_url.startswith(GEMINI_PREFIX)]
        stage2_enum = bodies[1]["generationConfig"][
            "response_schema"]["properties"]["line"]["enum"]
        self.assertIn("open-heart", stage2_enum)     # Claude の本命
        self.assertIn("loving-heart", stage2_enum)   # Gemini の本命
        self.assertLessEqual(len(stage2_enum) - 1, ij.MAX_STAGE2_CANDIDATES)

    def test_both_models_see_the_same_closed_set(self):
        self.add_item("cs1", "シルバー ネックレス")
        op, r = FakeOpener(ref_image=REF_JPEG), FakeRunner()
        self.run_judge(opener=op, runner=r)
        body = json.loads([q for q in op.requests
                           if q.full_url.startswith(GEMINI_PREFIX)][0]
                          .data.decode("utf-8"))
        enum = body["generationConfig"]["response_schema"]["properties"]["line"]["enum"]
        schema = json.loads(r.calls[0]["argv"][r.calls[0]["argv"].index("--json-schema")
                                              + 1])
        self.assertEqual(enum, schema["properties"]["line"]["enum"])

    def test_gemini_disagreement_is_conflict(self):
        self.add_item("cf1", "シルバー ネックレス")
        s = self.run_judge(opener=FakeOpener(gemini="gemini_result_conflict.json"))
        self.assertEqual(s["conflict"], 1)
        self.assertEqual(self.judgements()[0]["final_tier"], "conflict")
        self.assertIsNone(self.judgements()[0]["final_line"])

    def test_low_gemini_confidence_is_mid(self):
        self.add_item("md1", "シルバー ネックレス")
        s = self.run_judge(opener=FakeOpener(gemini="gemini_result_mid.json"))
        self.assertEqual(s["mid"], 1)
        self.assertEqual(self.judgements()[0]["final_tier"], "mid")

    def test_gemini_abstention_is_mid(self):
        self.add_item("ab1", "シルバー ネックレス")
        s = self.run_judge(opener=FakeOpener(gemini="gemini_result_none.json"))
        self.assertEqual(s["mid"], 1)
        self.assertEqual(self.judgements()[0]["gemini_line"], "none")

    def test_brand_filtered_item_is_not_judged(self):
        # 足切りに落ちた出品は判定もしないし、記録も作らない
        self.add_item("bf1", "シルバー ネックレス", brand_id=123905)
        s = self.run_judge()
        self.assertEqual(s["judged"], 0)
        self.assertEqual(self.judgements(), [])
        self.assertFalse(os.path.exists(self.paths["budget"]))

    def test_model_switch_is_counted_and_saved(self):
        self.add_item("sw1", "シルバー ネックレス")
        op = FakeOpener(gemini_errors=[429, 429],
                        error_payload=fixture("gemini_result_429.json"))
        s = self.run_judge(opener=op)
        self.assertEqual(s["judged"], 1)
        self.assertEqual(s["model_switches"], 1)
        self.assertEqual(s["gemini_model"], ij.GEMINI_FALLBACK_MODEL)
        self.assertEqual(self.judgements()[0]["gemini_model"],
                         ij.GEMINI_FALLBACK_MODEL)

    def test_budget_is_reserved_before_each_call(self):
        # API を叩く前に1件ずつ確保する（途中で落ちても消費が残る）
        self.add_item("bg1", "シルバー ネックレス")
        self.add_item("bg2", "シルバー リング")
        self.run_judge(max_items=2)
        with open(self.paths["budget"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["count"], 2)

    def test_budget_is_kept_even_if_item_fails(self):
        self.add_item("bg3", "シルバー ネックレス")
        self.run_judge(opener=FakeOpener(image=b"<html>"))
        with open(self.paths["budget"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["count"], 1)

    def test_resource_exhausted_pauses_for_the_day(self):
        self.add_item("rx1", "シルバー ネックレス")
        self.add_item("rx2", "シルバー リング")
        s = self.run_judge(opener=self.exhausted_opener())
        self.assertEqual(s["status"], "paused")
        self.assertIn("枠切れ", ij.load_status(self.paths["status"])["reason"])
        self.assertEqual(len(self.judgements()), 1)

    def test_exhausted_row_records_the_model_actually_used(self):
        # 切替後に枠切れしたら、行と summary に flash-lite が残る（成功時の記録が走らないため）
        self.add_item("exm1", "シルバー ネックレス")
        s = self.run_judge(opener=self.exhausted_opener())
        self.assertEqual(s["exhausted"], 1)
        self.assertEqual(s["gemini_model"], ij.GEMINI_FALLBACK_MODEL)
        row = self.judgements()[0]
        self.assertEqual(row["status"], "exhausted")
        self.assertEqual(row["gemini_model"], ij.GEMINI_FALLBACK_MODEL)

    def test_validate_does_not_touch_production_status(self):
        # 検証の失敗で本番の判定を止めない（status は validate_status.json に分離）
        self.add_item("vd1", "ティファニー オープンハート ネックレス")
        paths = dict(self.paths)
        paths.pop("status")
        s = ij.run(self.conn, mode="validate", api_key="K", paths=paths,
                   clock=lambda: NOW, runner=FakeRunner(), opener=FakeOpener(),
                   claude_bin="/usr/bin/true", entries=self.entries,
                   log=lambda *_a: None, sleeper=lambda _s: None, seed=1)
        self.assertEqual(s["judged"], 1)
        self.assertIn("validate_status.json", ij.VALIDATE_STATUS_PATH)
        self.assertFalse(os.path.exists(ij.STATUS_PATH))

    def test_error_rate_counts_auto_only(self):
        for i in range(6):
            ij.save_judgement(self.conn, {"id": "v%d" % i, "image": "i%d" % i,
                                          "mode": "validate",
                                          "judged_at": NOW.isoformat(),
                                          "status": "error", "error": "x"})
        rate, total = ij.error_rate_today(self.conn, lambda: NOW)
        self.assertEqual((rate, total), (0.0, 0))          # auto は0件
        self.assertEqual(ij.check_fail_closed(self.conn, lambda: NOW,
                                              self.paths["canary"],
                                              self.paths["status"]), "")

    def test_exhausted_pause_expires_next_day(self):
        self.add_item("ex1", "シルバー ネックレス")
        self.run_judge(opener=self.exhausted_opener())
        st = ij.load_status(self.paths["status"])
        self.assertTrue(st["paused"])
        self.assertEqual(st["paused_until"], ij.next_midnight(lambda: NOW).isoformat())
        # 当日は止まったまま、翌日は自動で解除される
        self.assertTrue(ij.is_paused(self.paths["status"], lambda: NOW))
        tomorrow = NOW + timedelta(days=1)
        self.assertFalse(ij.is_paused(self.paths["status"], lambda: tomorrow))
        self.assertEqual(ij.warning_text(self.paths["status"], lambda: tomorrow), "")

    def test_exhausted_is_not_counted_as_error(self):
        for i in range(6):
            self.add_item("ex%d" % i, "シルバー ネックレス %d" % i)
        s = self.run_judge(opener=self.exhausted_opener(), max_items=6)
        self.assertEqual(s["exhausted"], 1)
        self.assertEqual(s["error"], 0)
        self.assertEqual(self.judgements()[0]["status"], "exhausted")
        # 枠切れはエラー率の母数にも分子にも入れない
        self.assertEqual(ij.error_rate_today(self.conn, lambda: NOW), (0.0, 0))

    def test_exhausted_pause_survives_fail_closed(self):
        # 枠切れで止めた後、当日エラー率の停止で上書きして翌日も止まる事故を防ぐ
        for i in range(6):
            self.add_item("eh%d" % i, "シルバー ネックレス %d" % i)
            ij.save_judgement(self.conn, {"id": "old%d" % i, "image": "o%d" % i,
                                          "mode": "auto", "judged_at": NOW.isoformat(),
                                          "status": "error", "error": "x"})
        self.run_judge(opener=self.exhausted_opener(), max_items=6)
        st = ij.load_status(self.paths["status"])
        self.assertIn("paused_until", st)                 # 期限付きのまま
        self.assertTrue(ij.is_paused(self.paths["status"], lambda: NOW))
        tomorrow = NOW + timedelta(days=1)
        self.assertFalse(ij.is_paused(self.paths["status"], lambda: tomorrow))

    def test_exhausted_item_is_retried_next_run(self):
        self.add_item("er1", "シルバー ネックレス")
        self.run_judge(opener=self.exhausted_opener())
        self.assertEqual(self.judgements()[0]["status"], "exhausted")
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["er1"])   # 翌日すぐ再判定できる

    def test_timed_pause_is_not_overwritten_by_weaker_reason(self):
        ij.pause("枠切れ", self.paths["status"], lambda: NOW,
                 until=ij.next_midnight(lambda: NOW))
        ij.pause("当日エラー率 50%", self.paths["status"], lambda: NOW,
                 until=ij.next_midnight(lambda: NOW))
        self.assertEqual(ij.load_status(self.paths["status"])["reason"], "枠切れ")

    def test_stronger_reason_overwrites_and_keeps_history(self):
        ij.pause("枠切れ", self.paths["status"], lambda: NOW,
                 until=ij.next_midnight(lambda: NOW))
        ij.pause("Gemini API の認証/権限エラー", self.paths["status"], lambda: NOW)
        st = ij.load_status(self.paths["status"])
        self.assertNotIn("paused_until", st)              # 手動復帰になる
        self.assertIn("認証", st["reason"])
        self.assertIn("枠切れ", st["reason"])             # 前の理由も残す

    def test_auth_pause_has_no_expiry(self):
        self.add_item("au1", "シルバー ネックレス")
        self.run_judge(opener=FakeOpener(
            gemini_errors=[403], error_payload=fixture("gemini_result_403.json")))
        st = ij.load_status(self.paths["status"])
        self.assertNotIn("paused_until", st)
        later = NOW + timedelta(days=30)
        self.assertTrue(ij.is_paused(self.paths["status"], lambda: later))

    def test_expired_pause_is_cleared_and_run_continues(self):
        self.add_item("ep1", "シルバー ネックレス")
        ij.pause("枠切れ", self.paths["status"], lambda: NOW,
                 until=ij.next_midnight(lambda: NOW))
        tomorrow = NOW + timedelta(days=1, hours=9)
        s = self.run_judge(clock=lambda: tomorrow)
        self.assertEqual(s["judged"], 1)
        self.assertFalse(ij.load_status(self.paths["status"])["paused"])

    def test_validate_ignores_production_fail_closed(self):
        # 本番のカナリア一致率が悪くても validate は止まらない
        for i in range(25):
            ij.append_canary({"date": NOW.date().isoformat(), "id": "z%d" % i,
                              "title_family": "kiss", "final_family": "apple",
                              "tier": "high", "agree": False}, self.paths["canary"])
        self.add_item("vg1", "ティファニー オープンハート ネックレス")
        paths = dict(self.paths)
        paths.pop("status")
        s = ij.run(self.conn, mode="validate", api_key="K", paths=paths,
                   clock=lambda: NOW, runner=FakeRunner(), opener=FakeOpener(),
                   claude_bin="/usr/bin/true", entries=self.entries,
                   log=lambda *_a: None, sleeper=lambda _s: None, seed=1)
        self.assertEqual(s["judged"], 1)
        self.assertEqual(s["status"], "ok")
        self.assertFalse(os.path.exists(ij.VALIDATE_STATUS_PATH))

    def test_total_time_stays_within_deadline(self):
        # 「指定 timeout を使い切る」通信相手でも、総所要が締切＋5秒を超えない
        for i in range(4):
            self.add_item("dl%d" % i, "シルバー ネックレス %d" % i)
        t = [0.0]

        def consume(sec):
            t[0] += float(sec)

        R = 40
        op = FakeOpener(consume=consume)
        r = FakeRunner(consume=consume)
        s = self.run_judge(max_seconds=R, monotonic=lambda: t[0], opener=op, runner=r,
                           max_items=4, sleeper=consume)
        self.assertLessEqual(t[0], R + 5, "締切を超えて走った: %.1f秒" % t[0])
        self.assertIn(s["status"], ("timeboxed", "ok"))
        # 各通信の timeout も残り秒に丸められている
        self.assertTrue(all(x is None or x <= ij.GEMINI_TIMEOUT for x in op.timeouts))
        if r.calls:
            self.assertLessEqual(r.calls[0]["timeout"], ij.AI_TIMEOUT)

    def test_deadline_stops_new_items(self):
        for i in range(3):
            self.add_item("dn%d" % i, "シルバー ネックレス %d" % i)
        t = [0.0]
        s = self.run_judge(max_seconds=45, monotonic=lambda: t[0], max_items=3,
                           runner=FakeRunner(consume=lambda x: t.__setitem__(0, t[0] + x)))
        self.assertEqual(s["status"], "timeboxed")
        self.assertLess(s["judged"], 3)

    def test_timeboxed_item_is_not_an_error(self):
        for i in range(3):
            self.add_item("tb%d" % i, "シルバー ネックレス %d" % i)
        t = [0.0]
        s = self.run_judge(max_seconds=40, monotonic=lambda: t[0], max_items=3,
                           opener=FakeOpener(consume=lambda x: t.__setitem__(0, t[0] + x)),
                           runner=FakeRunner(consume=lambda x: t.__setitem__(0, t[0] + x)))
        rows = [r for r in self.judgements() if r["status"] == "timeboxed"]
        self.assertEqual(s["error"], 0)
        self.assertGreaterEqual(s["timeboxed_items"], 1)
        self.assertTrue(rows)
        # 時間切れはエラー率の母数にも分子にも入れない
        rate, total = ij.error_rate_today(self.conn, lambda: NOW)
        self.assertEqual(rate, 0.0)
        self.assertEqual(total, s["judged"])

    def test_timeboxed_item_is_retried_next_day_only(self):
        self.add_item("tr1", "シルバー ネックレス")
        ij.save_judgement(self.conn, {"id": "tr1", "image": "https://img.invalid/tr1.jpg",
                                      "mode": "auto", "judged_at": NOW.isoformat(),
                                      "status": "timeboxed", "error": "時間切れ",
                                      "rule_version": ij.RULE_VERSION})
        self.assertEqual(ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                           entries=self.entries), [])
        tomorrow = NOW + timedelta(days=1)
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: tomorrow,
                                entries=self.entries)
        self.assertEqual([t["id"] for t in got], ["tr1"])

    def test_state_error_mid_run_does_not_mark_items_as_error(self):
        # 予算ファイルが途中で壊れたケース。残り全件に error 行を付けずに抜ける
        for i in range(4):
            self.add_item("sm%d" % i, "シルバー ネックレス %d" % i)
        orig = ij._spend
        calls = []

        def flaky(n, clock=None, path=None):
            calls.append(n)
            if len(calls) >= 2:
                raise ij.StateUnreadable("予算ファイルが壊れました")
            return orig(n, clock, path)

        ij._spend = flaky
        try:
            s = self.run_judge(max_items=4)
        finally:
            ij._spend = orig
        self.assertEqual(s["status"], "state_unreadable")
        self.assertEqual(s["judged"], 1)
        self.assertEqual(s["error"], 0)
        rows = self.judgements()
        self.assertEqual(len(rows), 1)                      # error 行を量産しない
        self.assertEqual(rows[0]["status"], "ok")

    def test_missing_brand_columns_stops_the_run(self):
        self.add_item("mb1", "シルバー ネックレス")
        self.conn.execute("ALTER TABLE items RENAME COLUMN brand_id TO brand_id_old")
        self.conn.commit()
        logs = []
        s = self.run_judge(log=logs.append)
        self.assertEqual(s["status"], "state_unreadable")
        self.assertEqual(self.judgements(), [])
        self.assertTrue(any("brand_id" in m for m in logs), logs)

    def test_run_id_is_saved(self):
        self.add_item("rid1", "シルバー ネックレス")
        self.run_judge(run_id="val-abc123")
        self.assertEqual(self.judgements()[0]["run_id"], "val-abc123")

    def test_max_items_limits_calls(self):
        for i in range(5):
            self.add_item("m%d" % i, "シルバー ネックレス %d" % i)
        r = FakeRunner()
        s = self.run_judge(max_items=2, runner=r)
        self.assertEqual(s["judged"], 2)
        # 見本画像が取れる環境なので1件あたり 第1段＋第2段 の2回
        self.assertEqual(len(r.calls), 4)
        self.assertEqual(s["stage2"], 2)

    def test_one_claude_call_per_item_without_references(self):
        for i in range(2):
            self.add_item("nr%d" % i, "シルバー ネックレス %d" % i)
        r = FakeRunner()
        s = self.run_judge(max_items=2, runner=r, opener=self.no_ref_opener())
        self.assertEqual(s["judged"], 2)
        self.assertEqual(s["stage2"], 0)        # 見本0枚なら第2段を呼ばない
        self.assertEqual(len(r.calls), 2)

    def test_daily_cap_blocks(self):
        self.add_item("p1", "シルバー ネックレス")
        ij._write_json(self.paths["budget"], {"date": NOW.date().isoformat(),
                                              "count": 300})
        s = self.run_judge(daily_cap=300)
        self.assertEqual(s["status"], "cap")
        self.assertEqual(self.judgements(), [])

    def test_time_box_stops_mid_way(self):
        for i in range(4):
            self.add_item("t%d" % i, "シルバー ネックレス %d" % i)
        t = [0.0]
        s = self.run_judge(max_seconds=60, monotonic=lambda: t[0],
                           opener=FakeOpener(consume=lambda x: t.__setitem__(0, t[0] + x)))
        self.assertEqual(s["status"], "timeboxed")
        self.assertLess(s["judged"], 4)

    def test_item_error_is_isolated(self):
        self.add_item("e1", "シルバー ネックレス")
        self.add_item("e2", "シルバー リング")
        op = FakeOpener(image=b"<html>not an image")
        s = self.run_judge(opener=op)
        self.assertEqual(s["judged"], 0)
        self.assertEqual(s["error"], 2)
        self.assertTrue(all(r["status"] == "error" for r in self.judgements()))

    def test_auth_error_pauses(self):
        self.add_item("a1", "シルバー ネックレス")
        self.add_item("a2", "シルバー リング")
        s = self.run_judge(opener=FakeOpener(
            gemini_errors=[403, 403], error_payload=fixture("gemini_result_403.json")))
        self.assertEqual(s["status"], "paused")
        self.assertTrue(ij.is_paused(self.paths["status"]))
        self.assertEqual(len(self.judgements()), 1)      # 1件目で止まる

    def test_daily_quota_pauses_for_the_day(self):
        # 本文に PerDay があるときだけ当日停止（翌日0時に自動再開）
        for i in range(4):
            self.add_item("r%d" % i, "シルバー ネックレス %d" % i)
        s = self.run_judge(opener=self.exhausted_opener())
        self.assertEqual(s["status"], "paused")
        st = ij.load_status(self.paths["status"])
        self.assertIn("枠切れ", st["reason"])
        self.assertIn("paused_until", st)
        self.assertEqual(len(self.judgements()), 1)

    def test_per_minute_limit_ends_the_run_without_pausing(self):
        # 毎分制限は当日停止しない。行も書かない（次の run で普通に拾う）
        for i in range(4):
            self.add_item("rl%d" % i, "シルバー ネックレス %d" % i)
        s = self.run_judge(opener=self.ratelimited_opener(), max_items=4)
        self.assertEqual(s["status"], "ratelimited")
        self.assertEqual(s["ratelimited"], 1)
        self.assertEqual(s["exhausted"], 0)
        self.assertEqual(self.judgements(), [])          # 未判定のまま
        self.assertFalse(ij.is_paused(self.paths["status"]))
        # 次の run で同じ出品が普通に選ばれる
        got = ij.select_targets(self.conn, 10, "auto", clock=lambda: NOW,
                                entries=self.entries)
        self.assertEqual(len(got), 4)

    def test_model_switch_is_counted_on_timeout(self):
        # 時間切れで終わった回も、軽いモデルへ逃げた事実を指標に残す
        self.add_item("tms1", "シルバー ネックレス")
        t = [0.0]
        quick = {"error": {"code": 429, "message": "quota", "details": [
            {"@type": "google.rpc.RetryInfo", "retryDelay": "1s"}]}}
        op = FakeOpener(gemini_errors=[429, 429], error_payload=quick,
                        consume=lambda x: t.__setitem__(0, t[0] + x))
        # GEMINI_TIMEOUT(60秒) を使い切る相手なので、切替まで届く持ち時間を与える
        s = self.run_judge(opener=op, max_seconds=150, monotonic=lambda: t[0],
                           sleeper=lambda x: t.__setitem__(0, t[0] + float(x)))
        self.assertEqual(s["status"], "timeboxed")
        self.assertEqual(s["model_switches"], 1)
        self.assertEqual(s["gemini_model"], ij.GEMINI_FALLBACK_MODEL)

    def test_model_switch_is_counted_even_when_the_run_fails(self):
        self.add_item("ms1", "シルバー ネックレス")
        s = self.run_judge(opener=self.ratelimited_opener())
        self.assertEqual(s["status"], "ratelimited")
        self.assertEqual(s["model_switches"], 1)     # 例外で終わっても計上する
        self.assertEqual(s["gemini_model"], ij.GEMINI_FALLBACK_MODEL)

    def test_per_minute_limit_is_not_counted_as_error(self):
        for i in range(6):
            self.add_item("rn%d" % i, "シルバー ネックレス %d" % i)
        s = self.run_judge(opener=self.ratelimited_opener(), max_items=6)
        self.assertEqual(s["error"], 0)
        self.assertEqual(ij.error_rate_today(self.conn, lambda: NOW), (0.0, 0))

    def test_paused_run_does_nothing(self):
        self.add_item("q1", "シルバー ネックレス")
        ij.pause("テスト", self.paths["status"], lambda: NOW)
        s = self.run_judge()
        self.assertEqual(s["status"], "paused")
        self.assertEqual(self.judgements(), [])

    def test_resume_clears_pause(self):
        ij.pause("テスト", self.paths["status"], lambda: NOW)
        self.assertTrue(ij.is_paused(self.paths["status"]))
        ij.resume(self.paths["status"], lambda: NOW)
        self.assertFalse(ij.is_paused(self.paths["status"]))
        self.assertEqual(ij.warning_text(self.paths["status"]), "")

    def test_warning_text_when_paused(self):
        ij.pause("カナリア一致率 70%（母数25）", self.paths["status"], lambda: NOW)
        self.assertIn("画像判定を一時停止中", ij.warning_text(self.paths["status"]))
        self.assertIn("カナリア", ij.warning_text(self.paths["status"]))

    def test_error_rate_pauses(self):
        for i in range(6):
            self.add_item("x%d" % i, "シルバー ネックレス %d" % i)
        self.run_judge(opener=FakeOpener(image=b"nope"), max_items=6)
        self.assertTrue(ij.is_paused(self.paths["status"]))
        self.assertIn("エラー率", ij.load_status(self.paths["status"])["reason"])

    def test_canary_records_and_rate_pauses(self):
        self.add_item("c1", "ティファニー ラビングハート ネックレス")
        s = self.run_judge(mode="canary")
        self.assertEqual(s["judged"], 1)
        with open(self.paths["canary"], encoding="utf-8") as f:
            rec = json.loads(f.readline())
        # 両モデルとも open-heart と答える fixture なので、ラビングハートとは不一致
        self.assertEqual(rec["title_family"], soba.family_of("loving-heart"))
        self.assertEqual(rec["rule_version"], ij.RULE_VERSION)
        self.assertEqual(rec["ai_model"], "sonnet")
        self.assertNotIn("agree", rec)              # 保存しない（families から計算する）
        self.assertFalse(ij.canary_agrees(rec))
        # 母数20以上・一致率90%未満になったら止まる
        for i in range(25):
            ij.append_canary({"date": NOW.date().isoformat(), "id": "z%d" % i,
                              "title_family": "kiss", "final_family": "apple",
                              "tier": "high", "agree": False}, self.paths["canary"])
        rate, n = ij.canary_rate(self.paths["canary"], lambda: NOW)
        self.assertGreaterEqual(n, 20)
        self.assertLess(rate, 0.9)
        self.assertIn("カナリア", ij.check_fail_closed(self.conn, lambda: NOW,
                                                      self.paths["canary"],
                                                      self.paths["status"]))

    def test_canary_rate_ignores_old_records(self):
        old = (NOW - timedelta(days=30)).date().isoformat()
        for i in range(30):
            ij.append_canary({"date": old, "id": "o%d" % i, "title_family": "kiss",
                              "final_family": "apple", "tier": "high",
                              "agree": False}, self.paths["canary"])
        rate, n = ij.canary_rate(self.paths["canary"], lambda: NOW)
        self.assertEqual(n, 0)
        self.assertEqual(rate, 1.0)

    def test_validate_mode_is_not_published_as_auto(self):
        self.add_item("v1", "ティファニー オープンハート ネックレス")
        s = self.run_judge(mode="validate", seed=1)
        self.assertEqual(s["judged"], 1)
        self.assertEqual(self.judgements()[0]["mode"], "validate")

    def test_discovery_raises(self):
        with self.assertRaises(NotImplementedError):
            self.run_judge(mode="discovery")

    def test_gate_is_tiffany_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            ij.gate_is_tiffany()


if __name__ == "__main__":
    unittest.main()
