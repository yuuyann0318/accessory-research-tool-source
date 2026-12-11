#!/bin/bash
# ダブルクリックで起動：サーバーを立ち上げてブラウザを開きます
cd "$(dirname "$0")"
python3 server.py &
SERVER_PID=$!
sleep 2
open "http://localhost:8765/"
echo "停止するには、このウィンドウで Ctrl+C を押してください"
wait $SERVER_PID
