"""
DB → web/data.json / web/data.mobile.json 書き出し（静的サイト公開用）

ダッシュボードはこの JSON だけを読んで動く（サーバー不要）。
PC は data.json（全件）、スマホは data.mobile.json（新着1,500件＋24時間以内に終わる出品）を読む。
終了済み除外と残り時間は、JSONが古くても正しく出るよう
end_at を渡してダッシュボード側（ブラウザ）でライブ計算する。

軽量化：画像URLは共通の接頭辞/接尾辞を top-level に持ち、item 側は中間部のみ。
url は id から復元できるため持たない。end_at/first_seen は epoch秒(int)。

    python3 build_data.py            # data.json / data.mobile.json を書き出すだけ
    python3 build_data.py --collect  # 収集してから書き出す
    python3 build_data.py --collect --judge  # 収集 → 画像判定 → 書き出し（公開の本番経路）
"""
import argparse
import json
import os
import time
from datetime import datetime

import collector
import image_judge

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
DATA_PATH = os.path.join(WEB_DIR, "data.json")
MOBILE_PATH = os.path.join(WEB_DIR, "data.mobile.json")

# 全画像URLで共通の接頭辞/接尾辞。item 側はこの間の中間部だけを持つ（軽量化）
IMG_PRE = "https://auc-pctr.c.yimg.jp/i/auctions.c.yimg.jp/images.auctions.yahoo.co.jp/image/"
IMG_SUF = "?pri=l&w=300&h=300&up=0&nf_src=sy&nf_path=images/auc/pc/top/image/1.0.3/na_170x170.png&nf_st=200"

# スマホ版に載せる新着件数（DBクエリが新着順のため先頭からスライス）
MOBILE_LIMIT = 1500
# 新着1,500件に入らなくても、終了までこの秒数以内の出品はスマホ版に載せる。
# 画面の「まもなく終了」は見ている時刻から24時間で数えるので、データを作ったあとに
# 24時間以内に入る出品が抜けないよう、2時間の余裕を足す（仕様書004）
MOBILE_SOON_SECONDS = (24 + 2) * 3600

# ダッシュボードが使う列だけ出力（軽量化）。url は id から復元するため持たない
BASE_FIELDS = [
    "id", "title", "image", "current_price", "buynow_price", "bids",
    "end_at", "keyword", "is_store", "free_shipping", "postage",
    "ring_size", "condition", "aftermarket", "first_seen",
]
# 画像判定の結果（判定が付いた出品にだけ入る。未判定の item はキー自体を持たない）
# 2026-10-20: Vision 廃止にともない img_pages（同じ画像のページ）は出さない
JUDGE_FIELDS = ["img_line", "img_tier"]
# DB から取らずに相場表から作る列（「高」のときだけ・family の幅が3倍以上なら出さない）
DERIVED_FIELDS = ["img_price"]
FIELDS = BASE_FIELDS + JUDGE_FIELDS

# 公開に出すのは auto モードの成功行のうち 高/中/不一致 だけ
# （canary・validate は検証用なので出さない。該当なしは表示しない）
BASE_SELECT_SQL = (
    "SELECT " + ", ".join("i." + c for c in BASE_FIELDS) + " FROM items i "
    "WHERE (i.end_at IS NULL OR i.end_at > ?) "
    "ORDER BY i.first_seen DESC, i.rowid DESC"
)
# 判定ルールが変わった古い行と、出荷精度を検証していない主票は公開しない。
# パラメータは (rule_version, release_ai_model, now_iso) の順。
SELECT_SQL = (
    "SELECT " + ", ".join("i." + c for c in BASE_FIELDS) + ", "
    "j.final_line AS img_line, j.final_tier AS img_tier "
    "FROM items i LEFT JOIN image_judgements j "
    "  ON j.id = i.id AND j.mode = 'auto' AND j.status = 'ok' "
    "     AND j.rule_version = ? "
    "     AND j.ai_model = ? "
    "     AND j.final_tier IN ('high','mid','conflict') "
    "WHERE (i.end_at IS NULL OR i.end_at > ?) "
    "ORDER BY i.first_seen DESC, i.rowid DESC"
)
# 公開 JSON から必ず落とす列（廃止した Vision 由来の列を含む）
LEGACY_JUDGE_FIELDS = ["img_pages"]


def _epoch(s):
    """ISO文字列 → epoch秒(int)。None/空/解析失敗は None"""
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except (ValueError, TypeError):
        return None


_PRICE_WARNED = False


def _warn_price_once(err, log=print):
    """相場表の読み込み失敗は1回だけ知らせる（4,000件分ログを出さない）"""
    global _PRICE_WARNED
    if not _PRICE_WARNED:
        _PRICE_WARNED = True
        log("参考相場を付けられません（相場表の読み込み失敗）: %s: %s"
            % (type(err).__name__, err))


def compress_item(it):
    """item(dict) を圧縮（破壊的更新）：
    - image: 接頭/接尾が一致すれば中間部だけに。一致しなければフルURLのまま（None/空はそのまま）
    - end_at / first_seen: epoch秒(int) に変換（解析失敗は None）
    """
    img = it.get("image")
    if img and img.startswith(IMG_PRE) and img.endswith(IMG_SUF):
        it["image"] = img[len(IMG_PRE):len(img) - len(IMG_SUF)]
    it["end_at"] = _epoch(it.get("end_at"))
    it["first_seen"] = _epoch(it.get("first_seen"))
    if it.get("img_tier") == "high" and it.get("img_line"):
        # 相場表（soba.json）が壊れていても公開を止めない。値段を出さないだけにする
        try:
            it["img_price"] = image_judge.price_label(it["img_line"])
        except Exception as e:  # noqa: BLE001
            _warn_price_once(e)
    for key in JUDGE_FIELDS + DERIVED_FIELDS:   # 判定が無い item は img_* のキーごと落とす
        if not it.get(key):
            it.pop(key, None)
    return it


def _strip_judge_fields(it):
    """判定由来の列を落とす（公開ゲートが閉じているとき・前回JSONの再利用時）。

    2026-10-21: 収集失敗で前回 data.json をそのまま配り直す経路がゲートを
    素通りしていた。再利用する items にも同じフィルタをかける。
    """
    if not isinstance(it, dict):
        return it
    out = dict(it)
    for key in JUDGE_FIELDS + DERIVED_FIELDS + LEGACY_JUDGE_FIELDS:
        out.pop(key, None)
    return out


def _mobile_item(it):
    """スマホ版は「同じ画像のページ」を落とす（data.mobile.json を太らせない）。

    2026-10-20 に img_pages の出力自体をやめたので通常は素通りする。将来また
    重い列を足したときの保険として残す（PC版にしか出さない列の置き場）。
    """
    if not isinstance(it, dict) or "img_pages" not in it:
        return it
    m = dict(it)
    m.pop("img_pages", None)
    return m


def _mobile_items(items, now_ts):
    """スマホ版の出品：新着順の先頭 MOBILE_LIMIT 件と、MOBILE_SOON_SECONDS 以内に終わる出品。

    items は新着順のまま受け取り、並びは変えない（重複もしない）。
    """
    out = []
    for i, it in enumerate(items):
        if i < MOBILE_LIMIT:
            out.append(_mobile_item(it))
            continue
        end = it.get("end_at") if isinstance(it, dict) else None
        if isinstance(end, (int, float)) and now_ts < end <= now_ts + MOBILE_SOON_SECONDS:
            out.append(_mobile_item(it))
    return out


# 2026-10-21: 公開 warning に画像判定の停止理由は出さない。
# 理由: 判定機能は publish.command に入っておらず生徒には存在しない機能なのに、
# 「Gemini API の無料枠切れ（HTTP 429）」のような内部用語だけが見えてしまう。
# 停止理由は内部ログと state/judge_status.json にだけ残す。
def _judge_note_for_log(text):
    """判定系の状態を内部ログ用に1行にする（公開物には出さない）"""
    return " ".join(str(text or "").split())


def _load_previous(path):
    """既存 data.json を dict で返す（無い・壊れている・items が無いときは None）。"""
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(prev, dict) or not isinstance(prev.get("items"), list):
        return None
    return prev


def _stale_warning(parse_warning, last_run):
    """前回取得分を表示中であることをダッシュボードの⚠バナーへ出すための文言。"""
    when = ""
    if isinstance(last_run, str) and last_run:
        try:
            when = datetime.fromisoformat(last_run).strftime("%H:%M")
        except ValueError:
            when = ""
    tail = (
        f"前回取得分（{when} 時点）を表示しています。" if when
        else "前回取得分を表示しています。"
    )
    if parse_warning:
        return parse_warning + tail
    return "ヤフオクに接続できなかったため、" + tail


def _write_json(path, obj):
    """原子的に差し替え（読み込み中の破損を防ぐ）"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def build(log=print):
    collector.init_db()
    conn = collector.get_db()
    now = collector.now_jst()
    now_iso = now.isoformat()

    # LEFT JOIN 先が無い DB でも落ちないよう、毎回ここで用意する。
    # 用意できなくても公開は止めない（画像判定の列を諦めて従来の形で書き出す）
    # 出荷ゲート: state/judge_release.json が enabled のときだけ img_* を公開する。
    # 検証（validate_judge.py）に通る前のバッジを生徒に見せないための門。
    fields, sql, released = BASE_FIELDS, BASE_SELECT_SQL, False
    try:
        if image_judge.release_enabled():
            image_judge.init_tables(conn)
            fields, sql, released = FIELDS, SELECT_SQL, True
        else:
            log("画像判定バッジは非公開（出荷ゲート未開放: %s）"
                % os.path.basename(image_judge.RELEASE_PATH))
    except Exception as e:  # noqa: BLE001
        # 公開 warning には出さない（内部ログだけ）。判定列を諦めて従来の形で書き出す
        log("画像判定テーブルを準備できません（%s）: %s" % (type(e).__name__, e))
        fields, sql, released = BASE_FIELDS, BASE_SELECT_SQL, False
    params = ((image_judge.RULE_VERSION, image_judge.RELEASE_AI_MODEL, now_iso)
              if released else (now_iso,))
    rows = conn.execute(sql, params).fetchall()
    items = [compress_item({k: r[k] for k in fields}) for r in rows]

    def meta(key):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    last_run = meta("last_run")
    warning = meta("parse_warning") or ""
    fetch_ok = meta("fetch_ok")
    # 画像判定の停止理由は内部ログにだけ出す（公開 warning には連結しない）
    try:
        note = image_judge.warning_text()
        if note:
            log("画像判定の状態: %s" % _judge_note_for_log(note))
    except Exception as e:  # noqa: BLE001 ここで落ちると公開が止まる
        log("画像判定の状態を読めません: %s" % type(e).__name__)

    # 収集が失敗したとき（取得0ページ or 解析警告あり）に限り、0件で上書きしない。
    # 正常収集の結果が本当に0件（keywords 変更・掃除など）なら、そのまま0件を書く。
    if not items and (warning or fetch_ok == "0"):
        prev = _load_previous(DATA_PATH)
        prev_items = prev["items"] if prev else []
        if prev_items:
            conn.close()
            # 再利用する JSON には rule_version が無く、現行ルールの判定か確かめ
            # られない。ゲートが開いていても判定列は落とす（次の正常 build で復活）
            prev_items = [_strip_judge_fields(it) for it in prev_items]
            log("前回分の画像判定バッジを落としました（再利用JSONは版を照合できない）")
            stale = _stale_warning(warning, last_run)
            data = dict(prev)
            data.update({
                "generated_at": now_iso,
                "last_run": last_run,
                "warning": stale,
                "total": len(prev_items),
                "items": prev_items,
            })
            m_items = _mobile_items(prev_items, now.timestamp())
            m_counts = {}
            for it in m_items:
                kw = it.get("keyword") if isinstance(it, dict) else None
                if kw is not None:
                    m_counts[kw] = m_counts.get(kw, 0) + 1
            mobile = {
                "generated_at": now_iso,
                "last_run": last_run,
                "warning": stale,
                "keywords": sorted(m_counts),
                "keyword_counts": m_counts,
                "total": len(m_items),
                "img_pre": prev.get("img_pre", IMG_PRE),
                "img_suf": prev.get("img_suf", IMG_SUF),
                "items": m_items,
            }
            os.makedirs(WEB_DIR, exist_ok=True)
            _write_json(DATA_PATH, data)
            _write_json(MOBILE_PATH, mobile)
            log(f"0件のため前回の data.json を維持（{len(prev_items)}件・警告を表示）")
            return len(prev_items)

    kw_rows = conn.execute(
        "SELECT keyword, COUNT(*) c FROM items "
        "WHERE (end_at IS NULL OR end_at > ?) GROUP BY keyword ORDER BY keyword",
        (now_iso,),
    ).fetchall()
    conn.close()

    # 全件（PC用）
    data = {
        "generated_at": now_iso,
        "last_run": last_run,
        "warning": warning,
        "keywords": [r[0] for r in kw_rows],
        "keyword_counts": {r[0]: r[1] for r in kw_rows},
        "total": len(items),
        "img_pre": IMG_PRE,
        "img_suf": IMG_SUF,
        "items": items,
    }

    # 新着1,500件＋24時間以内に終わる出品（スマホ用）。keywords/keyword_counts はその中から再計算
    m_items = _mobile_items(items, now.timestamp())
    m_counts = {}
    for it in m_items:
        m_counts[it["keyword"]] = m_counts.get(it["keyword"], 0) + 1
    mobile = {
        "generated_at": now_iso,
        "last_run": last_run,
        "warning": warning,
        "keywords": sorted(m_counts),
        "keyword_counts": m_counts,
        "total": len(m_items),
        "img_pre": IMG_PRE,
        "img_suf": IMG_SUF,
        "items": m_items,
    }

    os.makedirs(WEB_DIR, exist_ok=True)
    _write_json(DATA_PATH, data)
    _write_json(MOBILE_PATH, mobile)
    log(f"data.json 書き出し: {len(items)}件 / data.mobile.json 書き出し: {len(m_items)}件")
    return len(items)


# カナリア（見張り）のために必ず残しておく時間。auto が時間を使い切っても
# 1件は回せるようにする（見張りが動かないと fail-closed が永久に発動しない）
CANARY_RESERVE_SECONDS = 90
# 見本セットの構築に1回の judge で使ってよい上限（publish を待たせない）
REF_SET_SECONDS = 120
REF_SET_MAX_PER_RUN = 40
# auto（本番の判定）に必ず残す秒数。短い --judge-seconds でも0にしない
AUTO_FLOOR_SECONDS = 120
# --judge-build-refs（手動）の既定。無制限に走らせない
REF_BUILD_MAX = 60
REF_BUILD_SECONDS = 600


def run_judge(limit, seconds, model, log=print, clock=None, cap=None):
    """画像判定（カナリア → auto）を回す。

    見張り（カナリア）を先に回す。auto が長引いても見張りが潰れないため。
    カナリアと auto は**別々の try** で囲み、片方が想定外の失敗をしても
    もう片方は動かす。どちらが失敗しても build は必ず走らせる。
    """
    now = clock or time.monotonic
    try:
        collector.init_db()
        conn = collector.get_db()
    except Exception as e:  # noqa: BLE001 publish を止めない
        log("画像判定をスキップ: %s: %s" % (type(e).__name__, e))
        return {"status": "skipped"}

    try:
        try:
            api_key = (image_judge.read_api_key() or "").strip()
        except Exception as e:  # noqa: BLE001 秘密値は出さず、理由の型名だけ出す
            log("画像判定をスキップ: キーを読めません（%s）" % type(e).__name__)
            return {"status": "skipped"}
        if not api_key:
            # キー未配置（空ファイル・空白のみを含む）。ログは1行で済ませる
            log(image_judge.UNAVAILABLE_MSG)
            return {"status": "unavailable"}
        try:
            image_judge.init_tables(conn)
        except Exception as e:  # noqa: BLE001
            log("画像判定をスキップ: %s: %s" % (type(e).__name__, e))
            return {"status": "skipped"}

        # 持ち時間は1本の締切で管理する。見本づくり・カナリア・auto の合計が
        # --judge-seconds を超えないようにする（以前は見本づくりが別枠で、
        # 合計が指定を超えることがあった）
        budget = image_judge.Deadline(int(seconds), now)

        def left():
            # 端数切り捨てだと「開始直後に --judge-seconds 10 が 9 になる」ので丸める
            return max(0, int(round(budget.left())))

        # 配分: まず auto の取り分（本番の判定）を先に確保してから、見本づくりと
        # 見張りに配る。短い持ち時間でも auto が0秒にならないようにする
        auto_floor = max(AUTO_FLOOR_SECONDS, left() // 3)

        try:
            ref_window = min(REF_SET_SECONDS, max(0, left() - auto_floor) // 4)
            if ref_window > 0 and image_judge.ref_set_due():
                image_judge.build_reference_set(
                    conn, deadline=budget.child(ref_window),
                    max_downloads=REF_SET_MAX_PER_RUN, log=log)
        except Exception as e:  # noqa: BLE001 見本づくりの失敗で判定を止めない
            log("見本セットの構築をスキップ: %s: %s" % (type(e).__name__, e))

        canary = None
        canary_window = min(CANARY_RESERVE_SECONDS, max(0, left() - auto_floor))
        try:
            if (image_judge.canary_remaining(conn, ai_model=image_judge.ai_model_name(model)) > 0
                    and canary_window > 0):
                canary = image_judge.run(
                    conn, max_items=image_judge.CANARY_PER_RUN,
                    max_seconds=canary_window, mode="canary", model=model,
                    # 締切は親と同じ時計で作る（子が自前で作ると枠を食み出す）
                    deadline=budget.child(canary_window),
                    log=log, daily_cap=image_judge.CANARY_PER_DAY,
                    paths={"budget": image_judge.CANARY_BUDGET_PATH})
        except Exception as e:  # noqa: BLE001 見張りの失敗で本番判定を止めない
            log("カナリアをスキップ: %s: %s" % (type(e).__name__, e))
            canary = {"status": "skipped"}

        rest = left()
        if rest < image_judge.MIN_ITEM_SECONDS:
            log("画像判定: 残り時間が足りないので auto は次回に回します")
            return {"status": "timeboxed", "canary": canary}

        try:
            auto = image_judge.run(
                conn, max_items=limit, max_seconds=rest, model=model, log=log,
                deadline=budget.child(rest),
                daily_cap=(cap if cap is not None else image_judge.DEFAULT_DAILY_CAP))
        except Exception as e:  # noqa: BLE001
            log("画像判定をスキップ: %s: %s" % (type(e).__name__, e))
            auto = {"status": "skipped"}
        return dict(auto, canary=canary) if canary is not None else auto
    finally:
        conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", action="store_true", help="収集してから書き出す")
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--require-complete-collect", action="store_true",
                    help="取得・保存・解析の失敗が1件でもあれば書き出さず終了する")
    ap.add_argument("--judge", action="store_true", help="書き出す前に画像判定を回す")
    ap.add_argument("--judge-limit", type=int, default=image_judge.DEFAULT_MAX_ITEMS,
                    help="1回で判定する最大件数")
    ap.add_argument("--judge-seconds", type=int, default=image_judge.DEFAULT_MAX_SECONDS,
                    help="判定にかけてよい秒数の上限")
    ap.add_argument("--judge-model", default=image_judge.DEFAULT_MODEL,
                    help="画像判定に使うモデル")
    ap.add_argument("--judge-cap", type=int, default=image_judge.DEFAULT_DAILY_CAP,
                    help="auto の1日上限（カナリアは別枠）")
    ap.add_argument("--judge-build-refs", action="store_true",
                    help="見本セット（出品写真）を今すぐ作り直す（通常は週1回）")
    ap.add_argument("--judge-refs-max", type=int, default=None,
                    help="見本セット構築で新規に取得する画像の上限枚数（既定60）")
    ap.add_argument("--judge-void-errors", metavar="YYYY-MM-DD",
                    help="その日の status='error' 行を void にして再判定に戻す")
    ap.add_argument("--judge-release-on", action="store_true",
                    help="画像判定バッジを公開する（出荷検証に合格してから）")
    ap.add_argument("--judge-release-off", action="store_true",
                    help="画像判定バッジを非公開に戻す")
    ap.add_argument("--judge-resume", action="store_true",
                    help="fail-closed の一時停止を解除してから実行する")
    args = ap.parse_args()
    if args.require_complete_collect and not args.collect:
        ap.error("--require-complete-collect は --collect と一緒に指定してください")
    if args.judge_build_refs:
        collector.init_db()
        _conn = collector.get_db()
        try:
            _max = (REF_BUILD_MAX if args.judge_refs_max is None
                    else args.judge_refs_max)
            _r = image_judge.build_reference_set(
                _conn, force=True, max_downloads=_max, log=print,
                deadline=image_judge.Deadline(REF_BUILD_SECONDS))
            print("見本セット: %s / %d family / 取得%d枚 / 失敗%d枚"
                  % (_r["status"], len(_r["families"]), _r["downloaded"],
                     _r["failed"]))
        finally:
            _conn.close()
    if args.judge_void_errors:
        collector.init_db()
        _conn = collector.get_db()
        try:
            image_judge.init_tables(_conn)
            _n = image_judge.void_errors(_conn, args.judge_void_errors)
            _rate, _total = image_judge.error_rate_today(_conn)
            print("%s の error 行 %d 件を void にしました（当日エラー率 %.0f%%／%d件中）"
                  % (args.judge_void_errors, _n, _rate * 100, _total))
        finally:
            _conn.close()
    if args.judge_release_on or args.judge_release_off:
        on = bool(args.judge_release_on) and not args.judge_release_off
        image_judge.set_release(on)
        print("画像判定バッジを%sにしました（%s）"
              % ("公開" if on else "非公開", image_judge.RELEASE_PATH))
    if args.judge_resume:
        image_judge.resume()
        print("画像判定の一時停止を解除しました")
    if args.collect:
        collector.collect(pages=args.pages,
                          require_complete=args.require_complete_collect)
    if args.judge:
        run_judge(args.judge_limit, args.judge_seconds, args.judge_model,
                  cap=args.judge_cap)
    build()
