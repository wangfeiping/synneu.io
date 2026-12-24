#!/usr/bin/env bash
# 下载 APUS Reflex4 的官方 GGUF Q4_K_M 版（约 36 GB，可断点续传），并核对校验和
set -euo pipefail
cd "$(dirname "$0")/.."
B=https://huggingface.co/apus-ailab/APUS-Reflex4-GGUF-Q4_K_M/resolve/main
mkdir -p data/models/reflex4 && cd data/models/reflex4
curl -fSL -o SHA256SUMS "$B/SHA256SUMS"
for f in mmproj-Reflex4-F16.gguf APUS-Reflex4-Q4_K_M.gguf; do
  sum=$(grep -E "[ *](\./)?$f\$" SHA256SUMS)
  sha256sum -c --status <<<"$sum" 2>/dev/null && { echo "$f 已存在"; continue; }
  curl -fSL -C - --retry 5 -o "$f" "$B/$f"
  sha256sum -c <<<"$sum"
done
