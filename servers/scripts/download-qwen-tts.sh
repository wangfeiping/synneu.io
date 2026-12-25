#!/usr/bin/env bash
# 下载 Qwen3-TTS 1.7B Base 的 GGUF Q8 版（约 2.3 GB，可断点续传），并核对校验和
set -euo pipefail
cd "$(dirname "$0")/.."
B=https://huggingface.co/ggml-org/Qwen3-TTS-12Hz-1.7B-Base-GGUF/resolve/ca27d74bc954b73dadab5b71ca265d87fc861a7c
mkdir -p data/models/qwen3-tts && cd data/models/qwen3-tts
while read -r sum f; do
  sha256sum -c --status <<<"$sum  $f" 2>/dev/null && { echo "$f 已存在"; continue; }
  curl -fSL -C - --retry 5 -o "$f" "$B/$f"
  sha256sum -c <<<"$sum  $f"
done <<'S'
ac7931aeb2e7aad1a6ed6602d353a5679c9d096b18ce8204ac730a8408d572e1 Qwen3-TTS-12Hz-1.7B-Base-Q8_0.gguf
6fd65188839bcd6ecc91b277ad471e22a0edfada4699a0fe82f1165c18cfcce2 mmproj-Qwen3-TTS-12Hz-1.7B-Base-Q8_0.gguf
S
