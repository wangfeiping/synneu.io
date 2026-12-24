# 两种不能操作本机的 bot。镜像里没有 tools/、agents/、policy/：即使配置写错，也不能操作任何东西
FROM python:3.12-slim AS base
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# target: voice —— 语音聊天（@voice）
FROM base AS voice
COPY requirements-voice.txt .
RUN pip install --no-cache-dir -r requirements-voice.txt
COPY core ./core
COPY voice/agent.py ./voice/
COPY profiles/voice.yaml ./profiles/
CMD ["python", "-u", "-m", "voice.agent", "start"]

# target: chat（默认）—— 文字聊天（@qwen、@claude）
FROM base AS chat
COPY main.py .
COPY core ./core
COPY profiles/qwen.yaml profiles/claude.yaml ./profiles/
CMD ["python", "-u", "main.py"]
