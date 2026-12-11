"""
ダッシュボード用サーバー（標準ライブラリのみ）

    python3 server.py

http://localhost:8765/ を開くと、収集した商品一覧が見られます。
バックグラウンドで定期的にヤフオクを再収集します。

【公開時の保護】
収集の手動トリガー(/api/refresh)と内部ログ(/api/status)は管理トークンが必要です。
起動時にコンソールへ「管理用URL（?admin=◯◯付き）」を表示します。
先生はそのURLで開くと「最新を取得」ボタンが使え、生徒に渡すのはトークン無しのURLです。
"""
import json
import os
import re
import secrets
import threading
import time
import traceback
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.parse

import collector

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")
TOKEN_PATH = os.path.join(BASE_DIR, "admin_token.txt")
PORT = 8765
JST = timezone(timedelta(hours=9))

# 定期収集の間隔（分）。0以下で無効。
AUTO_REFRESH_MINUTES = 30
# 各キーワードの取得ページ数（1ページ=最大100件）
PAGES = 2

_refresh_lock = threading.Lock()
_refresh_state = {"running": False, "log": [], "last": None}


def load_admin_token():
    if os.path.exists(TOKEN_PATH):
        t = open(TOKEN_PATH, encoding="utf-8").read().strip()
        if t:
            return t
    t = secrets.token_urlsafe(12)
    with open(TOKEN_PATH, "w", encoding="utf-8") as f:
        f.write(t)
    return t


ADMIN_TOKEN = load_admin_token()


# ----------------------------------------------------------------------
# 収集
# ----------------------------------------------------------------------
def run_collection(pages=PAGES):
    if not _refresh_lock.acquire(blocking=False):
        return False
    _refresh_state["running"] = True
    _refresh_state["log"] = []

    def log(msg):
        _refresh_state["log"].append(msg)

    try:
        collector.collect(pages=pages, log=log)
        _refresh_state["last"] = datetime.now(JST).isoformat()
    except Exception as e:  # noqa: BLE001
        _refresh_state["log"].append(f"収集中にエラー: {e}")
    finally:
        _refresh_state["running"] = False
        _refresh_lock.release()
    return True


def auto_refresh_loop():
    while True:
        time.sleep(max(1, AUTO_REFRESH_MINUTES) * 60)
        if AUTO_REFRESH_MINUTES > 0:
            threading.Thread(target=run_collection, daemon=True).start()


# ----------------------------------------------------------------------
# 残り時間のライブ再計算
# ----------------------------------------------------------------------
def fmt_remaining(end_at_iso, now):
    """end_at(ISO) と現在時刻から「残り◯日◯時間」等の文字列を作る。終了済みは None。"""
    if not end_at_iso:
        return ""  # 終了時刻不明（解析できず）。表示はそのまま空で。
    try:
        end = datetime.fromisoformat(end_at_iso)
    except (ValueError, TypeError):
        return ""
    if end.tzinfo is None:        # 旧データ等でタイムゾーンが無ければJSTとみなす
        end = end.replace(tzinfo=JST)
    diff = (end - now).total_seconds()
    if diff <= 0:
        return None  # 終了済み
    mins = int(diff // 60)
    days, rem = divmod(mins, 1440)
    hours, m = divmod(rem, 60)
    if days > 0:
        return f"{days}日{hours}時間"
    if hours > 0:
        return f"{hours}時間{m}分"
    return f"{m}分"


# ----------------------------------------------------------------------
# データ取得
# ----------------------------------------------------------------------
def query_items(params):
    collector.init_db()
    conn = collector.get_db()
    try:
        return _query_items(conn, params)
    finally:
        conn.close()


def _query_items(conn, params):
    now = datetime.now(JST)
    now_iso = now.isoformat()

    where = ["(end_at IS NULL OR end_at > ?)"]   # 終了済みは除外
    args = [now_iso]

    q = params.get("q", [""])[0].strip()
    if q:
        where.append("title LIKE ?")
        args.append(f"%{q}%")

    keyword = params.get("keyword", [""])[0].strip()
    if keyword:
        where.append("keyword = ?")
        args.append(keyword)

    # 即決：あり(1)／なし(0)／両方(空)
    bn = params.get("buynow", [""])[0]
    if bn == "1":
        where.append("buynow_price IS NOT NULL")
    elif bn == "0":
        where.append("buynow_price IS NULL")

    # 個人(0)／ストア(1)／両方(空)
    st = params.get("store", [""])[0]
    if st in ("0", "1"):
        where.append("is_store = ?")
        args.append(int(st))

    # 総額（現在価格＋送料、送料無料/不明は0扱い）で絞る ※全件に対しSQLで効かせる
    total_expr = "(current_price + CASE WHEN free_shipping=1 THEN 0 ELSE COALESCE(postage,0) END)"
    pmin = params.get("min", [""])[0].strip()
    if pmin.isdigit():
        where.append(f"{total_expr} >= ?")
        args.append(int(pmin))
    pmax = params.get("max", [""])[0].strip()
    if pmax.isdigit():
        where.append(f"{total_expr} <= ?")
        args.append(int(pmax))

    # 号数：以上
    smin = params.get("size_min", [""])[0].strip()
    if re.fullmatch(r"\d+\.?\d*", smin or ""):
        where.append("ring_size >= ?")
        args.append(float(smin))

    # 除外ワード（スペース/カンマ/読点区切り、各語を NOT LIKE）
    ex = params.get("exclude", [""])[0].strip()
    if ex:
        for w in re.split(r"[\s,、　]+", ex):
            if w:
                where.append("title NOT LIKE ?")
                args.append(f"%{w}%")

    sort = params.get("sort", ["new"])[0]
    order = {
        "new": "first_seen DESC, rowid DESC",
        "price_asc": "current_price IS NULL, current_price ASC",  # 価格不明は末尾
        "price_desc": "current_price DESC",
        "ending": "end_at IS NULL, end_at ASC",   # 終了時刻が近い順、不明は末尾
        "bids": "bids DESC",
    }.get(sort, "first_seen DESC, rowid DESC")

    sql = "SELECT * FROM items WHERE " + " AND ".join(where) + f" ORDER BY {order} LIMIT 600"
    rows = []
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        live = fmt_remaining(d.get("end_at"), now)
        if live is None:
            continue  # 取得後に終了したものは出さない
        if live:      # 解析できていれば残り時間をライブ値で上書き
            d["time_left"] = live
        rows.append(d)

    kw_rows = conn.execute(
        "SELECT keyword, COUNT(*) c FROM items "
        "WHERE (end_at IS NULL OR end_at > ?) GROUP BY keyword ORDER BY keyword",
        (now_iso,),
    ).fetchall()
    keywords = [r[0] for r in kw_rows]
    keyword_counts = {r[0]: r[1] for r in kw_rows}
    total = conn.execute(
        "SELECT COUNT(*) FROM items WHERE (end_at IS NULL OR end_at > ?)", (now_iso,)
    ).fetchone()[0]

    def meta(key):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    last_run = meta("last_run")
    warning = meta("parse_warning") or ""

    return {
        "items": rows,
        "keywords": keywords,
        "keyword_counts": keyword_counts,
        "total": total,
        "shown": len(rows),
        "last_run": last_run,
        "warning": warning,
    }


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _is_admin(self, params):
        return secrets.compare_digest(params.get("token", [""])[0], ADMIN_TOKEN)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            params = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                with open(os.path.join(WEB_DIR, "index.html"), encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
                return

            # web/ 配下の .js だけ配信（パストラバーサル防止）
            if re.fullmatch(r"/[\w.-]+\.js", path):
                fp = os.path.join(WEB_DIR, os.path.basename(path))
                if os.path.exists(fp):
                    with open(fp, encoding="utf-8") as f:
                        self._send(200, f.read(), "application/javascript; charset=utf-8")
                    return
                self._send(404, {"error": "not found"})
                return

            if path == "/api/items":
                self._send(200, query_items(params))
                return

            if path == "/api/status":
                resp = {"running": _refresh_state["running"], "last": _refresh_state["last"]}
                if self._is_admin(params):
                    resp["log"] = _refresh_state["log"]   # ログは管理者のみ
                self._send(200, resp)
                return

            self._send(404, {"error": "not found"})
        except Exception:  # noqa: BLE001
            print("GETエラー:", traceback.format_exc())   # 詳細はサーバログのみ
            self._send(500, {"error": "internal"})

    def do_POST(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/api/refresh":
                if not self._is_admin(params):
                    self._send(403, {"started": False, "reason": "forbidden"})
                    return
                if _refresh_state["running"]:
                    self._send(200, {"started": False, "reason": "already_running"})
                    return
                threading.Thread(target=run_collection, daemon=True).start()
                self._send(200, {"started": True})
                return
            self._send(404, {"error": "not found"})
        except Exception:  # noqa: BLE001
            self._send(500, {"error": "internal"})


def main():
    collector.init_db()
    conn = collector.get_db()
    count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    conn.close()
    if count == 0:
        print("データが空なので初回収集を実行します …")
        threading.Thread(target=run_collection, daemon=True).start()

    if AUTO_REFRESH_MINUTES > 0:
        threading.Thread(target=auto_refresh_loop, daemon=True).start()

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"生徒に渡すURL : http://localhost:{PORT}/")
    print(f"先生の管理URL : http://localhost:{PORT}/?admin={ADMIN_TOKEN}")
    print("（公開時は trycloudflare のURLに ?admin=… を付けると管理者）")
    print("終了するには Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました")


if __name__ == "__main__":
    main()
