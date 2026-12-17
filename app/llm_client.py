import os
import time
import requests

# -------------------------------
# GROQ CONFIG
# -------------------------------
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# -------------------------------
# Tunable parameters
# -------------------------------
REQUEST_TIMEOUT = 60
MAX_TOKENS = 2048
RETRIES = 2
RETRY_DELAY = 2


def call_llm(model: str, prompt: str, *, optional=False) -> str:
    """
    Unified LLM caller (Groq-compatible, OpenAI-style).
    KEEP FUNCTION NAME: call_llm (required by architecture)
    """

    if not GROQ_API_KEY:
        raise Exception("GROQ_API_KEY not set in environment variables")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "temperature": 0,
        "max_tokens": MAX_TOKENS
    }

    if "gpt-oss" in model:
        payload["reasoning_effort"] = "low"

    last_error = None

    attempts = 1 if optional else RETRIES
    for attempt in range(attempts):
        try:
            response = requests.post(
                GROQ_API_URL,
                headers=headers,
                json=payload,
                timeout=10 if optional else REQUEST_TIMEOUT
            )

            if response.status_code != 200:
                last_error = f"HTTP {response.status_code}: {response.text}"
                raise Exception(last_error)

            data = response.json()

            if "choices" in data and data["choices"]:
                content = data["choices"][0]["message"]["content"]
                return content.strip()

            last_error = "Invalid Groq response format"
            raise Exception(last_error)

        except Exception as e:
            last_error = str(e)
            if attempt < attempts - 1:
                time.sleep(RETRY_DELAY)
            else:
                break

    raise Exception(f"LLM call failed: {last_error}")
