# JLPT N5 Telegram-бот

Отдельное приложение для подготовки к поездке в Японию: курс N5, SRS, симулятор и финальный тест на локальной Ollama.

## Структура

```
japan-tutor/
  main.py              # Telegram + Ollama
  user_progress.db     # прогресс SQLite (не в git)
  .env                 # секреты (не в git)
  .env.example
  requirements.txt
  japan/
    jlpt_n5_kb.json    # база знаний N5
    archive/           # сырые выгрузки
```

## Запуск

1. Ollama запущена: `ollama pull qwen2.5:14b`
2. Скопируй `.env.example` → `.env` и заполни:
   ```env
   TELEGRAM_BOT_TOKEN=...
   OLLAMA_HOST=http://127.0.0.1:11434
   OLLAMA_MODEL=qwen2.5:14b
   TRIP_DATE=2026-08-20
   ```
3. ```bash
   cd japan-tutor
   python -m venv .venv
   source .venv/Scripts/activate   # Windows Git Bash
   pip install -r requirements.txt
   python main.py
   ```

## Команды

`/start` `/course` `/srs` `/sim` `/exam` `/stats` `/stop`
