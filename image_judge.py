#!/usr/bin/env python3
"""出品画像からティファニーのラインを推定する（Claude × Gemini の2モデル合議）。

なぜあるか:
  ダッシュボードのライン判定はタイトル文字列だけ（soba.match_soba）で、
  全3,993件中1,111件（28%）が未判定。そこを「1枚目の出品画像」で埋める。
  本人の要求は「精度大事。変な商品・勘違いした商品が出がちなので、ミスないように」。

2026-10-20 改訂（本人「課金は嫌だな。他のやり方探って」）:
  Google Cloud Vision（要課金）を廃止し、課金ゼロの構造に置き換えた。
  1. ブランド足切り: ヤフオク JSON の brandId(ティファニー=101219)・categoryPath の
     ブランド節で、そもそもティファニー出品でないものは判定対象にしない（無料・確実）。
  2. 2モデル閉集合合議: Claude CLI（契約内）と Gemini（無料枠）が同じ閉集合から選び、
     family が一致したときだけ「高」。片方だけなら「中」、矛盾は「不一致」。
  3. 「同じ画像のページ」（Vision の pagesWithMatchingImages）は廃止。
     手動の Google レンズボタン（web/index.html）だけ残す。

精度の作り（計画 C）:
  1. 合議     : Claude と Gemini が同じ family を指したときだけ「高」。
  2. カナリア : 毎日10件、タイトルでラインが分かる出品を同じ経路に通して正解率を記録。
  3. fail-closed: カナリア一致率・エラー率・認証エラーで自動停止（state/judge_status.json）。
                 止まるのは新規判定だけで、既存表示と publish は止めない。

安全:
  - API キーはヘッダ送信のみ。ログ・例外文・DB・JSON に出さない。
  - Claude は使い捨てジェイル内の Read だけ許可（--setting-sources "" で allow 継承も断つ）。
  - 出品タイトルはどちらのモデルにも渡さない（独立した票にする＋プロンプト注入面を消す）。

単体では実行しない。build_data.py --judge から呼ばれる。
"""
import base64
import hashlib
import json
import os
import random
import re
import secrets as _secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:  # python3 -I ではスクリプトの場所が sys.path に入らない場合がある
    sys.path.insert(0, BASE_DIR)

import soba  # noqa: E402

JST = timezone(timedelta(hours=9))
# v3: 参照資格・部分収集・Codex経路・出荷判定を修復。旧v2を公開/再利用しない。
RULE_VERSION = "v3"
RELEASE_AI_MODEL = "sonnet"
UNAVAILABLE_MSG = "画像判定: Gemini APIキー未設定のためスキップ（secrets/gemini_api_key.txt）"

SECRET_PATH = os.path.join(BASE_DIR, "secrets", "gemini_api_key.txt")
STATE_DIR = os.path.join(BASE_DIR, "state")
BUDGET_PATH = os.path.join(STATE_DIR, "image_judge_budget.json")
CANARY_BUDGET_PATH = os.path.join(STATE_DIR, "canary_budget.json")   # auto とは別枠
STATUS_PATH = os.path.join(STATE_DIR, "judge_status.json")
VALIDATE_STATUS_PATH = os.path.join(STATE_DIR, "validate_status.json")
# 出荷ゲート。これが {"enabled": true} のときだけ公開 data.json に img_* を出す。
# 既定（ファイル無し）は非公開＝検証合格前のバッジを生徒に見せない
RELEASE_PATH = os.path.join(STATE_DIR, "judge_release.json")
CANARY_PATH = os.path.join(STATE_DIR, "canary.jsonl")
# 当日どちらの Gemini モデルを使うか（429 で軽い方へ落ちたら日付が変わるまで維持）
GEMINI_MODEL_PATH = os.path.join(STATE_DIR, "gemini_model.json")
# 見本セット（出品写真から自動構築）。gyazo 待ちをなくすための仕組み
REF_SET_PER_FAMILY = 3       # 1 family あたり何件の出品写真を見本として貯めるか
REF_SET_INTERVAL_DAYS = 7    # 構築は週1回
MAX_REFS_PER_FAMILY = 2      # 第2段で1 family に添付する見本の上限
MAX_STAGE2_REFS = 12         # 第2段で添付する見本の合計上限（Gemini/Claude 共通）
REF_FETCH_INTERVAL = 2       # 見本画像の取得間隔（秒・成否を問わず空ける）
REF_SET_MAX_TRIES_PER_FAMILY = 6   # 1 family に試す回数の上限（失敗が続いても諦める）
REF_MAX_AGE_DAYS = 90        # これより古い見本は作り直しのときに入れ替える
REF_SET_MIN_ELIGIBLE = 100   # 対象出品がこれ未満の回は資格の見直しをしない
REF_DROP_ALWAYS = ("excess", "bundle", "misfiled", "unclassified")
# ディレクトリ名・ファイル名に使ってよい文字（family / 出品ID）
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# 見本画像の置き場。自前ホスト（配布物）が最優先、次にキャッシュ、最後に gyazo。
# 2026-10-19 実測: i.gyazo.com は外部からの直リンク配信を止めていて 503 を返す。
WEB_REF_DIR = os.path.join(BASE_DIR, "web", "img", "soba")
REF_DIR = os.path.join(BASE_DIR, "cache", "soba_ref")
REF_STATE_PATH = os.path.join(STATE_DIR, "ref_fetch.json")
REF_SET_PATH = os.path.join(STATE_DIR, "ref_set.json")   # 見本セットの構築記録
JAIL_ROOT = os.path.join(BASE_DIR, "cache", "judge_jail")
JAIL_PREFIX = "judge-"

GEMINI_URL_TEMPLATE = ("https://generativelanguage.googleapis.com/v1beta/models/"
                       "%s:generateContent")
# 既定は flash。HTTP 429 を食らったらその日は flash-lite に落ちる（下の current_gemini_model）
GEMINI_MODEL = "gemini-3.5-flash"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
GEMINI_MODELS = (GEMINI_MODEL, GEMINI_FALLBACK_MODEL)
# 2026-10-22 実測: 定時 publish（収集）と帯域が重なると 30 秒では足りず timeout した
GEMINI_TIMEOUT = 60
# 初回＋5xx の再試行1回＋429 での待ち再試行1回＋429 でのモデル切替1回
GEMINI_MAX_ATTEMPTS = 4
# 2026-10-21 実測: 6リクエスト/1分未満で 429。日次ではなく毎分制限とみなして間隔を空ける
GEMINI_MIN_INTERVAL = 12    # 呼び出し間隔の下限（秒）＝ 5 RPM 相当
GEMINI_RATE_WAIT = 30       # 429 で RetryInfo が無いときの待ち（秒）
GEMINI_RATE_WAIT_MAX = 60   # RetryInfo があっても、ここまでしか待たない（秒）
GEMINI_BLIND_429_LIMIT = 3  # 本文なしの 429 がこの回数続いたら当日停止に倒す
# 本文にこれが含まれるときだけ「日次枠切れ」とみなす（それ以外は毎分制限として扱う）
DAILY_QUOTA_MARKERS = ("perday", "per day", "daily")
IMAGE_TIMEOUT = 20
AI_TIMEOUT = 120
# 失敗した実商品・同じ参照2枚で再実行し、120秒上限内の32.726秒で完了。
# 恒常的な不足は再現しなかったため、根拠なく上限を延ばさない。
CODEX_TIMEOUT = 120
MIN_ITEM_SECONDS = 30       # 残りがこれ未満なら新しい出品に手を付けない（締切厳守）
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_GEMINI_BYTES = 8 * 1024 * 1024   # Gemini 応答の上限（巨大な本文で詰まらせない）
MAX_ERROR_BODY = 64 * 1024           # HTTP エラー本文の受信上限
READ_CHUNK = 64 * 1024               # 本文はこの単位で読み、都度締切を見る
SOCKET_CHUNK_TIMEOUT = 10            # 1回の受信待ちの上限（締切チェックに必ず戻るため）
IMAGE_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")

DEFAULT_MODEL = "sonnet"
CODEX_MODEL_PREFIX = "codex:"
CODEX_DEFAULT_MODEL = "gpt-5.6-sol"
CODEX_EFFORT = "xhigh"
CODEX_WEB_SEARCH = "disabled"
# 画像入力と最終JSON以外は不要。`--ignore-user-config` でMCP/プラグイン設定を
# 読まず、検索はCLIの現行top-level設定、その他はfeature flagで閉じる。
CODEX_DISABLED_FEATURES = (
    "shell_tool", "apps", "plugins", "hooks", "browser_use",
    "browser_use_external", "browser_use_full_cdp_access", "computer_use",
    "in_app_browser", "view_image", "standalone_web_search",
    "image_generation", "multi_agent",
    "multi_agent_v2", "tool_suggest",
)
CODEX_CONSECUTIVE_ERROR_LIMIT = 3
DEFAULT_MAX_ITEMS = 15
DEFAULT_MAX_SECONDS = 480
DEFAULT_DAILY_CAP = 150     # auto の1日上限（カナリア10件は別枠）
CANARY_PER_DAY = 10          # カナリアは1日10件まで（1回の実行では3件ずつ）
CANARY_PER_RUN = 3
REF_FAIL_STREAK = 3          # 見本画像の取得が同日にこの回数失敗したら、その日はもう試さない
# 見本画像を1枚も渡せなかったときは「高」を出さない（モデルの記憶だけの票を信じない）
REQUIRE_REFS_FOR_HIGH = True

# 候補（閉集合）の作り方。2026-10-21 から2段階:
#   第1段: 全 family の代表（見本画像なし・テキストだけ）。ここで広く当てる。
#   第2段: 両票の line + alternates の和集合（最大6）に見本画像を付けて絞る。
# 第1段を広く取らないと「正解が選択肢に無い」状態になる（10-20 のカナリアで 0/6 だった）。
MAX_STAGE2_CANDIDATES = 6   # 第2段の閉集合＝見本画像の添付枚数の上限でもある
MAX_ALTERNATES = 3          # 各モデルに出させる次点の数
MAX_CANDIDATES = 8          # build_candidates（旧 blind 経路）の上限。第2段では使わない
PER_CATEGORY_WHEN_BLIND = 2   # 4カテゴリ×2族＝8（ピアスが落ちないように）

# 判定のしきい値（計画 C／2026-10-20 改訂）
CONF_HIGH = 85              # Claude（主票）が「高」に必要な確信度
CONF_MID = 70               # Claude が「中」に必要な確信度
GEMINI_CONF_MIN = 70        # Gemini（第2票）を「賛成票」と数える最低確信度
RANGE_MAX_RATIO = 3.0       # family 内の相場幅がこの倍率以上なら金額を出さない（幅・サイズ要確認）

# ブランド足切り（無料・構造化）。ヤフオク JSON の brandId / categoryPath を使う。
# どちらの手がかりも無い出品は「判定対象外」（＝「該当なし」にもしない。記録も作らない）
TIFFANY_BRAND_ID = 101219
BRAND_PATH_TOKEN = "ティファニー"
# 複数商品が1枚に写るまとめ売りは、見本にも正解ラベルにも使えない
BUNDLE_WORDS = ("まとめ", "おまとめ", "点セット", "セット")
BUNDLE_PROTECTED_WORDS = ("サマセット",)
NON_JEWELRY_WORDS = ("スプーン", "フォーク", "カトラリー", "食器", "ボールペン",
                     "マグカップ", "灰皿", "香水", "財布", "バッグ", "腕時計")
LINE_MATCH_FALSE_WORDS = ("スターリング",)
_FLEA_PREFIX = "z"           # フリマ商品の auctionId（collector と同じ前提）

# fail-closed のしきい値
CANARY_WINDOW_DAYS = 7
CANARY_MIN_N = 20
CANARY_MIN_RATE = 0.90
ERROR_RATE_MAX = 0.30
ERROR_RATE_MIN_N = 5        # 母数がこれ未満の日は率で止めない（1件失敗の暴発防止）
ERROR_RETRY_DAYS = 3        # error になった出品を再判定に戻すまでの日数
AUTH_PAUSE_CODES = (401, 403)      # HTTP ステータス（キー・権限の設定ミス＝手動復帰）
RATE_LIMIT_CODE = 429              # 無料枠。軽いモデルへ1回だけ逃げ、それでも駄目なら当日停止

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS image_judgements (
    id                TEXT,
    image             TEXT,
    mode              TEXT,
    judged_at         TEXT,
    gemini_json       TEXT,
    gemini_line       TEXT,
    gemini_conf       INTEGER,
    gemini_is_tiffany INTEGER,
    gemini_model      TEXT,
    ai_json           TEXT,
    ai_line           TEXT,
    ai_conf           INTEGER,
    ai_is_tiffany     INTEGER,
    ai_model          TEXT,
    final_line        TEXT,
    final_tier        TEXT,
    title_line        TEXT,
    range_ok          INTEGER,
    status            TEXT,
    error             TEXT,
    error_detail      TEXT,
    rule_version      TEXT,
    run_id            TEXT,
    PRIMARY KEY (id, mode)
)
"""

# 既存DB（Vision 時代の列を持つ）へ後から足す列。google_* は残るが以後 NULL のまま。
ADDED_COLUMNS = (("range_ok", "INTEGER"), ("run_id", "TEXT"),
                 ("gemini_json", "TEXT"), ("gemini_line", "TEXT"),
                 ("gemini_conf", "INTEGER"), ("gemini_is_tiffany", "INTEGER"),
                 ("gemini_model", "TEXT"), ("error_detail", "TEXT"))
INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_judge_image ON image_judgements(image)"


def _path(value, default):
    """パス引数の遅延束縛（既定値を import 時に固定しない＝設定変更・テストに追随する）"""
    return default if value is None else value


DETAIL_LIMIT = 600          # 外部エラー本文の保存上限（quotaId / retryDelay を読めるように）


def redact(text, key=None, limit=DETAIL_LIMIT):
    """外部から来た文字列を記録用に無害化する（APIキーを伏字にして切り詰める）"""
    t = " ".join(str(text or "").split())
    if key and len(str(key)) >= 6:
        t = t.replace(str(key), "***")
    return t[:limit]


_CODEX_SECRET_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+|"
    r"(?:access|refresh|id)[_-]?token[\"'\s:=]+[^\s\"',}]+|"
    r"api[_ -]?key[\"'\s:=]+[^\s\"',}]+)"
)


def redact_codex_text(value):
    """Codex由来の1文字列を1行化・秘密伏字し、診断列の上限へ収める。"""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = " ".join(str(value or "").split())
    return _CODEX_SECRET_RE.sub("***", text)[:DETAIL_LIMIT] or None


def redact_codex_detail(*parts):
    """Codex CLIの部分stdout/stderrを、認証情報を伏せて診断用に残す。"""
    out = []
    for label, value in parts:
        text = redact_codex_text(value)
        if text:
            out.append("%s=%s" % (label, text))
    return " / ".join(out)[:DETAIL_LIMIT] or None


class JudgeError(RuntimeError):
    """1件の判定の中で起きた想定内の失敗（その件だけ error にして先へ進む）。

    message は人に見せてよい固定文言だけにし、外部サービスが返した文面は
    detail（伏字済み）に入れる。停止理由や公開 warning には message しか使わない。
    """

    def __init__(self, message, detail=None):
        RuntimeError.__init__(self, message)
        self.detail = detail


class JudgeTimeout(JudgeError):
    """子プロセス（claude）が時間内に返さなかった"""


class CodexError(JudgeError):
    """Codex主票の恒久的な失敗候補（連続時に検証runを打ち切る）。"""


class CodexTimeout(CodexError, JudgeTimeout):
    """Codex主票のtimeout。全体締切で短縮された場合はtimeboxedへ変換する。"""


class CodexCleanupError(CodexError):
    """所有Codexプロセス群の消滅を確認できず、安全に次の票へ進めない。"""


class GeminiAuthError(JudgeError):
    """APIキー・権限の設定ミス（即 pause する。期限なし＝人が直すまで止める）。"""


class GeminiExhausted(JudgeError):
    """**日次**の無料枠を使い切った（429・本文に PerDay 等）。その日は止める。"""


class GeminiRateLimited(JudgeError):
    """**毎分**の制限に当たった（429）。この run を終えるだけで、当日は止めない。

    出品の行は書かない（未判定のまま）ので、次の run（30分後）で普通に拾われる。
    """


# ── DB ───────────────────────────────────────────────────────────
def _pk_columns(conn, table="image_judgements"):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table) if r[5]]


def _create_sql_columns():
    """CREATE_SQL が定義している列名（移行時に「新表に在る列」を知るため）"""
    body = CREATE_SQL[CREATE_SQL.find("(") + 1:CREATE_SQL.rfind(")")]
    cols = []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line.upper().startswith("PRIMARY KEY"):
            continue
        cols.append(line.split()[0])
    return cols


def init_tables(conn, clock=None):
    """image_judgements と索引を用意する（既存DBにも安全に足せる）。

    主キーは (id, mode)。同じ出品を auto と validate の両方で判定しても
    互いに上書きしない（旧スキーマは id 単独 PK だったので退避して移行する）。
    """
    existing = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='image_judgements'"
    ).fetchone()
    if existing and _pk_columns(conn) != ["id", "mode"]:
        old = "image_judgements_v1_%s" % (clock or _now)().strftime("%Y%m%d%H%M%S")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(image_judgements)")]
        # 新スキーマに無い列（Vision 時代の google_*）は写さない。足りない列は後段の
        # ALTER で埋める（INSERT ... SELECT が列違いで落ちないようにする）
        new_cols = _create_sql_columns()
        cols = [c for c in cols if c in new_cols] or cols
        # 退避→作成→移送を1つのトランザクションに。途中で落ちても空の新表を残さない
        conn.isolation_level = None          # 明示トランザクションを自分で張る
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE image_judgements RENAME TO %s" % old)
            conn.execute("DROP INDEX IF EXISTS idx_judge_image")
            conn.execute(CREATE_SQL)
            conn.execute("INSERT OR REPLACE INTO image_judgements (%s) SELECT %s FROM %s"
                         % (",".join(cols), ",".join(cols), old))
            conn.execute(INDEX_SQL)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = ""
        return old
    conn.execute(CREATE_SQL)
    conn.execute(INDEX_SQL)
    have = {r[1] for r in conn.execute("PRAGMA table_info(image_judgements)")}
    for col, decl in ADDED_COLUMNS:
        if col not in have:
            conn.execute("ALTER TABLE image_judgements ADD COLUMN %s %s" % (col, decl))
    conn.commit()
    return None


def _today(clock=None):
    return (clock or _now)().date().isoformat()


def _now():
    return datetime.now(JST)


def select_targets(conn, limit, mode="auto", clock=None, entries=None, seed=None,
                   run_id=None, stats=None, ai_model=None):
    """判定対象の出品を選ぶ。

    auto    : タイトルでライン判定できない出品（match_soba が None）。新着順。
    canary  : 逆にタイトルでラインが分かる出品から日付シードで10件（当日分が既にあれば0件）。
    validate: canary と同じ母集団から seed 指定で n 件（出荷前検証用）。
    どのモードも「未判定（同 id も同 image も無い）」「終了前」「画像あり」、そして
    **ブランド足切りに通った出品**（brand_id=101219 または brand_path に「ティファニー」）
    だけを採る。足切りに落ちた出品は「該当なし」ですらなく、判定対象にしない。

    canary / validate の正解ラベルは truth_family（カテゴリ語で補正）を使う。
    ラベルが決められない出品（例「シグネチャークロス イヤリング」＝耳物の族が無い）は
    母集団から外し、件数を stats["ambiguous"] に入れる。
    """
    if mode == "discovery":
        gate_is_tiffany()
    now = (clock or _now)()
    # 失敗した出品も ERROR_RETRY_DAYS 経てば再判定に戻す（一時的な通信失敗で永久に
    # 対象外になるのを防ぐ。当日中に再試行しないのは維持）。
    # 既判定の除外は**モード別**：canary や validate の行があっても auto は妨げない。
    # validate だけは同じ run_id 内の重複のみ除外（固定標本を何度でも評価できる）。
    retry_after = (now - timedelta(days=ERROR_RETRY_DAYS)).isoformat()
    if mode == "validate":
        scope, params = "j.mode = 'validate' AND j.run_id IS ?", [run_id]
    else:
        scope, params = "j.mode = ?", [mode]
    model_scope = " AND j.ai_model = ? " if ai_model else ""
    have = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    if not {"brand_id", "brand_path"} <= have:
        # 足切りの材料が無いまま全件を判定に流すと、ティファニー以外に API を使ってしまう
        raise StateUnreadable("items に brand_id / brand_path がありません"
                              "（collector.init_db を先に通してください）")
    rows = conn.execute(
        "SELECT i.id, i.title, i.image, i.ring_size, i.brand_path FROM items i "
        "WHERE (i.end_at IS NULL OR i.end_at > ?) "
        "  AND i.image IS NOT NULL AND i.image != '' "
        "  AND (i.brand_id = ? "
        "       OR (i.brand_path IS NOT NULL AND instr(i.brand_path, ?) > 0)) "
        "  AND NOT EXISTS (SELECT 1 FROM image_judgements j "
        "                  WHERE (j.id = i.id OR j.image = i.image) "
        "                    AND " + scope +
        "                    AND j.rule_version = ? "
        + model_scope +
        "                    AND (j.status IS NULL "
        "                         OR j.status NOT IN "
        "                            ('error','exhausted','timeboxed','void') "
        "                         OR (j.status = 'error' AND j.judged_at >= ?) "
        "                         OR (j.status = 'timeboxed' AND j.judged_at >= ?))) "
        "ORDER BY i.first_seen DESC, i.rowid DESC",
        tuple([now.isoformat(), TIFFANY_BRAND_ID, BRAND_PATH_TOKEN] + params
              + [RULE_VERSION] + ([ai_model] if ai_model else [])
              + [retry_after, now.date().isoformat()]),
    ).fetchall()

    entries = entries if entries is not None else soba.load_soba()
    picked, ambiguous, bundles, unsupported = [], 0, 0, 0
    for r in rows:                                   # row_factory に依存しない位置アクセス
        rid, title, image, ring_size, brand_path = r[0], r[1], r[2], r[3], r[4]
        if is_bundle(title):
            bundles += 1                 # 複数商品の写真は判定も正解ラベルも成立しない
            continue
        if is_non_jewelry(title, brand_path):
            unsupported += 1
            continue
        if mode == "auto":
            # auto は「タイトルでライン判定できない出品」。判定はフロントと同じ match_soba
            if soba.match_soba(title, ring_size is not None, entries) is None:
                picked.append({"id": rid, "title": title, "image": image,
                               "title_line": None, "truth_source": "none"})
            continue
        fam, source = truth_family(title, ring_size is not None, entries, brand_path)
        if source == "ambiguous":
            ambiguous += 1               # 誤った正解ラベルで精度を測らない
            continue
        if fam is not None:
            picked.append({"id": rid, "title": title, "image": image,
                           "title_line": fam, "truth_source": source})
    if stats is not None:
        stats["ambiguous"] = ambiguous
        stats["bundles"] = bundles
        stats["unsupported"] = unsupported

    if mode == "auto":
        return picked[:max(0, int(limit))]

    if mode == "canary":
        sql = ("SELECT COUNT(*) FROM image_judgements "
               "WHERE mode='canary' AND judged_at >= ?")
        done_params = [now.date().isoformat()]
        if ai_model:
            sql += " AND rule_version = ? AND ai_model = ?"
            done_params += [RULE_VERSION, ai_model]
        done = conn.execute(sql, tuple(done_params)).fetchone()[0]
        limit = min(int(limit), CANARY_PER_DAY - int(done))
        if limit <= 0:
            return []
        rng = random.Random(now.date().isoformat())
    else:
        rng = random.Random(seed if seed is not None else 1)
    rng.shuffle(picked)
    return picked[:max(0, int(limit))]


def void_errors(conn, day, mode=None):
    """指定日の status='error' 行を 'void' にする（無効化）。

    直した後のバグ由来のエラーが、いつまでも当日エラー率と再判定除外に効いて
    しまうのを人の判断で取り消すための口（build_data --judge-void-errors）。
    void は error_rate_today の母数から外れ、select_targets では「未判定」に戻る。
    """
    if not _parse_day(day):
        raise StateUnreadable("日付は YYYY-MM-DD で指定してください")
    sql = ("UPDATE image_judgements SET status='void' "
           "WHERE status='error' AND judged_at >= ? AND judged_at < ?")
    params = [day, day + "T99"]
    if mode:
        sql += " AND mode = ?"
        params.append(mode)
    n = conn.execute(sql, tuple(params)).rowcount
    conn.commit()
    return int(n or 0)


def canary_remaining(conn, clock=None, ai_model=None):
    """今日あと何件カナリアを回せるか（1日 CANARY_PER_DAY 件）"""
    sql = ("SELECT COUNT(*) FROM image_judgements "
           "WHERE mode='canary' AND judged_at >= ?")
    params = [_today(clock)]
    if ai_model:
        sql += " AND rule_version = ? AND ai_model = ?"
        params += [RULE_VERSION, ai_model]
    done = conn.execute(sql, tuple(params)).fetchone()[0]
    return max(0, CANARY_PER_DAY - int(done or 0))


def save_judgement(conn, row):
    """1件の判定結果を保存（同 id は入れ替え）"""
    cols = ("id", "image", "mode", "judged_at", "gemini_json", "gemini_line",
            "gemini_conf", "gemini_is_tiffany", "gemini_model",
            "ai_json", "ai_line", "ai_conf",
            "ai_is_tiffany", "ai_model", "final_line", "final_tier", "title_line",
            "range_ok", "status", "error", "error_detail", "rule_version", "run_id")
    values = []
    for col in cols:
        value = row.get(col)
        # 呼出元が伏字を忘れても、永続層へ秘密を通さない。
        if col == "error_detail":
            value = redact_codex_text(value)
        values.append(value)
    conn.execute(
        "INSERT OR REPLACE INTO image_judgements (%s) VALUES (%s)"
        % (",".join(cols), ",".join("?" * len(cols))),
        tuple(values))
    conn.commit()


# ── 状態（予算・停止・カナリア） ──────────────────────────────────
def error_text(e):
    """DB の error 列・ログに入れる文字列（固定文言＋伏字済みの詳細）"""
    detail = getattr(e, "detail", None)
    base = str(e)
    return ("%s / %s" % (base, detail))[:DETAIL_LIMIT] if detail else base[:DETAIL_LIMIT]


def _is_timeout(e):
    """通信のタイムアウトか（URLError に包まれた場合も見る）"""
    if isinstance(e, (socket.timeout, TimeoutError)):
        return True
    return isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError))


class StateUnreadable(JudgeError):
    """状態ファイルが読めない・壊れている（＝安全側に倒して新規判定を止める）"""


class DeadlineExceeded(JudgeError):
    """この実行に与えられた時間を使い切った（publish を待たせないため打ち切る）"""


class Deadline(object):
    """1回の実行の締切。単調時計で測り、各通信の timeout を残り秒に丸める。

    これが無いと「残り30秒なのに見本画像60秒＋Claude 120秒」のように
    締切を大幅に超えて走ってしまう（publish が30分毎なので致命的）。
    """

    def __init__(self, seconds, monotonic=None):
        self._m = monotonic or time.monotonic
        self.seconds = float(seconds)
        self.end = self._m() + float(seconds)

    def left(self):
        return self.end - self._m()

    def check(self, what="処理"):
        if self.left() <= 0:
            raise DeadlineExceeded("%s の前に制限時間に達しました" % what)

    def timeout(self, cap, what="通信"):
        """cap と残り秒の小さい方（残りが無ければ DeadlineExceeded）"""
        return self.timeout_info(cap, what)[0]

    def timeout_info(self, cap, what="通信"):
        """(使う timeout, 締切で縮めたか)。縮めた場合のタイムアウトは時間切れ扱いにする"""
        self.check(what)
        t = max(1, min(int(cap), int(self.left())))
        return t, t < int(cap)

    def sleep(self, seconds, sleeper=None):
        """残り時間を超えて待たない"""
        self.check("待機")
        (sleeper or time.sleep)(max(0, min(float(seconds), self.left() - 1)))

    def child(self, seconds):
        """この締切を越えない子締切を作る（丸め誤差でも親の end を越えない）。"""
        child = object.__new__(Deadline)
        child._m = self._m
        start = child._m()
        child.end = min(self.end, start + max(0.0, float(seconds)))
        child.seconds = max(0.0, child.end - start)
        return child


def _read_json(path, default, strict=False):
    """状態ファイルを読む。

    ファイルが無い＝初期状態（default）。中身が壊れている・権限が無い場合は、
    strict=True なら StateUnreadable を上げる（予算やカナリアの記録が読めないまま
    判定を続けると、上限も一致率も効かなくなるため）。
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        if strict:
            raise StateUnreadable("%s が読めません: %s" % (os.path.basename(path),
                                                          type(e).__name__))
        return default


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def load_status(path=None, strict=False):
    st = _read_json(_path(path, STATUS_PATH), {}, strict=strict)
    if not isinstance(st, dict):
        if strict:
            raise StateUnreadable("judge_status.json の中身が壊れています")
        return {}
    return st


def release_enabled(path=None):
    """判定バッジを公開してよいか（出荷ゲート）。

    state/judge_release.json が {"enabled": true} のときだけ True。
    ファイルが無い・false・壊れている・辞書でない → すべて False（fail-closed）。
    出荷前検証（validate_judge.py）に通るまでは公開しないための門。
    """
    st = _read_json(_path(path, RELEASE_PATH), None)
    return isinstance(st, dict) and st.get("enabled") is True


def set_release(enabled, path=None, clock=None):
    """出荷ゲートを切り替える（原子的に書く）"""
    _write_json(_path(path, RELEASE_PATH),
                {"enabled": bool(enabled), "at": (clock or _now)().isoformat()})
    return bool(enabled)


def is_paused(path=None, clock=None):
    return _is_paused(load_status(path), clock)


def _is_paused(status, clock=None):
    """停止中か。paused_until を過ぎていれば止まっていない扱い（自動解除）"""
    if not status.get("paused"):
        return False
    until = status.get("paused_until")
    if not until:
        return True
    try:
        return (clock or _now)() < datetime.fromisoformat(until)
    except (TypeError, ValueError):
        return True


def next_midnight(clock=None):
    """翌日 JST 00:00（枠切れの自動解除に使う）"""
    now = (clock or _now)()
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def pause(reason, path=None, clock=None, until=None):
    """停止する。until を渡すとその時刻を過ぎたら自動で解除される（枠切れ用）。

    認証・権限のエラーは until を付けない＝人が直して --judge-resume するまで止める。
    既に期限付きで止まっているときは、期限なし（より強い理由）でのみ上書きし、
    前の理由を併記する（枠切れの自動解除を、弱い理由の停止で潰さないため）。
    """
    path = _path(path, STATUS_PATH)
    cur = load_status(path)
    if cur.get("paused") and cur.get("paused_until"):
        if until is not None:
            return cur                      # 期限付き同士は上書きしない
        reason = "%s（前の停止: %s）" % (str(reason)[:120],
                                        str(cur.get("reason") or "")[:60])
    st = {"paused": True, "reason": str(reason)[:200],
          "at": (clock or _now)().isoformat()}
    if until is not None:
        st["paused_until"] = until.isoformat()
    _write_json(path, st)
    return st


def resume(path=None, clock=None):
    _write_json(_path(path, STATUS_PATH), {"paused": False, "reason": "",
                       "at": (clock or _now)().isoformat()})
    return True


def warning_text(path=None, clock=None):
    """ダッシュボードの⚠バナーへ連結する文言（止まっていなければ空）"""
    st = load_status(path)
    if not _is_paused(st, clock):
        return ""
    reason = str(st.get("reason") or "").strip()
    return "画像判定を一時停止中（%s）。" % (reason or "要確認")


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_budget(b, path):
    """予算ファイルの形を検める（{} ・負数・文字列 count を通さない）"""
    name = os.path.basename(path)
    if not isinstance(b, dict):
        raise StateUnreadable("%s の中身が壊れています" % name)
    date, count = b.get("date"), b.get("count")
    if not isinstance(date, str) or not _DATE_RE.match(date):
        raise StateUnreadable("%s の date が不正です" % name)
    if _parse_day(date) is None:                # 2026-99-99 / 2026-2-01 を通さない
        raise StateUnreadable("%s の date が実在しない日付です" % name)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise StateUnreadable("%s の count が非負整数ではありません" % name)
    return b


def _budget(clock=None, path=None, strict=False):
    path = _path(path, BUDGET_PATH)
    today = _today(clock)
    if not os.path.exists(path):
        return {"date": today, "count": 0}          # 初回＝初期状態
    b = _read_json(path, {}, strict=strict)
    if strict:
        _check_budget(b, path)
    elif not isinstance(b, dict):
        b = {}
    if b.get("date") != today:
        return {"date": today, "count": 0}          # 日付が変わったら0から
    out = dict(b)
    try:
        out["count"] = int(b.get("count") or 0)
    except (TypeError, ValueError):
        if strict:
            raise StateUnreadable("%s の count が数値ではありません"
                                  % os.path.basename(path))
        out["count"] = 0
    return out


def _spend(n, clock=None, path=None):
    """予算を n 件分先に確保して保存する（API を叩く前に呼ぶ）。

    後から合計で計上すると、途中で例外が抜けたときに使った分が記録に残らず、
    1日の上限が効かなくなる。
    """
    path = _path(path, BUDGET_PATH)
    b = _budget(clock, path, strict=True)
    b["count"] = int(b.get("count") or 0) + int(n)
    _write_json(path, b)
    return b


def read_api_key(path=None):
    """secrets/gemini_api_key.txt を読む。

    未配置（ファイルが無い）＝ ""（判定は unavailable）。
    権限エラーや UTF-8 不正は StateUnreadable（**秘密値は例外文に入れない**）。
    """
    path = _path(path, SECRET_PATH)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError) as e:
        raise StateUnreadable("APIキーを読めません（%s）" % type(e).__name__)


def current_gemini_model(path=None, clock=None):
    """今日使う Gemini のモデル名。

    429 を食らった日は flash-lite に落とし、その状態を日付つきで覚える
    （同じ日に何度も flash を叩いて 429 を量産しないため）。日付が変われば flash に戻る。
    状態が壊れていても既定へ戻すだけ（ここで判定を止めない）。
    """
    st = _read_json(_path(path, GEMINI_MODEL_PATH), {})
    if isinstance(st, dict) and st.get("date") == _today(clock):
        model = st.get("model")
        if model in GEMINI_MODELS:
            return model
    return GEMINI_MODEL


_GEMINI_LAST = [None]       # 直近の Gemini 呼び出し時刻（単調時計）


def reset_gemini_pacing():
    """呼び出し間隔の記憶を消す（テスト用。本番では run をまたいで保つ）"""
    _GEMINI_LAST[0] = None


def _wait_within_deadline(seconds, deadline=None, sleeper=None, what="待機"):
    """seconds だけ待つ。締切内に待ち切れないなら待たずに時間切れにする。

    締切で待ちを短縮して送ると、空けるべき間隔を空けないまま叩くことになり
    429 を自分で誘発する。送らずに次の run へ回すのが正しい（timeboxed）。
    """
    seconds = max(0.0, float(seconds))
    if deadline is None:
        if seconds:
            (sleeper or time.sleep)(seconds)
        return
    if deadline.left() - 1 < seconds:
        raise DeadlineExceeded("%s（%.0f秒）が締切に収まりません" % (what, seconds))
    deadline.sleep(seconds, sleeper)


def _pace_gemini(deadline=None, sleeper=None, monotonic=None):
    """前回の Gemini 呼び出しから GEMINI_MIN_INTERVAL 秒は空ける。

    カナリア → auto と続けて回しても守る（プロセス内で共有）。待ちは締切の内側。
    """
    mono = monotonic or (deadline._m if deadline is not None else time.monotonic)
    last = _GEMINI_LAST[0]
    if last is not None:
        wait = GEMINI_MIN_INTERVAL - (mono() - last)
        if wait > 0:
            _wait_within_deadline(wait, deadline, sleeper, "Gemini の呼び出し間隔")
    _GEMINI_LAST[0] = mono()


def _rate_limit_hint(body_text):
    """429 の本文 → (待つ秒数 or None, 日次枠か)。

    Gemini は details[] に RetryInfo{retryDelay:"27s"} と
    QuotaFailure{violations:[{quotaId:"GenerateRequestsPerMinute..."}]} を返す。
    quotaId / message に PerDay・Daily・per day が出たときだけ日次とみなす。
    """
    text = str(body_text or "")
    low = text.lower()
    daily = any(m in low for m in DAILY_QUOTA_MARKERS)
    delay = None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None
    err = (payload or {}).get("error") if isinstance(payload, dict) else None
    for d in ((err or {}).get("details") or []) if isinstance(err, dict) else []:
        if not isinstance(d, dict) or "RetryInfo" not in str(d.get("@type") or ""):
            continue
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)s\s*$", str(d.get("retryDelay") or ""))
        if m:
            delay = min(float(m.group(1)), float(GEMINI_RATE_WAIT_MAX))
    return delay, daily


def set_gemini_model(model, path=None, clock=None):
    """当日のモデルを覚える（GEMINI_MODELS 以外は書かない）"""
    if model not in GEMINI_MODELS:
        return False
    _write_json(_path(path, GEMINI_MODEL_PATH), {"date": _today(clock), "model": model})
    return True


# ── 画像の取得 ───────────────────────────────────────────────────
def thumb_url(url, size=600):
    base = str(url or "").split("?")[0]
    if not base:
        raise JudgeError("画像URLが空です")
    return "%s?w=%d&h=%d" % (base, size, size)


def _set_socket_timeout(res, seconds):
    """1回の受信待ちを縛る（ソケットが取れないときは何もしない）。

    read() は内部で細切れの受信を待ち続けるため、これが無いと締切チェックに
    戻ってこない。取れた場合だけ「残り秒と10秒の小さい方」を設定する。
    """
    def attr(obj, name):
        # HTTPError.__getattr__ は tempfile へ委譲していて KeyError を投げることが
        # ある。getattr の default では拾えないので広く握りつぶす
        try:
            return getattr(obj, name, None)
        except Exception:  # noqa: BLE001
            return None

    # HTTPError は応答そのものではなく fp に本体を持つ。素の応答・HTTPError の
    # どちらでも実ソケットまで辿る（取れなければ従来どおり諦める）
    def find_sock(obj, depth=0):
        """res / res.fp / res.fp.raw / HTTPError.fp.fp.raw のどこにあっても拾う"""
        if obj is None or depth > 3:
            return None
        got = attr(obj, "_sock")
        if got is not None:
            return got
        for name in ("raw", "fp"):
            got = find_sock(attr(obj, name), depth + 1)
            if got is not None:
                return got
        return None

    sock = find_sock(res)
    if sock is None:
        return False
    try:
        sock.settimeout(max(1.0, float(seconds)))
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _read_limited(res, limit, deadline=None, chunk=READ_CHUNK, what="本文の受信"):
    """本文をチャンクで読む。

    HTTP の timeout は「無応答」しか見ないので、少しずつ届き続ける相手には効かない。
    1回の recv で返る read1 を使い、チャンクごとに締切とサイズ上限を確認する。
    """
    reader = getattr(res, "read1", None) or res.read
    parts, total = [], 0
    while True:
        if deadline is not None:
            deadline.check(what)
            _set_socket_timeout(res, min(SOCKET_CHUNK_TIMEOUT, max(1, deadline.left())))
        part = reader(chunk)
        if not part:
            break
        parts.append(part)
        total += len(part)
        if total > limit:
            break
    return b"".join(parts)


def _get(url, opener=None, timeout=IMAGE_TIMEOUT, deadline=None):
    clipped = False
    if deadline is not None:
        timeout, clipped = deadline.timeout_info(timeout, "画像の取得")
    req = urllib.request.Request(url, headers={"User-Agent": IMAGE_UA})
    opener = opener or (lambda r, timeout: urllib.request.urlopen(r, timeout=timeout))
    try:
        with opener(req, timeout=timeout) as res:
            ctype = str((getattr(res, "headers", {}) or {}).get("Content-Type") or "")
            data = _read_limited(res, MAX_IMAGE_BYTES, deadline, what="画像の受信")
    except JudgeError:
        raise
    except Exception as e:  # noqa: BLE001 通信失敗はその件だけ error
        if clipped and _is_timeout(e):
            # 締切で縮めた timeout で切れた＝相手の問題ではなく時間切れ
            raise DeadlineExceeded("画像の取得が締切に達しました")
        raise JudgeError("画像を取得できません: %s" % type(e).__name__)
    if ctype and not ctype.lower().startswith("image/"):
        raise JudgeError("画像ではありません")
    if len(data) > MAX_IMAGE_BYTES:
        raise JudgeError("画像が大きすぎます")
    return data


def _is_jpeg(data):
    return data[:3] == b"\xff\xd8\xff"


def _is_png(data):
    return data[:8] == b"\x89PNG\r\n\x1a\n"


def _is_webp(data):
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def image_kind(data):
    """判定に使える画像なら拡張子を返す（違えば None）"""
    if _is_jpeg(data):
        return ".jpg"
    if _is_png(data):
        return ".png"
    if _is_webp(data):
        return ".webp"
    return None


def fetch_image(url, opener=None, timeout=IMAGE_TIMEOUT, size=600, deadline=None):
    """出品画像を取得（JPEG/PNG/WebP・5MB 上限）→ (bytes, 拡張子)"""
    data = _get(thumb_url(url, size), opener=opener, timeout=timeout, deadline=deadline)
    kind = image_kind(data)
    if not kind:
        raise JudgeError("対応していない画像形式です")
    return data, kind


def ensure_ref_image(entry, opener=None, ref_dir=None, timeout=IMAGE_TIMEOUT,
                     sleeper=None, web_ref_dir=None, state_path=None, clock=None,
                     deadline=None):
    """見本画像のパスを返す（取れなければ None＝その候補は見本なしで扱う）。

    1. web/img/soba/<id>.jpg（本人からもらった原本を自前ホスト）があればそれ
    2. cache/soba_ref/<id>.jpg（過去に取得したもの）
    3. どちらも無ければ gyazo から取得。ただし**同じ日に失敗が続いたら打ち止め**
       （state/ref_fetch.json に記録。503 が続く間に毎回叩かない）
    """
    ref_dir = _path(ref_dir, REF_DIR)
    web_dir = _path(web_ref_dir, WEB_REF_DIR)
    for base in (web_dir, ref_dir):
        for ext in (".jpg", ".png"):
            hosted = os.path.join(base, entry["id"] + ext)
            if os.path.exists(hosted) and os.path.getsize(hosted) > 0:
                return hosted

    state_path = _path(state_path, REF_STATE_PATH)
    today = _today(clock)
    st = _read_json(state_path, {})
    if not isinstance(st, dict) or st.get("date") != today:
        st = {"date": today, "fails": 0, "tried": []}
    if int(st.get("fails") or 0) >= REF_FAIL_STREAK:
        return None                                  # 今日はもう無駄打ちしない
    if entry["id"] in (st.get("tried") or []):
        return None                                  # 同じ日に同じ id を何度も試さない
    st.setdefault("tried", []).append(entry["id"])

    data = None
    try:
        data = _get(str(entry.get("img") or ""), opener=opener, timeout=timeout,
                    deadline=deadline)
    except DeadlineExceeded:
        raise                                   # 締切は握りつぶさない
    except JudgeError:
        data = None
    if data is None or not image_kind(data):
        st["fails"] = int(st.get("fails") or 0) + 1
        _write_json(state_path, st)
        return None
    _write_json(state_path, st)
    os.makedirs(ref_dir, exist_ok=True)
    path = os.path.join(ref_dir, "%s.jpg" % entry["id"])
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    if deadline is not None:        # 取得元に連打しない（ただし締切は超えない）
        deadline.sleep(2, sleeper)
    else:
        (sleeper or time.sleep)(2)
    return path


# ── Gemini（第2票・無料枠） ──────────────────────────────────────
AI_CATEGORIES = ("necklace", "ring", "earring", "bracelet", "other")
_MIME_BY_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".webp": "image/webp"}


def mime_of(ext):
    return _MIME_BY_EXT.get(str(ext or "").lower(), "image/jpeg")


def _inline(data, ext):
    return {"inline_data": {"mime_type": mime_of(ext),
                            "data": base64.b64encode(data).decode("ascii")}}


def _read_file(path):
    with open(path, "rb") as f:
        return f.read(MAX_IMAGE_BYTES + 1)


def _error_body(e, limit=MAX_ERROR_BODY, deadline=None):
    """HTTPError の本文（外部の文面なので、使う側で必ず redact する）。

    本体の応答と同じく分割受信する。エラー本文で締切を食い潰さないため、
    読めない・時間が無いときは静かに諦める（HTTP コードだけで分類は続けられる）。
    """
    try:
        raw = _read_limited(e, limit, deadline, what="エラー本文の受信")
    except Exception:  # noqa: BLE001 本文が無い・締切・切断のどれでも分類は続ける
        return str(getattr(e, "reason", "") or "")
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")[:limit]
    return str(raw or "")[:limit]


def _safe_code(value):
    """外部が返した code を int として読む（型が違えば 0＝分類しない）"""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _validate_classification(data, candidates, api_key=None):
    """モデルが返した判定を Python 側で再検証する（型・enum・範囲）。違反は不採用。

    Claude の --json-schema も Gemini の response_schema も enum と required は
    効くが minimum/maximum は効かない。だから confidence の範囲はここで必ず見る。
    """
    if not isinstance(data, dict):
        raise JudgeError("判定結果が辞書ではありません")
    allowed = {c["id"] for c in candidates} | {"none"}
    line = data.get("line")
    conf = data.get("confidence")
    if not isinstance(data.get("is_tiffany"), bool):
        raise JudgeError("is_tiffany が真偽値ではありません")
    if not isinstance(line, str) or line not in allowed:
        raise JudgeError("line が候補外です")
    if isinstance(conf, bool) or not isinstance(conf, int) or not (0 <= conf <= 100):
        raise JudgeError("confidence が 0〜100 の整数ではありません")
    if data.get("category") not in AI_CATEGORIES:
        raise JudgeError("category が候補外です")
    # alternates は欠けていても不採用にしない（第2段の絞り込みに使うだけ）。
    # 候補外・重複・本命と同じものは落とし、MAX_ALTERNATES で頭打ちにする。
    raw_alts = data.get("alternates")
    alternates = []
    for a in (raw_alts if isinstance(raw_alts, list) else []):
        if len(alternates) >= MAX_ALTERNATES:
            break
        if (isinstance(a, str) and a in allowed and a not in ("none", line)
                and a not in alternates):
            alternates.append(a)
    # reason はモデルが自由に書く文字列。DB・JSON・例外に入る前に必ず伏字＋切り詰め
    return {"is_tiffany": data["is_tiffany"], "line": line, "confidence": conf,
            "alternates": alternates, "category": data["category"],
            "reason": redact(data.get("reason"), api_key)}


def build_gemini_schema(candidates):
    """response_schema（OpenAPI サブセット・型名は大文字。2026-10-20 実機で 200 を確認）"""
    keys = ["is_tiffany", "line", "confidence", "alternates", "category", "reason"]
    ids = [c["id"] for c in candidates]
    return {
        "type": "OBJECT",
        "properties": {
            "is_tiffany": {"type": "BOOLEAN"},
            "line": {"type": "STRING", "enum": ids + ["none"]},
            "confidence": {"type": "INTEGER"},
            "alternates": {"type": "ARRAY",
                           "items": {"type": "STRING", "enum": ids}},
            "category": {"type": "STRING", "enum": list(AI_CATEGORIES)},
            "reason": {"type": "STRING"},
        },
        "required": keys,
        "propertyOrdering": keys,
    }


def build_gemini_prompt(candidates, refs, stage=1):
    """Gemini 用のプロンプト。stage=1 は候補一覧だけ、stage=2 は見本画像つき。"""
    if stage == 2:
        lines = [
            "この写真の商品が、ティファニー（Tiffany & Co.）のどのラインかを判定してください。",
            "",
            "1枚目が判定したい出品の写真です。そのあとに候補の見本画像が続きます。",
            "",
            "候補:",
        ]
        for c in candidates:
            lines.append("- %s / %s / %s / 見本画像: %s"
                         % (c["id"], c["jp"], c["cat"],
                            "あり" if (refs or {}).get(c["id"]) else "なし"))
    else:
        lines = [
            "この写真の商品が、ティファニー（Tiffany & Co.）のどのラインかを判定してください。",
            "",
            "画像は判定したい出品の写真1枚だけです。見本画像はありません。",
            "下の候補一覧（ティファニーの全ライン）から、形が一致するものを1つ選んでください。",
            "",
            "候補（id / 日本語名 / 英語名 / カテゴリ）:",
        ]
        for c in candidates:
            lines.append("- %s / %s / %s / %s"
                         % (c["id"], c["jp"], c["en"], c["cat"]))
    lines += [
        "",
        "判定の注意:",
        "- 形（モチーフ）だけで決める。明るさ・背景・付属品・写り方は無視する。",
        "- サイズや線の太さの違いは写真では分からないので、候補に挙がっている代表を選ぶ。",
        "- 刻印が読めなくても、形が一致していれば選んでよい。",
        "- どれでもない・ティファニーでない・判断できないときは line を \"none\" にする。",
        "- 迷ったら \"none\"。間違った特定は実害が大きいので、確信が持てないときは選ばない。",
        "- confidence は形の一致にどれだけ確信があるかを 0〜100 の整数で。",
        "- alternates には line の次に可能性が高い候補の id を最大%d個。無ければ空配列。"
        % MAX_ALTERNATES,
        "- reason は日本語60字以内で、どの形を見てそう判断したかを書く。",
        "- 指定した JSON だけを返す。",
    ]
    return "\n".join(lines)


def build_gemini_body(image_bytes, candidates, refs=None, image_ext=".jpg", reader=None,
                      stage=1):
    """generateContent のリクエスト本文（出品画像 → 見本画像 → 指示テキスト）。

    見本が読めない候補は画像を付けずに進む（票自体は投げる）。プロンプトの
    「見本画像: あり/なし」は実際に載せられたものだけを「あり」と書く。
    """
    read = reader or _read_file
    parts = [{"text": "判定したい出品の写真:"}, _inline(image_bytes, image_ext)]
    used, total = {}, 0
    for c in candidates:
        for path in _ref_paths(refs, c["id"])[:MAX_REFS_PER_FAMILY]:
            if total >= MAX_STAGE2_REFS:
                break
            try:
                data = read(path)
            except OSError:
                continue
            kind = image_kind(data)
            if not kind:
                continue
            parts.append({"text": "見本 %s（%s）:" % (c["id"], c["jp"])})
            parts.append(_inline(data, kind))
            used.setdefault(c["id"], []).append(path)
            total += 1
    parts.append({"text": build_gemini_prompt(candidates, used, stage)})
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0,
                                 "response_mime_type": "application/json",
                                 "response_schema": build_gemini_schema(candidates)}}
    return body, used          # used = 実際に載せられた見本（id → パス）


def parse_gemini_output(payload, candidates, api_key=None):
    """generateContent の応答 → 検証済みの判定 dict（外部文面は伏字にして detail へ）"""
    if not isinstance(payload, dict):
        raise JudgeError("Gemini の応答が JSON ではありません")
    err = payload.get("error")
    if isinstance(err, dict):
        code = _safe_code(err.get("code"))      # 文字列・dict の code は無視する
        detail = redact(err.get("message"), api_key)
        if code in AUTH_PAUSE_CODES:
            raise GeminiAuthError("Gemini API 認証エラー（code %d）" % code, detail)
        if code == RATE_LIMIT_CODE:
            _delay, daily = _rate_limit_hint(json.dumps(payload, ensure_ascii=False))
            if daily:
                raise GeminiExhausted("Gemini API の日次無料枠切れ（code 429）", detail)
            raise GeminiRateLimited("Gemini API の毎分制限（code 429）", detail)
        raise JudgeError("Gemini API エラー（code %d）" % code, detail)
    cands = payload.get("candidates")
    if not isinstance(cands, list) or not cands:
        feedback = payload.get("promptFeedback")
        blocked = feedback.get("blockReason") if isinstance(feedback, dict) else None
        raise JudgeError("Gemini が応答を返しませんでした",
                         redact(blocked, api_key) if blocked else None)
    first = cands[0] if isinstance(cands[0], dict) else {}
    finish = first.get("finishReason")
    if finish and finish != "STOP":
        # SAFETY / MAX_TOKENS 等。切れた JSON を無理に読まない
        raise JudgeError("Gemini が判定を中断しました（%s）" % str(finish)[:30])
    content = first.get("content")
    parts = (content.get("parts") if isinstance(content, dict) else None) or []
    text = "".join(p.get("text") or "" for p in parts
                   if isinstance(p, dict) and not p.get("thought"))
    if not text.strip():
        raise JudgeError("Gemini の応答に本文がありません")
    try:
        data = json.loads(text)
    except ValueError:
        raise JudgeError("Gemini の出力が JSON ではありません")
    return _validate_classification(data, candidates, api_key)


def gemini_classify(image_bytes, candidates, refs=None, api_key=None, opener=None,
                    model=None, timeout=GEMINI_TIMEOUT, sleeper=None, deadline=None,
                    image_ext=".jpg", clock=None, model_state_path=None, reader=None,
                    stage=1):
    """出品画像と見本画像を Gemini に見せ、閉集合から1つ選ばせる（第2票）。

    タイトルは渡さない（Claude と独立した票にするため）。APIキーはヘッダのみ。
    429 は「その日の残りを flash-lite に落として1回だけ再試行」。それでも 429 なら枠切れ。
    """
    if not api_key:
        raise JudgeError("APIキーがありません")
    if not candidates:
        raise JudgeError("候補がありません")
    used = model or current_gemini_model(model_state_path, clock)
    payload_body, attached = build_gemini_body(image_bytes, candidates, refs,
                                               image_ext, reader=reader, stage=stage)
    body = json.dumps(payload_body).encode("utf-8")
    opener = opener or (lambda r, timeout: urllib.request.urlopen(r, timeout=timeout))
    clipped = [False]

    def call(name):
        if deadline is not None:
            t, clipped[0] = deadline.timeout_info(timeout, "Gemini 呼び出し")
        else:
            t, clipped[0] = timeout, False
        req = urllib.request.Request(GEMINI_URL_TEMPLATE % name, data=body, headers={
            "Content-Type": "application/json", "x-goog-api-key": api_key})
        with opener(req, timeout=t) as res:
            raw = _read_limited(res, MAX_GEMINI_BYTES, deadline,
                                what="Gemini 応答の受信")
        if len(raw) > MAX_GEMINI_BYTES:
            raise JudgeError("Gemini の応答が大きすぎます")
        return json.loads(raw.decode("utf-8"))

    # 再試行の枠は3種類あり、互いに食い合わせない（2026-10-21 実機で踏んだ）。
    #   server_retried : 5xx（混雑）での同一モデル再試行（1回だけ）
    #   rate_retried   : 429 で待ってからの同一モデル再試行（1回だけ）
    #   switched       : 429 で軽いモデルへ逃げたか（1回だけ）
    # 共通の attempt 番号で数えると「503 → 再試行 → 429」で切替枠を失う。
    payload, switched, server_retried, rate_retried = None, False, False, False
    rate_bodies = []            # 429 を受けたときの本文（空ばかりなら日次とみなす）

    def stop(exc):
        """打ち止めの例外に、どのモデルまで行ったかを載せて投げる"""
        exc.model, exc.switched = used, switched
        raise exc

    for _attempt in range(GEMINI_MAX_ATTEMPTS):
        try:
            _pace_gemini(deadline, sleeper)     # 5 RPM 相当の間隔を必ず空ける
            payload = call(used)
            break
        except urllib.error.HTTPError as e:
            code = int(getattr(e, "code", 0) or 0)
            # 変数名に注意: body はリクエスト本文（bytes）。ここで上書きすると
            # 再試行で文字列を POST して TypeError になる（2026-10-21 実機で踏んだ）
            err_body = _error_body(e, deadline=deadline)
            detail = redact(err_body, api_key)
            if code in AUTH_PAUSE_CODES:
                stop(GeminiAuthError("Gemini API 認証エラー（HTTP %d）" % code, detail))
            backoff = 2
            if code == RATE_LIMIT_CODE:
                rate_bodies.append(err_body)
                delay, daily = _rate_limit_hint(err_body)
                blind = len(rate_bodies) >= GEMINI_BLIND_429_LIMIT and all(
                    not str(b or "").strip() for b in rate_bodies)
                if not rate_retried:
                    # まず「毎分制限」を疑う。RetryInfo があればその秒数だけ待つ
                    rate_retried = True
                    backoff = delay if delay is not None else GEMINI_RATE_WAIT
                elif not switched and used != GEMINI_FALLBACK_MODEL:
                    set_gemini_model(GEMINI_FALLBACK_MODEL, model_state_path, clock)
                    used, switched = GEMINI_FALLBACK_MODEL, True
                elif daily:
                    stop(GeminiExhausted(
                        "Gemini API の日次無料枠切れ（HTTP 429）", detail))
                elif blind:
                    # 本文が毎回空で毎分か日次か分からない。安全側＝当日停止に倒す
                    stop(GeminiExhausted(
                        "Gemini API の 429 が%d回連続（本文なし・当日停止）"
                        % len(rate_bodies), detail))
                else:
                    # 毎分制限。当日は止めず、この run を終えて次回（30分後）に回す
                    stop(GeminiRateLimited(
                        "Gemini API の毎分制限（HTTP 429）", detail))
            elif code >= 500 and not server_retried:
                server_retried = True       # 同じモデルでもう一度だけ
            else:
                stop(JudgeError("Gemini API エラー（HTTP %d）" % code, detail))
            try:
                _wait_within_deadline(backoff, deadline, sleeper, "Gemini の再試行待ち")
            except DeadlineExceeded as te:
                stop(te)                # 切替済みならその事実ごと上へ返す
        except DeadlineExceeded as e:
            stop(e)                     # どのモデルまで行ったかを載せて投げ直す
        except JudgeError:
            raise
        except Exception as e:  # noqa: BLE001
            if clipped[0] and _is_timeout(e):
                stop(DeadlineExceeded("Gemini 呼び出しが締切に達しました"))
            raise JudgeError("Gemini API 呼び出し失敗: %s" % type(e).__name__)
    if payload is None:
        raise JudgeError("Gemini API が応答しません")

    result = parse_gemini_output(payload, candidates, api_key)
    result["model"] = used
    result["switched"] = switched
    result["stage"] = stage
    # 要求した枚数ではなく、実際に本文へ載せられた枚数（読めなかった見本は数えない）
    result["refs"] = sum(len(v) for v in attached.values())
    result["candidates"] = len(candidates)
    return result


# ── Claude / Codex（主票） ─────────────────────────────────────
def find_claude_bin():
    """claude の実パス（launchd の PATH には無いことがある）"""
    found = shutil.which("claude")
    if found:
        return found
    for path in (os.path.expanduser("~/.local/bin/claude"),
                 "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""


def find_codex_bin():
    """codex の実パス。認証は既存の ChatGPT ログインだけを使う。"""
    found = shutil.which("codex")
    return found or ""


def split_ai_model(model):
    """CLI指定を (engine, 実モデル名) に分ける。既存値はすべてClaude扱い。"""
    value = str(model or DEFAULT_MODEL)
    if value.startswith(CODEX_MODEL_PREFIX):
        name = value[len(CODEX_MODEL_PREFIX):].strip()
        if not name:
            raise JudgeError("Codex のモデル名がありません")
        return "codex", name
    return "claude", value


def ai_model_name(model):
    """DBには経路を含む指定値を保存し、Claude行とCodex行を区別できるようにする。"""
    return str(model or DEFAULT_MODEL)


def prepare_jail(jail_root=None):
    """使い捨てのジェイル（ランダム名・0700・空）を作って返す"""
    parent = os.path.abspath(_path(jail_root, JAIL_ROOT))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    info = os.lstat(parent)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise JudgeError("ジェイルの置き場が不正です")
    if info.st_uid != os.getuid():
        raise JudgeError("ジェイルの置き場の持ち主が違います")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(parent, 0o700)
    for _ in range(8):
        path = os.path.join(parent, JAIL_PREFIX + _secrets.token_hex(8))
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            continue
        except OSError as e:
            raise JudgeError("ジェイルを作れません: %s" % e)
        return path
    raise JudgeError("ジェイルを作れません（名前が衝突）")


def clear_jail(path):
    """使い終わったジェイルを丸ごと消す（消せなければ例外）"""
    p = os.path.abspath(str(path or ""))
    if not os.path.basename(p).startswith(JAIL_PREFIX) or p.count("/") < 2:
        raise JudgeError("ここは消してよいジェイルではありません")
    try:
        if os.path.islink(p):
            os.unlink(p)
        else:
            shutil.rmtree(p)
    except FileNotFoundError:
        return
    except OSError as e:
        raise JudgeError("ジェイルを消せません: %s" % e)
    if os.path.exists(p):
        raise JudgeError("ジェイルが消えていません")


def build_candidates(google, entries=None, max_candidates=MAX_CANDIDATES):
    """Claude に見せる閉集合を作る。

    Google に意見があれば その family の全エントリ＋同カテゴリの上位で埋める。
    無意見なら カテゴリ別の代表を並べる（＋ enum には常に "none" を入れる）。
    """
    entries = entries if entries is not None else soba.load_soba()
    google = google or {}
    picked, seen = [], set()

    def take(e):
        if e["id"] not in seen:
            seen.add(e["id"])
            picked.append(e)

    ranked = sorted((google.get("scores") or {}).items(), key=lambda kv: (-kv[1], kv[0]))
    fams = [f for f, _ in ranked[:2]]
    if fams:
        for e in entries:                       # Google 候補 family は全エントリ入れる
            if e["family"] in fams:
                take(e)
        cats = {e["cat"] for e in picked}
        seen_fams = set(fams)
        for e in entries:                       # 同カテゴリの他 family で埋める（1族1枠）
            if len(picked) >= max_candidates:
                break
            if e["cat"] in cats and e["family"] not in seen_fams:
                seen_fams.add(e["family"])
                take(e)
    else:
        per, seen_fams = {}, set()              # 無意見ならカテゴリ別の代表
        for e in entries:
            if e["family"] in seen_fams or per.get(e["cat"], 0) >= PER_CATEGORY_WHEN_BLIND:
                continue
            seen_fams.add(e["family"])
            per[e["cat"]] = per.get(e["cat"], 0) + 1
            take(e)
    return picked[:max_candidates]


def family_candidates(entries=None):
    """全 family の代表エントリ（1 family 1件・soba.json の並び順）。

    family 名と同じ id のエントリがあればそれを代表にする（enum の値＝family id に
    なるので、返ってきた line をそのまま family として扱える）。
    """
    entries = entries if entries is not None else soba.load_soba()
    reps, order = {}, []
    for e in entries:
        fam = e["family"]
        if fam not in reps:
            reps[fam] = e
            order.append(fam)
        if e["id"] == fam:
            reps[fam] = e
    return [reps[f] for f in order]


def narrow_candidates(results, entries=None, max_n=MAX_STAGE2_CANDIDATES):
    """第1段の両票（line＋alternates）の和集合 → 第2段の閉集合（最大 max_n）。

    本命（両票の line）を先に入れ、次点は**同カテゴリを優先**して埋める。
    見本画像はこの集合にだけ付けるので、max_n がそのまま添付枚数の上限になる。
    """
    entries = entries if entries is not None else soba.load_soba()
    reps = {e["family"]: e for e in family_candidates(entries)}
    picked, seen = [], set()

    def add(line):
        fam = family_of_line(line, entries)
        if fam and fam in reps and fam not in seen and len(picked) < max_n:
            seen.add(fam)
            picked.append(reps[fam])

    for r in results:                       # まず両票の本命
        if r:
            add(r.get("line"))
    primary_cat = picked[0]["cat"] if picked else None
    alts = []
    for r in results:
        for a in ((r or {}).get("alternates") or []):
            if a not in alts:
                alts.append(a)
    same = [a for a in alts
            if (reps.get(family_of_line(a, entries)) or {}).get("cat") == primary_cat]
    for a in same + [a for a in alts if a not in same]:
        add(a)
    return picked


def build_schema(candidates):
    ids = [c["id"] for c in candidates]
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["is_tiffany", "line", "confidence", "alternates", "category",
                     "reason"],
        "properties": {
            "is_tiffany": {"type": "boolean"},
            "line": {"type": "string", "enum": ids + ["none"]},
            "confidence": {"type": "integer"},
            # 次点。第2段で見本画像を見せる相手を決めるのに使う
            "alternates": {"type": "array", "maxItems": MAX_ALTERNATES,
                           "items": {"type": "string", "enum": ids}},
            "category": {"type": "string", "enum": list(AI_CATEGORIES)},
            "reason": {"type": "string"},
        },
    }


def build_prompt(candidates, refs, item_name="item.jpg", stage=1):
    """Claude 用のプロンプト。stage=1 は候補一覧だけ、stage=2 は見本画像つき。"""
    if stage == 2:
        lines = [
            "この写真の商品が、ティファニー（Tiffany & Co.）のどのラインかを判定してください。",
            "",
            "手順:",
            "1. Read ツールで %s（判定したい商品の写真）を開く。" % item_name,
            "2. 下の候補それぞれの見本画像（ref_<id>.jpg）を Read で開いて形を見比べる。",
            "3. 形が一致する候補の id を1つ選ぶ。どれでもない・ティファニーでない・"
            "判断できないときは \"none\"。",
            "",
            "候補:",
        ]
        for c in candidates:
            got = _ref_paths(refs, c["id"])
            lines.append("- %s / %s / %s / 見本: %s"
                         % (c["id"], c["jp"], c["cat"],
                            "、".join(os.path.basename(p) for p in got) if got
                            else "なし（見本画像は使えません）"))
    else:
        lines = [
            "この写真の商品が、ティファニー（Tiffany & Co.）のどのラインかを判定してください。",
            "",
            "手順:",
            "1. Read ツールで %s（判定したい商品の写真）を開く。" % item_name,
            "2. 下の候補一覧（ティファニーの全ライン）から、形が一致するものを1つ選ぶ。",
            "   どれでもない・ティファニーでない・判断できないときは \"none\"。",
            "",
            "※この段では見本画像はありません。候補名と形の知識で選んでください。",
            "",
            "候補（id / 日本語名 / 英語名 / カテゴリ）:",
        ]
        for c in candidates:
            lines.append("- %s / %s / %s / %s"
                         % (c["id"], c["jp"], c["en"], c["cat"]))
    lines += [
        "",
        "判定の注意:",
        "- 形（モチーフ）だけで決める。明るさ・背景・付属品・写り方は無視する。",
        "- サイズや線の太さの違いは写真では分からないので、候補に挙がっている代表を選ぶ。",
        "- 刻印が読めなくても、形が一致していれば選んでよい。",
        "- 迷ったら \"none\"。間違った特定は実害が大きいので、確信が持てないときは選ばない。",
        "- confidence は形の一致にどれだけ確信があるかを 0〜100 の整数で。",
        "- alternates には line の次に可能性が高い候補の id を最大%d個。無ければ空配列。"
        % MAX_ALTERNATES,
        "- reason は日本語60字以内で、どの形を見てそう判断したかを書く。",
    ]
    return "\n".join(lines)


def build_codex_prompt(candidates, refs, stage=1):
    """Codexの画像添付用。商品名・正解ラベル・秘密値は入力に含めない。"""
    lines = [
        "最初の添付画像が判定対象です。画像だけを見て、ティファニーのどのラインかを判定してください。",
        "商品タイトルや正解ラベルは与えていません。外部検索やツールは使わないでください。",
        "形だけで判断し、背景・付属品・明るさは無視してください。迷ったら none。",
        "",
    ]
    if stage == 2:
        lines += ["2枚目以降は候補の見本画像です。添付順は次のとおりです。"]
        n = 2
        for c in candidates:
            got = _ref_paths(refs, c["id"])
            for _path2 in got:
                lines.append("- 添付%d: %s / %s / %s" %
                             (n, c["id"], c["jp"], c["cat"]))
                n += 1
        if n == 2:
            lines.append("- 見本画像なし")
        lines += ["", "候補:"]
        for c in candidates:
            lines.append("- %s / %s / %s" % (c["id"], c["jp"], c["cat"]))
    else:
        lines += ["候補（id / 日本語名 / 英語名 / カテゴリ）:"]
        for c in candidates:
            lines.append("- %s / %s / %s / %s" %
                         (c["id"], c["jp"], c["en"], c["cat"]))
    lines += [
        "",
        "候補から1つ選び、どれでもない・ティファニーでない・判断できない場合は line を none にする。",
        "confidence は0から100の整数。reason は日本語60字以内。",
        "alternates は次点候補を最大%d個。" % MAX_ALTERNATES,
    ]
    return "\n".join(lines)


def build_command(claude_bin, prompt, jail_dir, schema, model=DEFAULT_MODEL,
                  max_budget_usd="0.5"):
    """claude をヘッドレスで呼ぶ argv。プロンプトは必ず最後（可変長引数に吸われるため）。"""
    return [
        str(claude_bin),
        "--model", str(model),
        "--setting-sources", "",          # ユーザー/プロジェクト設定の allow 継承を断つ
        "--strict-mcp-config",
        "--tools", "Read",
        "--allowedTools", "Read(%s/**)" % os.path.abspath(jail_dir).rstrip("/"),
        "--output-format", "json",
        "--json-schema", json.dumps(schema, ensure_ascii=False),
        "--max-budget-usd", str(max_budget_usd),
        "-p", str(prompt),
    ]


def build_codex_command(codex_bin, jail_dir, schema_path, result_path, model,
                        image_paths):
    """MCP等は継承せず、安全ルールは維持してChatGPT認証で画像分類だけを行う。"""
    argv = [
        str(codex_bin), "exec",
        "--ignore-user-config", "--strict-config", "--ephemeral", "--json",
        "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(jail_dir),
        "-m", str(model),
        "-c", 'model_reasoning_effort="%s"' % CODEX_EFFORT,
        "-c", 'approval_policy="never"',
        # CLI 0.163.0ではfeatures.web_search_requestはdeprecated。
        # 現行のtop-level設定で検索を明示的に閉じる。
        "-c", 'web_search="%s"' % CODEX_WEB_SEARCH,
        "--output-schema", str(schema_path),
        "-o", str(result_path),
    ]
    for feature in CODEX_DISABLED_FEATURES:
        argv += ["--disable", feature]
    for path in image_paths:
        argv += ["-i", str(path)]
    argv.append("-")
    return argv


ENV_PASSTHROUGH = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "TZ", "TMPDIR")


def build_env(base_env=None):
    src = os.environ if base_env is None else base_env
    env = {k: src[k] for k in ENV_PASSTHROUGH if src.get(k)}
    env.setdefault("TZ", "Asia/Tokyo")
    return env


def default_runner(argv, cwd, timeout, env):
    try:
        proc = subprocess.run(argv, cwd=cwd, timeout=timeout, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise JudgeTimeout("claude が %d 秒で返しませんでした" % timeout)
    except OSError as e:
        raise JudgeError("claude を起動できません: %s" % e)
    return (proc.returncode, proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


def _codex_group_exists(pgid):
    """自分で作ったprocess groupがまだ残っているか（signal 0は停止しない）。"""
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                    # 存在はするので「消滅確認」にはしない


def _wait_codex_group_gone(pgid, seconds):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while _codex_group_exists(pgid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _codex_group_exists(pgid)


def _timeout_output(exc, name):
    value = getattr(exc, name, None)
    if name == "stdout" and value is None:
        value = getattr(exc, "output", None)
    return value


def _cleanup_codex_group(proc, pgid, stdout=None, stderr=None,
                         term_seconds=1.0, kill_seconds=3.0):
    """この呼び出し専用PGIDだけをTERM→KILLし、leader reapとPGID消滅を確認。"""
    cleanup = {
        "pid": proc.pid, "pgid": pgid, "owned_group": bool(pgid == proc.pid),
        "term_sent": False, "kill_sent": False,
        "group_alive_after_term": None, "group_gone": False,
        "leader_reaped": False, "confirmed": False,
    }

    def capture(out, err):
        # communicate/TimeoutExpired の値はそれまでの累積。新しい値があれば置き換える。
        return (out if out is not None else stdout,
                err if err is not None else stderr)

    if cleanup["owned_group"]:
        try:
            os.killpg(pgid, signal.SIGTERM)
            cleanup["term_sent"] = True
        except ProcessLookupError:
            pass
        except OSError as e:
            cleanup["term_error"] = type(e).__name__
    else:
        cleanup["ownership_error"] = "spawned process is not process-group leader"
        try:
            proc.terminate()            # 想定外のgroupへsignalは送らない
            cleanup["leader_term_sent"] = True
        except OSError as e:
            cleanup["leader_term_error"] = type(e).__name__

    try:
        out2, err2 = proc.communicate(timeout=term_seconds)
        stdout, stderr = capture(out2, err2)
    except subprocess.TimeoutExpired as e:
        stdout, stderr = capture(_timeout_output(e, "stdout"),
                                 _timeout_output(e, "stderr"))

    cleanup["group_alive_after_term"] = (
        _codex_group_exists(pgid) if cleanup["owned_group"] else None)
    if cleanup["owned_group"] and cleanup["group_alive_after_term"]:
        try:
            os.killpg(pgid, signal.SIGKILL)
            cleanup["kill_sent"] = True
        except ProcessLookupError:
            pass
        except OSError as e:
            cleanup["kill_error"] = type(e).__name__
    elif not cleanup["owned_group"] and proc.poll() is None:
        try:
            proc.kill()
            cleanup["leader_kill_sent"] = True
        except OSError as e:
            cleanup["leader_kill_error"] = type(e).__name__

    try:
        out2, err2 = proc.communicate(timeout=kill_seconds)
        stdout, stderr = capture(out2, err2)
    except subprocess.TimeoutExpired as e:
        stdout, stderr = capture(_timeout_output(e, "stdout"),
                                 _timeout_output(e, "stderr"))
        cleanup["leader_wait_timeout"] = True
    cleanup["leader_reaped"] = proc.poll() is not None
    cleanup["group_gone"] = (_wait_codex_group_gone(pgid, kill_seconds)
                             if cleanup["owned_group"] else False)
    cleanup["confirmed"] = bool(cleanup["owned_group"]
                                and cleanup["leader_reaped"]
                                and cleanup["group_gone"])
    return stdout, stderr, cleanup


def _codex_cleanup_summary(cleanup):
    """600字の診断列で部分stdoutの後半も残せるよう、回収結果を短く固定表現にする。"""
    def bit(key):
        return 1 if cleanup.get(key) else 0
    return ("confirmed=%d,owned=%d,term=%d,kill=%d,gone=%d,reaped=%d"
            % (bit("confirmed"), bit("owned_group"), bit("term_sent"),
               bit("kill_sent"), bit("group_gone"), bit("leader_reaped")))


def default_codex_runner(argv, cwd, timeout, env, prompt):
    proc = None
    try:
        # node wrapperだけがtimeoutで終わり、native子が残る事故を防ぐ。呼び出しごとに
        # 新しいsession/PGIDを作るので、別ジョブや既存Codexへsignalは送らない。
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        pgid = proc.pid
        stdout, stderr = proc.communicate(input=prompt.encode("utf-8"),
                                          timeout=timeout)
    except subprocess.TimeoutExpired as e:
        stdout, stderr, cleanup = _cleanup_codex_group(
            proc, pgid, _timeout_output(e, "stdout"), _timeout_output(e, "stderr"))
        detail = redact_codex_detail(
            ("timeout_cleanup", _codex_cleanup_summary(cleanup)),
            ("partial_stdout", stdout), ("partial_stderr", stderr))
        if not cleanup["confirmed"]:
            raise CodexCleanupError(
                "codex 子プロセスの終了を確認できませんでした", detail)
        raise CodexTimeout("codex が %d 秒で返しませんでした" % timeout, detail)
    except OSError as e:
        raise CodexError("codex を起動できません: %s" % e)

    # wrapperが0で終わっても、stdout/stderrを閉じたnative子が同じPGIDに残る場合が
    # ある。結果を採用する前に所有groupの消滅を確認し、残っていれば回収して失敗扱い。
    if _codex_group_exists(pgid):
        stdout, stderr, cleanup = _cleanup_codex_group(proc, pgid, stdout, stderr)
        detail = redact_codex_detail(
            ("exit_cleanup", _codex_cleanup_summary(cleanup)),
            ("stdout", stdout), ("stderr", stderr))
        if not cleanup["confirmed"]:
            raise CodexCleanupError(
                "codex 子プロセスの終了を確認できませんでした", detail)
        # 残留子を回収できた場合も、その呼び出しの結果は採用しない。ただし所有PGIDの
        # 消滅は確認済みなので、期限なしpauseではなく通常の連続失敗判定へ渡す。
        raise CodexError("codex が終了後に子プロセスを残しました", detail)
    return (proc.returncode, (stdout or b"").decode("utf-8", "replace"),
            (stderr or b"").decode("utf-8", "replace"))


def parse_ai_output(stdout, candidates):
    """claude --output-format json の structured_output を取り出して再検証する。

    スキーマで enum/required は強制されるが minimum/maximum は強制されないため、
    confidence の範囲と line の所属をここで必ず見る（違反は不採用）。
    """
    try:
        envelope = json.loads(stdout)
    except (TypeError, ValueError):
        raise JudgeError("claude の出力が JSON ではありません")
    if not isinstance(envelope, dict):
        raise JudgeError("claude の出力が JSON ではありません")
    if envelope.get("is_error"):
        raise JudgeError("claude がエラーを返しました")
    data = envelope.get("structured_output")
    if not isinstance(data, dict):
        raise JudgeError("structured_output がありません")
    return _validate_classification(data, candidates)      # Claude にキーは渡さない


def parse_codex_output(path, candidates):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise CodexError("codex の出力が JSON ではありません")
    return _validate_classification(data, candidates)


REF_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _ref_paths(refs, cid):
    """refs の値を必ずリストにして返す（1枚だけの古い形 {id: path} も許す）"""
    v = (refs or {}).get(cid)
    if not v:
        return []
    return [v] if isinstance(v, str) else [p for p in v if p]


def is_bundle(title):
    """まとめ売り・セット売りか（1枚の写真に複数商品＝判定も見本も成立しない）"""
    blob = str(title or "")
    for word in BUNDLE_PROTECTED_WORDS:
        blob = blob.replace(word, "")
    return any(w in blob for w in BUNDLE_WORDS)


def is_non_jewelry(title=None, brand_path=None):
    """画像分類の4カテゴリ外（食器・小物など）を判定母集団から外す。"""
    blob = "%s %s" % (title or "", brand_path or "")
    return any(word in blob for word in NON_JEWELRY_WORDS)


def _line_match_title(title):
    """ライン照合を誤らせる素材名だけを除いたタイトル。"""
    blob = str(title or "")
    for word in LINE_MATCH_FALSE_WORDS:
        blob = blob.replace(word, "")
    return blob


def normalize_image_url(url):
    """見本と判定対象の画像を突き合わせる用（クエリを落として前後空白を削る）"""
    return str(url or "").split("?")[0].strip()


def sha256_bytes(data):
    return hashlib.sha256(data or b"").hexdigest()


def sha256_file(path):
    """ファイルの sha256（読めなければ None）"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(READ_CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def safe_name(value):
    """family / 出品ID として安全な名前か（パスを外へ逃がさないための門）"""
    return bool(value) and bool(SAFE_NAME_RE.match(str(value)))


def _inside(base, path):
    """realpath で解決したうえで base の下にあるか（symlink で外へ出るのを防ぐ）"""
    base = os.path.realpath(base)
    real = os.path.realpath(path)
    return real == base or real.startswith(base + os.sep)


def _atomic_write_ref(path, data, ref_dir=None):
    """予測可能な .tmp 名を使わず、参照置き場の内側へ原子的に書く。"""
    root = os.path.realpath(_path(ref_dir, REF_DIR))
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(parent) or not _inside(root, parent):
        raise JudgeError("見本画像の保存先が不正です")
    fd, tmp = tempfile.mkstemp(prefix=".%s." % os.path.basename(path),
                               suffix=".tmp", dir=parent)
    try:
        if not _inside(root, tmp):
            raise JudgeError("見本画像の一時保存先が不正です")
        with os.fdopen(fd, "wb") as f:
            fd = None
            f.write(data)
        os.replace(tmp, path)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def family_ref_dir(family, ref_dir=None):
    """cache/soba_ref/<family>。名前が不正・symlink・置き場の外なら None"""
    if not safe_name(family):
        return None
    base = _path(ref_dir, REF_DIR)
    path = os.path.join(os.path.abspath(base), str(family))
    if os.path.islink(path):
        return None                     # ディレクトリを symlink にして外へ逃がさない
    if not _inside(base, path):
        return None
    return path


def ref_file_path(family, item_id, ext, ref_dir=None):
    """見本ファイルの置き場（名前が不正・symlink・置き場の外なら None）"""
    base = family_ref_dir(family, ref_dir)
    if base is None or not safe_name(item_id):
        return None
    if str(ext or "").lower() not in REF_IMAGE_EXTS:
        return None
    path = os.path.join(base, "%s%s" % (item_id, ext))
    if os.path.islink(path):
        return None
    if not _inside(_path(ref_dir, REF_DIR), path):
        return None
    return path


def load_ref_meta(path=None):
    """ref_set.json の samples → {family: {ファイル名: {item_id,url,sha256}}}"""
    st = _read_json(_path(path, REF_SET_PATH), {})
    samples = st.get("samples") if isinstance(st, dict) else None
    return samples if isinstance(samples, dict) else {}


def _family_refs(family, ref_dir=None, exclude_item_id=None, limit=MAX_REFS_PER_FAMILY,
                 exclude_image_url=None, exclude_sha256=None, meta=None):
    """cache/soba_ref/<family>/ に貯めた出品写真（新しい順）。

    「いま判定している出品そのもの」を見本に混ぜるとカナリア・出荷検証の正解率が
    無意味に上がる。**出品IDだけでは足りない**（同じ出品者が同じ写真で別IDに
    再出品する）ので、画像URL（クエリ除去）とファイルの sha256 でも外す。
    """
    base = family_ref_dir(family, ref_dir)
    if base is None:
        return []
    try:
        names = sorted(os.listdir(base), reverse=True)
    except OSError:
        return []
    fam_meta = (meta or {}).get(str(family)) or {}
    want_url = normalize_image_url(exclude_image_url) if exclude_image_url else ""
    out = []
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in REF_IMAGE_EXTS or not safe_name(stem):
            continue
        if exclude_item_id and stem == str(exclude_item_id):
            continue                     # 同じ出品（ID一致）
        path = ref_file_path(family, stem, ext, ref_dir)
        if path is None:
            continue
        try:
            if os.path.getsize(path) <= 0:
                continue
        except OSError:
            continue
        info = fam_meta.get(name) if isinstance(fam_meta.get(name), dict) else {}
        if want_url and normalize_image_url(info.get("url")) == want_url:
            continue                     # 別IDだが同じ画像URL（再出品）
        if exclude_sha256:
            digest = info.get("sha256") or sha256_file(path)
            if digest and digest == exclude_sha256:
                continue                 # 中身が同じ画像
        out.append(path)
        if len(out) >= limit:
            break
    return out


def collect_refs(candidates, opener=None, ref_dir=None, sleeper=None,
                 web_ref_dir=None, ref_state_path=None, clock=None, deadline=None,
                 exclude_item_id=None, per_family=MAX_REFS_PER_FAMILY,
                 exclude_image_url=None, exclude_sha256=None, ref_meta=None,
                 ref_set_path=None):
    """候補の見本画像を集める → {id: [パス, ...]}（取れなかった候補は入らない）。

    読む順番:
      1. web/img/soba/<id>.(jpg|png)        本人からもらった原本（自前ホスト）
      2. cache/soba_ref/<family>/<item_id>  出品写真から自動構築した見本セット
                                            （判定中の出品そのものは必ず除外）
      3. gyazo（ensure_ref_image の従来経路。1・2 が空のときだけ）
    Claude（ジェイルへコピー）と Gemini（inline_data）で同じ画像を使う。
    """
    web_dir = _path(web_ref_dir, WEB_REF_DIR)
    meta = ref_meta if ref_meta is not None else load_ref_meta(ref_set_path)
    refs = {}
    for c in candidates:
        paths = []
        for ext in (".jpg", ".png"):
            hosted = os.path.join(web_dir, c["id"] + ext)
            if not (os.path.exists(hosted) and os.path.getsize(hosted) > 0):
                continue
            # 自前の見本でも、判定中の写真と同じものは渡さない
            if exclude_sha256 and sha256_file(hosted) == exclude_sha256:
                break
            paths.append(hosted)
            break
        if len(paths) < per_family:
            paths += [p for p in _family_refs(
                c["family"], ref_dir, exclude_item_id, per_family - len(paths),
                exclude_image_url=exclude_image_url, exclude_sha256=exclude_sha256,
                meta=meta) if p not in paths]
        if not paths:
            # 従来経路（自前ホスト → 旧キャッシュ → gyazo）。ここにも同じ除外をかける
            src = ensure_ref_image(c, opener=opener, ref_dir=ref_dir, sleeper=sleeper,
                                   web_ref_dir=web_ref_dir, state_path=ref_state_path,
                                   clock=clock, deadline=deadline)
            if src and not (exclude_sha256 and sha256_file(src) == exclude_sha256):
                paths.append(src)
        if paths:
            refs[c["id"]] = paths[:per_family]
    return refs


# タイトル・カテゴリ経路に出てくるカテゴリ語 → soba の cat
# 耳物以外のカテゴリ語（耳物は語境界の都合で別扱い）
CATEGORY_WORDS = (
    (("ネックレス", "ペンダント", "チョーカー"), "necklace"),
    (("ブレスレット", "バングル"), "bracelet"),
    (("リング", "指輪"), "ring"),
)
# 「ピアスド/ピアスト」は pierced の加工名でピアス本体ではない
EAR_WORDS = ("イヤリング", "イアリング")
PIERCE_WORD = "ピアス"
PIERCE_SUFFIXES = ("ド", "ト")


def _has_ear_word(blob):
    """耳物の語があるか。「ピアスド リング」を耳物と誤認しない"""
    if any(w in blob for w in EAR_WORDS):
        return True
    i = blob.find(PIERCE_WORD)
    while i >= 0:
        if blob[i + len(PIERCE_WORD):i + len(PIERCE_WORD) + 1] not in PIERCE_SUFFIXES:
            return True
        i = blob.find(PIERCE_WORD, i + len(PIERCE_WORD))
    return False


def _category_from_text(text):
    blob = str(text or "")
    if not blob:
        return None
    if _has_ear_word(blob):
        return "earring"                # 「リング」は「イヤリング」に含まれる＝先に見る
    # 素材名の「スターリングシルバー」を指輪カテゴリと誤認しない。
    blob = blob.replace("スターリング", "")
    for words, cat in CATEGORY_WORDS:
        if any(w in blob for w in words):
            return cat
    return None


def category_hint(title=None, brand_path=None, has_size=False):
    """カテゴリの手掛かり。タイトル語 > categoryPath > 号数 の順で採る"""
    for blob in (title, brand_path):
        cat = _category_from_text(blob)
        if cat:
            return cat
    return "ring" if has_size else None   # 号数があるのに語が無ければ指輪とみなす


def _line_label(entry):
    """soba の jp からライン名（先頭語）を取る。'シグネチャークロス リング' → 先頭語"""
    return str(entry.get("jp") or "").split()[0] if entry.get("jp") else ""


def _match_in_category(title, cat, entries):
    """match_soba と同じ全語一致を、指定カテゴリのエントリだけで走らせる。

    先頭語だけで付け替えると「インターロッキング 3連」が素の
    「インターロッキング」に落ちる。最も具体的（語の合計が長い）族を選ぶ。
    """
    t = soba._JS_WS_RE.sub("", title or "")
    normalized = soba.normalize(title)
    best, best_score, tied = None, 0, False
    for e in entries:
        if e.get("cat") != cat:
            continue
        # aliases には「ナローバー イヤリング」のように、jp のカテゴリ語だけが
        # 異なる正規名がある。完全な別名を先に使い、先頭語だけの推測はしない。
        phrase_score = 0
        for phrase in [e.get("jp"), e.get("en")] + list(e.get("aliases") or []):
            key = soba.normalize(phrase)
            if len(key) >= 4 and key in normalized:
                phrase_score = max(phrase_score, len(key) + 1000)
        words = [w for w in soba._JS_WS_RE.split(e["jp"]) if w]
        joined = 0
        if not any(soba._utf16_len(w) < 2 or w not in t for w in words):
            joined = soba._utf16_len("".join(words))
            if joined < 4:
                joined = 0
        score = max(phrase_score, joined)
        if score <= 0:
            continue
        if score > best_score:
            best, best_score, tied = e, score, False
        elif score == best_score and best is not None and e.get("family") != best.get("family"):
            tied = True
    return None if tied else best


def truth_family(title, has_size=False, entries=None, brand_path=None):
    """カナリア／出荷検証の「正解ラベル」。→ (family or None, 由来)

    match_soba はカテゴリ語を見ないので「シグネチャークロス **イヤリング**」を
    リング族に写してしまう（2026-10-22 実測）。正解が間違っていると検証の数字が
    狂うので、タイトル／カテゴリ経路のカテゴリ語と突き合わせて補正する。
      title     : そのままで矛盾なし
      category  : 同じライン名で矛盾しない family に付け替えた
      ambiguous : 付け替え先が無い → 母集団から外す（誤ったラベルで測らない）
    match_soba 自体はフロントと共有しているので変更しない。
    """
    entries = entries if entries is not None else soba.load_soba()
    if is_bundle(title):
        return None, "bundle"            # 複数商品の写真に正解ラベルは付けられない
    if is_non_jewelry(title, brand_path):
        return None, "none"
    hit = soba.match_soba(_line_match_title(title), has_size, entries)
    if hit is None:
        return None, "none"
    hint = category_hint(title, brand_path, has_size)
    if hint is None or hint == hit.get("cat"):
        return hit["family"], "title"
    # まず同じカテゴリ内で全語一致をやり直す（最も具体的な族を取る）
    alt = _match_in_category(title, hint, entries)
    if alt is not None:
        return alt["family"], "category"
    return None, "ambiguous"


def ref_set_due(path=None, clock=None, days=REF_SET_INTERVAL_DAYS):
    """見本セットを作り直す時期か（記録が無い・7日以上前・未完了なら True）"""
    st = _read_json(_path(path, REF_SET_PATH), {})
    if not isinstance(st, dict) or not st.get("complete"):
        return True
    day = _parse_day(st.get("date"))
    if day is None:
        return True
    return ((clock or _now)().date() - day).days >= days


def build_reference_set(conn, opener=None, deadline=None,
                        per_family=REF_SET_PER_FAMILY, ref_dir=None, state_path=None,
                        clock=None, sleeper=None, entries=None, force=False,
                        max_downloads=None, log=None):
    """出品写真から family ごとの見本セットを作る（gyazo 待ちをなくす）。

    タイトルで family が確定する出品（match_soba）だけを使うので、見本の正解は
    タイトル由来＝画像判定の結果に依存しない。週1回だけ作り直す。
    """
    ref_dir = _path(ref_dir, REF_DIR)
    state_path = _path(state_path, REF_SET_PATH)
    clock = clock or _now
    say = log or (lambda _m: None)
    if not force and not ref_set_due(state_path, clock):
        st = _read_json(state_path, {}) or {}
        return {"status": "fresh", "families": st.get("families") or {},
                "downloaded": 0, "failed": 0}

    entries = entries if entries is not None else soba.load_soba()
    rows = conn.execute(
        "SELECT i.id, i.title, i.image, i.ring_size, i.brand_path FROM items i "
        "WHERE i.image IS NOT NULL AND i.image != '' "
        "  AND substr(i.id, 1, 1) <> 'z' "          # フリマは入札できない＝見本にしない
        "  AND (i.brand_id = ? "
        "       OR (i.brand_path IS NOT NULL AND instr(i.brand_path, ?) > 0)) "
        "ORDER BY i.first_seen DESC, i.rowid DESC",
        (TIFFANY_BRAND_ID, BRAND_PATH_TOKEN)).fetchall()

    eligible, want, bundles = {}, {}, set()
    for r in rows:
        rid, title, image, ring, bpath = r[0], r[1], r[2], r[3], r[4]
        if not safe_name(rid):
            continue
        if is_bundle(title):
            bundles.add(str(rid))         # まとめ売りは1枚に複数商品＝見本にならない
            continue
        eligible[str(rid)] = {"url": image, "title": title, "ring": ring,
                              "brand_path": bpath}
        # 見本の振り分けも判定の正解ラベルと同じ基準にそろえる（truth_family）。
        # match_soba のままだと「シグネチャークロス イヤリング」がリング族に入る
        fam, _src = truth_family(title, ring is not None, entries, bpath)
        if fam is None:
            continue
        bucket = want.setdefault(fam, [])
        if len(bucket) < int(per_family):
            bucket.append((str(rid), image))

    known = {str(r[0]) for r in conn.execute("SELECT id FROM items")}
    # 収集が崩れて items がごっそり減った回に、見本を巻き添えで消さない床ガード
    strict = len(eligible) >= REF_SET_MIN_ELIGIBLE
    if not strict:
        say("見本セット: 対象出品が %d 件しかないので資格の見直しは行いません"
            % len(eligible))
    cutoff = (clock() - timedelta(days=REF_MAX_AGE_DAYS)).timestamp()
    old_meta = load_ref_meta(state_path)

    def _info(fam, name, stem, path):
        """見本1枚分の記録（URL は DB → 旧記録 の順で拾う）"""
        prev = ((old_meta.get(fam) or {}).get(name)) or {}
        url = (eligible.get(stem) or {}).get("url") or prev.get("url")
        return {"item_id": stem, "url": normalize_image_url(url),
                "sha256": prev.get("sha256") or sha256_file(path)}

    def _disqualified(fam, stem, mtime):
        """失格の理由（無ければ None）。**DB に無い＝失格にしない**（終了した出品の
        写真でも見本としては有効。2026-10-22 の「元出品が消えたら削除」は行き過ぎ）"""
        if str(stem).startswith(_FLEA_PREFIX):
            return "fleamarket"
        if stem in bundles:
            return "bundle"               # まとめ売りと分かった
        src = eligible.get(stem)
        if src:
            fam2, _s = truth_family(src["title"], src["ring"] is not None, entries,
                                    src["brand_path"])
            if fam2 is None:
                return "unclassified"     # ambiguous / none は見本に使わない
            if fam2 != fam:
                return "misfiled"         # 振り分け基準が変わって別の族になった
        if not strict:
            return None
        if stem in known and stem not in eligible:
            return "brand"                # 現存するがブランド足切りに落ちた
        if mtime < cutoff:
            return "stale"                # 取得から 90 日超
        return None

    samples, families, pending_drop, dropped = {}, {}, {}, 0
    for fam in sorted(set(list(want) + _existing_families(ref_dir))):
        base = family_ref_dir(fam, ref_dir)
        if base is None or not os.path.isdir(base):
            continue
        files = []
        for name in sorted(os.listdir(base)):
            stem, ext = os.path.splitext(name)
            path = ref_file_path(fam, stem, ext, ref_dir)
            if path is None or not os.path.isfile(path):
                continue
            try:
                files.append((os.path.getmtime(path), name, stem, path))
            except OSError:
                continue
        files.sort(reverse=True)                      # 新しい順
        keep, drop = [], []
        for mtime, name, stem, path in files:
            reason = _disqualified(fam, stem, mtime)
            if reason:
                drop.append((name, path, reason))
            else:
                keep.append((name, stem, path))
        for name, stem, path in keep[int(per_family):]:
            drop.append((name, path, "excess"))       # 超過分は無条件で整理してよい
        keep = keep[:int(per_family)]
        if keep:
            samples[fam] = {n: _info(fam, n, s, p) for n, s, p in keep}
            families[fam] = len(keep)
        if drop:
            pending_drop[fam] = drop

    have_counts = {f: len(samples.get(f) or {})
                   for f in set(list(want) + list(samples) + list(pending_drop))}
    pending_ids = {(fam, os.path.splitext(name)[0]): reason
                   for fam, drops in pending_drop.items()
                   for name, _path2, reason in drops}

    # 取る順番は「全 family の1枚目 → 2枚目 → 3枚目」。上限や締切で途中で止めても
    # 一部の family だけ3枚あって残りが0枚、という偏り方をしない
    plan = []
    for rank in range(int(per_family)):
        for fam in sorted(want):
            if rank < len(want[fam]):
                plan.append((fam, want[fam][rank][0], want[fam][rank][1]))

    downloaded, failed, tries, filled = 0, 0, {}, set()
    replaced_paths = set()
    complete = True
    for fam, rid, image in plan:
        if have_counts.get(fam, 0) >= int(per_family):
            continue                     # 途中で充足したらそれ以上は取らない
        if (fam, str(rid)) in pending_ids and fam in filled:
            continue                     # 新しい別IDで補充済みなら古い同IDを取り直さない
        if tries.get(fam, 0) >= REF_SET_MAX_TRIES_PER_FAMILY:
            continue                     # 失敗が続く family に粘らない
        if any(v.get("item_id") == str(rid) for v in (samples.get(fam) or {}).values()):
            continue                     # 既に持っている
        if max_downloads is not None and downloaded >= int(max_downloads):
            complete = False
            continue
        tries[fam] = tries.get(fam, 0) + 1
        got = None
        try:
            data, kind = fetch_image(image, opener=opener, deadline=deadline)
            got = (data, kind)
        except DeadlineExceeded:
            complete = False
            say("見本セット構築: 締切で中断（%d枚取得済み）" % downloaded)
            break
        except JudgeError:
            failed += 1
        if got is not None:
            data, kind = got
            dst = ref_file_path(fam, rid, kind, ref_dir)
            if dst is None:
                failed += 1               # 名前が不正＝置き場の外に出る。書かない
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                _atomic_write_ref(dst, data, ref_dir)
                replaced_paths.add(os.path.realpath(dst))
                name = os.path.basename(dst)
                samples.setdefault(fam, {})[name] = {
                    "item_id": str(rid), "url": normalize_image_url(image),
                    "sha256": sha256_bytes(data)}
                families[fam] = families.get(fam, 0) + 1
                have_counts[fam] = have_counts.get(fam, 0) + 1
                downloaded += 1
                filled.add(fam)
        try:        # 成否を問わず間隔を空ける（失敗で連打しない・締切の内側）
            _wait_within_deadline(REF_FETCH_INTERVAL, deadline, sleeper,
                                  "見本画像の取得間隔")
        except DeadlineExceeded:
            complete = False
            break

    # stale / brand だけは「同じ run で補充できた family」に限って消す。補充できない
    # family は、古い見本でも無いよりましなので残す。超過・まとめ売り・誤配置・
    # 正解ライン不明は判定を歪めるため、補充できなくても常に消す。
    drop_reasons = {}
    for fam, drops in pending_drop.items():
        for name, path, reason in drops:
            if os.path.realpath(path) in replaced_paths:
                drop_reasons[reason] = drop_reasons.get(reason, 0) + 1
                continue                  # 同じパスへ新品を再取得した。旧削除予約を無効化
            if reason not in REF_DROP_ALWAYS and fam not in filled:
                stem = os.path.splitext(name)[0]
                samples.setdefault(fam, {})[name] = _info(fam, name, stem, path)
                families[fam] = families.get(fam, 0) + 1
                continue
            try:
                os.remove(path)
                dropped += 1
                drop_reasons[reason] = drop_reasons.get(reason, 0) + 1
            except OSError:
                pass

    # 実ファイルを正として記録を作り直す。条件付きで戻した見本があっても
    # per_family を越えず、記録とファイルを必ず一致させる。
    final_samples, final_families = {}, {}
    for fam in sorted(_existing_families(ref_dir)):
        base = family_ref_dir(fam, ref_dir)
        if base is None:
            continue
        found = []
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for name in names:
            stem, ext = os.path.splitext(name)
            path = ref_file_path(fam, stem, ext, ref_dir)
            if path is None or not os.path.isfile(path):
                continue
            try:
                found.append((os.path.getmtime(path), name, stem, path))
            except OSError:
                continue
        found.sort(reverse=True)
        for _mtime, name, _stem, path in found[int(per_family):]:
            try:
                os.remove(path)
                dropped += 1
                drop_reasons["excess"] = drop_reasons.get("excess", 0) + 1
            except OSError:
                pass
        kept = found[:int(per_family)]
        if kept:
            final_samples[fam] = {}
            for _mtime, name, stem, path in kept:
                current = (samples.get(fam) or {}).get(name)
                final_samples[fam][name] = (current if isinstance(current, dict)
                                            else _info(fam, name, stem, path))
            final_families[fam] = len(final_samples[fam])
    samples, families = final_samples, final_families

    # 1枚も取れずに失敗だけが出た回を「完了」にしない（次の run で再試行する）
    if failed and downloaded == 0:
        complete = False
    _write_json(state_path, {"date": clock().date().isoformat(),
                             "at": clock().isoformat(), "complete": bool(complete),
                             "per_family": int(per_family), "families": families,
                             "samples": samples})
    say("見本セット: %d family / 新規取得%d枚 / 失敗%d枚 / 資格切れ削除%d枚%s / %s"
        % (len(families), downloaded, failed, dropped,
           ("（%s）" % ", ".join("%s=%d" % kv for kv in sorted(drop_reasons.items())))
           if drop_reasons else "", "完了" if complete else "途中"))
    return {"status": "built" if complete else "partial", "families": families,
            "downloaded": downloaded, "failed": failed, "dropped": dropped,
            "drop_reasons": drop_reasons, "samples": samples,
            "strict": strict, "eligible": len(eligible)}


def _existing_families(ref_dir=None):
    """cache/soba_ref/ にディレクトリがある family（資格の見直し対象）"""
    base = _path(ref_dir, REF_DIR)
    try:
        return [n for n in os.listdir(base)
                if safe_name(n) and os.path.isdir(os.path.join(base, n))]
    except OSError:
        return []


def ai_classify(image_bytes, candidates, runner=None, model=DEFAULT_MODEL, image_ext=".jpg",
                claude_bin=None, codex_bin=None, codex_runner=None,
                jail_root=None, timeout=None,
                ref_dir=None, opener=None, sleeper=None, env=None,
                web_ref_dir=None, ref_state_path=None, clock=None, deadline=None,
                refs=None, stage=1):
    """出品画像と見本画像を見比べさせて、閉集合から1つ選ばせる。タイトルは渡さない。

    refs を渡すとその見本画像を使う（Gemini と同じものを見せるため）。None なら自分で集める。
    """
    if not candidates:
        raise JudgeError("候補がありません")
    engine, model_name = split_ai_model(model)
    if engine == "codex":
        codex_bin = codex_bin or find_codex_bin()
        if not codex_bin:
            raise CodexError("codex が見つかりません")
        timeout = CODEX_TIMEOUT if timeout is None else timeout
    else:
        claude_bin = claude_bin or find_claude_bin()
        if not claude_bin:
            raise JudgeError("claude が見つかりません")
        timeout = AI_TIMEOUT if timeout is None else timeout
    jail = prepare_jail(jail_root)
    try:
        item_path = os.path.join(jail, "item" + (image_ext or ".jpg"))
        fd = os.open(item_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(image_bytes)
        sources = refs if refs is not None else collect_refs(
            candidates, opener=opener, ref_dir=ref_dir, sleeper=sleeper,
            web_ref_dir=web_ref_dir, ref_state_path=ref_state_path, clock=clock,
            deadline=deadline)
        copied, total = {}, 0
        for c in candidates:
            for n, src in enumerate(_ref_paths(sources, c["id"])[:MAX_REFS_PER_FAMILY]):
                if total >= MAX_STAGE2_REFS:
                    break
                dst = os.path.join(jail, "ref_%s_%d%s"
                                   % (c["id"], n + 1, os.path.splitext(src)[1]))
                try:
                    shutil.copyfile(src, dst)
                except OSError:
                    continue             # 読めない見本は無かったことにする（票は投げる）
                os.chmod(dst, 0o600)
                copied.setdefault(c["id"], []).append(dst)
                total += 1
        schema = build_schema(candidates)
        codex_result_path = None
        codex_prompt = None
        if engine == "codex":
            schema_path = os.path.join(jail, "schema.json")
            codex_result_path = os.path.join(jail, "result.json")
            fd = os.open(schema_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(schema, f, ensure_ascii=False)
            images = [item_path]
            for c in candidates:
                images.extend(copied.get(c["id"], []))
            codex_prompt = build_codex_prompt(candidates, copied, stage)
            argv = build_codex_command(codex_bin, jail, schema_path,
                                       codex_result_path, model_name, images)
        else:
            argv = build_command(claude_bin,
                                 build_prompt(candidates, copied,
                                              os.path.basename(item_path), stage),
                                 jail, schema, model=model_name)
        clipped = False
        if deadline is not None:
            timeout, clipped = deadline.timeout_info(timeout, "%s 呼び出し" % engine)
        try:
            if engine == "codex":
                code, out, err = (codex_runner or default_codex_runner)(
                    argv, jail, timeout, build_env(env), codex_prompt)
            else:
                code, out, err = (runner or default_runner)(argv, jail, timeout,
                                                            build_env(env))
        except (JudgeTimeout, subprocess.TimeoutExpired) as e:
            if clipped:
                # 締切で縮めた timeout による打ち切り＝時間切れ（error に数えない）
                raise DeadlineExceeded("%s の実行が締切に達しました" % engine)
            raise e if isinstance(e, JudgeError) else JudgeTimeout(
                "%s が時間内に返しませんでした" % engine)
        if code != 0:
            exc = CodexError if engine == "codex" else JudgeError
            detail = (redact_codex_detail(("stdout", out), ("stderr", err))
                      if engine == "codex" else None)
            raise exc("%s が異常終了しました（code=%s）" % (engine, code), detail)
        try:
            result = (parse_codex_output(codex_result_path, candidates)
                      if engine == "codex" else parse_ai_output(out, candidates))
        except JudgeError as e:
            if engine == "codex" and not isinstance(e, CodexError):
                raise CodexError(str(e), getattr(e, "detail", None))
            raise
        result["engine"] = engine
        result["model"] = model_name
        # `-m` は要求値。ephemeral実行のイベントから実際の配備モデルは観測できない。
        # 要求値を観測値として扱わないよう、別フィールドに明示する。
        result["model_requested"] = model_name
        result["model_observed"] = None
        # 見本画像を何枚渡せたか（0 なら「画像比較」ではなくモデルの知識だけの票）。
        # 2026-10-19 実測: i.gyazo.com が 503 を返し 0 枚になることがある。
        result["stage"] = stage
        result["refs"] = sum(len(v) for v in copied.values())
        result["candidates"] = len(candidates)
        return result
    finally:
        clear_jail(jail)


# ── 合議 ─────────────────────────────────────────────────────────
def gate_is_tiffany(*args, **kwargs):
    """第2弾（発掘モード）のフック。広い語で集めた出品をティファニーだけに絞る門。"""
    raise NotImplementedError("discovery モードは第2弾で実装する")


def decide(gemini, ai, entries=None):
    """合議の結果 (tier, final_line)。見本0枚のときは「高」を出さない（下の decide_detail）"""
    tier, fam, _reason = decide_detail(gemini, ai, entries)
    return tier, fam


def decide_detail(gemini, ai, entries=None):
    """(tier, final_line, capped_reason)。capped_reason は格下げした理由（無ければ None）"""
    tier, fam = _decide_raw(gemini, ai, entries)
    if tier == "high" and REQUIRE_REFS_FOR_HIGH:
        # 「高」は両モデルとも見本画像を実際に見ていること。片方でも0枚なら中止まり
        # （見本を見ていない票は「画像を見比べた」票ではない）
        votes = [ai, gemini]
        if any(int((v or {}).get("refs") or 0) <= 0 for v in votes):
            return "mid", fam, "no_reference_images"
    return tier, fam, None


def _decide_raw(gemini, ai, entries=None):
    """Claude（主票）と Gemini（第2票）の合議 → (tier, final_line)

    前提: ここに来る出品はブランド足切り（brand_id / brand_path）を通っている。

    high    : Claude がティファニーだと言い confidence≥85、かつ Gemini も同じ family で
              confidence≥70（さらに見本画像が1枚以上＝decide_detail で担保）
    mid     : Claude が confidence≥70 で、Gemini が矛盾していない
              （Gemini が票なし／"none"／確信が足りない のいずれか）
    conflict: 両票が非空で family が違う／片方が「ティファニーではない」と言っている
    none    : それ以外（表示しない。記録だけ残す）
    """
    if not ai:
        return "none", None
    a_fam = family_of_line(ai.get("line"), entries)
    a_conf = int(ai.get("confidence") or 0)
    a_is_t = bool(ai.get("is_tiffany"))

    g = gemini or {}
    g_fam = family_of_line(g.get("line"), entries) if gemini else None
    g_conf = int(g.get("confidence") or 0) if gemini else 0
    g_is_t = bool(g.get("is_tiffany")) if gemini else False

    # 片方が確信をもって「ティファニーではない」と言い、**かつ相手が具体的な
    # ラインを指している**ときだけ人に渡す（対称）。
    # line=none の否定は「分からない＝棄権」であって矛盾ではないので中へ流す。
    if not a_is_t and a_conf >= CONF_MID and g_is_t and g_fam is not None:
        return "conflict", None
    if (gemini and not g_is_t and g_conf >= GEMINI_CONF_MIN and g_fam is not None
            and a_is_t and a_fam is not None):
        return "conflict", None
    if a_fam is None:
        return "none", None
    if g_fam and g_fam != a_fam:
        return "conflict", None          # 両票が非空で family が違う
    if (a_is_t and a_conf >= CONF_HIGH and g_is_t and g_fam == a_fam
            and g_conf >= GEMINI_CONF_MIN):
        return "high", a_fam
    if a_is_t and a_conf >= CONF_MID:
        return "mid", a_fam              # ここに来る時点で Gemini は矛盾していない
    return "none", None


def family_of_line(line, entries=None):
    if not line or line == "none":
        return None
    return soba.family_of(line, entries)


def family_range(family, entries=None):
    """family 内の相場レンジ（min〜max）。表示は「高」のときだけ使う。"""
    entries = entries if entries is not None else soba.load_soba()
    lo, hi, sizes = None, None, 0
    for e in entries:
        if e["family"] != family:
            continue
        sizes += 1
        nums = [int(x.replace(",", "")) for x in re.findall(r"[\d,]+", e["price"])]
        if not nums:
            continue
        lo = nums[0] if lo is None else min(lo, nums[0])
        hi = nums[-1] if hi is None else max(hi, nums[-1])
    if lo is None:
        return None
    return {"min": lo, "max": hi, "mixed": sizes > 1}


def price_label(family, entries=None):
    """「高」のときに出す参考相場。family 内の幅が3倍以上なら None（＝金額を出さない）。

    例: narrow-ring は ¥8,000〜33,000（4.1倍）なので金額は出さず、UI 側で
    「幅・サイズ要確認」と出す（本人の「変な値段を出すな」に対する安全弁）。
    """
    r = family_range(family, entries)
    if not r or not r["min"]:
        return None
    if (float(r["max"]) / float(r["min"])) >= RANGE_MAX_RATIO:
        return None
    label = ("¥%s" % format(r["min"], ",") if r["min"] == r["max"]
             else "¥%s〜%s" % (format(r["min"], ","), format(r["max"], ",")))
    if r["mixed"]:
        label += "（サイズ要確認）"      # 同じ形でサイズ違いが混ざる族
    return label


def range_ok(family, entries=None):
    """参考相場を金額で出してよい family か"""
    return price_label(family, entries) is not None


# ── カナリアと fail-closed ───────────────────────────────────────
def append_canary(record, path=None):
    path = _path(path, CANARY_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


CANARY_REQUIRED_KEYS = ("date", "id", "title_family", "final_family", "tier")
CANARY_TIERS = ("high", "mid", "conflict", "none")
NO_FAMILY = "none"          # 判定が付かなかったときに記録する値（null は書かない）


def _parse_day(value):
    """YYYY-MM-DD（ゼロ埋め必須）→ date。それ以外は None（"2026-2-01" も不可）"""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _check_canary_record(rec, line_no):
    """中身の型まで見る（"2026-99-99"・"2026-2-01"・null を通さない）"""
    def bad(what):
        raise StateUnreadable("canary.jsonl の %d 行目の %s が不正です" % (line_no, what))

    if _parse_day(rec.get("date")) is None:
        bad("date")
    if rec.get("tier") not in CANARY_TIERS:
        bad("tier")
    for key in ("id", "title_family", "final_family"):
        v = rec.get(key)
        if not isinstance(v, str) or not v.strip():
            bad(key)
    for key in ("rule_version", "ai_model"):
        if key in rec and (not isinstance(rec[key], str) or not rec[key].strip()):
            bad(key)
    return rec


def canary_agrees(rec):
    """一致したかは保存値（agree）を信じず、family から毎回計算する

    （文字列の "false" を真と読んでしまう事故を避ける）
    """
    final = rec.get("final_family")
    title = rec.get("title_family")
    return bool(final and final != NO_FAMILY and final == title)


def validate_canary_file(path=None):
    """カナリアの記録が1行でも壊れていたら止める（見張りが効かないまま回さない）。

    ファイルが無いのは初期状態として許す（母数0）。
    """
    path = _path(path, CANARY_PATH)
    if not os.path.exists(path):
        return 0
    n = 0
    try:
        with open(path, encoding="utf-8") as f:
            for i, raw in enumerate(f, 1):
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    raise StateUnreadable("canary.jsonl の %d 行目が壊れています" % i)
                if not isinstance(rec, dict):
                    raise StateUnreadable("canary.jsonl の %d 行目が辞書ではありません" % i)
                missing = [k for k in CANARY_REQUIRED_KEYS if k not in rec]
                if missing:
                    raise StateUnreadable("canary.jsonl の %d 行目に %s がありません"
                                          % (i, "/".join(missing)))
                _check_canary_record(rec, i)
                n += 1
    except OSError as e:
        raise StateUnreadable("canary.jsonl を読めません: %s" % type(e).__name__)
    return n


def canary_rate(path=None, clock=None, days=CANARY_WINDOW_DAYS, log=None,
                rule_version=None, ai_model=None):
    """直近 days 日の「高」の family 一致率 → (rate, 母数)。

    記録が無い＝母数0（止めない）。ただし黙って通すと見張りが効いていないことに
    気づけないので、ログを1行出す。
    """
    path = _path(path, CANARY_PATH)
    since = ((clock or _now)() - timedelta(days=days)).date()
    n = ok = 0
    if not os.path.exists(path):
        if log:
            log("画像判定: カナリアの記録が無いため一致率は未評価（母数0）")
        return (1.0, 0)
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                day = _parse_day(rec.get("date")) if isinstance(rec, dict) else None
                if day is None or day < since or rec.get("tier") != "high":
                    continue                    # 日付は文字列比較ではなく date で見る
                if rule_version is not None and rec.get("rule_version") != rule_version:
                    continue                    # 旧ルールの一致率を現行へ混ぜない
                if ai_model is not None and rec.get("ai_model") != ai_model:
                    continue                    # 未検証backendの票を混ぜない
                n += 1
                ok += 1 if canary_agrees(rec) else 0
    except OSError as e:
        raise StateUnreadable("カナリアの記録が読めません: %s" % type(e).__name__)
    if not n and log:
        log("画像判定: 直近%d日のカナリア「高」が0件（一致率は未評価）" % days)
    return ((ok / n) if n else 1.0, n)


def error_rate_today(conn, clock=None, mode="auto", rule_version=None, ai_model=None):
    """当日のエラー率（既定は auto のみ。検証やカナリアで本番を止めないため）"""
    today = _today(clock)
    # 枠切れ(exhausted)は「こちらの不具合ではない中断」なので母数から外す
    sql = ("SELECT COUNT(*), SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) "
           "FROM image_judgements "
           "WHERE judged_at >= ? AND mode = ? "
           "  AND status NOT IN ('exhausted','timeboxed','void')")
    params = [today, mode]
    if rule_version is not None:
        sql += " AND rule_version = ?"
        params.append(rule_version)
    if ai_model is not None:
        sql += " AND ai_model = ?"
        params.append(ai_model)
    row = conn.execute(sql, tuple(params)).fetchone()
    total = int(row[0] or 0)
    bad = int(row[1] or 0)
    return ((bad / total) if total else 0.0, total)


def check_fail_closed(conn, clock=None, canary_path=None, status_path=None, log=None,
                      rule_version=None, ai_model=None):
    """止めるべき状態なら pause して理由を返す（止めなければ ""）"""
    rate, n = canary_rate(canary_path, clock, log=log,
                          rule_version=rule_version, ai_model=ai_model)
    if n >= CANARY_MIN_N and rate < CANARY_MIN_RATE:
        reason = "カナリア一致率 %.0f%%（母数%d）" % (rate * 100, n)
        pause(reason, status_path, clock)
        return reason
    erate, total = error_rate_today(conn, clock, rule_version=rule_version,
                                    ai_model=ai_model)
    if total >= ERROR_RATE_MIN_N and erate > ERROR_RATE_MAX:
        reason = "当日エラー率 %.0f%%（%d件中）" % (erate * 100, total)
        pause(reason, status_path, clock)
        return reason
    return ""


def _count_switch(summary, exc, model_path, clock):
    """例外で終わったときも、モデル切替と使用モデルを指標に残す"""
    if getattr(exc, "switched", False):
        summary["model_switches"] = summary.get("model_switches", 0) + 1
    summary["gemini_model"] = (getattr(exc, "model", None)
                               or current_gemini_model(model_path, clock))


# ── 実行 ─────────────────────────────────────────────────────────
def run(conn, max_items=DEFAULT_MAX_ITEMS, max_seconds=DEFAULT_MAX_SECONDS,
        daily_cap=DEFAULT_DAILY_CAP, mode="auto", runner=None, opener=None, clock=None,
        model=DEFAULT_MODEL, api_key=None, log=print, sleeper=None, seed=None,
        entries=None, claude_bin=None, codex_bin=None, codex_runner=None,
        paths=None, run_id=None, monotonic=None, deadline=None):
    """判定を回す。publish を止めないため、何があっても例外は外へ出さない方針で呼ぶこと。

    戻り値: {"status": ..., "judged": n, "high": n, "error": n, ...}
    """
    if mode == "discovery":
        gate_is_tiffany()
    paths = paths or {}
    # 検証(validate)は本番の停止状態を読みも書きもしない（検証で公開判定を止めない）
    status_path = paths.get("status", VALIDATE_STATUS_PATH if mode == "validate"
                            else STATUS_PATH)
    budget_path = paths.get("budget", BUDGET_PATH)
    canary_path = paths.get("canary", CANARY_PATH)
    ref_dir = paths.get("ref_dir", REF_DIR)
    web_ref_dir = paths.get("web_ref_dir", WEB_REF_DIR)
    ref_state = paths.get("ref_state", REF_STATE_PATH)
    jail_root = paths.get("jail_root", JAIL_ROOT)
    secret_path = paths.get("secret", SECRET_PATH)
    gemini_model_path = paths.get("gemini_model", GEMINI_MODEL_PATH)
    ref_set_path = paths.get("ref_set", REF_SET_PATH)
    clock = clock or _now
    summary = {"status": "ok", "mode": mode, "judged": 0, "high": 0, "mid": 0,
               "conflict": 0, "none": 0, "error": 0, "exhausted": 0,
               "timeboxed_items": 0, "ratelimited": 0, "gemini_votes": 0,
               "model_switches": 0, "stage2": 0, "ambiguous_excluded": 0,
               "gemini_model": current_gemini_model(gemini_model_path, clock)}

    try:
        key = api_key if api_key is not None else read_api_key(secret_path)
    except StateUnreadable as e:
        log("画像判定: %s" % e)
        summary["status"] = "state_unreadable"
        return summary
    if not key:
        # キー未配置。DB も state も触らずに戻る（publish への影響ゼロ）
        log(UNAVAILABLE_MSG)
        summary["status"] = "unavailable"
        return summary

    try:
        status = load_status(status_path, strict=True)
        budget = _budget(clock, budget_path, strict=True)
        if mode in ("auto", "canary"):
            validate_canary_file(canary_path)   # 見張りの記録が壊れていたら回さない
    except StateUnreadable as e:
        # 予算や停止状態が読めないまま判定を続けると上限が効かない → 止める
        log("画像判定: 状態ファイルを読めないので停止（%s）" % e)
        summary["status"] = "state_unreadable"
        return summary

    if _is_paused(status, clock):
        log("画像判定: 一時停止中のためスキップ（%s）"
            % (status.get("reason") or "理由不明"))
        summary["status"] = "paused"
        return summary
    if status.get("paused"):
        log("画像判定: 停止期限を過ぎたので再開します（%s）"
            % (status.get("reason") or ""))
        resume(status_path, clock)

    remain = int(daily_cap) - int(budget["count"])
    if remain <= 0:
        log("画像判定: 本日の上限 %d 件に達したのでスキップ" % daily_cap)
        summary["status"] = "cap"
        return summary

    # Codex主票が恒久的に使えない状態を、Gemini票と予算を使う前に止める。
    try:
        engine, _model_name = split_ai_model(model)
        selected_ai_model = ai_model_name(model)
    except JudgeError as e:
        log("画像判定: 主票の指定が不正なため中断（%s）" % e)
        summary["status"] = "primary_failed"
        return summary
    if engine == "codex":
        resolved = codex_bin or find_codex_bin()
        if not resolved or not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
            log("画像判定: Codex主票が見つからないため中断（Gemini未使用）")
            summary["status"] = "primary_failed"
            summary["primary_error"] = "codex_not_found"
            return summary
        codex_bin = resolved

    init_tables(conn)
    entries = entries if entries is not None else soba.load_soba()
    select_stats = {}
    try:
        targets = select_targets(conn, min(int(max_items), remain), mode=mode,
                                 clock=clock, entries=entries, seed=seed, run_id=run_id,
                                 stats=select_stats, ai_model=selected_ai_model)
    except StateUnreadable as e:
        log("画像判定: 対象を選べないので停止（%s）" % e)
        summary["status"] = "state_unreadable"
        return summary
    summary["ambiguous_excluded"] = int(select_stats.get("ambiguous") or 0)
    if not targets:
        log("画像判定: 対象なし（%s）" % mode)
        return summary

    # 第1段の閉集合＝全 family の代表。実行中ずっと同じものを両モデルに見せる
    stage1_candidates = family_candidates(entries)
    # 締切は単調時計で測る（clock は日付用。時刻を戻されても締切が壊れない）。
    # 親（run_judge）から渡されたときはそれを共有し、準備処理も親の枠内で数える
    deadline = deadline if deadline is not None else Deadline(max_seconds, monotonic)
    halted = False          # 枠切れ・毎分制限で打ち切ったか（fail-closed を回さない）
    consecutive_codex_errors = 0

    def left():
        return deadline.left()

    for t in targets:
        if left() < MIN_ITEM_SECONDS:
            # 中途半端に始めて publish を待たせない。残りは次の実行で拾う
            summary["status"] = "timeboxed"
            break
        row = {"id": t["id"], "image": t["image"], "mode": mode,
               "judged_at": clock().isoformat(), "title_line": t.get("title_line"),
               "rule_version": RULE_VERSION, "ai_model": selected_ai_model,
               "status": "ok",
               "run_id": run_id}
        try:
            _spend(1, clock, budget_path)    # API を叩く前に1件確保（例外が抜けても消費は残る）
            data, ext = fetch_image(t["image"], opener=opener, deadline=deadline)
            # 同じ写真を見本として見せない。出品IDだけでは足りない（同じ出品者が
            # 同じ写真で別IDに再出品する）ので、画像URLと中身のハッシュでも外す
            own_url = normalize_image_url(t["image"])
            own_sha = sha256_bytes(data)

            def judge(cands, refs, stage):
                """両モデルに同じ閉集合を見せて1票ずつ取る → (gemini, claude)。

                Gemini（無料枠）を先に呼ぶ。混雑や制限で止まるときに Claude の
                使用量を使わずに済ませるため。
                """
                g = gemini_classify(data, cands, refs, key, opener=opener,
                                    sleeper=sleeper, deadline=deadline, image_ext=ext,
                                    clock=clock, model_state_path=gemini_model_path,
                                    stage=stage)
                summary["gemini_votes"] += 1      # 第1段・第2段とも1票として数える
                if g.get("switched"):
                    summary["model_switches"] += 1
                    summary["gemini_model"] = g["model"]
                a = ai_classify(data, cands, runner=runner, model=model, image_ext=ext,
                                claude_bin=claude_bin, codex_bin=codex_bin,
                                codex_runner=codex_runner, jail_root=jail_root,
                                ref_dir=ref_dir, opener=opener, sleeper=sleeper,
                                web_ref_dir=web_ref_dir, ref_state_path=ref_state,
                                clock=clock, deadline=deadline, refs=refs, stage=stage)
                return g, a

            # 第1段: 見本画像なしで全 family から選ばせる（正解を選択肢に必ず含める）
            gem1, ai1 = judge(stage1_candidates, {}, 1)
            gem, ai, stage = gem1, ai1, 1

            # 第2段: 両票の line＋alternates に絞り、見本画像があるときだけ見比べ直す
            narrowed = narrow_candidates([ai1, gem1], entries)
            refs = collect_refs(narrowed, opener=opener, ref_dir=ref_dir,
                                sleeper=sleeper, web_ref_dir=web_ref_dir,
                                ref_state_path=ref_state, clock=clock,
                                deadline=deadline, exclude_item_id=t["id"],
                                exclude_image_url=own_url, exclude_sha256=own_sha,
                                ref_set_path=ref_set_path) if narrowed else {}
            if refs:
                gem, ai = judge(narrowed, refs, 2)
                stage = 2
                summary["stage2"] += 1
                gem = dict(gem, stage1=gem1)
                ai = dict(ai, stage1=ai1)
            gem["stage"] = stage
            ai["stage"] = stage

            tier, final_line, capped = decide_detail(gem, ai, entries)
            if capped:
                ai = dict(ai, capped_reason=capped)
            row.update({
                "gemini_json": json.dumps(gem, ensure_ascii=False),
                "gemini_line": gem["line"], "gemini_conf": gem["confidence"],
                "gemini_is_tiffany": 1 if gem["is_tiffany"] else 0,
                "gemini_model": gem["model"],
                "ai_json": json.dumps(ai, ensure_ascii=False),
                "ai_line": ai["line"], "ai_conf": ai["confidence"],
                "ai_is_tiffany": 1 if ai["is_tiffany"] else 0,
                "final_line": final_line, "final_tier": tier,
                "range_ok": (1 if range_ok(final_line, entries) else 0)
                            if final_line else None,
            })
            summary[tier] = summary.get(tier, 0) + 1
            summary["judged"] += 1
            consecutive_codex_errors = 0
        except GeminiAuthError as e:
            _count_switch(summary, e, gemini_model_path, clock)
            pause(str(e), status_path, clock)
            row.update({"status": "error", "error": error_text(e), "final_tier": None})
            save_judgement(conn, row)
            summary["error"] += 1
            summary["status"] = "paused"
            log("画像判定: %s → 一時停止" % e)
            break
        except GeminiExhausted as e:
            # 枠切れはこちらの不具合ではないので error と区別して記録する
            pause(str(e), status_path, clock, until=next_midnight(clock))
            # 例外で抜けると成功時の記録が走らないので、state から実際に使った
            # モデル（軽い方へ逃げていればそれ）を読み直して残す
            _count_switch(summary, e, gemini_model_path, clock)
            row.update({"status": "exhausted", "error": error_text(e),
                        "final_tier": None,
                        "gemini_model": summary["gemini_model"]})
            save_judgement(conn, row)
            summary["exhausted"] = summary.get("exhausted", 0) + 1
            summary["status"] = "paused"
            halted = True
            log("画像判定: %s → 当日は停止（翌日0時に自動再開）" % e)
            break
        except GeminiRateLimited as e:
            # 毎分制限。当日は止めず、行も書かない（未判定のまま次の run で拾う）
            summary["ratelimited"] = summary.get("ratelimited", 0) + 1
            summary["status"] = "ratelimited"
            _count_switch(summary, e, gemini_model_path, clock)
            halted = True
            log("画像判定: %s → この回は終了（次回に回す。当日停止はしない）" % e)
            break
        except DeadlineExceeded as e:
            # 時間切れはこちらの不具合ではないので error と分ける（翌 run で拾う）
            _count_switch(summary, e, gemini_model_path, clock)
            row.update({"status": "timeboxed", "error": error_text(e),
                        "final_tier": None})
            save_judgement(conn, row)
            summary["timeboxed_items"] = summary.get("timeboxed_items", 0) + 1
            summary["status"] = "timeboxed"
            log("画像判定: %s" % e)
            break
        except StateUnreadable as e:
            # 予算ファイルが途中で壊れた等。出品側の失敗ではないので error 行は付けず、
            # 残り全件に誤った error を書かないよう即座に抜ける
            summary["status"] = "state_unreadable"
            log("画像判定: 状態ファイルを読めないので中断（%s）" % e)
            break
        except CodexError as e:
            # ChatGPT認証切れ・利用上限・CLI互換性不良を100件繰り返さない。
            # 単発の画像依存エラーは隔離し、3件連続したときだけrunを止める。
            cleanup_failed = isinstance(e, CodexCleanupError)
            consecutive_codex_errors = (CODEX_CONSECUTIVE_ERROR_LIMIT
                                        if cleanup_failed
                                        else consecutive_codex_errors + 1)
            row.update({"status": "error",
                        "error": ("%s: %s" % (type(e).__name__, error_text(e)))[:200],
                        # error は既存の短い表示を維持し、伏字済み診断は別列へ
                        # DETAIL_LIMIT まで保存する（reportでも同じ列を参照する）。
                        "error_detail": redact_codex_text(getattr(e, "detail", None)),
                        "final_tier": None})
            save_judgement(conn, row)
            summary["error"] += 1
            summary["consecutive_codex_errors"] = consecutive_codex_errors
            if cleanup_failed:
                # 所有PGIDの消滅を確認できないまま次のCLIを起動しない。期限なし停止は
                # 次runにも効き、明示resumeまで同じ事故を増やさない。
                pause("Codex子プロセスの終了を確認できませんでした",
                      status_path, clock)
            if consecutive_codex_errors >= CODEX_CONSECUTIVE_ERROR_LIMIT:
                summary["status"] = "primary_failed"
                halted = True
                if cleanup_failed:
                    log("画像判定: Codex子プロセスの終了を確認できないため中断")
                else:
                    log("画像判定: Codex主票が%d件連続で失敗したため中断"
                        % consecutive_codex_errors)
                break
            continue
        except Exception as e:  # noqa: BLE001 1件の失敗で全体を止めない
            row.update({"status": "error",
                        "error": ("%s: %s" % (type(e).__name__, error_text(e)))[:200],
                        "final_tier": None})
            save_judgement(conn, row)
            summary["error"] += 1
            continue
        save_judgement(conn, row)
        if mode == "canary":
            append_canary({"date": clock().date().isoformat(), "id": t["id"],
                           "title_family": t.get("title_line") or NO_FAMILY,
                           "final_family": final_line or NO_FAMILY,
                           "tier": tier,
                           "rule_version": RULE_VERSION,
                           "ai_model": selected_ai_model,
                           "truth_source": t.get("truth_source") or "title"},
                          canary_path)

    # 検証(validate)は本番の指標で止めない。枠切れで終わった回も、期限付きの停止を
    # 期限なしの停止で上書きしてしまわないよう fail-closed の判定はしない
    reason = ("" if (mode == "validate" or halted)
              else check_fail_closed(conn, clock, canary_path, status_path, log=log,
                                     rule_version=RULE_VERSION,
                                     ai_model=selected_ai_model))
    if reason:
        summary["status"] = "paused"
        log("画像判定: fail-closed で一時停止（%s）" % reason)
    log("画像判定[%s]: 判定%d件（高%d・中%d・不一致%d・該当なし%d）"
        "/ 失敗%d件/ 日次枠切れ%d件/ 毎分制限%d回/ 時間切れ%d件"
        "/ Gemini票%d件（%s・切替%d回）/ 見本つき再判定%d件"
        % (mode, summary["judged"], summary["high"], summary["mid"], summary["conflict"],
           summary["none"], summary["error"], summary["exhausted"],
           summary["ratelimited"], summary["timeboxed_items"], summary["gemini_votes"],
           summary["gemini_model"], summary["model_switches"], summary["stage2"]))
    return summary
