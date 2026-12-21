FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent.py .
# 预先下载 silero VAD 等模型文件
RUN python agent.py download-files || true
CMD ["python", "agent.py", "start"]
