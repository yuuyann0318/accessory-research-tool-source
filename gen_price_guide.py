#!/usr/bin/env python3
"""web/soba.json → web/price_guide.js を生成する（相場表の単一ソース化）。

相場表のデータは web/soba.json だけが正。price_guide.js はその生成物で、
フロント（web/index.html）が <script src="price_guide.js"> で読む。
Python 側（soba.py）も同じ web/soba.json を読むので、JS と Python の相場表が
二重管理にならない。

使い方:
    python3 -I gen_price_guide.py            # 生成して web/price_guide.js を置換
    python3 -I gen_price_guide.py --check    # 生成結果と現ファイルを比較（差分あれば終了コード1）
    python3 -I gen_price_guide.py --out PATH # 任意の場所へ出力（置換しない）

注意: web/price_guide.js は launchd（com.sedori.yahoo.publish）が30分毎に
そのまま GitHub Pages へ公開する。壊れた中間状態を1秒でも置かないため、
書き込みは一時ファイル → os.replace の原子的置換にしている。
"""
import argparse
import difflib
import json
import os
import stat
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:  # python3 -I ではスクリプトの場所が sys.path に入らない場合がある
    sys.path.insert(0, BASE_DIR)

import soba  # noqa: E402  （相場表の検証を一本化するため）

SOBA_JSON = soba.SOBA_JSON
OUT_JS = os.path.join(BASE_DIR, "web", "price_guide.js")

HEADER = """/* ティファニー メルカリ相場ガイド（生徒配布の価格表データ）
   タイトル照合・相場レンジ解析つき。ダッシュボードの相場表パネル＆狙い目判定に使う。
   ※このファイルは gen_price_guide.py による自動生成。直接編集禁止。元は web/soba.json */
"""

# ↓ ここから下は web/price_guide.js（2026-10-19 時点）から文字どおりコピーしたもの。
#   挙動を変えないため、整形も含めて手を入れないこと。
TAIL = r"""const CAT_LABEL = {necklace:"ネックレス", ring:"リング", bracelet:"ブレスレット", earring:"ピアス"};

// 相場文字列 → {min,max}
function sobaRange(s){
  const n = (s.match(/[\d,]+/g)||[]).map(x=>parseInt(x.replace(/,/g,""),10));
  if(!n.length) return null;
  return {min:n[0], max:n[n.length-1]};
}

// タイトルから最も具体的に一致する相場エントリを探す（号数があればリング優先）
// 暴発防止：一致した語の合計が4文字以上の「特徴的な一致」のみ採用（「キス」等2文字単独はマッチ無効）。
function matchSoba(title, hasSize){
  const t=(title||"").replace(/\s+/g,"");
  let best=null, bestLen=0;
  for(const e of SOBA){
    const words=e.jp.split(/\s+/).filter(Boolean);
    if(words.some(w=>w.length<2 || !t.includes(w))) continue;  // 全語含むものだけ
    const joinedLen=words.join("").length;
    if(joinedLen<4) continue;                                  // 短すぎる一致は無効（誤マッチ防止）
    const bonus=(hasSize && e.cat==="ring")?100:0;
    const score=joinedLen+bonus;
    if(score>bestLen){ bestLen=score; best=e; }
  }
  return best;
}
"""


def load_entries(path=SOBA_JSON):
    """web/soba.json を読む。soba.load_soba の検証を通すので、id 重複・キー欠け・
    存在しない family を含む相場表からは公開ファイルを生成しない（fail-closed）"""
    return soba.load_soba(path)


def render(entries):
    """相場表エントリ列 → price_guide.js の中身（文字列）"""
    lines = [HEADER, "const SOBA = [\n"]
    for e in entries:
        lines.append("  " + json.dumps(e, ensure_ascii=False) + ",\n")
    lines.append("];\n")
    lines.append("\n")
    lines.append("const SOBA_BY_ID = Object.fromEntries(SOBA.map(e=>[e.id,e]));\n")
    lines.append("\n")
    lines.append(TAIL)
    return "".join(lines)


def write_atomic(path, text):
    """一時ファイル → os.replace。公開対象ファイルを壊れた状態で置かないため"""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".price_guide.", suffix=".js.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        # mkstemp は 0600。既存ファイルの権限（無ければ 0644）に合わせてから置換する
        mode = 0o644
        if os.path.exists(path):
            mode = stat.S_IMODE(os.stat(path).st_mode)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description="web/soba.json から web/price_guide.js を生成")
    ap.add_argument("--check", action="store_true",
                    help="生成結果と現在の web/price_guide.js を比較するだけ（差分があれば終了コード1）")
    ap.add_argument("--out", default=None, help="出力先（既定: web/price_guide.js）")
    ap.add_argument("--soba", default=SOBA_JSON, help="入力の相場表 JSON")
    a = ap.parse_args(argv)

    text = render(load_entries(a.soba))

    if a.check:
        target = a.out or OUT_JS
        try:
            with open(target, encoding="utf-8") as f:
                current = f.read()
        except FileNotFoundError:
            print("ERROR: %s が無い" % target, file=sys.stderr)
            return 1
        if current == text:
            return 0
        diff = difflib.unified_diff(
            current.splitlines(keepends=True), text.splitlines(keepends=True),
            fromfile=target + " (現在)", tofile="generated (web/soba.json より)")
        sys.stderr.writelines(diff)
        return 1

    write_atomic(a.out or OUT_JS, text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
