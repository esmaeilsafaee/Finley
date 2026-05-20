#!/usr/bin/env python3
"""Structured logging for Finley.

Environment variables:
  LOG_LEVEL:   DEBUG | INFO | WARNING | ERROR  (default: INFO)
  LOG_FORMAT:  json | console                  (default: console)
"""

import json
import os
import sys
from datetime import datetime, timezone
from typing import Optional

_LEVELS = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "SUCCESS": 50,
}

_COLORS = {
    "SUCCESS": "\033[32m",
    "ERROR": "\033[31m",
    "WARNING": "\033[33m",
    "INFO": "\033[34m",
    "DEBUG": "\033[90m",
}
_RESET = "\033[0m"
_DIM = "\033[2m"


class _Log:
    def __init__(self) -> None:
        self._level = _LEVELS.get(os.getenv("LOG_LEVEL", "INFO").upper(), _LEVELS["INFO"])
        self._format = os.getenv("LOG_FORMAT", "console").lower()
        raw_cats = os.getenv("LOG_CATEGORIES", "").strip()
        self._categories: Optional[set] = (
            {c.strip().lower() for c in raw_cats.split(",") if c.strip()}
            if raw_cats else None
        )

    def _should_log(self, level: str, category: Optional[str] = None) -> bool:
        if _LEVELS.get(level, 0) < self._level:
            return False
        if self._categories is not None and category:
            return category.lower() in self._categories
        return True

    def _emit(
        self,
        level: str,
        msg: str,
        category: Optional[str] = None,
        extra: Optional[dict] = None,
    ) -> None:
        if not self._should_log(level, category):
            return
        if self._format == "json":
            self._emit_json(level, msg, category, extra)
        else:
            self._emit_console(level, msg, category, extra)

    def _emit_json(
        self,
        level: str,
        msg: str,
        category: Optional[str] = None,
        extra: Optional[dict] = None,
    ) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": msg,
        }
        if category:
            entry["category"] = category
        if extra:
            entry["context"] = extra
        print(json.dumps(entry, default=str), flush=True)

    def _emit_console(
        self,
        level: str,
        msg: str,
        category: Optional[str] = None,
        extra: Optional[dict] = None,
    ) -> None:
        color = _COLORS.get(level, "")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prefix = (
            f"{color}[{ts} {level}]{_RESET} {_DIM}[{category}]{_RESET}"
            if category
            else f"{color}[{ts} {level}]{_RESET}"
        )
        line = f"{prefix} {msg}"
        if extra:
            line += f" {_DIM}({' '.join(f'{k}={v}' for k, v in extra.items())}){_RESET}"
        print(line, flush=True)

    def success(self, msg: str, category: Optional[str] = None, **extra) -> None:
        self._emit("SUCCESS", msg, category, extra or None)

    def error(self, msg: str, category: Optional[str] = None, **extra) -> None:
        self._emit("ERROR", msg, category, extra or None)

    def warning(self, msg: str, category: Optional[str] = None, **extra) -> None:
        self._emit("WARNING", msg, category, extra or None)

    def info(self, msg: str, category: Optional[str] = None, **extra) -> None:
        self._emit("INFO", msg, category, extra or None)

    def debug(self, msg: str, category: Optional[str] = None, **extra) -> None:
        self._emit("DEBUG", msg, category, extra or None)


log = _Log()
