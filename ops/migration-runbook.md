<!-- この文書は、claude.ai 上の手順書ページ（https://claude.ai/artifact/J4cDJm1JteFC1LxBGSrH4m 、共有された人だけが開ける）と同じ内容です。どちらかを直すときは、同じPRで両方を直します。経緯は docs/specs/001-spec-workflow-and-deploy-path.md を参照。 -->

# 本番フォルダのGit移行手順書

定期実行で動いている本番の作業フォルダを GitHub のリポジトリにつなぎ、以後は「プルするだけで、次の定時処理で本番に反映」できる状態にします。既存のファイルは1つも上書きせず、DB・キー・キーワードもそのまま残します。

- つなぐ先：**yuuyann0318/accessory-research-tool-source**（コミット `53ac45d` に固定してつなぎ、そのあと main をプルで受け取る）
- 所要：**約20〜30分**（うち公開処理の待ち 5〜15分）
- 定時処理の停止：**最大30分**（1〜2回とばす）

## このページを実行するAIへ

- 1から順に実行し、各段階の**出力をそのまま**人間に見せてから次へ進んでください。
- 「止まる条件」に1つでも当たったら、**その場で止めて報告**してください。自分で判断して回避・修正・削除はしないでください。
- 各コマンド欄は、それだけで完結するように書いてあります。欄ごとにそのまま実行してください。
- 次のものは変更・削除・送信しないでください：`db.sqlite`、`secrets/`、`state/`、`keywords.txt`、`_publish/`、LaunchAgent の plist、GitHub のリポジトリ設定。作業フォルダではコミットも push もしません（このフォルダは受け取るだけにします）。
- バックアップには認証情報が含まれます。外部に送ったり、共有したりしないでください。
- 迷ったら「何もせずに報告」が正解です。定時処理が止まっているだけなら、公開ページは最後の状態のまま表示され続けるので安全です。

## リスクを最小にする進め方

実行するかどうか、いつ実行するかを決めるのは本番の持ち主（人間）です。AIは次の3つの区切りを守ってください。

**区切り1：段階1だけ実行して報告**：読むだけで、何も変えません。結果を人間に見せ、**「続けてよい」と言われるまで段階2に進まない**でください。

**区切り2：段階2〜7は続けて一気に**：人間が画面を見ていられる時間に行います（目安30分）。途中で長く空けないでください。中断したら、下の「緊急時の対処①」で定時処理だけ再開します。

**区切り3：段階8で報告**：結果を人間に渡して終わりです。移行後の最初のプルは、依頼元から連絡があるまで行いません。

## 起こりうることと、その影響

公開ページに影響が出うるのは段階7の公開処理だけで、これはふだん30分ごとに動いているものと同じ処理です。手順の中で、公開中のページや DB を書き換える操作はありません。

| 起きること | 影響 | 対処 |
|---|---|---|
| 途中で止まった・中断した・分からなくなった | 定時処理が止まったまま。ページは表示されるが更新されない | 緊急時の対処①で再開し、報告 |
| 段階5で「足りないファイル以外の差分」が出た | なし（何も上書きしていない） | 止めて報告。緊急時の対処①で再開してよい |
| 段階6のテストが失敗した | なし（本番のコードは変わっていない） | 止めて報告。緊急時の対処①で再開してよい |
| 段階7の公開処理がエラーになった | 更新が止まる。ページは前回の状態のまま | ログを報告。移行前のログ（バックアップ内の logs_publish.txt）にも同じエラーがあったか確認 |
| 公開ページの表示がおかしくなった | 受講生が使えない | 緊急時の対処② |
| DB が壊れた・消えた | 集めた出品データが失われる | 緊急時の対処③ |
| どうしても元に戻らない | — | 緊急時の対処④（移行前のフォルダに丸ごと戻す） |
| 途中で Mac がスリープ・電源断した | 途中で止まる | 起動後に段階1から。すでに .git があれば報告 |

## 段階1 事前確認（読むだけ）

本番の作業フォルダの場所、まだGitにつながっていないこと、公開処理が動いていないことを確かめます。何も変更しません。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
echo "作業フォルダ: $DIR"
PROG="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:1' "$PLIST")"
[ "$(dirname "$PROG")" = "$DIR" ] && echo "起動スクリプトの場所: 一致" || echo "注意: 起動スクリプト（$PROG）が作業フォルダと別の場所"
case "$DIR" in "$HOME/Documents"*|"$HOME/Desktop"*|*"Mobile Documents"*|*CloudStorage*) echo "注意: 同期されうる場所です。iCloud 等の同期の有無を人間に確認";; esac
[ -e "$HOME/.sedori-last-backup" ] && echo "注意: 以前のバックアップ記録あり（$(cat "$HOME/.sedori-last-backup")）"
git --version
git -C "$DIR" rev-parse --show-toplevel 2>&1   # 期待: not a git repository
ls -la "$DIR"
launchctl print "gui/$(id -u)/com.sedori.yahoo.publish" | grep -E 'state =|last exit code'
pgrep -fl '[p]ublish\.command|[b]uild_data\.py' || echo "公開処理: 実行中なし"
tail -n 5 "$DIR/logs_publish.txt"
```

**期待する結果**

- 作業フォルダのパスが出る
- Git は「not a git repository」
- `db.sqlite`・`publish.command`・`_publish` がある
- 「公開処理: 実行中なし」

**ここで一度止まり、結果を人間に見せて「続けてよい」をもらってから段階2へ**

**止まる条件**

- 作業フォルダがすでに Git 管理（パスが表示される）→ `git -C "$DIR" remote -v` と `git -C "$DIR" status` の結果を添えて報告
- 公開処理が実行中 → 終わるまで待ってやり直す（強制終了しない）
- plist が無い・パスが取れない
- 「注意: 起動スクリプト…が作業フォルダと別の場所」と出た
- 「注意: 以前のバックアップ記録あり」と出た（やり直しの可能性があるため、状況を報告）
- 「注意: 同期されうる場所です」と出た → iCloud Drive（デスクトップと書類の同期）などで同期されていないか人間に確認。同期されているなら進まない（.git が壊れる恐れ）

## 段階2 定時処理を止める

作業中に30分ごとの公開処理が割り込まないよう、LaunchAgent を一時的に外します。plist ファイル自体はそのまま残ります。

```bash
if pgrep -fl '[p]ublish\.command|[b]uild_data\.py'; then
  echo "公開処理が実行中のため中止。終わってからやり直してください"
else
  launchctl bootout "gui/$(id -u)/com.sedori.yahoo.publish"
  launchctl print "gui/$(id -u)/com.sedori.yahoo.publish" 2>&1 | head -1 # 期待: Could not find service
fi
```

**期待する結果**：「Could not find service」と出る（＝止まった）

**止まる条件**：「実行中のため中止」と出た、または bootout がエラーになった

## 段階3 バックアップ

念のため、フォルダ全体をホームフォルダに控えます。DB はファイルの単純コピーだと壊れることがあるため、SQLite のバックアップ機能で書き出します。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
(
  set -e
  [ ! -e "$HOME/.sedori-last-backup" ] || { echo "以前のバックアップ記録があるため中止（やり直しの可能性）。人間に報告"; exit 1; }
  [ -s "$DIR/db.sqlite" ] || { echo "db.sqlite が見つからないため中止"; exit 1; }
  BK="$HOME/sedori-backup-$(date +%Y%m%d-%H%M%S)"
  mkdir -m 700 "$BK"
  /usr/bin/python3 - "$DIR/db.sqlite" "$BK/db.sqlite" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); src.close()
print("DB backup:", dst.execute("PRAGMA integrity_check").fetchone()[0]); dst.close()
PY
  rsync -a --exclude 'db.sqlite' --exclude 'db.sqlite-wal' --exclude 'db.sqlite-shm' "$DIR/" "$BK/folder/"
  echo "$BK" > "$HOME/.sedori-last-backup"
  du -sh "$BK" "$BK/db.sqlite"; echo "バックアップ先: $BK"
)
```

**期待する結果**：「DB backup: ok」と、バックアップ先のパス・容量が出る

**止まる条件**：「中止」と出た、「DB backup: ok」以外が出た、エラーが出た、または DB の容量が明らかに小さい（数KBなど）

## 段階4 Gitにつなぐ（ファイルは書き換えない）

作業フォルダの中で Git を始め、GitHub の履歴を取り込みます。つなぐ先は、本番と同じ中身であることを確認済みの版（53ac45d）に固定します。あとから main に変更が入っていても、それは移行後のプルで受け取ります。`git reset`（オプションなし）は履歴と索引だけを合わせ、手元のファイルには触りません。リポジトリは公開なので、取得に認証は要りません。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
(
  cd "$DIR" || exit 1
  git init -b main &&
  git remote add origin https://github.com/yuuyann0318/accessory-research-tool-source.git &&
  git fetch origin main &&
  git reset -q 53ac45d905f1311e0392f4ca36c82647a6c1b8dd && # 本番と同じ中身の版に固定（main がこの先に進んでいても同じ）
  git branch --set-upstream-to=origin/main main &&
  echo "== .gitignore の状態（下の表で判断）" &&
  git status --porcelain -- .gitignore
)
```

最後の表示で、除外設定ファイル（`.gitignore`）を次のように扱ってください。

**「 D .gitignore」または何も出ない**：手元に無いか、同じ内容です。「 D」のときだけ、下を実行して置いてください。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
git -C "$DIR" checkout -- .gitignore && echo .gitignore >> "$(cat "$HOME/.sedori-last-backup")/added-files.txt"
```

**止まる条件**

- 「 M .gitignore」（手元に内容の違う .gitignore がある）→ `git -C "$DIR" diff -- .gitignore` を添えて報告
- git fetch などがエラーになった

## 段階5 差分を確かめる

手元のファイルが GitHub の内容と同じかを確かめます。内容・実行権限・ファイルの種類（シンボリックリンクなど）のどれかが違うファイルがあれば、上書きせずに止めます。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
(
  cd "$DIR" || exit 1
  echo "== 足りないファイル以外の差分（内容・権限・種類の違い。期待: なし）"
  git diff --name-status | grep -v '^D' || echo "なし"
  echo "== GitHubにあって手元に無いファイル（tests/ などが出るのは正常）"
  git diff --name-only --diff-filter=D | tee -a "$(cat "$HOME/.sedori-last-backup")/added-files.txt"
  echo "== 手元にだけあるファイル（消さない・登録しない）"
  git status --porcelain --untracked-files=all | grep '^??' || echo "なし"
)
```

**期待する結果**：「足りないファイル以外の差分」が「なし」。そのときだけ下を実行して、**足りないファイルだけ**を置きます（既存のファイルには一切触れません）。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
git -C "$DIR" diff --name-only --diff-filter=D -z | xargs -0 git -C "$DIR" checkout --
git -C "$DIR" status --short
```

表示が「??」で始まる行だけになれば完了です。

**止まる条件**

- 「足りないファイル以外の差分」に1つでも出た → `git -C "$DIR" diff --stat --summary` と `git -C "$DIR" diff` を添えて報告。下のコマンドは実行しない
- 「手元にだけあるファイル」は消さずに、一覧を報告に含める

## 段階6 テスト（本番フォルダの外で）

本番の DB や出力に触れないよう、一時フォルダに複製してからテストします。テストは外部通信も AI の呼び出しもしません。相場表の公開用JSが最新かどうかは、本番フォルダで確認だけします（書き換えません）。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
T="$(mktemp -d)"
git clone -q "$DIR" "$T/src" && (cd "$T/src" && /usr/bin/python3 -I -B -m unittest discover -s tests > "$T/test.log" 2>&1; echo "test exit: $?"; tail -n 4 "$T/test.log")
(cd "$DIR" && /usr/bin/python3 -I -B gen_price_guide.py --check; echo "check exit: $?")
rm -rf "$T"
```

**期待する結果**：「test exit: 0」とテストの最後が「OK」（skipped があっても可）、「check exit: 0」。定時処理と同じ /usr/bin/python3 で確かめます

**止まる条件**：test exit または check exit が 0 以外、FAILED や ERROR が出た → 段階7に進まず報告（定時処理は止まったまま）

## 段階7 定時処理を再開し、1回だけすぐ回す

LaunchAgent を元に戻し、本番と同じ環境で1回すぐに実行します。収集に数分かかります。終わったらログと、Git管理のファイルが変わっていないことを確かめます。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart "gui/$(id -u)/com.sedori.yahoo.publish"
echo "開始しました。完了まで待ちます…"; sleep 10
while pgrep -f '[p]ublish\.command|[b]uild_data\.py' >/dev/null; do sleep 20; done
tail -n 15 "$DIR/logs_publish.txt"
git -C "$DIR" status --short | grep -v '^??' || echo "Git管理のファイルに変更なし"
```

2〜3分おいてから、公開ページのデータ更新時刻を確かめます。

```bash
curl -fsS "https://yuuyann0318.github.io/sedori-dashboard/data.mobile.json?t=$(date +%s)" | python3 -c 'import json,sys; print(json.load(sys.stdin)["generated_at"])'
```

**期待する結果**

- ログの最後が「公開更新OK」、または「公開データに変更なし」の次に「送信待ちcommitなし」
- 「Git管理のファイルに変更なし」
- generated_at が今の時刻に近い

**止まる条件**

- ログにエラー・「公開停止」・「push失敗」が出た
- Git管理のファイルに変更が出た
- → いずれもログの最後30行を添えて報告。force push や再試行の工夫はしない

## 段階8 報告

次の形で人間に報告してください。人間はこれを依頼元にそのまま転送します。

```bash
【Git移行の結果】
完了 / 途中で停止（段階◯）
作業フォルダ: （パス）
バックアップ先: （パス）
段階5 足りないファイル以外の差分: なし / あり（一覧）
段階5 手元にだけあるファイル: （一覧）
段階6 テスト: OK（◯件、skip ◯件） / 失敗
段階7 ログ最後の行: （そのまま）
段階7 generated_at: （値）
git log --oneline -1: （値）
```

## うまくいかなかったときの戻し方

この移行で増えるのは `.git` フォルダと、段階4・5で置いたファイル（一覧はバックアップ内の added-files.txt）だけで、既存ファイルの中身・権限は変えていません。それらを消せば移行前と同じ状態に戻ります。DB などはそもそも触っていません。人間の了承を得てから実行してください。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
BK="$(cat "$HOME/.sedori-last-backup")"
if pgrep -fl '[p]ublish\.command|[b]uild_data\.py'; then echo "公開処理が実行中のため中止。終わってからやり直してください"; else
  launchctl bootout "gui/$(id -u)/com.sedori.yahoo.publish" 2>/dev/null
  (
    cd "$DIR" || exit 1
    [ -f "$BK/added-files.txt" ] && while IFS= read -r f; do rm -f -- "$f"; rmdir -p -- "$(dirname -- "$f")" 2>/dev/null; done < "$BK/added-files.txt"
    [ -d .git ] && rm -rf .git
  )
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi
```

DB やほかのファイルに問題が見つかった場合は、自分で戻さず、バックアップの場所を添えて報告してください。

## 緊急時の対処

移行中・移行後に本番がおかしくなったときの対処です。①以外は、**必ず人間の了承を得てから**実行してください。どの場合も、何をしたかを依頼元（このページを送った人）に報告してください。削除はせず、問題のあるものは名前を変えて残します。

### ① 定時処理だけを再開する（中断したとき）

移行で足したもの（.git や tests/ など）は本番の処理に使われないので、残ったままでも再開して問題ありません。すでに登録済みなら何もしません。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
if launchctl print "gui/$(id -u)/com.sedori.yahoo.publish" >/dev/null 2>&1; then
  echo "定時処理はすでに登録されています（再開の操作は不要）"
else
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi
launchctl print "gui/$(id -u)/com.sedori.yahoo.publish" | grep -E 'state =|last exit code'   # 期待: state = not running または running
```

### ② 公開ページの表示がおかしい

まず定時処理を止め、状況を集めて報告します。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
if pgrep -fl '[p]ublish\.command|[b]uild_data\.py'; then echo "公開処理が実行中。終わるまで待ってからやり直してください"; else
  launchctl bootout "gui/$(id -u)/com.sedori.yahoo.publish" 2>/dev/null
  git -C "$DIR/_publish" fetch origin
  echo "== 未送信のcommit数（期待: 0）"; git -C "$DIR/_publish" rev-list --count origin/main..HEAD
  git -C "$DIR/_publish" log --oneline -5
  git -C "$DIR/_publish" show --stat HEAD | head -20
  git -C "$DIR/_publish" status --short
  tail -n 30 "$DIR/logs_publish.txt"
fi
```

人間の了承があれば、直前の公開を打ち消して、ひとつ前の公開内容に戻します（履歴を消さない通常の push です。force push はしません）。未送信の commit が無く、直前が通常の公開（data update）のときだけ実行されます。**定時処理を再開すると、作業フォルダ内の今の内容で再び公開されます。**原因（例：直前にプルした画面の変更）を戻すまで、定時処理は止めたままにしてください。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
P="$DIR/_publish"
if [ "$(git -C "$P" rev-list --count origin/main..HEAD)" = 0 ] && [ "$(git -C "$P" log -1 --format=%s)" = "data update" ]; then
  git -C "$P" -c user.email=sedori@local -c user.name=sedori revert --no-edit HEAD &&
  git -C "$P" push origin main
else
  echo "条件を満たさないため中止（未送信のcommitがある、または直前が通常の公開ではない）。報告してください"
fi
```

### ③ DB が壊れた・消えた

段階3のバックアップから戻します。今の DB は消さず、名前を変えて残します。バックアップ以降に集めた分は失われますが、出品中のものは次の収集で集め直されます。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
BK="$(cat "$HOME/.sedori-last-backup")"
if pgrep -fl '[p]ublish\.command|[b]uild_data\.py'; then echo "公開処理が実行中のため中止。終わってからやり直してください"; else
  launchctl bootout "gui/$(id -u)/com.sedori.yahoo.publish" 2>/dev/null
  TS="$(date +%Y%m%d-%H%M%S)"
  (cd "$DIR" || exit 1
   for f in db.sqlite db.sqlite-wal db.sqlite-shm; do [ -e "$f" ] && mv -- "$f" "$f.broken-$TS"; done
   cp "$BK/db.sqlite" db.sqlite &&
   /usr/bin/python3 -c 'import sqlite3; print("DB:", sqlite3.connect("db.sqlite").execute("PRAGMA integrity_check").fetchone()[0])')
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi   # 期待: DB: ok
```

### ④ どうしても戻らない：移行前のフォルダに丸ごと戻す

今のフォルダは名前を変えて残し、段階3のバックアップを元の場所に戻します。公開用リポジトリ（_publish）は GitHub 側の最新に合わせ直してから再開します（合わせないと次の push が失敗するため）。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
BK="$(cat "$HOME/.sedori-last-backup")"
if pgrep -fl '[p]ublish\.command|[b]uild_data\.py'; then echo "公開処理が実行中のため中止。終わってからやり直してください"; else
  launchctl bootout "gui/$(id -u)/com.sedori.yahoo.publish" 2>/dev/null
  TS="$(date +%Y%m%d-%H%M%S)"
  if mv -- "$DIR" "$DIR.broken-$TS" &&
     cp -a "$BK/folder" "$DIR" &&
     cp "$BK/db.sqlite" "$DIR/db.sqlite" &&
     git -C "$DIR/_publish" pull --ff-only origin main &&
     launchctl bootstrap "gui/$(id -u)" "$PLIST"; then
    echo "戻しました。古いフォルダ: $DIR.broken-$TS"
  else
    echo "途中で失敗しました。定時処理は止まったままです。ここまでの出力をすべて報告してください"
  fi
fi
```

## 移行後：変更を本番に反映するとき

依頼元から「マージしたのでプルしてください」と連絡が来たら、次を実行します。公開処理と同じ鍵（ロック）を取ってからプルするので、実行中の公開処理と重なりません。実行中なら終わるまで待ちます。

```bash
PLIST="$HOME/Library/LaunchAgents/com.sedori.yahoo.publish.plist"
DIR="$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST")"
/usr/bin/python3 - "$DIR/publish.command" <<'PY'
import fcntl, hashlib, os, subprocess, sys
project = os.path.dirname(os.path.realpath(sys.argv[1]))
key = hashlib.sha256(project.encode("utf-8")).hexdigest()[:20]
fd = os.open("/tmp/yahoo-sedori-publish-%s.lock" % key, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)  # 公開処理が終わるまで待つ
sys.exit(subprocess.run(["git", "-C", project, "pull", "--ff-only", "origin", "main"]).returncode)
PY
git -C "$DIR" log --oneline -1
```

**反映のタイミング**：次の定時処理で自動的に公開されます（通常30分以内。Macのスリープ中などは遅れます）。急ぐときは `launchctl kickstart gui/$(id -u)/com.sedori.yahoo.publish`

**プルが失敗したら**：そのまま報告してください。`--force` や `reset --hard` は使いません

**本番フォルダでは**：ファイルを直接編集しません。変更はすべて GitHub の PR 経由で届きます

この手順は、リポジトリのソースが本番の照合用ハッシュ（ops/SOURCE-SHA256.txt）と一致していることを確認したうえで書いています。リポジトリの README は、この移行に合わせて更新済みです（経緯は docs/specs/001-spec-workflow-and-deploy-path.md）。
