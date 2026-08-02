FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /data ./japan
COPY japan/jlpt_n5_kb.json ./japan/jlpt_n5_kb.json
COPY main.py .

# SQLite progress will live in /data when mounted
ENV DB_PATH=/data/user_progress.db

CMD ["python", "main.py"]
