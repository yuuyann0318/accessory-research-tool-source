# 相場表の family（画像で見分けられない集合）判断メモ

- `web/soba.json` の `family` は「出品画像1枚だけ見て区別できない集合」の代表 id。画像判定はこの単位で Google と AI の一致を見る。
- 既定は **自分自身の id**（画像で見分けられるものは分ける）。下に書いたものだけが例外＝複数エントリを束ねた族。
- 代表 id は族のメンバーのうち配列で最初に現れるものを使う（`family` は必ず実在の id を指す）。
- 迷ったら**束ねる**。細かく分けて外すより、束ねて相場レンジが広くなるほうが被害が小さい（本人の要望「精度大事。変な商品・勘違いした商品が出がち」）。

## 束ねた族（9エントリ → 8族に集約・70件中61族）

| family | メンバー | 束ねた理由 |
|---|---|---|
| `open-heart` | open-heart / open-heart-xs-11mm / open-heart-xs-7mm | モチーフが同一で違いはサイズだけ。基準物の写らない商品写真では 7mm/11mm/無印を判別できない |
| `return-to-tiffany-heart` | return-to-tiffany-heart / rtt-heart-ball-chain | ハートタグは同じで差はチェーン種別。ペンダント部だけの写真が多くチェーンが写らないことがある |
| `infinity-narrow` | infinity-narrow / infinity-wide | 差は線の太さだけ。比較対象が写らないと細め/太めを判定できない |
| `sig-cross-combi-x` | sig-cross-combi-x / sig-cross-combi | どちらもシルバー×ゴールドのコンビ。X 有無の差が写真の角度・光でつぶれる |
| `narrow-ring` | narrow-ring / classic-band-ring | どちらも無地バンド。指に嵌めていない写真では幅（＝価格差）を測れない |
| `hook-and-eye-bracelet` | hook-and-eye-bracelet / hook-and-eye-rare | 「希少」の差が外形に出ず、通常品と同じに写る |
| `heart-tag-bracelet` | heart-tag-bracelet / rtt-heart-bracelet | どちらもハートタグ付きブレスレット。刻印が読めないと同一に見える |
| `bamboo-large-earrings` | bamboo-large-earrings / bamboo-small-earrings | 差はフープ径だけ。白背景の単体写真では大小を判定できない |

## 分けたまま残した（紛らわしいが画像で区別できるもの）

- `interlocking` / `interlocking-triple`: 輪の本数は数えられる。
- `loving-heart-ring` / `triple-loving-heart-ring`: ハートの数は数えられる。
- `hook-and-eye-ring` / `hook-and-eye-double-ring`: バンドが1本か2本かは見える。
- `signature-cross` / `sig-cross-combi-x`: 単色シルバーか2色コンビかは色で分かる。
- `rope-double-heart` / `rope-double-heart-combi`: 同上（2色かどうか）。
- `venetian` / `id-venetian`: ID プレートの有無が見える。
- `rtt-blue-heart`: ブルーエナメルの色で一目で分かる。
- `grooved-ring`: 溝が見えるので無地バンド族には入れない。
- `narrow-bar-hook` / `narrow-hoop-earrings`: バーとフープで形が違う。
- カテゴリ（ネックレス/リング/ブレス/ピアス）が違うものは常に別族（例: `open-heart` と `open-heart-ring` と `open-heart-earrings`）。

## aliases の原則

- `aliases` は Google の候補名・ページ題名を family へ写像するための別名（英名・略称・別表記）。**第1弾ではタイトル照合には使わない**（`match_soba` は `jp` だけを見る）。
- **族をまたぐ総称は入れない**。「Return to Tiffany」「RTT」「T&Co」のようなライン全体の総称は複数 family に割れるため、`soba.alias_index()` が fail-closed で落とす（= 使われない）。ティファニーかどうかの判定は別経路（`google_is_tiffany`）で行う。
- 総称にあたる語（例: 「Infinity Pendant」「Bamboo Earrings」）は族の代表エントリにだけ置く。
