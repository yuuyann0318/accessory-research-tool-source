#!/bin/bash
# 収集 → data.json 書き出し → GitHub Pages へ公開（定期実行される本体）
set -euo pipefail
SCRIPT_PATH="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
DIR="$(dirname "$SCRIPT_PATH")"

# 反映helperと公開処理が同時に本体を触らないよう、同じproject path由来の
# advisory lockを処理全区間で保持する。Pythonからbashへexecした後もfdを継承し、
# 再入時はそのfdが実際に同じlock fileを保持できることを検査する。
LOCK_VERIFIED=0
if [[ "${YAHOO_PUBLISH_LOCK_HELD:-}" == "1" &&
      "${YAHOO_PUBLISH_LOCK_FD:-}" =~ ^[0-9]+$ ]]; then
  if /usr/bin/python3 - "$YAHOO_PUBLISH_LOCK_FD" "$SCRIPT_PATH" <<'PY'
import fcntl
import hashlib
import os
import sys

fd = int(sys.argv[1])
project = os.path.dirname(os.path.realpath(sys.argv[2]))
key = hashlib.sha256(project.encode("utf-8")).hexdigest()[:20]
lock_path = "/tmp/yahoo-sedori-publish-%s.lock" % key
opened = os.fstat(fd)
expected = os.stat(lock_path)
if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
    raise SystemExit(1)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
PY
  then
    LOCK_VERIFIED=1
  fi
fi
if [[ "$LOCK_VERIFIED" != "1" ]]; then
  exec /usr/bin/python3 - "$SCRIPT_PATH" "$@" <<'PY'
import fcntl
import hashlib
import os
import sys

script = os.path.realpath(sys.argv[1])
project = os.path.dirname(script)
key = hashlib.sha256(project.encode("utf-8")).hexdigest()[:20]
lock_path = "/tmp/yahoo-sedori-publish-%s.lock" % key
with open(script, "rb") as source:
    started_hash = hashlib.sha256(source.read()).digest()
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
# 初回反映がrollbackされた場合、待機中だったprocessに旧scriptを実行させない。
with open(script, "rb") as source:
    if hashlib.sha256(source.read()).digest() != started_hash:
        raise SystemExit(75)
os.set_inheritable(fd, True)
env = os.environ.copy()
env["YAHOO_PUBLISH_LOCK_HELD"] = "1"
env["YAHOO_PUBLISH_LOCK_FD"] = str(fd)
os.execve("/bin/bash", ["/bin/bash", script] + sys.argv[2:], env)
PY
fi
unset LOCK_VERIFIED

cd "$DIR"
PUB="$DIR/_publish"
DIST_FILES=(index.html price_guide.js data.json data.mobile.json)
{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') 公開処理 ====="
  # 1) 全取得が成功した場合だけ静的データを書き出す。画像判定の出荷ゲートを
  # 開けた後だけ、精度検証した出荷モデルを明示して新規判定も回す。
  if python3 -c 'import image_judge,sys; sys.exit(0 if image_judge.release_enabled() else 1)'; then
    python3 build_data.py --collect --pages 2 --require-complete-collect \
      --judge --judge-model sonnet
  else
    python3 build_data.py --collect --pages 2 --require-complete-collect
  fi
  # 2) 配布4ファイルだけを公開リポに反映する。
  mkdir -p "$PUB"
  cp web/index.html web/price_guide.js web/data.json web/data.mobile.json "$PUB/"
  cd "$PUB"
  # 既に別ファイルがstageされていたら、その状態を変えずに安全停止する。
  # commit --onlyも併用し、検査後にindexが変わっても配布4ファイル以外を入れない。
  unexpected=""
  while IFS= read -r path; do
    case "$path" in
      index.html|price_guide.js|data.json|data.mobile.json) ;;
      *) unexpected="${unexpected}${path}"$'\n' ;;
    esac
  done < <(git diff --cached --name-only --)
  if [[ -n "$unexpected" ]]; then
    echo "公開停止: 配布対象外のstageがあります（indexは変更しません）"
    printf '%s\n' "$unexpected"
    exit 1
  fi
  git add -- "${DIST_FILES[@]}"
  if git diff --cached --quiet -- "${DIST_FILES[@]}"; then
    echo "公開データに変更なし"
  else
    git -c user.email=sedori@local -c user.name=sedori \
      commit -q -m "data update" --only -- "${DIST_FILES[@]}"
  fi
  # 前回commit後にpushだけ失敗した場合も、差分の有無とは独立して通常pushを再送する。
  if git rev-parse --verify --quiet refs/remotes/origin/main >/dev/null; then
    ahead="$(git rev-list --count refs/remotes/origin/main..HEAD)"
  else
    ahead=1
  fi
  if [[ "$ahead" -gt 0 ]]; then
    if git push origin main; then
      echo "公開更新OK"
    else
      echo "push失敗（履歴は書き換えず停止）"
      exit 1
    fi
  else
    echo "送信待ちcommitなし"
  fi
} >> "$DIR/logs_publish.txt" 2>&1
