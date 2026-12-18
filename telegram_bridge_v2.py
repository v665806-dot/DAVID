"""Telegram-мост David v2: long polling + логирование в файл (совместим с pythonw).

Обычный запуск (в консоли, для отладки):
    python telegram_bridge.py

Фоновый запуск на Windows (без окна, логи в logs/telegram.log):
    Start-Process pythonw -ArgumentList "telegram_bridge.py" -WorkingDirectory "C:/Users/6658o6/david-local"
"""

import json
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from harness import build_system, strip_tool_lines, log_turn
from ollama_bridge import stream_chat
from tools import fetch_marked, fetch_vault_marked
from checks import run_checks
from config import MODEL, AGENT_NAME

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_URL = "https://api.telegram.org/bot"
CONFIG_PATH = Path(__file__).with_name("telegram_config.json")
LOG_PATH = Path(__file__).with_name("logs") / "telegram.log"

MAX_TOOL_ROUNDS = 3
HISTORY_LIMIT = 20
POLL_TIMEOUT = 30

GREETING = (
    "Привет! Я David — твой локальный ИИ-исполнительный ассистент.\n"
    "Работаю через Ollama на твоём ПК. Пиши вопрос или задачу."
)


def log(msg=""):
    line = str(msg)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        if sys.stdout is not None:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    except Exception:
        pass


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


CONFIG = load_config()
TOKEN = str(CONFIG["TELEGRAM_TOKEN"]).strip()
ALLOWED_USER_ID = int(CONFIG["TELEGRAM_ALLOWED_USER_ID"])


def api_call(method, params, timeout=60, retries=3):
    url = BASE_URL + TOKEN + "/" + method
    data = urllib.parse.urlencode(params).encode("utf-8")
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    obj = json.loads(e.read().decode("utf-8"))
                    pause = obj.get("parameters", {}).get("retry_after", 2)
                except Exception:
                    pause = 2
                time.sleep(float(pause))
                last = e
                continue
            raise
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            last = e
            time.sleep(2)
    raise last if last else RuntimeError("api_call failed: " + method)


def send_message(chat_id, text):
    api_call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=30)


def send_long_message(chat_id, text):
    if not text:
        text = "Пустой ответ."
    LIMIT = 4000
    if len(text) <= LIMIT:
        send_message(chat_id, text)
        return

    chunks = []
    cur = ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) <= LIMIT:
            cur += line
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        while len(line) > LIMIT:
            chunks.append(line[:LIMIT])
            line = line[LIMIT:]
        cur = line
    if cur:
        chunks.append(cur)

    for piece in chunks:
        if piece:
            send_message(chat_id, piece)
            time.sleep(0.3)


def get_updates(offset):
    return api_call(
        "getUpdates",
        {
            "offset": offset,
            "timeout": POLL_TIMEOUT,
            "allowed_updates": '["message"]',
        },
        timeout=POLL_TIMEOUT + 20,
    )


def clear_webhook():
    try:
        api_call("deleteWebhook", {}, timeout=30)
        log("[init] webhook cleared")
    except Exception as e:
        log("[init] deleteWebhook skip: " + str(e))


def generate_reply(system_msg, history, user_text):
    messages = [dict(system_msg)] + list(history)
    messages.append({"role": "user", "content": user_text})

    reply = ""
    tools_served = False
    for _ in range(MAX_TOOL_ROUNDS):
        reply = "".join(stream_chat(messages)).strip()

        if tools_served:
            break

        marked = fetch_marked(reply)
        vmarked = fetch_vault_marked(reply)
        if not marked and not vmarked:
            break

        messages.append({"role": "assistant", "content": reply})
        payload = ""
        for token, content in marked:
            payload += "\n[содержимое файла " + token + "]\n" + content + "\n"
        for label, body in vmarked:
            payload += "\n[инструмент vault: " + label + "]\n" + body + "\n"
        messages.append({
            "role": "user",
            "content": (
                "Данные получены. Используй их и выдай финальный ответ по задаче. "
                "Больше никаких маркеров VAULT_* не выводи.\n" + payload
            ),
        })
        tools_served = True

    clean_reply = strip_tool_lines(reply)
    clean, warnings = run_checks(clean_reply)
    log_turn("assistant", clean)
    if warnings:
        log("[warnings] " + "; ".join(warnings))
    if not clean:
        clean = clean_reply if clean_reply else "Пустой ответ модели."
    return clean


def trim_history(history, limit=HISTORY_LIMIT):
    if len(history) > limit:
        del history[: len(history) - limit]


def main():
    clear_webhook()
    system_msg = {"role": "system", "content": build_system()}
    history = {}
    offset = 0

    log("=== David Telegram-мост запущен ===")
    log("Модель: " + MODEL)
    log("Белый список user_id: " + str(ALLOWED_USER_ID))
    log("Журнал: " + str(LOG_PATH))

    while True:
        try:
            resp = get_updates(offset)
        except Exception as e:
            log("[poll error] " + str(e))
            time.sleep(5)
            continue

        if not resp.get("ok"):
            log("[telegram error] " + str(resp))
            time.sleep(5)
            continue

        for update in resp.get("result", []):
            uid = update.get("update_id")
            if uid is not None:
                offset = uid + 1

            msg = update.get("message")
            if not msg:
                continue

            chat_id = msg.get("chat", {}).get("id")
            from_id = msg.get("from", {}).get("id")
            text = msg.get("text") or ""

            if from_id != ALLOWED_USER_ID:
                try:
                    send_message(chat_id, "Доступ запрещён.")
                    log("[denied] от user_id " + str(from_id))
                except Exception:
                    pass
                continue

            if not text:
                continue

            t = text.strip()
            try:
                if t in ("/start", "/help"):
                    send_long_message(chat_id, GREETING)
                else:
                    log("[user] " + t)
                    log_turn("user", t)
                    h = history.setdefault(chat_id, [])
                    ans = generate_reply(system_msg, h, t)
                    h.append({"role": "user", "content": t})
                    h.append({"role": "assistant", "content": ans})
                    trim_history(h)
                    send_long_message(chat_id, ans)
                    log("[assistant] " + ans[:300])
            except Exception as e:
                log("[handle error] " + str(e))
                log(traceback.format_exc())
                try:
                    send_message(chat_id, "Ошибка обработки. Попробуй ещё раз.")
                except Exception:
                    pass

        time.sleep(0.3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Остановлено (Ctrl+C).")
    except Exception:
        log("=== ФАТАЛЬНАЯ ОШИБКА ===")
        log(traceback.format_exc())