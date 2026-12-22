#!/usr/bin/env bash
# 下载真全双工模式用的 MiniCPM-o 4.5 GGUF 模型（约 9.5 GB）到 data/models/MiniCPM-o-4_5-gguf
#   ./scripts/download-duplex-models.sh            # LLM 用 Q4_K_M（推荐）
#   QUANT=Q8_0 ./scripts/download-duplex-models.sh  # 更高精度，更慢；同时修改 compose 里 omni 的 --model
# 国内网络可设 HF_ENDPOINT=https://hf-mirror.com
set -euo pipefail
cd "$(dirname "$0")/.."
QUANT=${QUANT:-Q4_K_M}
DIR=data/models/MiniCPM-o-4_5-gguf
mkdir -p "$DIR"
if command -v hf >/dev/null; then HF=(hf); elif command -v uvx >/dev/null; then HF=(uvx --from "huggingface_hub[hf_xet]" hf)
else echo "需要 huggingface 的 hf 命令（pip install -U huggingface_hub）或 uv"; exit 1; fi
"${HF[@]}" download openbmb/MiniCPM-o-4_5-gguf \
  "MiniCPM-o-4_5-${QUANT}.gguf" \
  audio/MiniCPM-o-4_5-audio-F16.gguf \
  vision/MiniCPM-o-4_5-vision-F16.gguf \
  tts/MiniCPM-o-4_5-tts-F16.gguf tts/MiniCPM-o-4_5-projector-F16.gguf \
  token2wav-gguf/encoder.gguf token2wav-gguf/flow_matching.gguf token2wav-gguf/flow_extra.gguf \
  token2wav-gguf/hifigan2.gguf token2wav-gguf/prompt_cache.gguf \
  --local-dir "$DIR"
du -sh "$DIR"
echo "✔ 完成。启动：docker compose --profile duplex up -d --build"
