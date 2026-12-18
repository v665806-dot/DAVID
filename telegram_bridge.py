"""Telegram-мост David v5: чат + команды task-tracker + файловое логирование.

Команды (обрабатываются без вызова модели):
    /tasks              показать доску (todo/doing/review/done)
    /wip                загруженность по WIP-лимитам
    /task <текст> [p:high|medium|low] [due:ГГГГ-ММ-ДД] [prj:Проект]
    /move <имя> <todo|doing|review|done>

Изменения v5:
  - автоудаление сообщений удалено полностью (сообщения остаются в чате);
  - системный промпт обновляется по TTL;
  - до MAX_TOOL_ROUNDS кругов инструментов;
  - в лог пишется сырой ответ модели и причина остановки генерации.
"""

import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import tracker_tools as tracker
import task_nl

from harness import build_system, strip_tool_lines, log_turn
from ollama_bridge import stream_chat
from tools import fetch_marked, fetch_vault_marked
from checks import run_checks
from config import MODEL, AGENT_NAME
import voice_stt

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_URL = "https://api.telegram.org/bot"
CONFIG_PATH = Path(__file__).with_name("telegram_config.json")
LOG_PATH = Path(__file__).with_name("logs") / "telegram.log"
LOCK_PATH = Path(__file__).with_name("telegram_bridge.lock")
_lock_fh = None

MAX_TOOL_ROUNDS = 3
HISTORY_LIMIT = 20
POLL_TIMEOUT = 30

# Системный промпт пересобирается не чаще раза в SYSTEM_TTL секунд,
# чтобы новые заметки появлялись в карте vault без перезапуска бота.
SYSTEM_TTL = 120.0

GREETING = (
    "Привет! Я David - твой локальный ИИ-исполнительный ассистент.\n"
    "Работаю через Ollama на твоём ПК. Пиши вопрос или задачу.\n\n"
    "Команды трекера:\n"
    "/tasks - доска задач\n"
    "/wip - загруженность\n"
    "/task <текст> - создать задачу\n"
    "/move <имя> <статус> - двигать карточку"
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


# ---------------------------------------------------------------- Telegram API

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
    r = api_call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=30)
    return (r.get("result") or {}).get("message_id")


def send_long_message(chat_id, text):
    if not text:
        text = "Пустой ответ."
    LIMIT = 4000
    if len(text) <= LIMIT:
        return [send_message(chat_id, text)]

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

    ids = []
    for piece in chunks:
        if piece:
            ids.append(send_message(chat_id, piece))
            time.sleep(0.3)
    return ids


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


def acquire_single_instance():
    """Telegram отдаёт 409 Conflict, если getUpdates зовут из двух мест одновременно.

    Блокировочный файл: второй запуск сразу говорит, какой PID держит токен,
    вместо бесконечного «[poll error] 409» в консоли.
    """
    global _lock_fh
    if not LOCK_PATH.exists() or LOCK_PATH.stat().st_size == 0:
        LOCK_PATH.write_text(" ", encoding="utf-8")
    fh = open(LOCK_PATH, "r+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        pid = (fh.read() or "").strip() or "?"
        print("Мост уже запущен в другом окне (PID %s) — Telegram не отдаёт один токен двум." % pid)
        print("Найди его:  Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Select-Object ProcessId,CommandLine")
        print("Или убей:   taskkill /PID %s /F" % pid)
        print("Лок-файл:   %s" % LOCK_PATH)
        sys.exit(2)
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    fh.seek(0)
    _lock_fh = fh
    return fh


def log_bot_identity():
    try:
        me = (api_call("getMe", {}, timeout=20, retries=1) or {}).get("result") or {}
        log("[init] бот: @%s (id %s)" % (me.get("username"), me.get("id")))
    except Exception as e:
        log("[init] getMe: " + str(e))


def log_webhook_info():
    try:
        r = api_call("getWebhookInfo", {}, timeout=20, retries=1)
        info = (r or {}).get("result") or {}
        log("[telegram] webhook=%s pending=%s last_error=%s" % (
            info.get("url") or "(нет)",
            info.get("pending_update_count"),
            info.get("last_error_message") or "-",
        ))
    except Exception as e:
        log("[telegram] getWebhookInfo: " + str(e))


def clear_webhook():
    try:
        api_call("deleteWebhook", {}, timeout=30)
        log("[init] webhook cleared")
    except Exception as e:
        log("[init] deleteWebhook skip: " + str(e))


# ------------------------------------------------------------- системный промпт

_system_cache = {"ts": 0.0, "msg": None}


def get_system_msg():
    now = time.time()
    if _system_cache["msg"] is None or (now - _system_cache["ts"]) > SYSTEM_TTL:
        try:
            _system_cache["msg"] = {"role": "system", "content": build_system()}
            _system_cache["ts"] = now
            log("[system] промпт пересобран (%d символов)" % len(_system_cache["msg"]["content"]))
        except Exception as e:
            log("[system] ошибка сборки промпта: " + str(e))
            if _system_cache["msg"] is None:
                raise
    return _system_cache["msg"]


# --------------------------------------------------------------------- генерация

def handle_command(t):
    # Обрабатываем текстовые команды/интенты без вызова LLM (см. task_nl.dispatch).
    return task_nl.dispatch(t)


def generate_reply(system_msg, history, user_text):
    messages = [dict(system_msg)] + list(history)
    messages.append({"role": "user", "content": user_text})

    reply = ""
    stats = {}

    for round_i in range(MAX_TOOL_ROUNDS):
        stats = {}
        try:
            reply = "".join(stream_chat(messages, stats=stats)).strip()
        except Exception as e:
            log("[ollama error] " + str(e))
            return "Не смог получить ответ от локальной модели. Проверь, что Ollama запущен (ollama serve)."

        log("[raw] " + reply[:400].replace("\n", " "))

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

        last_round = (round_i == MAX_TOOL_ROUNDS - 1)
        instruction = (
            "Данные получены. Используй их и выдай финальный ответ по задаче. "
            "Больше никаких маркеров VAULT_* и READ_FILE не выводи.\n"
        )
        if last_round:
            instruction = (
                "Данные получены. Это последний круг: ответь финальным текстом "
                "по существу, без каких-либо маркеров.\n"
            )
        messages.append({"role": "user", "content": instruction + payload})
        log("[tool] круг %d: файлов %d, vault-инструментов %d"
            % (round_i + 1, len(marked), len(vmarked)))

    clean_reply = strip_tool_lines(reply)
    clean, warnings = run_checks(clean_reply)
    log_turn("assistant", clean)

    if warnings:
        log("[warnings] " + "; ".join(warnings))

    if not clean:
        thinking = stats.get("thinking") or ""
        done_reason = stats.get("done_reason")
        if thinking:
            log("[empty] модель ушла в размышления: %d символов thinking, done_reason=%s"
                % (len(thinking), done_reason))
            return (
                "Модель потратила весь лимит на размышления и не выдала ответ. "
                "Попробуй переформулировать короче или увеличь NUM_PREDICT в config.py."
            )
        log("[empty] пустой ответ модели, done_reason=%s" % done_reason)
        return clean_reply if clean_reply else "Пустой ответ модели."

    return clean


def trim_history(history, limit=HISTORY_LIMIT):
    if len(history) > limit:
        del history[: len(history) - limit]


# ------------------------------------------------------------------------- main

def main():
    acquire_single_instance()
    clear_webhook()
    log_bot_identity()
    history = {}
    offset = 0

    log("=== David Telegram-мост v5 запущен ===")
    log("Модель: " + MODEL)
    # Какую модель реально видит Ollama под этим именем: имя в config.py ничего не говорит
    # о том, что за файл лежит в хранилище (pull с hf.co — это те же веса под длинным именем).
    try:
        import json as _json, urllib.request as _u
        from config import OLLAMA_URL as _ou
        _req = _u.Request(_ou.rstrip("/") + "/api/show",
                          data=_json.dumps({"model": MODEL}).encode(),
                          headers={"Content-Type": "application/json"})
        with _u.urlopen(_req, timeout=15) as _r:
            _info = _json.loads(_r.read())
        _det = _info.get("details") or {}
        log("Модель (Ollama): семейство=%s, параметры=%s, квант=%s, capabilities=%s" % (
            _det.get("family"), _det.get("parameter_size"), _det.get("quantization_level"),
            ", ".join(_info.get("capabilities") or []) or "-"))
    except Exception as _e:
        log("[init] /api/show: " + str(_e))
    # Версия парсера дат: если в логе не "2026-12-17-dates", значит запущен старый процесс
    # или на диске лежит старая копия task_nl.py — оба случая чинятся по-разному.
    log("Парсер дат: " + getattr(task_nl, "PARSER_VERSION", "НЕТ (старый task_nl.py)"))
    # путь и время правки файла: сразу видно, что процесс поднят из нужной папки,
    # а не из старой копии проекта
    try:
        import os as _os
        _f = _os.path.abspath(task_nl.__file__)
        log("task_nl.py: %s (%s)" % (_f, time.strftime("%Y-%m-%d %H:%M", time.localtime(_os.path.getmtime(_f)))))
    except Exception:
        pass
    log("Белый список user_id: " + str(ALLOWED_USER_ID))

    while True:
        try:
            resp = get_updates(offset)
        except urllib.error.HTTPError as e:
            if e.code == 409:
                log("[poll error] 409 Conflict — этот же токен уже опрашивает другой процесс "
                    "(второе окно, старая копия проекта или другой ПК). Пока он жив, сообщения "
                    "сюда не придут.")
                log_webhook_info()
                time.sleep(10)
                continue
            log("[poll error] " + str(e))
            time.sleep(5)
            continue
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
                voice = msg.get("voice")
                if not voice:
                    continue
                try:
                    log("[voice] получено голосовое сообщение, распознаю...")
                    text = voice_stt.transcribe_voice(voice, TOKEN)
                    log("[voice->text] " + text)
                except Exception as e:
                    log("[voice error] " + str(e))
                    try:
                        send_message(chat_id, "Не удалось распознать голос. Попробуй ещё раз.")
                    except Exception:
                        pass
                    continue

            t = text.strip()
            try:
                if t in ("/start", "/help"):
                    send_long_message(chat_id, GREETING)
                    continue

                cmd_reply = handle_command(t)
                if cmd_reply is not None:
                    log("[cmd] " + t)
                    log("[cmd->] " + cmd_reply.replace("\n", " | ")[:300])
                    send_long_message(chat_id, cmd_reply)
                    continue

                log("[user] " + t)
                log_turn("user", t)
                h = history.setdefault(chat_id, [])
                ans = generate_reply(get_system_msg(), h, t)
                h.append({"role": "user", "content": t})
                h.append({"role": "assistant", "content": ans})
                trim_history(h)
                send_long_message(chat_id, ans)
                log("[assistant] " + ans[:300].replace("\n", " "))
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