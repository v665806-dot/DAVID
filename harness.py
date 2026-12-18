"""Диалоговый цикл Давида поверх Ollama."""
import sys
import json
import datetime
import re

import vault_tools as vt

from config import MODEL, RULES_FILE, LOG_DIR, AGENT_NAME
from ollama_bridge import stream_chat
from tools import fetch_marked, fetch_vault_marked
from checks import run_checks

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MAX_TOOL_ROUNDS = 3

TOOL_LINE = re.compile(r"^\s*(?:VAULT_(?:LIST|READ|AUDIT|FIND)\b|READ_FILE\b)", re.I)

# Ограничители, чтобы системный промпт не раздувал контекст маленькой модели.
MAX_INDEX_CHARS = 4000
MAX_SUBFOLDERS = 40
MAX_TASK_NAMES = 25
MAX_ROOT_FILES = 80
MAX_MAP_FOLDERS = 60

MEMORY_HEADER = (
    "\n\n# ПАМЯТЬ: ЗОНА DAVID И ВЕСЬ VAULT\n"
    "Ниже автоматически загружены: карта всего vault, содержимое david/index.md "
    "и список файлов зоны david/.\n\n"
    "ПРАВИЛА ДОСТУПА К VAULT:\n"
    "1. david/ — зона ЗАПИСИ. Только здесь разрешено создавать и изменять заметки.\n"
    "2. Все остальные папки vault — РЕЖИМ ЧТЕНИЯ (REFERENCE). Они существуют, "
    "их можно перечислять и читать, но менять нельзя.\n"
    "3. Чтобы увидеть содержимое папки вне david/, выведи отдельной строкой: "
    "VAULT_LIST <папка>   (например: VAULT_LIST 6. БИЗНЕС-ПРОЦЕССЫ)\n"
    "4. Чтобы прочитать конкретную заметку, выведи отдельной строкой: "
    "VAULT_READ <путь.md>\n"
    "5. НИКОГДА не утверждай, что папки или заметки нет, пока не проверил её "
    "через VAULT_LIST или VAULT_READ. Отсутствие файла в списке david/ "
    "НЕ означает, что его нет в vault.\n"
    "6. Для поиска по теме сразу используй: VAULT_FIND <слово> — он ищет по "
    "именам файлов и по тексту заметок всего vault.\n"
    "7. Маркеры VAULT_LIST / VAULT_READ за содержимым index.md и за списком "
    "файлов david/ не выводи — эти данные уже приведены ниже.\n"
    "8. Полный список задач доступен по VAULT_LIST david/tasks — "
    "в памяти ниже он сокращён.\n"
)


def log_turn(role, text):
    try:
        with open(LOG_DIR / "session.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(
                {"ts": datetime.datetime.now().isoformat(),
                 "role": role, "text": text},
                ensure_ascii=False) + "\n")
    except Exception:
        pass


def _clip(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[обрезано: показаны первые %d символов]" % limit


def vault_map():
    """Карта всего vault: папки, подпапки и количество заметок."""
    try:
        notes = [n for n in vt.list_notes("", recursive=True) if not n.endswith(".bak")]
    except Exception as e:
        return "## Карта vault\n(ОШИБКА загрузки: %s)" % e

    top = {}
    subs = {}
    root_files = []

    for n in notes:
        parts = n.split("/")
        if len(parts) == 1:
            root_files.append(n)
            continue
        head = parts[0]
        top[head] = top.get(head, 0) + 1
        if len(parts) >= 3:
            subs.setdefault(head, {})
            subs[head][parts[1]] = subs[head].get(parts[1], 0) + 1

    lines = [
        "## Карта vault",
        "Корень: %s" % vt.VAULT_ROOT,
        "Всего .md в vault: %d" % len(notes),
        "",
        "### Папки верхнего уровня",
    ]

    ordered = sorted(top, key=lambda x: (-top[x], x.lower()))
    for folder in ordered[:MAX_MAP_FOLDERS]:
        zone = "   <-- ЗОНА ЗАПИСИ" if folder == "david" else "   (только чтение)"
        lines.append("- %s/ — %d заметок%s" % (folder, top[folder], zone))
        sub = subs.get(folder) or {}
        for s in sorted(sub, key=lambda x: (-sub[x], x.lower()))[:MAX_SUBFOLDERS]:
            lines.append("    - %s/ — %d" % (s, sub[s]))
        if len(sub) > MAX_SUBFOLDERS:
            lines.append("    - ... и ещё %d подпапок" % (len(sub) - MAX_SUBFOLDERS))
    if len(ordered) > MAX_MAP_FOLDERS:
        lines.append("- ... и ещё %d папок" % (len(ordered) - MAX_MAP_FOLDERS))

    if root_files:
        lines.append("")
        lines.append("### Заметки в корне vault")
        for f in root_files[:MAX_ROOT_FILES]:
            lines.append("- " + f)
        if len(root_files) > MAX_ROOT_FILES:
            lines.append("- ... и ещё %d" % (len(root_files) - MAX_ROOT_FILES))

    return "\n".join(lines)


def david_files():
    """Файлы зоны david/; задачи сжимаются, чтобы не раздувать контекст."""
    try:
        notes = [str(n) for n in vt.list_notes(recursive=True)]
    except Exception as e:
        return "## Файлы зоны david/\n(ОШИБКА загрузки: %s)" % e

    clean = [n for n in notes if n.startswith("david/") and not n.endswith(".bak")]
    tasks = [n for n in clean if n.startswith("david/tasks/")]
    other = [n for n in clean if not n.startswith("david/tasks/")]

    lines = ["## Файлы зоны david/ (без .bak)"]
    if other:
        for n in other:
            lines.append("- " + n)
    else:
        lines.append("(кроме задач файлов нет)")

    if tasks:
        lines.append("")
        lines.append("## Задачи david/tasks/ — всего %d" % len(tasks))
        for n in tasks[:MAX_TASK_NAMES]:
            lines.append("- " + n)
        if len(tasks) > MAX_TASK_NAMES:
            lines.append("- ... и ещё %d (полный список: VAULT_LIST david/tasks)"
                         % (len(tasks) - MAX_TASK_NAMES))

    return "\n".join(lines)


def boot_memory():
    parts = []

    try:
        idx = vt.read_note("david/index.md")
        if idx and idx.strip():
            parts.append("## david/index.md (путеводитель зоны)\n" + _clip(idx, MAX_INDEX_CHARS))
        else:
            parts.append("## david/index.md\n(файл пуст или не найден)")
    except Exception as e:
        parts.append("## david/index.md\n(ОШИБКА загрузки: %s)" % e)

    parts.append(vault_map())
    parts.append(david_files())
    return "\n\n".join(parts)


def build_system():
    # Дата ставится в момент сборки промпта: иначе Давид считает «завтра» от неверной точки отсчёта.
    today = datetime.date.today()
    wd = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")[today.weekday()]
    stamp = (
        "\n\n# СЕГОДНЯШНЯЯ ДАТА\n"
        "%s, %s. Завтра %s. Послезавтра %s.\n"
    ) % (
        wd, today.isoformat(),
        (today + datetime.timedelta(days=1)).isoformat(),
        (today + datetime.timedelta(days=2)).isoformat(),
    )
    return RULES_FILE.read_text(encoding="utf-8", errors="replace") + stamp + MEMORY_HEADER + boot_memory()


def strip_tool_lines(text):
    return "\n".join(l for l in text.splitlines() if not TOOL_LINE.match(l)).strip()


def main():
    messages = [{"role": "system", "content": build_system()}]
    print(AGENT_NAME + " на связи. Модель: " + MODEL)
    print("Команда /exit - выход.")

    while True:
        try:
            user = input("> ")
        except (EOFError, KeyboardInterrupt):
            break
        user = user.strip()
        if not user:
            continue
        if user.lower() in ("/exit", "/quit"):
            break
        log_turn("user", user)
        messages.append({"role": "user", "content": user})

        reply = ""
        tools_served = False
        for _ in range(MAX_TOOL_ROUNDS):
            reply_parts = []
            for piece in stream_chat(messages):
                reply_parts.append(piece)
                sys.stdout.write(piece)
                sys.stdout.flush()
            reply = "".join(reply_parts).strip()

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
            print("\n[инструмент: данные загружены]\n")

        clean_reply = strip_tool_lines(reply)
        clean, warnings = run_checks(clean_reply)
        log_turn("assistant", clean)
        for w in warnings:
            print("\n[ПРОВЕРКА] " + w)
        print()
    print("\nСессия завершена.")


if __name__ == "__main__":
    main()
