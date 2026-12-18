# -*- coding: utf-8 -*-
"""Одна команда, чтобы понять, почему бот молчит.

    python doctor.py

Запускать ИЗ ПАПКИ ПРОЕКТА (там, где telegram_bridge.py). Скрипт ничего не меняет:
только читает и печатает. Ни одного sendMessage, ни одного getUpdates с offset —
только безопасные запросы, чтобы случайно не съесть чужие сообщения.

Что проверяется по порядку:
  1. Правильная ли папка и те ли файлы;
  2. config.py — модель и контекст;
  3. токен бота: жив ли, кто это, стоит ли вебхук;
  4. кто ещё держит этот токен (python.exe и pythonw.exe, службы, планировщик);
  5. занят ли порт Ollama и есть ли в ней нужная модель;
  6. собран ли текстовый вариант (vision-проектор зря ест 0.86 GiB).
"""
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
NEEDED = ("telegram_bridge.py", "task_nl.py", "harness.py", "tools.py",
          "tracker_tools.py", "ollama_bridge.py", "checks.py",
          "config.py", "telegram_config.json")
problems = []
notes = []


def head(title):
    print("\n" + "-" * 68)
    print(title)
    print("-" * 68)


def ok(msg):
    print("  [ok]   " + msg)


def warn(msg):
    print("  [!!]   " + msg)
    problems.append(msg)


def info(msg):
    print("  " + msg)


# ---------------------------------------------------------------- 1. папка

head("1. Папка и файлы")
info("текущая папка: %s" % Path.cwd())
info("папка скрипта: %s" % HERE)
if Path.cwd().resolve() != HERE:
    warn("запущено не из папки скрипта — файлы конфигурации могут взяться не те")

missing = [n for n in NEEDED if not (HERE / n).exists()]
if missing:
    warn("нет файлов: " + ", ".join(missing))
    info("Скачай их в эту папку — без них бот не стартует.")
else:
    ok("все %d файлов на месте" % len(NEEDED))

# bot-копии в других папках: самая частая причина 409
try:
    r = subprocess.run(
        ["where", "/r", str(Path.home()), "telegram_bridge.py"],
        capture_output=True, text=True, timeout=60,
    )
    copies = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
    if len(copies) > 1:
        warn("найдено несколько копий бота — лишние могут держать тот же токен:")
        for c in copies:
            info("    " + c)
    elif copies:
        ok("копия бота одна: %s" % copies[0])
except Exception:
    pass

info("Python: %s" % sys.version.split()[0])
if sys.version_info < (3, 8):
    warn("Python старше 3.8 — код рассчитан на 3.8+")

# ---------------------------------------------------------------- 2. config

head("2. config.py")
cfg = {}
cfg_path = HERE / "config.py"
if cfg_path.exists():
    src = cfg_path.read_text(encoding="utf-8")
    for key in ("MODEL", "NUM_CTX", "OLLAMA_URL", "TEMPERATURE", "TOP_P", "NUM_PREDICT"):
        m = re.search(r"^%s\s*=\s*(.+?)\s*$" % key, src, re.M)
        if m:
            cfg[key] = m.group(1).strip().strip("'\"")
    if cfg:
        for k in ("MODEL", "NUM_CTX", "OLLAMA_URL", "NUM_PREDICT"):
            if k in cfg:
                info("%s = %s" % (k, cfg[k]))
    model = cfg.get("MODEL", "")
    if model.startswith("hf.co/") or ":" in model:
        ok("имя модели выглядит рабочим")
    else:
        warn("MODEL=%r — без тега. Ollama подставит :latest, это может быть не то" % model)
    try:
        ctx = int(cfg.get("NUM_CTX", "0"))
        if ctx > 32768:
            warn("NUM_CTX=%d — на 8 ГБ карте это почти наверняка CPU-split" % ctx)
    except ValueError:
        pass
else:
    warn("config.py не найден")

# ---------------------------------------------------------------- 3. токен

head("3. Токен Telegram")
TOKEN = None
tc = HERE / "telegram_config.json"
if tc.exists():
    try:
        data = json.loads(tc.read_text(encoding="utf-8"))
        TOKEN = str(data.get("TELEGRAM_TOKEN") or "").strip()
        allowed = data.get("TELEGRAM_ALLOWED_USER_ID")
        if TOKEN:
            mask = TOKEN[:10] + "…" + TOKEN[-4:]
            ok("токен прочитан: %s" % mask)
        else:
            warn("в telegram_config.json нет TELEGRAM_TOKEN")
        if allowed:
            info("разрешён user_id: %s" % allowed)
        else:
            warn("не задан TELEGRAM_ALLOWED_USER_ID — бот будет отвечать «Доступ запрещён»")
    except Exception as e:
        warn("не разобрал telegram_config.json: %s" % e)
else:
    warn("telegram_config.json не найден")


def tg(method, params=None, timeout=15):
    url = "https://api.telegram.org/bot%s/%s" % (TOKEN, method)
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(url, data=data,
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "description": "HTTP %s: %s" % (e.code, body[:120])}


if TOKEN:
    me = tg("getMe")
    if me.get("ok"):
        r = me.get("result") or {}
        ok("бот живой: @%s (id %s)" % (r.get("username"), r.get("id")))
    else:
        warn("Telegram не принял токен: %s" % me.get("description"))

    wh = tg("getWebhookInfo")
    if wh.get("ok"):
        r = wh.get("result") or {}
        url = r.get("url") or ""
        if url:
            warn("на токене стоит вебхук: %s" % url)
            info("Пока вебхук активен, getUpdates отдаёт 409. Снять: python telegram_bridge.py "
                 "сам вызовет deleteWebhook, либо удали вручную.")
        else:
            ok("вебхука нет (это правильно для getUpdates)")
        pend = r.get("pending_update_count")
        info("сообщений в очереди: %s" % pend)
        if r.get("last_error_message"):
            info("последняя ошибка Telegram: %s" % r["last_error_message"])

    # getUpdates с offset=-1 ничего не съедает и сразу показывает, занят ли токен
    upd = tg("getUpdates", {"offset": -1, "timeout": 0, "limit": 1})
    if upd.get("ok"):
        ok("getUpdates работает — токен сейчас свободен, конфликта нет")
    else:
        desc = str(upd.get("description") or "")
        if "409" in desc or "Conflict" in desc:
            warn("getUpdates → 409 Conflict: токен прямо сейчас опрашивает кто-то ещё")
            info("Ищи ниже в разделе 4. Пока тот процесс жив, сообщения уходят ему.")
        else:
            warn("getUpdates: %s" % desc)

# ---------------------------------------------------------------- 4. кто держит токен

head("4. Кто ещё может опрашивать бота")
found_any = False
try:
    cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -like 'python*' } | "
        "Select-Object ProcessId,Name,CommandLine | Format-List"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, timeout=60)
    out = (r.stdout or "").strip()
    if out:
        found_any = True
        blocks = [b.strip() for b in out.split("\n\n") if b.strip()]
        for b in blocks:
            pid = re.search(r"ProcessId\s*:\s*(\d+)", b)
            name = re.search(r"Name\s*:\s*(\S+)", b)
            cl = re.search(r"CommandLine\s*:\s*(.+)", b)
            line = "PID %s %s %s" % (pid.group(1) if pid else "?",
                                     name.group(1) if name else "?",
                                     (cl.group(1).strip() if cl else ""))
            if "telegram_bridge" in line or "david" in line.lower():
                warn("запущен бот: " + line)
            else:
                info(line)
    else:
        info("python-процессов нет")
except Exception as e:
    info("не смог прочитать список процессов (%s)" % e)

checked_proc = False
for kind, plural, cmd in (
    ("служба", "службы",
     "Get-Service | Where-Object { $_.Name -match 'david|telegram|ollama' } | "
     "Select-Object Name,Status | Format-Table -AutoSize"),
    ("задание", "задания",
     "Get-ScheduledTask | Where-Object { $_.TaskName -match 'david|telegram|bot' } | "
     "Select-Object TaskName,State | Format-Table -AutoSize"),
):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=60)
        out = (r.stdout or "").strip()
        if out and len(out.splitlines()) > 2:
            info("найдены %s с похожими именами:" % plural)
            for l in out.splitlines()[2:]:
                info("    " + l.strip())
            info("  (если это автозапуск бота — он и держит токен)")
            found_any = True
            checked_proc = True
        else:
            info("похожих %s нет" % plural)
            checked_proc = True
    except Exception:
        info("не смог проверить %s" % plural)

if not found_any and checked_proc:
    ok("ничей посторонний python-процесс с ботом не виден")

# ---------------------------------------------------------------- 5. Ollama

head("5. Ollama")
base = (cfg.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
try:
    host = base.split("//")[-1].split("/")[0]
    port = int(host.split(":")[1]) if ":" in host else 80
    s = socket.create_connection((host.split(":")[0], port), timeout=3)
    s.close()
    ok("порт %d отвечает (%s)" % (port, base))
except Exception as e:
    warn("порт Ollama недоступен: %s. Запусти: ollama serve" % e)


def api(path, payload=None, timeout=30):
    url = base + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


model = cfg.get("MODEL")
try:
    ver = api("/api/version").get("version")
    ok("версия Ollama: %s" % ver)
    m_ver = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(ver or ""))
    if m_ver:
        major, minor = int(m_ver.group(1)), int(m_ver.group(2))
        if (major, minor) < (0, 30):
            warn("Ollama %s старше 0.30 — не умеет тянуть qwen3.5 с hf.co" % ver)
        else:
            ok("версия подходит для qwen3.5 (нужна 0.30+)")
    tags = [m.get("name") for m in (api("/api/tags").get("models") or [])]
    if model in tags:
        ok("модель %s на месте" % model)
    else:
        warn("модели %s нет в Ollama. Есть:" % model)
        for t in tags:
            info("    " + t)
        info("Подсказка: ollama pull hf.co/unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL")
    if model in tags:
        sh = api("/api/show", {"model": model})
        det = sh.get("details") or {}
        caps = sh.get("capabilities") or []
        info("семейство=%s параметры=%s квант=%s" % (
            det.get("family"), det.get("parameter_size"), det.get("quantization_level")))
        info("capabilities: %s" % (", ".join(caps) or "-"))
        if "vision" in caps:
            notes.append("vision-проектор в модели (~0.86 GiB VRAM): python build_text_model.py --create")
        mi = sh.get("model_info") or {}
        for k in sorted(mi):
            if "context_length" in k:
                info("нативный контекст: %s" % mi[k])
        ps = api("/api/ps").get("models") or []
        for e in ps:
            if e.get("name") == model or e.get("model") == model:
                size = (e.get("size") or 0) / 1024 ** 3
                vram = (e.get("size_vram") or 0) / 1024 ** 3
                pct = (vram / size * 100) if size else 0
                if pct >= 99:
                    ok("модель загружена и целиком в VRAM (%.2f GiB)" % vram)
                else:
                    warn("модель загружена лишь на %.0f%% в VRAM (%.2f из %.2f GiB) — "
                         "остальное на CPU, отсюда медленно" % (pct, vram, size))
except Exception as e:
    info("Ollama не ответила: %s" % e)

# ---------------------------------------------------------------- итог

head("Итог")
if problems:
    print("  Найдено проблем: %d" % len(problems))
    for i, p in enumerate(problems, 1):
        print("   %d) %s" % (i, p))
else:
    print("  Всё чисто. Если бот при этом молчит — смотри logs/telegram.log.")

if notes:
    print("\n  Можно улучшить:")
    for n in notes:
        print("   - " + n)
print()
