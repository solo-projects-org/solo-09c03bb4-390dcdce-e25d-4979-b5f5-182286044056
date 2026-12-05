FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
ENV APP_DB=/data/photo.db
EXPOSE 8000

# 单进程多线程：SQLite WAL 模式下，核算（写事务）期间读请求仍可查上一份报告
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "app:app"]
