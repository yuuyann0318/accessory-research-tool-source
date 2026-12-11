"""
ヤフオク収集エンジン（標準ライブラリのみ）

keywords.txt の各キーワードでヤフオク検索をスクレイプし、
商品情報を SQLite (db.sqlite) に保存（UPSERT）します。

使い方:
    python3 collector.py            # 1回だけ収集
    python3 collector.py --pages 2  # 各キーワード2ページ分（最大200件/語）
"""
import argparse
import gzip
import html
import json
import os
import random
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "db.sqlite")
KEYWORDS_PATH = os.path.join(BASE_DIR, "keywords.txt")

JST = timezone(timedelta(hours=9))


class CollectionIncomplete(RuntimeError):
    """公開に使えない不完全な収集（取得・保存・解析の失敗を含む）。"""

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 紳士的にアクセスするためのリクエスト間隔（秒）。揺らぎを足して機械的にしない。
POLITE_DELAY = 2.5
POLITE_JITTER = 1.5

# データ保持ポリシー
KEEP_AFTER_END_HOURS = 12   # 終了からこの時間が過ぎたら掃除
KEEP_UNSEEN_DAYS = 3        # この日数見かけなければ（出品取消等）掃除

_VALID_ID = re.compile(r"^[A-Za-z0-9]+$")

# Yahoo!フリマ（旧PayPayフリマ）の商品を取り込むか。
# このツールは「オークションの入札候補」を出すためのものなので既定は False。
# フリマ商品は page.auctions.yahoo.co.jp/jp/auction/<id> が 404 になり
# （実測 2026-10-19: z704031630 → 404 / オークション r1248464187 → 200）、
# ダッシュボードの「商品を見る」「入札予約」が両方リンク切れになる。
INCLUDE_FLEAMARKET = False

# フリマ商品のIDは実測で全件 "z" 始まり（固定サンプル100件中フリマ22件が全部z始まり・
# 非フリマにz始まりは0件）。JSONに種別フラグが無い旧データの掃除にだけ使う前提。
_FLEAMARKET_ID_PREFIX = "z"

# SQLite の INTEGER が扱える範囲（64bit符号付き）。これを超える値は保存できない。
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1


def now_jst():
    return datetime.now(JST)


# ----------------------------------------------------------------------
# DB
# ----------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            id            TEXT PRIMARY KEY,
            title         TEXT,
            url           TEXT,
            image         TEXT,
            current_price INTEGER,
            buynow_price  INTEGER,
            bids          INTEGER,
            time_left     TEXT,
            time_minutes  INTEGER,
            end_at        TEXT,
            keyword       TEXT,
            is_store      INTEGER,
            free_shipping INTEGER,
            postage       INTEGER,
            ring_size     REAL,
            condition     TEXT,
            aftermarket   INTEGER,
            brand_id      INTEGER,
            brand_path    TEXT,
            first_seen    TEXT,
            last_seen     TEXT
        )
        """
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
    )
    # 既存DBへのマイグレーション（無い列を後付け）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    for name, typ in [
        ("end_at", "TEXT"), ("is_store", "INTEGER"), ("free_shipping", "INTEGER"),
        ("postage", "INTEGER"), ("ring_size", "REAL"), ("condition", "TEXT"),
        ("aftermarket", "INTEGER"),
        # 2026-10-20: 画像判定の足切りに使う（ヤフオク JSON の brandId / categoryPath）
        ("brand_id", "INTEGER"), ("brand_path", "TEXT"),
    ]:
        if name not in cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {name} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_end_at ON items(end_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_keyword ON items(keyword)")
    conn.commit()
    conn.close()


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


# ----------------------------------------------------------------------
# 取得・解析
# ----------------------------------------------------------------------
def fetch(keyword, start=1, per=100, retries=3):
    params = {"p": keyword, "va": keyword, "n": per, "b": start, "exflg": 1}
    url = "https://auctions.yahoo.co.jp/search/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "ja,en;q=0.9",
            "Accept-Encoding": "gzip",
        },
    )
    last_err = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                data = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
            return data.decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def _wrap_text(block, cls):
    m = re.search(r'class="' + cls + r'">(.*?)</dd>', block, re.S)
    if not m:
        m = re.search(r'class="' + cls + r'">(.*?)</div>', block, re.S)
    if not m:
        return ""
    txt = re.sub(r"<[^>]+>", " ", m.group(1))
    return re.sub(r"\s+", " ", txt).strip()


def _time_to_minutes(text):
    """「1日」「12時間」「5分」「3日12時間」などを概算の分に変換。"""
    if not text:
        return None
    total = 0
    matched = False
    for value, unit in re.findall(r"(\d+)\s*(日|時間|分|秒)", text):
        matched = True
        v = int(value)
        if unit == "日":
            total += v * 1440
        elif unit == "時間":
            total += v * 60
        elif unit == "分":
            total += v
        elif unit == "秒":
            total += 1
    return total if matched else None


def _parse_postage(block):
    """送料テキストから金額(int)を取る。無料=0、未定/不明=None。"""
    m = re.search(r'Product__postage[^>]*>(.*?)</', block, re.S)
    if not m:
        return None
    txt = re.sub(r"<[^>]+>", "", m.group(1))
    if "無料" in txt:
        return 0
    mm = re.search(r"送料\s*([0-9,]+)\s*円", txt)
    if mm:
        return int(mm.group(1).replace(",", ""))
    if "0円" in txt:
        return 0
    return None  # 「送料未定」や空


def _parse_ring_size(title):
    """タイトルから号数(例:15号, 13.5号)を取る。型番ノイズを避けるため
    「号」直前が長い数字列(4桁以上=型番/年号)のものは除外し、リングの実号数(1〜30)のみ。"""
    sizes = []
    for m in re.finditer(r"(?<!\d)(\d{1,2}(?:\.\d)?)\s*号", title):
        v = float(m.group(1))
        if 1 <= v <= 30:
            sizes.append(v)
    return max(sizes) if sizes else None


def _parse_condition(title):
    if "新品" in title or "未使用" in title:
        return "新品・未使用"
    if "中古" in title or "美品" in title:
        return "中古"
    return ""


# ----------------------------------------------------------------------
# 新フロント（Next.js）の __NEXT_DATA__ JSON 解析
# 2026-10-14 頃にヤフオク検索が Next.js 化し、旧 <li class="Product"> の
# マークアップが消えた。商品データは下記 JSON に入っている。
# ----------------------------------------------------------------------
_NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S
)


def _extract_next_data(page_html):
    """<script id="__NEXT_DATA__"> の JSON を dict で返す。無い/壊れていれば None。"""
    m = _NEXT_DATA_RE.search(page_html)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _listing_items(data):
    """検索結果本体(listing.items)の配列を返す。無ければ None。

    PR枠（featuredListing.items）は取り込まない（listing 側に重複して載るため、
    別枠として足すと件数が水増しされる）。
    """
    props = data.get("props")
    if not isinstance(props, dict):
        return None
    for root in (props.get("pageProps"), props):   # pageProps 優先・無ければ props 直下
        if not isinstance(root, dict):
            continue
        node = root.get("initialState")
        for key in ("search", "items", "listing"):
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key)
        if isinstance(node, dict) and isinstance(node.get("items"), list):
            return node["items"]
    return None


def _as_int(value):
    """int/float を int に。bool・None・文字列・inf・nan・SQLite格納不能な巨大値は None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):  # nan / ±inf
            return None
        try:
            value = int(value)
        except (ValueError, OverflowError):
            return None
    elif not isinstance(value, int):
        return None
    if value < _SQLITE_INT_MIN or value > _SQLITE_INT_MAX:
        return None   # SQLite の INTEGER に入らない値は捨てる（upsert の OverflowError 回避）
    return value


BRAND_PATH_MAX = 200


def _brand_path(raw):
    """categoryPath([{id,name},...]) → "オークション/.../ティファニー/..." 文字列。

    画像判定の足切りで「ブランド節にティファニーが入っているか」を見るためだけに使う。
    解析できない形・空は None（＝手がかり無し）。長すぎる値は 200 字で切る。
    """
    if not isinstance(raw, list):
        return None
    names = []
    for node in raw:
        if not isinstance(node, dict):
            continue
        name = node.get("name")
        if isinstance(name, str) and name.strip():
            names.append(" ".join(name.split()))
    if not names:
        return None
    return "/".join(names)[:BRAND_PATH_MAX]


def _normalize_end_time(value):
    """ヤフオクの endTime を JST の ISO文字列（既存DBと同じ +09:00 形式）に正規化。

    解析できない値（"invalid" 等）は None を返し、呼び出し側で leftTime 計算に落とす。
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):          # fromisoformat は Z を解釈しない（3.11未満）
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:              # タイムゾーン無しはJSTとみなす
            dt = dt.replace(tzinfo=JST)
        # astimezone は年末端の値で OverflowError/OSError を投げうるのでここまで包む。
        # マイクロ秒は落として常に25文字 "YYYY-MM-DDTHH:MM:SS+09:00" に揃える。
        return dt.astimezone(JST).replace(microsecond=0).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _is_fleamarket(raw):
    """Yahoo!フリマ（旧PayPayフリマ）の出品かどうか。"""
    if raw.get("isFleamarketItem") is True:
        return True
    seller = raw.get("seller")
    if isinstance(seller, dict) and seller.get("type") == "FLEAMARKET":
        return True
    return False


def _minutes_to_time_left(minutes):
    """残り分 → 「◯日◯時間」「◯時間◯分」「◯分」。_time_to_minutes で戻しても
    元の分を超えない（表示粒度ぶんだけ切り捨て）。"""
    if minutes is None:
        return ""
    if minutes < 0:
        minutes = 0
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}日{hours}時間"
    if hours:
        return f"{hours}時間{mins}分"
    return f"{mins}分"


def _condition_from_code(code, title):
    """itemCondition("NEW"/"USED10"〜"USED80") → 表示用。不明はタイトル判定に戻す。"""
    if isinstance(code, str):
        if code.startswith("NEW"):
            return "新品・未使用"
        if code.startswith("USED"):
            return "中古"
    return _parse_condition(title)


def _item_from_json(raw, keyword):
    """listing の1件(dict) → 既存スキーマの dict。解析できなければ None。"""
    if not isinstance(raw, dict):
        return None
    aid = raw.get("auctionId")
    if not isinstance(aid, str) or not _VALID_ID.match(aid):
        return None
    if not INCLUDE_FLEAMARKET and _is_fleamarket(raw):
        return None   # フリマは入札できず商品URLも404になるため取り込まない

    title = raw.get("title")
    title = title if isinstance(title, str) else ""
    image = raw.get("imageUrl")
    image = image if isinstance(image, str) else ""

    minutes = _as_int(raw.get("leftTime"))
    if minutes is not None:
        minutes = max(0, minutes // 60)   # 終了直後の負値は0にクランプ

    seller = raw.get("seller")
    is_store_flag = seller.get("isStore") if isinstance(seller, dict) else None
    if isinstance(is_store_flag, bool):
        is_store = 1 if is_store_flag else 0
    else:  # 旧ヒューリスティック（個人出品IDは英字始まり）にフォールバック
        is_store = 0 if aid[0].isalpha() else 1

    free_shipping = 1 if raw.get("isFreeShipping") is True else 0
    postage = 0 if free_shipping else _as_int(raw.get("currentPriceShippingFee"))

    end_at = _normalize_end_time(raw.get("endTime"))

    return {
        "id": aid,
        "title": title,
        "url": "https://page.auctions.yahoo.co.jp/jp/auction/" + aid,
        "image": image,
        "current_price": _as_int(raw.get("price")),
        "buynow_price": _as_int(raw.get("buyNowPrice")),
        "bids": _as_int(raw.get("bidCount")) or 0,
        "time_left": _minutes_to_time_left(minutes),
        "time_minutes": minutes,
        "keyword": keyword,
        "is_store": is_store,
        "free_shipping": free_shipping,
        "postage": postage,
        "ring_size": _parse_ring_size(title),
        "condition": _condition_from_code(raw.get("itemCondition"), title),
        "aftermarket": 1 if ("社外" in title) else 0,
        "end_at": end_at,
        # ブランドの手がかり（画像判定の足切り用。無ければ None）
        "brand_id": _as_int(raw.get("brandId")),
        "brand_path": _brand_path(raw.get("categoryPath")),
    }


_PRODUCT_MARKERS = ("title", "imageUrl", "price", "buyNowPrice", "bidCount",
                    "seller", "endTime", "leftTime")


def _raw_item_kind(raw):
    """listing要素を item / excluded / non_item / malformed に分ける。

    空のUI要素など正常な非商品は失敗に数えない。一方、商品フィールドを持つのに
    auctionId が無い・壊れている行は、実商品を落とした疑いがあるので malformed。
    """
    if not isinstance(raw, dict):
        return "non_item"
    aid = raw.get("auctionId")
    if aid is None or aid == "":
        return "malformed" if any(k in raw for k in _PRODUCT_MARKERS) else "non_item"
    if not isinstance(aid, str) or not _VALID_ID.match(aid):
        return "malformed"
    if not INCLUDE_FLEAMARKET and _is_fleamarket(raw):
        return "excluded"
    return "item"


def parse_page(page_html, keyword, stats=None):
    """検索結果ページ → (商品 dict のリスト, 除外前にページから読めた件数)。

    新フロント(__NEXT_DATA__ JSON)を優先し、取れなければ旧HTML解析に落とす。
    raw_count は「ページに商品が載っていたか」の判定用。フリマ除外などで items が
    空になっても raw_count>0 なら次ページが存在しうるため、ページ送りを止めない。
    """
    data = _extract_next_data(page_html)
    if data is not None:
        raws = _listing_items(data)
        if raws:
            items = []
            seen = set()
            diag = {"parse_failures": 0, "excluded": 0, "non_items": 0,
                    "duplicates": 0, "parsed": 0, "raw_count": len(raws)}
            for raw in raws:
                kind = _raw_item_kind(raw)
                if kind != "item":
                    key = ("parse_failures" if kind == "malformed"
                           else "excluded" if kind == "excluded" else "non_items")
                    diag[key] += 1
                    continue
                it = _item_from_json(raw, keyword)
                if it is None:
                    diag["parse_failures"] += 1
                    continue
                if it["id"] in seen:
                    diag["duplicates"] += 1
                    continue
                seen.add(it["id"])
                items.append(it)
                diag["parsed"] += 1
            if stats is not None:
                stats.update(diag)
            if items:
                return items, len(raws)
            # JSONに商品はあったが全部除外された（例: 1ページ丸ごとフリマ）
            return [], len(raws)
    legacy = _parse_items_legacy(page_html, keyword)
    return legacy, len(legacy)


def parse_items(page_html, keyword):
    """検索結果ページ → 商品 dict のリスト（parse_page の薄いラッパー）。"""
    return parse_page(page_html, keyword)[0]


def _parse_items_legacy(page_html, keyword):
    """旧マークアップ(<li class="Product">)用の解析。2026-10-14 以前のページ用に残す。"""
    items = []
    parts = re.split(r'(?=<li class="Product">)', page_html)
    for block in parts:
        if not block.startswith('<li class="Product">'):
            continue
        end = block.find("</li>")
        if end != -1:
            block = block[: end + 5]

        m_id = re.search(r'data-auction-id="([^"]+)"', block)
        if not m_id:
            continue
        aid = m_id.group(1)
        if not _VALID_ID.match(aid):   # 不正なIDは弾く（属性インジェクション対策）
            continue

        m_title = re.search(r'data-auction-title="([^"]*)"', block)
        title = html.unescape(m_title.group(1)) if m_title else ""

        m_img = re.search(r'data-auction-img="([^"]+)"', block) or re.search(
            r'Product__imageData"\s*src="([^"]+)"', block
        )
        image = m_img.group(1) if m_img else ""

        url = "https://page.auctions.yahoo.co.jp/jp/auction/" + aid

        current_price = None
        buynow_price = None
        for pm in re.finditer(
            r'Product__price">\s*<span class="Product__label">(現在|即決)</span>'
            r'\s*<span class="Product__priceValue[^"]*">([\d,]+)円',
            block,
        ):
            val = int(pm.group(2).replace(",", ""))
            if pm.group(1) == "現在":
                current_price = val
            else:
                buynow_price = val

        bid_text = _wrap_text(block, "Product__bidWrap")
        m_bid = re.search(r"\d+", bid_text)
        bids = int(m_bid.group(0)) if m_bid else 0

        time_left = _wrap_text(block, "Product__timeWrap")
        time_minutes = _time_to_minutes(time_left)

        # 個人/ストア：個人出品IDは英字始まり、ストアは数字のみ
        is_store = 0 if aid[0].isalpha() else 1
        fm = re.search(r'data-auction-isfreeshipping="([^"]*)"', block)
        free_shipping = 1 if (fm and fm.group(1) not in ("", "0")) else 0
        postage = 0 if free_shipping else _parse_postage(block)
        ring_size = _parse_ring_size(title)
        condition = _parse_condition(title)
        aftermarket = 1 if ("社外" in title) else 0

        items.append(
            {
                "id": aid,
                "title": title,
                "url": url,
                "image": image,
                "current_price": current_price,
                "buynow_price": buynow_price,
                "bids": bids,
                "time_left": time_left,
                "time_minutes": time_minutes,
                "keyword": keyword,
                "is_store": is_store,
                "free_shipping": free_shipping,
                "postage": postage,
                "ring_size": ring_size,
                "condition": condition,
                "aftermarket": aftermarket,
                # 旧HTMLにはブランド情報が無い（JSON 経路でしか取れない）
                "brand_id": None,
                "brand_path": None,
                "end_at": None,   # 旧HTMLは終了時刻を持たない（collect が残り時間から計算）
            }
        )
    return items


# ----------------------------------------------------------------------
# 保存
# ----------------------------------------------------------------------
def upsert(conn, item, now_iso, end_at):
    conn.execute(
        """
        INSERT INTO items
            (id, title, url, image, current_price, buynow_price, bids,
             time_left, time_minutes, end_at, keyword,
             is_store, free_shipping, postage, ring_size, condition, aftermarket,
             brand_id, brand_path, first_seen, last_seen)
        VALUES (:id, :title, :url, :image, :current_price, :buynow_price, :bids,
                :time_left, :time_minutes, :end_at, :keyword,
                :is_store, :free_shipping, :postage, :ring_size, :condition, :aftermarket,
                :brand_id, :brand_path, :now, :now)
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title,
            image=excluded.image,
            current_price=excluded.current_price,
            buynow_price=excluded.buynow_price,
            bids=excluded.bids,
            time_left=excluded.time_left,
            time_minutes=excluded.time_minutes,
            end_at=excluded.end_at,
            keyword=excluded.keyword,
            is_store=excluded.is_store,
            free_shipping=excluded.free_shipping,
            postage=excluded.postage,
            ring_size=excluded.ring_size,
            condition=excluded.condition,
            aftermarket=excluded.aftermarket,
            -- 旧HTML経路（_parse_items_legacy）は brand を持たない。NULL で
            -- 既存の値を消さないよう、新しい値があるときだけ上書きする。
            -- 列ごとに COALESCE すると「別ブランドに変わったが path は NULL」の
            -- ときに古い path が残って食い違うので、2列を**組で**入れ替える。
            -- 新しい情報が brand_path だけのこともあるので、どちらかが非 NULL なら
            -- 組ごと excluded を採り、両方 NULL のときだけ既存を保持する
            brand_id=CASE WHEN excluded.brand_id IS NOT NULL
                            OR excluded.brand_path IS NOT NULL
                          THEN excluded.brand_id ELSE items.brand_id END,
            brand_path=CASE WHEN excluded.brand_id IS NOT NULL
                              OR excluded.brand_path IS NOT NULL
                            THEN excluded.brand_path ELSE items.brand_path END,
            last_seen=excluded.last_seen
        """,
        {**item, "now": now_iso, "end_at": end_at},
    )


def purge_fleamarket(conn, now_iso):
    """既にDBへ入っているフリマ商品の旧行を消す（自己修復型）。

    実測（2026-10-19）でフリマ商品の auctionId は全件 "z" 始まり
    （固定サンプル100件中フリマ22件が全部z始まり／非フリマにz始まりは0件）。
    旧コードで混入した行は JSON のフラグを持たないため、この前提で掃除する。

    ただし今回の収集で取り込まれた行（last_seen == now_iso）は残す。
    取り込み時点でフリマは除外済みなので、残った z 始まりは本物のオークション。
    将来ヤフオクが z 始まりのオークションIDを払い出しても消さないための保険。
    """
    return conn.execute(
        "DELETE FROM items WHERE substr(id, 1, 1) = ? AND last_seen < ?",
        (_FLEAMARKET_ID_PREFIX, now_iso),
    ).rowcount


def _resolve_end_at(item, now):
    """商品の終了時刻(ISO文字列)を決める。
    ページが持つ end_at を優先し、無ければ残り時間から計算、どちらも無ければ None。"""
    end_at = item.get("end_at")
    if end_at:
        return end_at
    minutes = item.get("time_minutes")
    if minutes is None:
        return None
    return (now + timedelta(minutes=minutes)).isoformat()


def cleanup(conn, now):
    """終了済み・長期間見かけない・終了時刻不明で古い商品を掃除し、DBの肥大と件数汚染を防ぐ。"""
    end_cut = (now - timedelta(hours=KEEP_AFTER_END_HOURS)).isoformat()
    seen_cut = (now - timedelta(days=KEEP_UNSEEN_DAYS)).isoformat()
    null_cut = (now - timedelta(hours=1)).isoformat()  # 終了時刻不明のまま再取得されない古い行
    c1 = conn.execute(
        "DELETE FROM items WHERE end_at IS NOT NULL AND end_at < ?", (end_cut,)
    ).rowcount
    c2 = conn.execute(
        "DELETE FROM items WHERE last_seen < ?", (seen_cut,)
    ).rowcount
    c3 = conn.execute(
        "DELETE FROM items WHERE end_at IS NULL AND last_seen < ?", (null_cut,)
    ).rowcount
    return c1 + c2 + c3


def load_keywords():
    keywords = []
    if not os.path.exists(KEYWORDS_PATH):
        return keywords
    with open(KEYWORDS_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                keywords.append(line)
    return keywords


def collect(pages=1, log=print, require_complete=False):
    init_db()
    keywords = load_keywords()
    if not keywords:
        log("キーワードがありません（keywords.txt を確認してください）")
        if require_complete:
            raise CollectionIncomplete("キーワードが無いため公開用の収集を中止しました")
        return 0

    now = now_jst()
    now_iso = now.isoformat()
    conn = get_db()
    total_new = 0
    total_seen = 0
    pages_fetched = 0
    fetch_failures = 0
    parse_failures = 0
    save_failures = 0
    raw_items_seen = 0

    for kw in keywords:
        kw_count = 0
        for page in range(pages):
            start = page * 100 + 1
            try:
                page_html = fetch(kw, start=start)
                pages_fetched += 1
            except Exception as e:  # noqa: BLE001
                fetch_failures += 1
                log(f"  取得失敗: {kw} (p{page + 1}) -> {e}")
                break
            page_stats = {}
            items, raw_count = parse_page(page_html, kw, stats=page_stats)
            raw_items_seen += raw_count
            page_parse_failures = int(page_stats.get("parse_failures") or 0)
            parse_failures += page_parse_failures
            if page_parse_failures:
                log(f"  解析失敗: {kw} (p{page + 1}) -> {page_parse_failures}件")
            if raw_count == 0:
                break          # ページに商品が無い＝次ページも無い
            for it in items:   # 除外で items が空でも、次ページは読む
                # データ起因の異常は1件スキップして続行（部分成功を守る）。
                # DB障害(OperationalError)は握り潰さず伝播させる。
                try:
                    cur = conn.execute(
                        "SELECT 1 FROM items WHERE id=?", (it["id"],)
                    ).fetchone()
                    is_new = cur is None
                    upsert(conn, it, now_iso, _resolve_end_at(it, now))
                except (OverflowError, ValueError, TypeError,
                        sqlite3.IntegrityError, sqlite3.DataError,
                        sqlite3.InterfaceError) as e:
                    save_failures += 1
                    log(f"  保存失敗: {it.get('id')} ({kw}) -> {e}")
                    continue
                if is_new:
                    total_new += 1
                kw_count += 1
                total_seen += 1
            conn.commit()
            time.sleep(POLITE_DELAY + random.uniform(0, POLITE_JITTER))
        log(f"  「{kw}」 {kw_count}件")

    # 解析失敗の検知：ページは取れたのに1件も解析できない＝サイト構造変化の疑い
    parse_warning = ""
    if parse_failures:
        parse_warning = (
            f"商品データ{parse_failures}件を解析できませんでした。"
            "未検出商品を削除せず、公開用の収集を中止します。"
        )
        log("⚠ " + parse_warning)
    elif pages_fetched > 0 and total_seen == 0 and raw_items_seen == 0:
        parse_warning = (
            "ページは取得できましたが商品を1件も解析できませんでした。"
            "ヤフオクのページ構造が変わった可能性があります（要メンテナンス）。"
        )
        log("⚠ " + parse_warning)

    complete = (pages_fetched > 0 and fetch_failures == 0 and parse_failures == 0
                and save_failures == 0 and not parse_warning)

    # 不完全な収集で「今回見えなかった＝終了」と扱わない。削除系は完全収集時だけ行う。
    if complete:
        # keywords.txt から外したキーワードの商品を掃除（チップを keywords.txt と一致）
        if keywords:
            ph = ",".join("?" * len(keywords))
            conn.execute(f"DELETE FROM items WHERE keyword NOT IN ({ph})", keywords)
            conn.commit()

        # 保険：旧コードで混入した／設定変更前に入ったフリマ行を落とす
        if not INCLUDE_FLEAMARKET:
            flea = purge_fleamarket(conn, now_iso)
            if flea:
                log(f"  掃除: フリマ商品 {flea}件 削除")
            conn.commit()

        removed = cleanup(conn, now)
        if removed:
            log(f"  掃除: 終了・取消などで {removed}件 削除")
    else:
        log("  掃除を保留: 不完全収集のため既存商品を削除しません")

    set_meta(conn, "last_run", now_iso)
    set_meta(conn, "parse_warning", parse_warning)
    # ページを1枚でも取得できたか。build_data の「0件で上書きしない」判定に使う
    set_meta(conn, "fetch_ok", "1" if pages_fetched > 0 else "0")
    set_meta(conn, "collect_complete", "1" if complete else "0")
    set_meta(conn, "collect_failures",
             str(fetch_failures + parse_failures + save_failures))
    conn.commit()
    conn.close()
    log(f"収集完了: 取得 {total_seen}件 / 新規 {total_new}件")
    if require_complete and not complete:
        raise CollectionIncomplete(
            "公開用の収集が不完全です（取得失敗%d件・解析失敗%d件・保存失敗%d件・解析警告%s）"
            % (fetch_failures, parse_failures, save_failures,
               "あり" if parse_warning else "なし"))
    return total_seen


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=1, help="各キーワードの取得ページ数")
    args = ap.parse_args()
    print(f"[{now_jst():%H:%M:%S}] 収集開始 …")
    collect(pages=args.pages)
