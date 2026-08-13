"""Telegram LLM Bridge — веб-приложение (FastAPI)."""

import sys

__version__ = "2.0.0"

# Консоль Windows по умолчанию в cp1251: любой print() с эмодзи или кириллицей
# в неподходящей кодировке валит процесс UnicodeEncodeError прямо в lifespan.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # поток может быть подменён (pytest, pythonw и т.п.)
        pass
