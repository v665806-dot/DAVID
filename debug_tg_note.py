# -*- coding: utf-8 -*-
"""Отладка ветки чтения заметки (путь Telegram) без PowerShell-пайпа.

Запуск:
    python debug_tg_note.py
"""
import sys
import inspect

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from harness import build_system, strip_tool_lines, log_turn
from ollama_bridge import stream_chat
from tools import fetch_marked, fetch_vault_marked
from checks import run_checks
import tools
import vault_tools as vault

print("=== MARKER PATTERNS ===", flush=True)
for name in ["VAULT_READ_MARKER", "VAULT_LIST_MARKER", "VAULT_AUDIT_MARKER", "READ_MARKER"]:
    rx = getattr(tools, name, None)
    print(name, "->", getattr(rx, "pattern", rx), flush=True)

print("\n=== vault.read_note signature ===", flush=True)
print(inspect.signature(vault.read_note), flush=True)
print("=== vault.list_notes signature ===", flush=True)
print(inspect.signature(vault.list_notes), flush=True)

user_text = "посмотри что есть по бюджетированию"
messages = [
    {"role": "system", "content": build_system()},
    {"role": "user", "content": user_text},
]

reply = ""
for rnd in range(3):
    print("\n===== ROUND %d RAW STREAM =====" % (rnd + 1), flush=True)
    reply = ""
    for piece in stream_chat(messages):
        reply += piece
        print(piece, end="", flush=True)
    reply = reply.strip()
    print("\n===== ROUND %d END (len=%d) =====" % (rnd + 1, len(reply)), flush=True)

    marked = fetch_marked(reply)
    vmarked = fetch_vault_marked(reply)
    print("fetch_marked tokens ->", [t for t, _ in marked], flush=True)
    print("fetch_vault_marked labels ->", [x[0] for x in vmarked], flush=True)
    for label, body in vmarked:
        print("--- body: " + label + " ---", flush=True)
        print(body[:500], flush=True)

    if not marked and not vmarked:
        print("NO TOOLS -> BREAK", flush=True)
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

clean_reply = strip_tool_lines(reply)
clean, warnings = run_checks(clean_reply)
print("\n===== FINAL =====", flush=True)
print("clean_reply len:", len(clean_reply), flush=True)
print("clean_reply:", repr(clean_reply[:800]), flush=True)
print("warnings:", warnings, flush=True)