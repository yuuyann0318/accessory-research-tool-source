# アクセコンサル・仕入れリサーチ｜運用とソースの引き継ぎ

改善レビュー用の公開スナップショットとして始まったリポジトリです。現在は、本番の作業フォルダをこのリポジトリにつなぎ、ここでの変更をPR経由で本番に届ける形への移行を進めています（経緯と流れは [docs/specs/001](docs/specs/001-spec-workflow-and-deploy-path.md)）。ここにマージしただけでは [現在の公開画面](https://yuuyann0318.github.io/sedori-dashboard/) は変わりません。移行後は、運用者がプルしたあとの定時処理で反映されます。まず下の「安全に試す」を実行すれば、ヤフオクへのアクセスやAI利用なしで確認できます。

変更は、PRごとに [docs/specs/](docs/specs/README.md) へ仕様書を置いてから行います。

## 1. 稼働している仕組み

```text
MacBook Air の LaunchAgent（30分間隔、ログインユーザーで実行）
  → publish.command（作業パスごとの排他ロック）
     → build_data.py --collect --pages 2 --require-complete-collect
        → collector.py：keywords.txt → ヤフオク検索HTML → 抽出 → SQLite
        → image_judge.py：必要時のみ画像のライン判定（出荷ゲートあり）
        → PC用 data.json / スマホ用 data.mobile.json
     → _publish の Git 作業コピーへ配布4ファイルのみコピー
     → 通常の git push（main）
     → GitHub Pages が main / ルートを配信
```

- 公開先は [sedori-dashboard](https://github.com/yuuyann0318/sedori-dashboard)。照合時の main は `2cbf02ed56f3fce0114f0aaa50fe8b580f4e8212`。公開HTML・Airの `web/index.html`・Airの `_publish/index.html` は同一バイト。公開用のデータ更新で main のコミットは進みます。
- [デザイン別版](https://github.com/yuuyann0318/sedori-dashboard-redesign) は別リポジトリ、別URLのUI。元のデータに依存しますが、指定された公開ページの稼働コードと混同していません。
- 稼働原本は macOS の専用作業フォルダにあります。利用者は自分の端末で任意のフォルダにクローンできます。本番の作業フォルダをこのリポジトリにつなぐ作業は、専用の移行手順（[docs/specs/001](docs/specs/001-spec-workflow-and-deploy-path.md) の 3.3）でだけ行ってください。それ以外の方法で、本リポジトリを公開処理の作業コピーや配信元にしないでください。

## 2. どこを読めば何が分かるか

| 知りたいこと | ファイル |
|---|---|
| 取得対象、取得間隔、ページ構造、例外 | `collector.py`。キーワード1行1語句。現在の検索結果から `__NEXT_DATA__` を優先し旧HTMLにフォールバック。検索の特集枠を混ぜずフリマを除外。SQLiteへUPSERT、終了・再収集データは保持条件で整理。 |
| DB→画面の契約 | `build_data.py`。本番は収集の完了を必須とし、不完全な取得で配布ファイルを差し替えない。スマホ版は新着最大1,500件と、終了まで26時間以内の出品（画面の「24時間以内」に更新の間隔ぶんの余裕を足したもの）、フィールドを圧縮。JSONに `generated_at`、`last_run`、`warning`、`keywords`、`keyword_counts`、`total`、`items` 等。 |
| 画像AI | `image_judge.py`、`validate_judge.py`、`tools/start_validation_detached.py`。候補ラインを絞ってClaude（稼働設定はSonnet）とGeminiの票を照合。Codex主票はコード上の別経路。版はv3、違う版・主票は公開対象外。出荷ゲート、信頼度、予算、429対応、検証とカナリアはここで管理。商品の真贋を判定するものではありません。 |
| メルカリ相場 | `web/soba.json`（相場マスター）、`soba.py`（照合）、`gen_price_guide.py`（公開JS生成）、`docs/soba_families.md`。相場は参考値です。定時ジョブはメルカリの最新売却価格を毎回取得しません。 |
| 公開ページの表示 | `web/index.html` に画面/CSS/JS。PC・スマホで別のJSONを取得。お気に入り、絞り込み、入札予約リンク、利益の目安を表示。外部サイト上の入札はこの定時処理の対象外。 |
| ローカル利用との違い | `server.py`、`start.command`、`start.bat`。ローカルサーバーは127.0.0.1:8765。静的PagesにはPythonサーバーや管理ルートはありません。 |
| 何が実際に公開されるか | `publish.command`。index.html、price_guide.js、data.json、data.mobile.json の4つだけ。別ファイルがステージ済みなら停止。pushだけ失敗した場合は次回の正常処理で未送信コミットを再送。 |
| 古い導入経路 | 旧トンネルや初期セットアップは現行のデータ更新に不要で、公開版には含めていません。現行ジョブは `ops/` のテンプレートを参照してください。 |

## 3. 安全に試す（本番・外部通信・AI課金なし）

macOSで Python 3.9以降（照合時は3.9.6）、Git、Node.js（JS照合用）を用意。pipパッケージは不要です。このリポジトリを単独にクローンしてから実行します。

```bash
python3 -I -B -m unittest discover -s tests
python3 -B gen_price_guide.py --check
python3 -B tools/seed_review_demo.py
python3 -m http.server 8766 --bind 127.0.0.1 --directory web
```

ブラウザで `http://127.0.0.1:8766/`。幅を狭くして再読み込みするとスマホ用JSONを確認できます。デモは仮データで、外部リンクは開かないでください。既存DB・出力があればデモ生成を拒否します。終了は Ctrl+C。

取得HTMLの原本は第三者ページの実キャプチャのため同梱していません。未提供ならその原本に依存するテストのみskipし、合成入力・モデル応答fixture・従来HTML・配布ガードは動きます。実商品データの相場突合も独立したテストとして扱います（未同梱ならskip）。運用端末の隔離コピーで許可済み原本を使うと507件すべて成功。レビュー用の収録ファイルのみでは484件実施対象、479件成功・5件skip。テスト側のみ日時の固定・実データ分離を行い、稼働ソースは変更していません。AI主票・Geminiの本番呼び出し、入札、publishはこのレビュー手順に含みません。

## 4. Mac側の運用情報

| 項目 | 実態／引継ぎ |
|---|---|
| 起動 | `~/Library/LaunchAgents/com.sedori.yahoo.publish.plist`。Label同名、引数は `/bin/bash <作業フォルダ>/publish.command`、WorkingDirectoryはローカル正本、StartInterval=1800秒、RunAtLoad=false（実機設定）。編集しない参照用テンプレートは `ops/`。実行環境のPATHは対話シェルと別物なのでPython、Git、Claudeの実体は移管先で個別に確認。 |
| 見る順 | ①公開JSONの `last_run` と `generated_at` ② `logs_publish.txt` の最後の開始・終了・エラー ③ LaunchAgent状態 ④ `_publish` のローカル・remote HEADと差分。スリープ・電源断時の更新保証はないため、復帰後は公開JSONまで見て判断。 |
| 収集条件 | `keywords.txt` が直接の運用入力、空欄と `#` 行は読み飛ばし。現行コードでは取得間隔の定数は2.5秒＋最大1.5秒の揺らぎ、終了後12時間・最終確認から3日・終了時刻不明は1時間などの保持条件があります。レビューには記法の例を収録。現場でキーワードを変える場合、別環境で少数ページを検証した後に本番へ。 `keywords_discovery.txt` は近接資料で定時処理の直接入力ではありません。 |
| 状態 | `db.sqlite` とWAL、`state/`（ゲート・利用量・カナリア等）、`cache/soba_ref/` / `web/img/soba/`（見本画像の候補）・ログ・`_publish/.git` は端末側。バックアップは生DBの単体コピーではなくSQLiteの整合したバックアップを利用。古い `items.db` は現行コードのDBでありません。 |
| 認証 | Geminiは `secrets/gemini_api_key.txt`、Claude/Codex・Gitはそれぞれその端末の正規の認証。キー、セッション、管理用トークン、認証付きremoteは移さない。レビューには不要。本番移管の際は管理者が正規手順で付与。 |
| 更新が止まったら | 不完全取得は旧配信を維持する設計。取得エラーと真正0件を分け、再実行前に開いている実行とネットワークを確認。push失敗なら未送信コミットと相手先を照合し、force pushしない。AIの異常は判定の公開有無とサイト更新の有無を分けて確認。 |

## 5. レビューで優先して見てほしい点

1. 一部キーワードの取得失敗で全体更新を止める安全性を保ちつつ、失敗対象・鮮度を可視化できないか。
2. 収集・画像AI・ビルド・配信の成功を分け、PC／スマホの配布差分と元データを追いやすくできないか。
3. 運用端末が停止したときも、二重実行なしで引き継ぐために何を外出し・設定化すべきか。まず読み取りまたは手元のfixtureで提案し、既存のジョブと公開先は変更しない（本番への反映経路の変更は [docs/specs/001](docs/specs/001-spec-workflow-and-deploy-path.md) を参照）。

## 6. 収録範囲・共有上の注意

`ops/SOURCE-SHA256.txt` に稼働ソースの照合用ハッシュ。生成物としての公開JSON、実DB、業務ログ、認証情報、AI参照用の実画像、第三者の検索HTML丸ごと、バイナリ、現在使っていない旧スクリプト、旧履歴やバックアップは含めません。この公開版はGitHubへのログインなしで閲覧できます。非公開の詳細版と本番環境は別管理です（本番の作業フォルダをこのリポジトリにつなぐ移行については [docs/specs/001](docs/specs/001-spec-workflow-and-deploy-path.md) を参照）。元のGitHub Pagesへの書込み、公開設定・定期ジョブ・本番データ変更はしていません。
