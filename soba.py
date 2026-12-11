#!/usr/bin/env python3
"""相場表（web/soba.json）を Python から読む・タイトル照合する（標準ライブラリのみ）。

なぜあるか:
  ダッシュボードのタイトル照合は JS の matchSoba（web/price_guide.js）だけが持っていた。
  画像判定は「タイトルでライン判定できない出品」だけを対象にするため、同じ判定を
  Python 側でも行う必要がある。相場表の実体は web/soba.json に一本化し、
  JS 側は gen_price_guide.py で生成、Python 側はこのモジュールが読む。

match_soba は web/price_guide.js の matchSoba を逐語移植したもの（挙動を変えない）。
JS 側と結果が一致することは tests/test_soba_parity.py が node で実測して担保する。
"""
import json
import os
import re
import unicodedata

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SOBA_JSON = os.path.join(BASE_DIR, "web", "soba.json")

REQUIRED_KEYS = ("id", "en", "jp", "cat", "family", "aliases", "price", "point", "img")
# 文字列で空でないことを要求する項目（ここが壊れるとブラウザ側 matchSoba が例外で止まる）
TEXT_KEYS = ("en", "jp", "cat", "price", "point", "img")
CATEGORIES = ("necklace", "ring", "bracelet", "earring")

# JS の \s（u フラグ無し）が一致する文字集合をそのまま再現する。
# Python の \s とは差がある（Python は \x1c-\x1f/\x85 を含み ﻿ を含まない）ため明示。
_JS_WS = ("[\t\n\v\f\r \u00a0\u1680\u2000-\u200a"
          "\u2028\u2029\u202f\u205f\u3000\ufeff]+")
_JS_WS_RE = re.compile(_JS_WS)

# normalize() で落とす記号（alias 照合用。空白は別途すべて落とす）
_DROP_CHARS = set(".,:;!?'’`\"“”()[]{}<>/\\|-‐–—_~・･、。+*#·")

_cache = {}


def _utf16_len(s):
    """JS の String.length（UTF-16 コード単位数）に合わせた長さ"""
    return len(s.encode("utf-16-le")) // 2


def _validate(entries, path):
    if not isinstance(entries, list) or not entries:
        raise ValueError("%s: 配列でないか空" % path)
    seen = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            raise ValueError("%s: [%d] が dict でない" % (path, i))
        for k in REQUIRED_KEYS:
            if k not in e:
                raise ValueError("%s: [%d] に %s が無い" % (path, i, k))
        if not isinstance(e["id"], str) or not e["id"]:
            raise ValueError("%s: [%d] の id が不正" % (path, i))
        if e["id"] in seen:
            raise ValueError("%s: id 重複 %s" % (path, e["id"]))
        seen.add(e["id"])
        if not isinstance(e["aliases"], list) or any(not isinstance(a, str) for a in e["aliases"]):
            raise ValueError("%s: [%d] の aliases が文字列配列でない" % (path, i))
        for k in TEXT_KEYS:
            if not isinstance(e[k], str) or not e[k].strip():
                raise ValueError("%s: [%d] の %s が空でない文字列でない" % (path, i, k))
        if e["cat"] not in CATEGORIES:
            raise ValueError("%s: [%d] の cat が不正: %r" % (path, i, e["cat"]))
        if not isinstance(e["family"], str) or not e["family"]:
            raise ValueError("%s: [%d] の family が不正" % (path, i))
    for e in entries:
        if e["family"] not in seen:
            raise ValueError("%s: family %s が存在しない id を指している" % (path, e["family"]))
    return entries


def load_soba(path=None):
    """web/soba.json を読んで検証済みのリストを返す（mtime でキャッシュ）。

    戻り値は共有キャッシュなので呼び出し側で書き換えないこと。
    """
    path = os.path.abspath(path or SOBA_JSON)
    st = os.stat(path)
    sig = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    with open(path, encoding="utf-8") as f:
        entries = json.load(f)
    _validate(entries, path)
    _cache[path] = (sig, entries)
    return entries


def _entries(entries=None):
    return load_soba() if entries is None else entries


def match_soba(title, has_size=False, entries=None):
    """タイトルから最も具体的に一致する相場エントリを返す（無ければ None）。

    web/price_guide.js の matchSoba の逐語移植:
      - タイトルの空白（JS の \\s 相当）をすべて除去して比較
      - エントリ jp を空白で分割した全語を含むものだけ候補
      - 1文字の語が含まれる jp は候補外（w.length<2）
      - 語の合計が4文字未満は不採用（「キス」等の誤マッチ防止）
      - 号数ありならリングに +100
      - スコアが厳密に大きいときだけ更新＝同点は配列順で先勝ち
    """
    t = _JS_WS_RE.sub("", title or "")
    best = None
    best_len = 0
    for e in _entries(entries):
        words = [w for w in _JS_WS_RE.split(e["jp"]) if w]
        if any(_utf16_len(w) < 2 or w not in t for w in words):
            continue
        joined_len = _utf16_len("".join(words))
        if joined_len < 4:
            continue
        bonus = 100 if (has_size and e["cat"] == "ring") else 0
        score = joined_len + bonus
        if score > best_len:
            best_len = score
            best = e
    return best


def family_of(entry_id, entries=None):
    """id → family（画像で見分けられない集合の代表 id）。未知の id は None"""
    for e in _entries(entries):
        if e["id"] == entry_id:
            return e["family"]
    return None


def normalize(s):
    """alias 照合用の正規化: NFKC（全角英数→半角）→ & を and → 小文字化 → 空白・記号除去"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = s.replace("&", "and")
    s = s.lower()
    return "".join(ch for ch in s if ch not in _DROP_CHARS and not ch.isspace())


def alias_index(entries=None):
    """正規化した別名 → family の辞書。

    対象は aliases + en + jp。複数の family に割れる別名は**採用しない**（誤判定を出さない
    ための fail-closed。例: 「Return to Tiffany」のようなライン全体の総称）。
    """
    buckets = {}
    order = []
    for e in _entries(entries):
        for raw in [e["en"], e["jp"]] + list(e.get("aliases") or []):
            key = normalize(raw)
            if not key:
                continue
            if key not in buckets:
                buckets[key] = set()
                order.append(key)
            buckets[key].add(e["family"])
    return {k: next(iter(buckets[k])) for k in order if len(buckets[k]) == 1}
