"""Мост к Ollama HTTP API. Только stdlib, без внешних пакетов.

Важно: параметр `think` у Ollama передаётся на ВЕРХНЕМ уровне payload,
а не внутри options. Для qwen3 (и david-qwen на его основе) размышления
по умолчанию включены: если их не отключить, весь num_predict уходит
в message.thinking, а message.content остаётся пустым.
"""
import json
import urllib.request
import urllib.error

from config import OLLAMA_URL, MODEL, NUM_CTX, TEMPERATURE, TOP_P, NUM_PREDICT

# False = отключить размышления. Если модель их не поддерживает,
# мост автоматически повторит запрос без этого поля.
THINK = False

# None = ещё не знаем, поддерживает ли модель thinking.
_THINK_SUPPORTED = None


def _options():
    return {
        "num_ctx": NUM_CTX,
        "temperature": TEMPERATURE,
        "top_p": TOP_P,
        "num_predict": NUM_PREDICT,
    }


def _build_payload(messages, model, stream, think):
    payload = {
        "model": model or MODEL,
        "messages": messages,
        "stream": stream,
        "options": _options(),
    }
    if think is not None:
        payload["think"] = think
    return payload


def _open(messages, model, stream, timeout):
    """Открывает соединение с Ollama с авто-фолбэком по параметру think."""
    global _THINK_SUPPORTED

    if _THINK_SUPPORTED is False:
        attempts = [None]
    else:
        attempts = [THINK, None]

    last_error = None
    for think in attempts:
        payload = _build_payload(messages, model, stream, think)
        req = urllib.request.Request(
            OLLAMA_URL + "/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            if think is not None:
                _THINK_SUPPORTED = True
            return resp
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            last_error = "Ollama HTTP %s: %s" % (e.code, body)
            low = body.lower()
            if e.code in (400, 500) and ("thinking" in low or "think" in low):
                _THINK_SUPPORTED = False
                continue
            raise RuntimeError(last_error) from e
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise RuntimeError(
                "Ollama недоступен по %s: %s. Запусти: ollama serve" % (OLLAMA_URL, e)
            ) from e

    raise RuntimeError(last_error or "Ollama: не удалось выполнить запрос")


def chat(messages, model=None, stats=None):
    """Нестриминговый ответ. stats (dict) заполняется служебными полями."""
    resp = _open(messages, model, False, timeout=180)
    with resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data.get("message") or {}
    if stats is not None:
        stats["thinking"] = msg.get("thinking") or msg.get("reasoning") or ""
        stats["done_reason"] = data.get("done_reason")
        stats["eval_count"] = data.get("eval_count")
    return msg.get("content") or ""


def stream_chat(messages, model=None, stats=None):
    """Стриминговый ответ. Возвращает генератор кусков текста.

    Если stats передан, в него собирается thinking модели — это нужно,
    чтобы отличать «модель промолчала» от «модель всё сожгла на размышления».
    """
    resp = _open(messages, model, True, timeout=300)
    with resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except Exception:
                continue

            msg = chunk.get("message") or {}
            piece = msg.get("content") or ""
            thinking = msg.get("thinking") or msg.get("reasoning") or ""

            if thinking and stats is not None:
                stats["thinking"] = stats.get("thinking", "") + thinking

            if piece:
                yield piece

            if chunk.get("done"):
                if stats is not None:
                    stats["done_reason"] = chunk.get("done_reason")
                    stats["eval_count"] = chunk.get("eval_count")
                break
