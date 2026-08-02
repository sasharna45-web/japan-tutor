# Деплой

## Локально (рекомендуется с Ollama)

Ollama и бот на одном ПК с GPU:

```bash
ollama serve   # если ещё не запущена
ollama pull qwen2.5:14b
cd D:\DEV\japan-tutor
python main.py
```

ПК должен быть включён — и для бота, и для Ollama.

## Облако без Ollama

На Fly.io/VPS локальная Ollama обычно недоступна.
Тогда нужен облачный LLM (Groq/OpenAI) — отдельная доработка кода.
Сейчас симулятор завязан на `OLLAMA_HOST`.
