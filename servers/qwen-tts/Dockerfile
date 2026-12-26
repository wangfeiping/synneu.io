# Qwen3-TTS 合成服务：官方 llama.cpp Vulkan 镜像，只换掉 libmtmd（加上 stream.patch）。
# 原版攒够约 6 秒的语音才开始输出，补丁改成约 0.5 秒就输出第一块，开口延迟从约 2 秒降到约 0.3 秒。
# 升级 llama.cpp 时：LLAMA_COMMIT 和下面镜像的 sha256 要一起换成同一个版本，并确认补丁还能打上。
FROM ubuntu:26.04 AS build
ARG LLAMA_COMMIT=b580dc116
RUN apt-get update && apt-get install -y --no-install-recommends build-essential ca-certificates cmake git libssl-dev
WORKDIR /src
COPY stream.patch /
RUN git clone -q --filter=blob:none --no-checkout https://github.com/ggml-org/llama.cpp . \
 && git checkout -q $LLAMA_COMMIT && git apply /stream.patch
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=OFF -DGGML_BACKEND_DL=ON \
      -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_SERVER=OFF -DLLAMA_BUILD_UI=OFF \
 && cmake --build build --target mtmd -j12 \
 && cp -L build/bin/libmtmd.so /libmtmd.so

# 和 docker-compose.yml 里的 reflex 用同一个镜像（b13642）
FROM ghcr.io/ggml-org/llama.cpp@sha256:71f6e969e56df077b26dfb70d819481e97842e1ad92d05bbcd1ee5272341e8c9
COPY --from=build /libmtmd.so /app/libmtmd.so.1.2.0
COPY start.sh /start.sh
ENTRYPOINT ["sh", "/start.sh"]
