FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY personal.md cli_chat.py check_llm.py simulate_webhook.py ./

RUN mkdir -p /app/data /app/logs

EXPOSE 8000

# SQLite + 进程内防抖队列需保持单 worker
CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
