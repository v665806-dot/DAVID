# -*- coding: utf-8 -*-
"""Самопроверка парсера дат Давида. Запуск:  python check_dates.py

Не требует Ollama, сети и vault: подменяет vault_tools заглушкой и гоняет
разбор фраз через настоящий task_nl. Если все строки «OK» — тот код,
что сейчас на диске, даты считает правильно.

Зачем: если в Telegram задача снова получает 30.11, этот скрипт за 2 секунды
покажет, дело в коде на диске или в незапущенном заново процессе бота.
"""
import datetime
import sys
import types

# --- заглушка vault_tools: task_nl импортирует tracker_tools, тот — vault_tools
_vt = types.ModuleType("vault_tools")
_vt.VAULT_ROOT = "."
_vt.list_notes = lambda *a, **k: []
_vt.read_note = lambda *a, **k: ""
_vt.create_note = lambda *a, **k: None
_vt.modify_note = lambda *a, **k: None
sys.modules.setdefault("vault_tools", _vt)

import task_nl  # noqa: E402

D = datetime.date.today()


def iso(days):
    return (D + datetime.timedelta(days=days)).isoformat()


def wo_to_sun():
    """Ближайший день недели строго после сегодняшнего."""
    for n in range(1, 8):
        wd = (D + datetime.timedelta(days=n)).weekday()
        if wd == 2:          # среда
            return D + datetime.timedelta(days=n)
    return D


CASES = [
    # (фраза, ожидаемая дата, ожидаемое название)
    ("создай задачу на завтра купить хлеб", iso(1), "купить хлеб"),
    ("создай задачу купить хлеб завтра", iso(1), "купить хлеб"),
    ("добавь задачу на послезавтра позвонить", iso(2), "позвонить"),
    ("создай задачу через 3 дня проверить логи", iso(3), "проверить логи"),
    ("создай задачу на следующей неделе проверить машину", None, "проверить машину"),
    ("создай задачу без даты починить кран", None, "починить кран"),
    ("создай задачу купить 1.5 кг муки", None, "купить 1.5 кг муки"),
    ("создай задачу на 20 декабря купить подарок", None, "купить подарок"),
    ("создай задачу подготовить отчёт к пятнице", None, "подготовить отчёт"),
    ("создай задачу прямо сейчас купить билет", None, "прямо сейчас купить билет"),
]

ok = True
print("Сегодня: %s (%s)" % (D.isoformat(), task_nl.PARSER_VERSION if hasattr(task_nl, "PARSER_VERSION") else "версия не найдена"))
print()

for text, want_due, want_title in CASES:
    p = task_nl.parse_task_nl(text)
    if p is None:
        print("  FAIL  %-52s -> None" % text)
        ok = False
        continue
    due = p.get("due")
    title = p.get("title")
    good = (due == want_due or want_due is None) and title == want_title
    print("  %s  %-52s -> due=%s | %s" % ("OK  " if good else "FAIL", text, due, title))
    if not good:
        ok = False

# «сегодня» / «в пятницу» — проверяем отдельно, здесь ожидания зависят от дня недели
print()
for phrase in ("сегодня", "завтра", "послезавтра", "через неделю", "к пятнице"):
    print("  %-16s -> %s" % (phrase, task_nl.parse_due(phrase)))

print()
print("ИТОГ:", "OK" if ok else "FAIL — код на диске старый или парсер сломан")
sys.exit(0 if ok else 1)
