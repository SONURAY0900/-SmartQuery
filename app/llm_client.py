"""Bounded Groq retries with shared per-model cooldowns. Never log prompts or keys."""
import logging
import math
import os
import time
from email.utils import parsedate_to_datetime
from threading import Lock

import requests

from app.config import MODELS

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
logger = logging.getLogger(__name__)
_lock = Lock()
_cooldowns = {}


class ProviderError(Exception):
    def __init__(self, status, retry_after=0):
        super().__init__(f"Groq status {status}")
        self.status = status
        self.retry_after = retry_after


def retry_seconds(value):
    try:
        return max(1, math.ceil(float(value)))
    except (TypeError, ValueError, OverflowError):
        try:
            return max(1, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (ValueError, TypeError, AttributeError, OverflowError):
            return 5


def call_llm(model, prompt, *, optional=False):
    if not GROQ_API_KEY:
        raise ProviderError("missing_key")
    models = list(dict.fromkeys([model, MODELS["explainer"]]))
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
    payload = {"messages": [{"role": "user", "content": prompt}],
               "temperature": 0, "max_tokens": 2304}
    deadline = time.monotonic() + 35
    incomplete = False
    for attempt in range(1 if optional else 3):
        now = time.monotonic()
        with _lock:
            ready = min(models, key=lambda m: max(now, _cooldowns.get(m, 0)))
            delay = max(0, _cooldowns.get(ready, 0) - now)
        if delay:
            if optional or delay > 25 or now + delay >= deadline:
                raise ProviderError(429, math.ceil(delay))
            time.sleep(delay)
        payload["model"] = ready
        if "gpt-oss" in ready:
            payload["reasoning_effort"] = "low"
        try:
            response = requests.post(GROQ_API_URL, headers=headers, json=payload.copy(),
                                     timeout=(5, 10 if optional else 25))
        except requests.RequestException as exc:
            logger.warning("Groq network failure model=%s type=%s", ready, type(exc).__name__)
            raise ProviderError("network") from exc
        status = response.status_code
        if status == 200:
            try:
                choice = response.json()["choices"][0]
                text = choice["message"]["content"]
                if not isinstance(text, str) or not text.strip() or choice.get("finish_reason") == "length":
                    raise ValueError()
                return text.strip()
            except (KeyError, IndexError, ValueError, TypeError) as exc:
                logger.warning("Groq incomplete response model=%s status=200", ready)
                if incomplete or optional or attempt == 2 or time.monotonic() >= deadline:
                    raise ProviderError("incomplete") from exc
                # A reasoning model can exhaust its budget before emitting any SQL.
                # Never execute partial content. Prefer another available model once.
                incomplete = True
                models = [m for m in models if m != ready] + [ready]
                payload["max_tokens"] = 4096
                continue

        wait = retry_seconds(response.headers.get("Retry-After"))
        logger.warning("Groq model=%s status=%d attempt=%d backoff=%ds",
                       ready, status, attempt + 1, wait)
        if status not in (429, 500, 502, 503, 504) or optional:
            raise ProviderError(status)
        with _lock:
            _cooldowns[ready] = max(_cooldowns.get(ready, 0), time.monotonic() + wait)
        if time.monotonic() >= deadline or attempt == 2:
            raise ProviderError(status, wait)
