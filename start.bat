@echo off
chcp 65001 >nul
cd /d %~dp0
echo ===== 仕入れリサーチ ヤフオク =====
echo ブラウザが開きます。閉じるにはこの黒い画面で Ctrl+C を押してください。
echo.
start "" http://localhost:8765/
python server.py
if errorlevel 1 (
  echo.
  echo [!] Python が見つからないか、エラーが出ました。
  echo     python の代わりに py で試します...
  py server.py
)
pause
