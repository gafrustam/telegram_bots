"""Text from Gonka (GonkaRouter). Separate from bot.py: every agent process needs it, and none of them needs Telegram."""

import asyncio
import logging
import os
import random
import re
import time

import httpx

API_BASE = os.environ.get("GONKA_API_BASE", "https://api.gonkarouter.io/v1")
API_KEY = os.environ.get("GONKA_API_KEY", "")
MODEL = os.environ.get("GONKA_MODEL", "deepseek-ai/DeepSeek-V4-Flash-0731")
ALL_MODELS = ["zai-org/GLM-5.3-Flash", "deepseek-ai/DeepSeek-V4-Flash-0731", "MiniMaxAI/MiniMax-M2.7"]
FALLBACK = next(m for m in ALL_MODELS if m != MODEL)
MAX_TOKENS = 3000          # reasoning models spend most of it thinking
REPLY_TIMEOUT = 60         # a stuck host answers 502 after ~110 s, so it is quicker to ask another one
BUSY_PAUSE = (1, 6)        # the account has a limit of 8 requests at a time, and agents think in parallel
BUSY_PATIENCE = 90         # seconds of "too many requests" before giving up

log = logging.getLogger("gonka")
http = httpx.AsyncClient(headers={"User-Agent": "philo-bot"})
THINK_RE = re.compile(r"<think>.*?</think>", re.S)
tokens_spent = 0           # by this process


class GonkaError(Exception):
    pass


class GonkaBusy(GonkaError):
    pass


async def call_model(messages: list[dict], model: str, max_tokens: int, timeout: float = 120) -> str:
    global tokens_spent
    response = await http.post(
        f"{API_BASE}/chat/completions",
        headers={"Authorization": f"Bearer {API_KEY}"},
        json={"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.9},
        timeout=httpx.Timeout(timeout, connect=15),
    )
    if response.status_code == 429 and "concurrent" in response.text:     # the other 429 means the model is overloaded
        raise GonkaBusy(f"HTTP 429: {response.text[:200]}")
    if response.status_code != 200:
        raise GonkaError(f"HTTP {response.status_code}: {response.text[:200]}")
    try:
        answer = response.json()
        content = answer["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise GonkaError(f"bad answer: {e}") from e
    tokens_spent += (answer.get("usage") or {}).get("total_tokens") or 0
    content = THINK_RE.sub("", content)           # MiniMax puts its reasoning right into the text
    if "<think>" in content:                      # cut off in the middle of reasoning: no text yet
        return ""
    return content.split("</think>")[-1].strip()


async def ask(messages: list[dict], clean, max_tokens: int = MAX_TOKENS, timeout: float = REPLY_TIMEOUT):
    """Call the model until `clean(text)` accepts the answer (it raises ValueError on a bad one).

    Identical requests come back from the router's cache, even a bad answer, so a repeat must differ.
    """
    last_error: Exception | None = None
    give_up = time.monotonic() + BUSY_PATIENCE
    for attempt, current in enumerate((MODEL, MODEL, FALLBACK)):
        if attempt:
            await asyncio.sleep(attempt)
        sent = [{**messages[0], "content": messages[0]["content"] + "​" * attempt}, *messages[1:]]
        while True:
            try:
                return clean(await call_model(sent, current, max_tokens, timeout))
            except GonkaBusy as e:     # a turn that doesn't count: the model has not been asked yet
                last_error = e
                if time.monotonic() > give_up:
                    raise
                await asyncio.sleep(random.uniform(*BUSY_PAUSE))
            except (httpx.HTTPError, GonkaError, ValueError) as e:
                last_error = e
                log.warning("%s, attempt %d: %s: %s", current, attempt + 1, type(e).__name__, e)
                break
    raise GonkaError(str(last_error) or type(last_error).__name__)
