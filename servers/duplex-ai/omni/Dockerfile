# 真全双工语音模型服务：llama.cpp-omni（MiniCPM-o 4.5 的 C++ 推理引擎），AMD GPU（ROCm/HIP）
#
# 上游只支持 CUDA / Metal，这里用 HIP 编译，并打了 rocm-igpu.patch：
#   - 集成显卡（Strix Halo 等 APU）在 ggml 里是 IGPU 类型，原代码只找 GPU 类型，会退回 CPU 并崩溃
#   - 补上 Linux 下缺失的 CoreML 空实现；新版 GCC 需要 -fpermissive
#   - ggml 调度器找不到后端时打印出具体的算子（便于排查）
#   - WS 接口的 force_listen 改走引擎自己的强制聆听（写入 listen 标记），否则插话后模型会接着讲被打断的内容
# 基础镜像用本机已有的 rocm/pytorch（自带完整 ROCm 7.2 SDK）；GPU_TARGETS 按显卡修改
FROM rocm/pytorch:rocm7.2.1_ubuntu24.04_py3.12_pytorch_release_2.9.1

ARG OMNI_REPO=https://github.com/tc-mb/llama.cpp-omni.git
# master 最新一次提交（iOS 桥接）在 Linux 上编译不过，固定在它前一个提交
ARG OMNI_COMMIT=465f441
ARG GPU_TARGETS=gfx1151

RUN pip install --no-cache-dir "cmake>=3.28"
COPY rocm-igpu.patch /tmp/
RUN git clone ${OMNI_REPO} /opt/omni && cd /opt/omni && git checkout -q ${OMNI_COMMIT} \
 && git apply /tmp/rocm-igpu.patch \
 && HIPCXX="$(hipconfig -l)/clang" HIP_PATH="$(hipconfig -R)" cmake -S . -B build -G Ninja \
      -DGGML_HIP=ON -DGPU_TARGETS=${GPU_TARGETS} -DCMAKE_BUILD_TYPE=Release \
      -DLLAMA_CURL=OFF -DCMAKE_CXX_FLAGS=-fpermissive \
 && cmake --build build --target llama-omni-server -j"$(nproc)" \
 && rm -rf build/ggml build/src build/common build/tools/*/CMakeFiles .git

# 服务端用相对路径找默认参考音色（tools/omni/assets/...），工作目录必须是源码根目录
WORKDIR /opt/omni
EXPOSE 9060
ENTRYPOINT ["./build/bin/llama-omni-server", "--host", "0.0.0.0", "--port", "9060", "-ngl", "99"]
CMD ["--model", "/models/MiniCPM-o-4_5-Q4_K_M.gguf", "--ctx-size", "8192"]
