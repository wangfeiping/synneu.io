#!/bin/sh
# 启动后先合成一句，让显卡把程序编译好；不然第一位用户要多等两秒
(
  until curl -fsS -o /dev/null http://127.0.0.1:8093/health; do sleep 1; done
  curl -fsS -o /dev/null http://127.0.0.1:8093/v1/audio/speech -H 'Content-Type: application/json' \
    -d '{"input":"你好，我已经准备好了，随时可以开始通话。","lang":"zh","response_format":"pcm","stream_format":"audio"}' \
    && touch /tmp/ready && echo "预热完成"
) 2>/dev/null &
exec /app/llama-server "$@"
