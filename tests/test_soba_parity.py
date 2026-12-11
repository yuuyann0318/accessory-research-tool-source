"""JS の matchSoba（web/price_guide.js）と Python の match_soba（soba.py）の一致を実測する。

node で price_guide.js を vm に読み込み、実データ由来 200 件＋境界ケース 20 件の
タイトルに matchSoba を当て、Python 版の結果 id と完全一致することを確認する。
node が無い環境では skip（CI 無しのローカル運用のため）。

実行:
    python3 -I -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TESTS_DIR)
if BASE_DIR not in sys.path:  # python3 -I では cwd が sys.path に入らないため明示
    sys.path.insert(0, BASE_DIR)

import soba  # noqa: E402

PRICE_GUIDE_JS = os.path.join(BASE_DIR, "web", "price_guide.js")
DATA_JSON = os.path.join(BASE_DIR, "web", "data.json")
REAL_LIMIT = 200

# 境界ケース（title, 号数あり）。JS 側の分岐を一通り踏む。
SYNTHETIC = [
    ("ティファニー キス ネックレス", False),              # 2文字語 → 不採用
    ("ティファニー カデナ ペンダント", False),            # 3文字語 → 不採用
    ("ティファニー オープンハート ネックレス 美品", False),
    ("ティファニー オープンハート リング 13号", True),    # 号数あり → リング +100
    ("ティファニー オープンハート リング 13号", False),
    ("ティファニー オープンハート 11mm", False),
    ("ティファニー　オープンハート　11mm", False),        # 全角空白
    ("ティファニー オープンハート 7mm ペンダント", False),
    ("ティファニーインフィニティ細めネックレス", False),   # 空白なし
    ("インフィニティ 太め", False),
    ("ティファニー ナロー リング 10号", True),
    ("ティファニー ナロー フープ ピアス", False),
    ("ティファニー リターントゥーハート ボールチェーン", False),
    ("ティファニー ハートタグ ブレスレット 925", False),
    ("ティファニー シグネチャークロス コンビ X", False),   # 1文字語 X は候補外
    ("", False),
    ("ティファニー 指輪", True),                          # 該当なし
    ("ティファニー フック＆アイ リング 11号", True),
    ("ティファニー ティアドロップ リング ピアス セット", False),  # 同点 → 配列順先勝ち
    ("ティファニー ビーンズ ピアス", False),
]

# price_guide.js を vm で評価し、cases に matchSoba を当てて id 列を返す
DRIVER_JS = r"""
const fs = require('fs'), vm = require('vm');
const code = fs.readFileSync(process.argv[2], 'utf8');
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const sandbox = { cases: cases, out: null };
vm.createContext(sandbox);
vm.runInContext(
  code + "\n;out = cases.map(c => { const r = matchSoba(c[0], c[1]); return r ? r.id : null; });",
  sandbox);
process.stdout.write(JSON.stringify(sandbox.out));
"""


def _node_bin():
    return shutil.which("node")


def _real_cases():
    try:
        with open(DATA_JSON, encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except (OSError, ValueError):
        return []
    return [(it.get("title"), it.get("ring_size") is not None) for it in items[:REAL_LIMIT]]


class SobaParityTest(unittest.TestCase):
    def test_synthetic_boundaries(self):
        self._assert_parity(SYNTHETIC)

    def test_real_data_parity(self):
        real = _real_cases()
        if len(real) < 100:
            self.skipTest("The review snapshot does not include live data (100+ rows required)")
        self._assert_parity(real)

    def _assert_parity(self, cases):
        node = _node_bin()
        if not node:
            self.skipTest("node が無い（parity は実測できないので skip）")

        tmp = tempfile.mkdtemp(prefix="soba_parity_")
        try:
            driver = os.path.join(tmp, "driver.js")
            payload = os.path.join(tmp, "cases.json")
            with open(driver, "w", encoding="utf-8") as f:
                f.write(DRIVER_JS)
            with open(payload, "w", encoding="utf-8") as f:
                json.dump([list(c) for c in cases], f, ensure_ascii=False)
            proc = subprocess.run([node, driver, PRICE_GUIDE_JS, payload],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            js_ids = json.loads(proc.stdout.decode("utf-8"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        self.assertEqual(len(js_ids), len(cases))
        py_ids = []
        for title, has_size in cases:
            e = soba.match_soba(title, has_size)
            py_ids.append(e["id"] if e else None)

        diffs = [(i, cases[i][0], cases[i][1], js_ids[i], py_ids[i])
                 for i in range(len(cases)) if js_ids[i] != py_ids[i]]
        self.assertEqual(diffs, [], "JS と Python の matchSoba がずれている: %r" % (diffs[:5],))
        # 全部 None だと「一致」に意味が無いので、実際に判定が出ていることも見る
        self.assertGreater(len([x for x in py_ids if x]), 0)


if __name__ == "__main__":
    unittest.main()
