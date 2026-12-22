# 只聊天的 bot（@qwen、@claude）。镜像里没有 tools/、agents/、policy/：即使配置写错，也不能操作任何东西
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .
COPY core ./core
COPY profiles/qwen.yaml profiles/claude.yaml ./profiles/
CMD ["python", "-u", "main.py"]
