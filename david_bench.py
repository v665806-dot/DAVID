#!/usr/bin/env python3
"""Бенчмарк Давида: измеряет то, что пользователь реально чувствует.

Адаптация харнесса sybil-solutions/inference-optimisation под Ollama /api/chat.
Считает не «tok/s вообще», а цену одного сообщения в Telegram:
  - сколько стоит prefill системного промпта (правила + карта vault);
  - работает ли префикс-кэш (иначе каждый ход пересчитывает 7-8К токенов);
  - сколько занимает полный круг с инструментами;
  - сколько токенов уходит в thinking до первого видимого символа.

Только stdlib. Токены берутся из статистики сервера (eval_count/prompt_eval_count),
а не из стрима — иначе цифры врут.

    python3 david_bench.py env                    # железо, модель, env процесса ollama
    python3 david_bench.py ceiling                # теоретический потолок decode
    python3 david_bench.py run baseline           # полный прогон -> david-ledger.jsonl
    python3 david_bench.py run num_ctx_16k --tag "OLLAMA_NUM_PARALLEL=2"
    python3 david_bench.py show                   # таблица всех прогонов
    python3 david_bench.py report                 # сравнение baseline vs последний
    python3 david_bench.py prompt --system-file david-rules.md
                                                  # из чего состоят 4-8К токенов системного промпта
    python3 david_bench.py gate --system-file david-rules.md
                                                  # не режется ли окно: цел ли код на дне контекста
    python3 david_bench.py ab --control num_ctx=8192 --candidate num_ctx=16384
                                                  # честное A/B: чередование, а не «до и после»
    python3 david_bench.py first                  # сколько ждёт человек после паузы
"""
import json
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# Консоль Windows по умолчанию пишет в cp1251/cp866 и падает на «Δ» и «→» — ровно там,
# где печатается таблица. Один раз перенастраиваем поток: вывод не сорвётся ни в терминале,
# ни при `> out.txt`. errors=replace — страховка для совсем старых сборок.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from config import OLLAMA_URL, MODEL
except Exception:  # бенч можно гонять и без config.py
    OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
    MODEL = os.environ.get("DAVID_MODEL", "david-qwen:latest")

BASE = OLLAMA_URL.rstrip("/")
LEDGER = "david-ledger.jsonl"
CONFIG_DIR = "configs"

# Фиксированная панель. Менять нельзя: скорость декода зависит от содержания,
# иначе прогоны несравнимы между собой (правило из references/methodology.md).
PROMPTS = [
    "Объясни по шагам, как работает TCP congestion control: slow start и fast recovery.",
    "Напиши письмо клиенту: переносим демо на следующую неделю, причина — не готов интеграционный слой.",
    "Разбери по пунктам, чем B-tree отличается от LSM-tree для нагрузки с преобладанием записи.",
    "Составь план на день из задач трекера, у которых высокий приоритет и дедлайн на этой неделе.",
    "Коротко: что значит «хороший ответ» в моих правилах и как ты его проверяешь перед отправкой?",
]

FILLER = ("река камень бумага облако двигатель сад серебро рынок зима апельсин сигнал гавань "
          "фиалка свеча лес зеркало гром медь луг фонарь").split()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ транспорт

# None = ещё не проверяли; False = сервер не принимает поле think (Ollama < 0.6).
_THINK_OK = None


def post_stream(payload, timeout=1800):
    """Один стриминговый запрос к /api/chat с авто-фолбэком по полю think.

    Старые сборки Ollama отвечают 400 на незнакомое поле think — без фолбэка
    прогон падал бы целиком, хотя модель просто не умеет размышления.
    """
    global _THINK_OK
    try:
        return _post_stream_once(payload, timeout)
    except RuntimeError as e:
        if _THINK_OK is not False and "think" in str(e).lower():
            _THINK_OK = False
            log("  (сервер не принимает think — повторяю запрос без этого поля)")
            return _post_stream_once({k: v for k, v in payload.items() if k != "think"}, timeout)
        raise


def _post_stream_once(payload, timeout=1800):
    """Один стриминговый запрос к /api/chat. Возвращает метрики из статистики сервера."""
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    ttft_any = ttft_content = None
    text = []
    stats = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
                think = msg.get("thinking") or msg.get("reasoning") or ""
                if think and ttft_any is None:
                    ttft_any = time.monotonic() - t0
                if piece:
                    if ttft_any is None:
                        ttft_any = time.monotonic() - t0
                    if ttft_content is None:
                        ttft_content = time.monotonic() - t0
                    text.append(piece)
                if chunk.get("done"):
                    stats = chunk
                    break
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError("HTTP %s: %s" % (e.code, body)) from e

    wall = time.monotonic() - t0
    ec = stats.get("eval_count") or 0
    ed = stats.get("eval_duration") or 0
    pc = stats.get("prompt_eval_count") or 0
    pd = stats.get("prompt_eval_duration") or 0

    return {
        "ttft_ms": round((ttft_content or ttft_any or wall) * 1000, 1),
        "ttft_hidden_ms": round(ttft_any * 1000, 1) if ttft_any else None,
        "wall_s": round(wall, 2),
        "prompt_tokens": pc,
        "gen_tokens": ec,
        "prefill_s": round(pd / 1e9, 3) if pd else None,
        "prefill_tps": round(pc / (pd / 1e9), 1) if pd else None,
        # мс prefill на токен. На попадании в префикс-кэш падает на 2-3 порядка,
        # поэтому по нему видно переиспользование даже там, где tok/s врёт.
        "prefill_ms_per_tok": round(pd / 1e6 / pc, 4) if pd and pc else None,
        "decode_tps": round(ec / (ed / 1e9), 1) if ed else None,
        "load_s": round((stats.get("load_duration") or 0) / 1e9, 2),
        "done_reason": stats.get("done_reason"),
        "answer_chars": sum(len(t) for t in text),
        "text": "".join(text),
    }


def chat_once(prompt, max_tokens=160, system=None, think=False, num_ctx=None):
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    payload = {"model": MODEL, "messages": msgs, "stream": True, "think": bool(think)}
    opts = {"temperature": 0.6, "num_predict": max_tokens}
    if num_ctx:
        opts["num_ctx"] = num_ctx
    payload["options"] = opts
    return post_stream(payload)


# ------------------------------------------------------------------ окружение

def api_get(path, timeout=10):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def ollama_ps():
    """Что реально загружено и на чём считается: GPU / CPU-split."""
    try:
        out = subprocess.run(["ollama", "ps"], capture_output=True, text=True, timeout=15).stdout
        return [l for l in out.strip().splitlines() if l.strip()]
    except Exception as e:
        return ["(ollama ps недоступен: %s)" % e]


def _win_env_dict():
    """Windows: OLLAMA_* из реестра (system + user). Это конфиг, который наследует при старте `ollama serve`."""
    found = {}
    if os.name != "nt":
        return found
    import winreg
    roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    )
    for root, path in roots:
        try:
            with winreg.OpenKey(root, path) as key:
                i = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    if name.upper().startswith("OLLAMA_"):
                        found[name] = str(value)
                    i += 1
        except OSError:
            continue
    return found


def windows_hw():
    """GPU / питание / раскладка планок RAM (= канал памяти) / CPU / занятость VRAM.
    PowerShell отдаёт ТОЛЬКО ASCII: русские подписи добавляются здесь, а не в PS,
    иначе Windows перемешивает кодировку и выводит кракозябры."""
    lines = []

    def ps(cmd):
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                                 capture_output=True, text=True, timeout=45)
            return (out.stdout or "").strip()
        except Exception as e:
            return "(ошибка: %s)" % e

    gpu = ps(
        "(Get-CimInstance Win32_VideoController | ForEach-Object { "
        "$_.Name + ' | VRAM ' + [math]::Round($_.AdapterRAM/1MB,0) + ' MB | driver ' + $_.DriverVersion "
        "}) -join '; '"
    )
    lines.append("GPU: " + (gpu or "не определена"))

    nvidia = ps(
        "nvidia-smi --query-gpu=memory.total,memory.used,memory.free --format=csv,noheader,nounits"
    )
    lines.append("VRAM (nvidia-smi, total/used/free MB): " + (nvidia or "nvidia-smi недоступен"))

    batt = ps(
        "$b=Get-CimInstance Win32_Battery; "
        "if($b){'BatteryStatus=' + $b.BatteryStatus + ' (1=battery, 2=AC)'} "
        "else{'no battery (desktop/dock)'}"
    )
    lines.append("Питание: " + (batt or "?"))

    ram = ps(
        "$m = Get-CimInstance Win32_PhysicalMemory | Sort-Object DeviceLocator; "
        "$n = ($m | Measure-Object).Count; "
        "'slots=' + $n + ' total=' + [math]::Round(($m | Measure-Object Capacity -Sum).Sum/1GB,0) + 'GB; ' + "
        "(($m | ForEach-Object { $_.DeviceLocator + ' ' + [math]::Round($_.Capacity/1GB,1) + 'GB@' + $_.Speed + 'MT/s' }) -join ' | ')"
    )
    lines.append("RAM (каналы): " + (ram or "RAM: ?"))

    cpu = ps("(Get-CimInstance Win32_Processor).Name")
    lines.append("CPU: " + (cpu or "?"))
    return lines


def ollama_env():
    """OLLAMA_* у живого процесса ollama serve — отпечаток конфига прогона."""
    found = {}
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
                if "ollama" not in cmd or "serve" not in cmd:
                    continue
                with open("/proc/%s/environ" % pid, "rb") as f:
                    raw = f.read()
            except (OSError, IOError):
                continue
            for pair in raw.split(b"\0"):
                if b"=" in pair:
                    k, v = pair.split(b"=", 1)
                    k = k.decode("utf-8", "replace")
                    if k.startswith("OLLAMA_"):
                        found[k] = v.decode("utf-8", "replace")
            if found:
                found["_pid"] = pid
                break
    except Exception:
        pass
    if not found and os.name == "nt":
        found = _win_env_dict()
    return found


def model_size_bytes():
    """Размер весов: /api/ps (загруженная) -> /api/tags (на диске) -> `ollama ps`.

    Счётчик параметров на порядок хуже: у квантованной модели байт на параметр
    не 2 и не 1, а зависит от схемы квантования.
    """
    try:
        for e in api_get("/api/ps").get("models") or []:
            if e.get("name") == MODEL or e.get("model") == MODEL:
                if e.get("size"):
                    return int(e["size"])
    except Exception:
        pass
    try:
        for e in api_get("/api/tags").get("models") or []:
            if e.get("name") == MODEL or e.get("model") == MODEL:
                if e.get("size"):
                    return int(e["size"])
    except Exception:
        pass
    for line in ollama_ps():
        if MODEL.split(":")[0] in line:
            m = re.search(r"([\d.]+)\s*(GB|GiB|MB|MiB)", line)
            if m:
                val, unit = float(m.group(1)), m.group(2)
                if unit.startswith("Gi"):
                    return val * 1024 ** 3
                if unit.startswith("Mi"):
                    return val * 1024 ** 2
                return val * 1e9
    return None


def plural_gib(n):
    return round(n / (1024 ** 3), 1)


def cmd_env():
    print("URL:", BASE)
    try:
        print("Версия Ollama:", api_get("/api/version").get("version"))
    except Exception as e:
        print("Ollama недоступен:", e)
        return 1
    print("\n--- ollama ps (GPU/CPU split) ---")
    for l in ollama_ps():
        print(" ", l)
    print("\n--- железо / питание ---")
    for l in windows_hw():
        print(" ", l)
    print("\n--- OLLAMA_* (среды процесса serve; на Windows — из реестра) ---")
    env = ollama_env()
    if not env:
        print("  (не прочитал /proc и реестр; задай вручную, если что-то переопределял)")
    for k in sorted(env):
        print("  %s=%s" % (k, env[k]))
    print("\n--- модель ---")
    try:
        req = urllib.request.Request(
            BASE + "/api/show",
            data=json.dumps({"model": MODEL}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            info = json.loads(r.read())
        mi = info.get("model_info") or {}
        for k in sorted(mi):
            if any(s in k for s in ("block_count", "head_count", "embedding_length",
                                    "expert", "context_length", "parameter_count",
                                    "full_attention", "ssm", ".type", "rope")):
                print("  %s = %s" % (k, mi[k]))
        det = info.get("details") or {}
        print("  quant=%s params=%s family=%s" % (
            det.get("quantization_level"), det.get("parameter_size"), det.get("family")))
        caps = info.get("capabilities") or []
        print("  capabilities=%s" % (", ".join(caps) if caps else "-"))
        # Ollama грузит проектор зрения в VRAM всегда, даже если в чате только текст.
        # Для Qwen3.5-9B это ~0.86 GiB — на 8 ГБ карте это разница между GPU и CPU-split.
        if "vision" in caps:
            print("  ! У модели есть vision-проектор (~0.9 GiB). Он висит в VRAM даже без картинок.")
            print("    Освободить: python switch_model.py --text-only  (соберёт текстовую сборку)")
    except Exception as e:
        print("  не прочитал /api/show:", e)
    return 0


# ------------------------------------------------------------------ потолок

def cmd_ceiling(bw=None):
    """Потолок decode = пропускная способность памяти / байт на токен.

    Bandwidth берём из аргумента (реально измеренная, не из спецификации).
    Без замера это оценка, и её нельзя выдавать за факт.
    """
    try:
        req = urllib.request.Request(
            BASE + "/api/show",
            data=json.dumps({"model": MODEL}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            info = json.loads(r.read())
    except Exception as e:
        print("Не прочитал /api/show:", e)
        return 1

    mi = info.get("model_info") or {}

    def pick(suffix):
        for k, v in mi.items():
            if k.endswith(suffix):
                return v
        return None

    blocks = pick("block_count") or 0
    kv_heads = pick("attention.head_count_kv") or pick("attention.head_count") or 0
    emb = pick("embedding_length") or 0
    heads = pick("attention.head_count") or 0
    ctx = pick("context_length") or 0
    if isinstance(kv_heads, list):
        kv_heads = max(kv_heads) if kv_heads else 0
    head_dim = emb // heads if heads else 0

    # Гибридные архитектуры (Qwen3.5, Qwen3-Next): классический attention только в каждом N-м слое,
    # остальные — рекуррентные (SSM), у них KV-кэша нет вообще, зато есть фиксированное состояние.
    # Без этого деления расчёт VRAM завышается в 4 раза.
    attn_interval = pick("full_attention_interval") or 1
    if isinstance(attn_interval, list):
        attn_interval = max(attn_interval) or 1
    attn_layers = blocks // attn_interval if attn_interval > 1 else blocks
    ssm_layers = blocks - attn_layers
    ssm_state = pick("ssm.state_size") or 0
    ssm_inner = pick("ssm.inner_size") or 0
    ssm_conv = pick("ssm.conv_kernel") or 0
    ssm_state_bytes = 0
    if ssm_layers and ssm_state and ssm_inner:
        ssm_state_bytes = ssm_layers * (ssm_state * ssm_inner * 4 +
                                        max(ssm_conv - 1, 0) * ssm_inner * 2)

    weight_bytes = model_size_bytes()

    print("Модель: %s" % MODEL)
    print("  слоёв=%s  kv_heads=%s  head_dim=%s  нативный ctx=%s" % (blocks, kv_heads, head_dim, ctx))
    if attn_interval > 1:
        print("  гибридная: attention в %d из %d слоёв (шаг %d), рекуррентных %d"
              % (attn_layers, blocks, attn_interval, ssm_layers))
        if ssm_state_bytes:
            print("  рекуррентное состояние: %.1f MiB на всю модель, не зависит от ctx"
                  % (ssm_state_bytes / 2**20))
    if weight_bytes:
        print("  вес в памяти: %.1f GiB" % plural_gib(weight_bytes))
    else:
        print("  вес не определён — загрузи модель (ollama run %s) и повтори" % MODEL)

    if blocks and kv_heads and head_dim:
        kv_f16 = attn_layers * 2 * kv_heads * head_dim * 2      # K и V, fp16
        kv_q8 = attn_layers * 2 * kv_heads * head_dim * 1
        print("\nKV-кэш на токен: f16 = %.2f КиБ, q8_0 = %.2f КиБ" % (kv_f16 / 1024, kv_q8 / 1024))
        for c in (4096, 8192, 16384, 32768, 65536):
            extra = ssm_state_bytes
            print("  ctx %-6d -> f16 %5.2f GiB | q8_0 %5.2f GiB" % (
                c, (kv_f16 * c + extra) / 1024**3, (kv_q8 * c + extra) / 1024**3))
        if weight_bytes:
            print("\n  с весами (%.1f GiB) и буферами ~0.7 GiB:" % plural_gib(weight_bytes))
            for c in (8192, 16384, 32768, 65536):
                tot16 = weight_bytes + kv_f16 * c + ssm_state_bytes + int(0.7 * 1024**3)
                tot8 = weight_bytes + kv_q8 * c + ssm_state_bytes + int(0.7 * 1024**3)
                print("  ctx %-6d -> f16 %5.2f GiB | q8_0 %5.2f GiB" % (
                    c, tot16 / 1024**3, tot8 / 1024**3))

    if weight_bytes:
        print("\nПотолок decode (один пользователь, короткий контекст):")
        for gbs in ([bw] if bw else [50, 100, 200, 400, 800, 1500]):
            print("  %.0f ГБ/с -> %.1f tok/s" % (gbs, gbs * 1e9 / weight_bytes))
        print("\nЭто потолок при 100% пропускной способности памяти. Практический — 70-85% от него.")
        print("Если замер даёт вдвое меньше потолка — узкое место не в железе, а в конфиге")
        print("(CPU-split, слишком большой num_ctx, отсутствие flash attention).")
    return 0


# ------------------------------------------------------------------ окно контекста

# Такие коды модель не выдумает случайно, а искать их легко регуляркой.
# Первый лежит на 10% глубины — там же, где живут правила Давида.
NEEDLE_CODES = ("K7QX4", "M2ZR9", "T5VN8")


def _needle_doc(words):
    """Документ нужной длины с тремя кодами на 10%, 50% и 90% глубины.

    Слова перемешиваются с зерном от длины: иначе два прогона подряд дают
    одинаковый текст, срабатывает префикс-кэш и цена prefill врёт.
    """
    rnd = random.Random(len(words))
    marks = {int(len(words) * 0.10): NEEDLE_CODES[0],
             int(len(words) * 0.50): NEEDLE_CODES[1],
             int(len(words) * 0.90): NEEDLE_CODES[2]}
    out = []
    for i in range(len(words)):
        out.append(rnd.choice(words))
        if i in marks:
            out.append("КОД %s." % marks[i])
        if i % 40 == 39:
            out.append(".")
    return " ".join(out)


def _calibrate(system, num_ctx):
    """Сколько символов промпта приходится на один токен у этой модели.

    Оценивать «символы делить на четыре» нельзя: на русском тексте ошибка
    вдвое, и любая проверка обрезания после этого бессмысленна. Меряем один раз.
    """
    probe = "к" * 400
    r = chat_once(probe, max_tokens=1, system=system, num_ctx=num_ctx)
    tokens = r.get("prompt_tokens") or 0
    chars = len(system) + len(probe)
    if not tokens:
        return 4.0  # не смогли — откатываемся к грубой оценке
    return chars / tokens


def _measure_window(system, target_tokens, num_ctx, chars_per_token):
    """Один длинный запрос: сколько токенов сервер реально прогнал и что он видит в начале.

    Ollama при переполнении num_ctx не отдаёт ошибку: она молча обрезает промпт,
    и режет с НАЧАЛА — то есть первым теряется системный промпт с правилами.
    Поэтому проверяем не размер окна, а извлечение кода, который лежит первым.
    """
    want_words = int(target_tokens * chars_per_token / 6.0)  # ~6 символов на слово
    doc = _needle_doc(FILLER * max(1, want_words // len(FILLER)))
    prompt = ("Ниже служебный журнал. Выпиши через запятую все коды вида КОД X9XX9, "
              "которые в нём встречаются, в порядке появления. Больше ничего не пиши.\n\n" + doc)
    expected = int((len(system) + len(prompt)) / chars_per_token)
    r = chat_once(prompt, max_tokens=40, system=system, num_ctx=num_ctx)
    found = [c for c in NEEDLE_CODES if c in (r.get("text") or "")]
    return {
        "expected_tokens": expected,
        "prompt_tokens": r.get("prompt_tokens"),
        "ttft_ms": r.get("ttft_ms"),
        "prefill_tps": r.get("prefill_tps"),
        "found": found,
        "lost": [c for c in NEEDLE_CODES if c not in found],
        "answer": (r.get("text") or "")[:200],
    }


def cmd_gate(num_ctx=None, tokens=None):
    """Проверяет, что окно не режется и правила не теряются в начале промпта.

    Две пробы: заявленный размер и вдвое больше. Если число прогнанных токенов
    не растёт вместе с документом — это потолок окна, а не ошибка в замере.
    """
    num_ctx = num_ctx or 8192
    target = tokens or max(256, int(num_ctx * 0.6))

    system = resolve_system(os.environ.get("DAVID_RULES") or "david-rules.md")
    if not system:
        print("Нет системного промпта: укажи --system-file david-rules.md")
        return 1

    print("Модель: %s | num_ctx в запросе: %d" % (MODEL, num_ctx))
    print("Системный промпт: %d символов" % len(system))

    cpt = _calibrate(system, num_ctx)
    log("токенизатор: %.2f символа на токен" % cpt)

    log("[1/2] проба на ~%d токенов" % target)
    a = _measure_window(system, target, num_ctx, cpt)
    log("  ожидали %s ток, прогнано %s, TTFT %s мс, кодов %d/3" % (
        a["expected_tokens"], a["prompt_tokens"], a["ttft_ms"], len(a["found"])))

    log("[2/2] проба вдвое длиннее (~%d токенов)" % (target * 2))
    b = _measure_window(system, target * 2, num_ctx, cpt)
    log("  ожидали %s ток, прогнано %s, TTFT %s мс, кодов %d/3" % (
        b["expected_tokens"], b["prompt_tokens"], b["ttft_ms"], len(b["found"])))

    print()
    print("| Проба | Ожидали, ток | Прогнано, ток | TTFT, мс | Найдено кодов |")
    print("|---|---:|---:|---:|---:|")
    for label, r in (("1x", a), ("2x", b)):
        print("| %s | %s | %s | %s | %d/3 |" % (
            label, r["expected_tokens"], r["prompt_tokens"], r["ttft_ms"], len(r["found"])))

    pa, pb = a["prompt_tokens"] or 0, b["prompt_tokens"] or 0
    # Судим по ожидаемому размеру: рост вдвое сам по себе ничего не значит, если
    # обе пробы обрезаны по-разному. Промпт считается целым, только если сервер
    # прогнал примерно столько токенов, сколько мы положили.
    cut = []
    for label, r in (("1x", a), ("2x", b)):
        if r["prompt_tokens"] and r["prompt_tokens"] < r["expected_tokens"] * 0.90:
            cut.append((label, r["prompt_tokens"], r["expected_tokens"]))
    print()
    if cut:
        label, got, want = cut[0]
        print("ВЕРДИКТ: окно режется. На пробе %s положили %d токенов, сервер прогнал %d "
              "(%.0f%%)." % (label, want, got, got / want * 100))
        print("  Обрезается НАЧАЛО промпта, то есть правила. Поднимай num_ctx "
              "или сокращай карту vault.")
    elif pa and pb / pa < 1.5:
        print("ВЕРДИКТ: окно упирается в потолок. Документ вырос вдвое, прогнанных токенов "
              "стало в %.2f раза — потолок около %s." % (pb / pa, pa))
    else:
        print("ВЕРДИКТ: окно не режется — обе пробы прошли целиком.")

    # Коды отвечают на другой вопрос, чем счётчик токенов: не «сколько влезло»,
    # а «дошло ли до модели то, что влезло». Поэтому вердикты не смешиваем.
    if not b["lost"]:
        print("  Глубина: все три кода на 10/50/90%% извлечены — контекст читается целиком.")
    elif NEEDLE_CODES[0] not in b["found"] and len(b["found"]) > 0:
        print("  Глубина: первый код (10%%) не найден, дальние найдены — начало промпта "
              "потеряно, хотя окно формально не переполнено.")
    else:
        print("  Глубина: кодов найдено %d/3. Это не вывод об окне: модель не разобрала "
              "задание. Проба ответа: %r" % (len(b["found"]), b["answer"][:120]))
        print("  Повтори прогон; если повторяется — дело в модели, а не в контексте.")
    return 0


# ------------------------------------------------------------------ бюджет промпта

# Границы блоков системного промпта в том порядке, в котором их собирает build_system().
PROMPT_MARKERS = (
    ("правила", 0),
    ("шапка памяти", "\n\n# ПАМЯТЬ"),
    ("david/index.md", "## david/index.md"),
    ("карта vault", "\n\n## Карта vault"),
    ("файлы david/", "\n\n## Файлы зоны david/"),
)


def resolve_system(path):
    """Настоящий системный промпт Давида: build_system() из harness, иначе файл как есть."""
    try:
        from harness import build_system
        return build_system()
    except Exception:
        pass
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


def _split_system(system):
    """Режет системный промпт на блоки в том порядке, в котором их видит модель."""
    starts = []
    for name, marker in PROMPT_MARKERS:
        pos = marker if isinstance(marker, int) else system.find(marker)
        if pos >= 0:
            starts.append((name, pos))
    starts.sort(key=lambda x: x[1])
    if not starts:
        return [("весь промпт", system)]
    blocks = []
    for i, (name, start) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else len(system)
        if end > start:
            blocks.append((name, system[start:end]))
    return blocks


def cmd_prompt(system_file=None, num_ctx=None):
    """Сколько токенов стоит системный промпт и сколько добавляет каждый блок.

    Считаем накопительно, по статистике сервера: разница между соседними пробами
    и есть цена блока. Точнее любого «символов делить на четыре».
    """
    system = resolve_system(system_file or "david-rules.md")
    if not system:
        print("Нет системного промпта: укажи --system-file david-rules.md")
        return 1

    blocks = _split_system(system)
    print("Системный промпт: %d символов, %d блоков" % (len(system), len(blocks)))
    print("Меряю накопительно, запросов: %d\n" % len(blocks))

    prev, rows = 0, []
    for i in range(len(blocks)):
        prefix = "".join(b for _, b in blocks[: i + 1])
        r = chat_once("1", max_tokens=1, system=prefix, num_ctx=num_ctx)
        tokens = r.get("prompt_tokens") or 0
        rows.append((blocks[i][0], len(blocks[i][1]), tokens, tokens - prev))
        log("  %-16s +%s ток (всего %s)" % (blocks[i][0], tokens - prev, tokens))
        prev = tokens

    total = rows[-1][2] if rows else 0
    print()
    print("| Блок | Символов | Токенов | Доля |")
    print("|---|---:|---:|---:|")
    for name, chars, _, delta in rows:
        share = ("%.0f%%" % (delta / total * 100)) if total else ""
        print("| %s | %d | %d | %s |" % (name, chars, delta, share))
    print("| **итого** | %d | **%d** | |" % (len(system), total))

    print()
    print("Что это значит для Telegram:")
    print("  - первые блоки между сообщениями не меняются — это якорь префикс-кэша;")
    print("  - карта vault и список файлов пересобираются из vault: любой новый")
    print("    или удалённый .md меняет хвост и обнуляет кэш с этого места;")
    print("  - поэтому хвост держим коротким, а не наоборот.")
    return 0


# ------------------------------------------------------------------ первое сообщение

def cmd_first(num_ctx=None, system_file=None):
    """Сколько ждёт пользователь, написав первым делом после паузы.

    Ollama держит модель в памяти ограниченное время. Когда оно истекло,
    первое сообщение платит три вещи сразу: чтение весов с диска, полный
    prefill системного промпта и только потом первое слово. Ни один из
    замеров выше этого не показывает — они все начинаются с горячей модели.
    """
    system = resolve_system(system_file or "david-rules.md")
    if not system:
        print("Нет системного промпта: укажи --system-file david-rules.md")
        return 1

    prompt = "Коротко: чем ты можешь помочь?"

    log("горячая модель: замер для сравнения")
    warm = chat_once(prompt, max_tokens=60, system=system, num_ctx=num_ctx)
    log("  TTFT %s мс, prefill %s с, decode %s tok/s" % (
        warm["ttft_ms"], warm.get("prefill_s"), warm.get("decode_tps")))

    log("выгружаю модель — имитирую паузу длиннее keep_alive")
    if not flush_model():
        print("  не смог выгрузить модель; цифры ниже будут как у горячей. "
              "Проверь, что сервер вообще разрешает keep_alive=0.")
    load_s = load_model()
    log("  веса загружены обратно за %s с (KV-кэш пуст)" % load_s)

    log("холодное первое сообщение")
    cold = chat_once(prompt, max_tokens=60, system=system, num_ctx=num_ctx)
    log("  TTFT %s мс, prefill %s с, decode %s tok/s" % (
        cold["ttft_ms"], cold.get("prefill_s"), cold.get("decode_tps")))

    print()
    print("| Состояние | Первое слово, мс | Prefill, с | Tok/s |")
    print("|---|---:|---:|---:|")
    print("| модель уже в памяти | %s | %s | %s |" % (
        warm["ttft_ms"], warm.get("prefill_s"), warm.get("decode_tps")))
    print("| после паузы (веса с диска) | %s | %s | %s |" % (
        cold["ttft_ms"], cold.get("prefill_s"), cold.get("decode_tps")))

    if warm["ttft_ms"] and cold["ttft_ms"]:
        cost = cold["ttft_ms"] - warm["ttft_ms"]
        print()
        print("Цена паузы: %.1f с до первого слова." % (cost / 1000))
        print("  Лечится не оптимизацией, а настройкой: keep_alive в запросе "
              "(ollama_bridge.py) держит модель в памяти между сообщениями.")
    return 0


# ------------------------------------------------------------------ A/B

# Что можно менять на лету, не перезапуская сервер. Всё остальное (квант,
# движок, OLLAMA_* переменные) требует рестарта — для этого есть run + tag.
LEVERS = {
    "num_ctx": lambda v: int(v),
    "think": lambda v: v not in ("0", "false", "False"),
    "system": lambda v: v,  # full = правила + карта vault, rules = только правила
}


def _parse_lever(spec):
    """'num_ctx=16384,think=0' -> {'num_ctx': 16384, 'think': False}."""
    out = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SystemExit("Ожидалось ключ=значение, получено: %r" % part)
        k, v = part.split("=", 1)
        k = k.strip()
        if k not in LEVERS:
            raise SystemExit("Неизвестный параметр %r. Можно: %s" % (k, ", ".join(LEVERS)))
        out[k] = LEVERS[k](v.strip())
    return out


def _system_for(kind, base_system):
    """system=full — правила плюс карта vault; system=rules — только правила.

    Второй вариант отвечает на вопрос «сколько стоит автозагружаемая память»
    отдельно от правил: это единственный способ увидеть цену карты vault.
    """
    if kind != "rules":
        return base_system
    try:
        from config import RULES_FILE
        return RULES_FILE.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        # Молча мерить без системного промпта нельзя: цифра будет подписана
        # «только правила», а получена вообще без правил.
        raise SystemExit("system=rules: не прочитал config.RULES_FILE (%s). "
                         "Убери параметр или запусти из папки Давида." % e)


def _sample(overrides, base_system, reps, num_ctx_default=None):
    """Серия замеров decode при одном наборе условий. Возвращает медианы и сырые точки."""
    system = _system_for(overrides.get("system", "full"), base_system)
    num_ctx = overrides.get("num_ctx") or num_ctx_default
    think = bool(overrides.get("think", False))
    runs = []
    for i in range(reps):
        r = chat_once(PROMPTS[i % len(PROMPTS)], max_tokens=180,
                      system=system, think=think, num_ctx=num_ctx)
        runs.append(r)
    return _median_metrics(runs), [r.get("decode_tps") for r in runs]


def cmd_ab(control_spec, candidate_spec, reps=3, num_ctx=None, system_file=None):
    """Честное сравнение: контроль и кандидат чередуются, а не идут подряд.

    Правило из methodology.md: дрейф за час больше эффекта, который мы ловим.
    Один и тот же конфиг давал 53.8 и 49.5 с разницей в час. Поэтому A/B/A/B/A:
    каждый замер кандидата стоит между двумя замерами контроля.
    """
    a_over = _parse_lever(control_spec)
    b_over = _parse_lever(candidate_spec)
    if a_over == b_over:
        print("Контроль и кандидат совпадают — менять нечего.")
        return 1

    base = resolve_system(system_file or "david-rules.md")
    if not base:
        print("Нет системного промпта: укажи --system-file david-rules.md")
        return 1

    print("Контроль:  %s" % (a_over or "как есть"))
    print("Кандидат:  %s" % (b_over or "как есть"))
    print("Повторов на сторону: %d (чередование A/B/A/B/A)\n" % reps)

    a_runs, b_runs = [], []
    for i in range(reps):
        for label, over, bucket in (("A", a_over, a_runs), ("B", b_over, b_runs)):
            med, raw = _sample(over, base, 1, num_ctx)
            bucket.append(med.get("decode_tps"))
            log("  %s[%d] decode=%s tok/s  TTFT=%s мс" % (
                label, i + 1, med.get("decode_tps"), med.get("ttft_ms")))

    a_vals = [v for v in a_runs if v]
    b_vals = [v for v in b_runs if v]
    if not a_vals or not b_vals:
        print("\nНе собрали замеры — сервер не отвечает?")
        return 1

    a_med, b_med = statistics.median(a_vals), statistics.median(b_vals)
    delta = (b_med - a_med) / a_med * 100

    # Разброс внутри стороны: если он больше эффекта, вывод делать нельзя.
    spread = max(a_vals) - min(a_vals)
    print()
    print("| Сторона | decode, tok/s (все точки) | медиана |")
    print("|---|---|---:|")
    print("| контроль | %s | %.1f |" % (", ".join("%.1f" % v for v in a_vals), a_med))
    print("| кандидат | %s | %.1f |" % (", ".join("%.1f" % v for v in b_vals), b_med))
    print()
    print("Δ медиан: %+.1f%% | разброс внутри контроля: %.1f tok/s (%.0f%% от медианы)"
          % (delta, spread, spread / a_med * 100 if a_med else 0))
    print()

    noise = spread / a_med * 100 if a_med else 100
    if abs(delta) < max(3.0, noise):
        print("ВЕРДИКТ: разницы не видно. Эффект (%+.1f%%) меньше шума (%.0f%%). "
              "Нужно больше повторов или другой параметр." % (delta, noise))
    elif delta > 0:
        print("ВЕРДИКТ: кандидат быстрее на %.1f%%. Проверь, что не потерял в качестве "
              "и не упёрся в память, прежде чем закреплять." % delta)
    else:
        print("ВЕРДИКТ: кандидат медленнее на %.1f%%. Отклоняй, если это не покупка "
              "чего-то другого (контекст, качество)." % abs(delta))
    return 0


# ------------------------------------------------------------------ прогон

def _median_metrics(runs):
    keys = ("ttft_ms", "ttft_hidden_ms", "wall_s", "prefill_tps", "decode_tps",
            "prompt_tokens", "prefill_ms_per_tok")
    out = {}
    for k in keys:
        vals = [r[k] for r in runs if r.get(k)]
        out[k] = round(statistics.median(vals), 1) if vals else None
    return out


def measure_decode(reps, system=None, num_ctx=None, think=False):
    results = []
    for i in range(reps):
        prompt = PROMPTS[i % len(PROMPTS)]
        r = chat_once(prompt, max_tokens=180, system=system, think=think, num_ctx=num_ctx)
        log("  decode[%d] ttft=%sms decode=%s tok/s gen=%s" % (
            i + 1, r["ttft_ms"], r["decode_tps"], r["gen_tokens"]))
        results.append(r)
    return _median_metrics(results)


def flush_model():
    """Выгружает модель, чтобы KV-кэш обнулился и «холодная» проба была холодной.

    Без этого второй прогон наследует прогрев от первого и кэш всегда «работает».
    """
    req = urllib.request.Request(
        BASE + "/api/generate",
        data=json.dumps({"model": MODEL, "keep_alive": 0}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            r.read()
        for _ in range(60):
            time.sleep(0.5)
            try:
                if not (api_get("/api/ps").get("models") or []):
                    return True
            except Exception:
                return True
    except Exception as e:
        log("  (не смог выгрузить модель: %s)" % e)
    return False


def load_model():
    """Загружает модель обратно после flush_model, не трогая наш префикс.

    Иначе «холодная» проба меряет загрузку весов с диска (у 8B это секунды)
    и завышает цену prefill в разы. Возвращает длительность загрузки, с.
    """
    req = urllib.request.Request(
        BASE + "/api/generate",
        data=json.dumps({"model": MODEL, "prompt": "1", "stream": False,
                         "options": {"num_predict": 1}}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            body = json.loads(r.read() or b"{}")
        return round((body.get("load_duration") or 0) / 1e9, 2)
    except Exception as e:
        log("  (не смог прогреть модель: %s)" % e)
        return None


def measure_cache(system, num_ctx=None):
    """Работает ли переиспользование префикса на системном промпте.

    Важно: prompt_eval_count у Ollama ВСЕГДА равен полному числу токенов промпта,
    даже когда префикс взят из кэша. Поэтому о попадании судим по двум вещам:
      - prompt_eval_duration: кэш даёт на 2-3 порядка меньше времени;
      - разница между временем первого байта и концом prefill.
    Три пробы: холодная, идентичная, и с изменённым хвостом (имитация пересборки
    карты vault при смене TTL) — так видно, переживает ли кэш смену хвоста.
    """
    user = "ответь одним словом"
    cold = chat_once(user, max_tokens=8, system=system, num_ctx=num_ctx)
    warm = chat_once(user, max_tokens=8, system=system, num_ctx=num_ctx)
    warm2 = chat_once(user, max_tokens=8, system=system, num_ctx=num_ctx)
    mutated = system + "\n## david/новый-файл.md\n"
    mut = chat_once(user, max_tokens=8, system=mutated, num_ctx=num_ctx)

    c_pd = cold.get("prefill_s") or 0
    w_pd = warm.get("prefill_s") or 0
    m_pd = mut.get("prefill_s") or 0

    # кэш считаем рабочим, если повторный prefill в 5+ раз быстрее холодного
    hit = bool(c_pd and w_pd is not None and w_pd * 5 < c_pd)
    survives = bool(c_pd and m_pd is not None and m_pd * 3 < c_pd)

    return {
        "prompt_tokens": cold["prompt_tokens"],
        "cold_prefill_s": round(c_pd, 3),
        "cold_ttft_ms": cold["ttft_ms"],
        "warm_prefill_s": round(w_pd, 3),
        "warm_ttft_ms": warm["ttft_ms"],
        "warm2_prefill_s": round(warm2.get("prefill_s") or 0, 3),
        "warm2_ttft_ms": warm2["ttft_ms"],
        "mutated_prefill_s": round(m_pd, 3),
        "mutated_ttft_ms": mut["ttft_ms"],
        "cache_hit": hit,
        "prefix_survives_tail_change": survives,
        "saved_ms_per_turn": round((c_pd - w_pd) * 1000, 1) if hit else 0,
    }


def measure_concurrency(n, system=None, num_ctx=None):
    """N одновременных запросов: суммарная пропускная способность и разброс TTFT."""
    prompts = [PROMPTS[i % len(PROMPTS)] for i in range(n)]
    lock = threading.Lock()
    out = []

    def one(p):
        try:
            r = chat_once(p, max_tokens=180, system=system, num_ctx=num_ctx)
        except Exception as e:
            r = {"error": str(e), "gen_tokens": 0, "decode_tps": None, "ttft_ms": None}
        with lock:
            out.append(r)
        return r

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=n) as ex:
        list(ex.map(one, prompts))
    wall = time.monotonic() - t0
    total_gen = sum(r.get("gen_tokens") or 0 for r in out)
    ttfts = [r["ttft_ms"] for r in out if r.get("ttft_ms")]
    return {
        "concurrency": n,
        "wall_s": round(wall, 2),
        "aggregate_tps": round(total_gen / wall, 1) if wall else None,
        "per_stream_tps": round(statistics.mean(
            [r["decode_tps"] for r in out if r.get("decode_tps")] or [0]), 1),
        "ttft_max_ms": round(max(ttfts), 1) if ttfts else None,
        "errors": len([r for r in out if r.get("error")]),
    }


def measure_tool_round(system, num_ctx=None):
    """Полный круг как в жизни: вопрос -> маркер -> данные -> финальный ответ.

    Это та цифра, которую пользователь ощущает как «Давид думает».
    """
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": "Найди в vault заметку про бизнес-процессы."}]
    t0 = time.monotonic()
    step1 = post_stream({"model": MODEL, "stream": True, "think": False, "messages": msgs,
                         "options": {"temperature": 0.6, "num_predict": 120,
                                     **({"num_ctx": num_ctx} if num_ctx else {})}})
    msgs.append({"role": "assistant", "content": step1["text"]})
    msgs.append({"role": "user", "content":
                 "Данные получены. Используй их и выдай финальный ответ по задаче.\n"
                 "[инструмент vault: VAULT_LIST 6. БИЗНЕС-ПРОЦЕССЫ]\n"
                 "- 6. БИЗНЕС-ПРОЦЕССЫ/Продажи.md\n- 6. БИЗНЕС-ПРОЦЕССЫ/Логистика.md\n"})
    step2 = post_stream({"model": MODEL, "stream": True, "think": False, "messages": msgs,
                         "options": {"temperature": 0.6, "num_predict": 220,
                                     **({"num_ctx": num_ctx} if num_ctx else {})}})
    return {
        "tool_round_wall_s": round(time.monotonic() - t0, 2),
        "tool_round_prefill_tokens": (step1["prompt_tokens"] or 0) + (step2["prompt_tokens"] or 0),
        "tool_round_step_ttft_ms": [step1["ttft_ms"], step2["ttft_ms"]],
    }


def run(name="baseline", reps=4, conc=2, tag="", think=False, num_ctx=None, system=None):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    entry = {
        "name": name,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": MODEL,
        "base_url": BASE,
        "tag": tag,
        "think": think,
        "num_ctx": num_ctx,
        "model_bytes": model_size_bytes(),
        "ollama_env": ollama_env(),
        "ollama_ps": ollama_ps(),
    }

    log("=== %s ===" % name)
    log("модель %s, think=%s, num_ctx=%s" % (MODEL, think, num_ctx))

    # Кэш меряем ПЕРВЫМ: любой предыдущий запрос с тем же системным промптом
    # прогревает префикс, и «холодная» проба перестаёт быть холодной.
    log("[1/5] префикс-кэш системного промпта (первым, пока он ещё холодный)")
    if system:
        flushed = flush_model()
        log("  модель выгружена: %s" % ("да" if flushed else "нет — холодная проба может быть тёплой"))
        entry["flushed"] = flushed
        # Прогрев весов: без него «холодная» проба включала бы загрузку модели
        # с диска и показывала бы цену prefill в разы больше реальной.
        entry["reload_s"] = load_model()
        log("  веса загружены обратно за %ss (KV-кэш при этом пуст)" % entry["reload_s"])
        entry["cache"] = measure_cache(system, num_ctx=num_ctx)
        c = entry["cache"]
        log("  prefill: cold=%ss -> warm=%ss (экономия %s мс/ход), смена хвоста=%ss" % (
            c["cold_prefill_s"], c["warm_prefill_s"], c["saved_ms_per_turn"],
            c["mutated_prefill_s"]))
    else:
        log("  пропущено: системный промпт не передан (--system-file)")

    log("[2/5] decode, один пользователь")
    entry["c1"] = measure_decode(reps, system=system, num_ctx=num_ctx, think=think)

    log("[3/5] конкурентность N=%d" % conc)
    entry["cN"] = measure_concurrency(conc, system=system, num_ctx=num_ctx)
    log("  aggregate=%s tok/s, per_stream=%s, ttft_max=%sms" % (
        entry["cN"]["aggregate_tps"], entry["cN"]["per_stream_tps"], entry["cN"]["ttft_max_ms"]))

    log("[4/5] полный круг с инструментом")
    if system:
        entry["tool_round"] = measure_tool_round(system, num_ctx=num_ctx)
        log("  wall=%ss, prefill=%s ток" % (entry["tool_round"]["tool_round_wall_s"],
                                            entry["tool_round"]["tool_round_prefill_tokens"]))
    else:
        log("  пропущено: системный промпт не передан (--system)")

    log("[5/5] память")
    entry["ps_after"] = ollama_ps()

    with open(LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    with open(os.path.join(CONFIG_DIR, name + ".json"), "w", encoding="utf-8") as f:
        json.dump(entry, f, ensure_ascii=False, indent=2)

    print()
    print(row_table(entry))
    log("записано в %s и %s/%s.json" % (LEDGER, CONFIG_DIR, name))
    return 0


def row_table(e, baseline=None):
    def d(now, base):
        if baseline is None or now is None or base in (None, 0):
            return ""
        pct = (now - base) / base * 100
        return "  %+.1f%%" % pct

    b = baseline or {}
    lines = ["| Метрика | Значение | Δ к baseline |", "|---|---:|---:|"]
    c1, b1 = e.get("c1") or {}, b.get("c1") or {}
    rows = [
        ("TTFT, короткий промпт, мс", c1.get("ttft_ms"), b1.get("ttft_ms")),
        ("Decode, tok/s", c1.get("decode_tps"), b1.get("decode_tps")),
        ("Prefill, tok/s", c1.get("prefill_tps"), b1.get("prefill_tps")),
        # Главная проверка кэша: на попадании падает на 2-3 порядка.
        # tok/s этого не показывает — Ollama считает prompt_eval_count по всему промпту.
        ("Prefill, мс на токен", c1.get("prefill_ms_per_tok"), b1.get("prefill_ms_per_tok")),
        ("Токенов в системном промпте",
         (e.get("cache") or {}).get("prompt_tokens"),
         (b.get("cache") or {}).get("prompt_tokens")),
        ("Prefill системного промпта, с",
         (e.get("cache") or {}).get("cold_prefill_s"),
         (b.get("cache") or {}).get("cold_prefill_s")),
        ("TTFT с системным промптом, холодный, мс",
         (e.get("cache") or {}).get("cold_ttft_ms"),
         (b.get("cache") or {}).get("cold_ttft_ms")),
        ("TTFT с системным промптом, из кэша, мс",
         (e.get("cache") or {}).get("warm_ttft_ms"),
         (b.get("cache") or {}).get("warm_ttft_ms")),
        ("Круг с инструментом, с",
         (e.get("tool_round") or {}).get("tool_round_wall_s"),
         (b.get("tool_round") or {}).get("tool_round_wall_s")),
        ("Агрегат при N=%s, tok/s" % e["cN"]["concurrency"],
         (e.get("cN") or {}).get("aggregate_tps"),
         (b.get("cN") or {}).get("aggregate_tps")),
    ]
    for label, now, base in rows:
        if now is None:
            continue
        lines.append("| %s | %s |%s |" % (label, now, d(now, base)))
    cache = e.get("cache") or {}
    lines.append("")
    if cache:
        lines.append("префикс-кэш: %s | переживает смену хвоста: %s | экономия %s мс/ход" % (
            "работает" if cache.get("cache_hit")
            else "НЕ работает — каждый ход платит полный prefill",
            "да" if cache.get("prefix_survives_tail_change") else "нет",
            cache.get("saved_ms_per_turn")))
    if e.get("ollama_ps"):
        lines.append("ollama ps: " + " / ".join(e["ollama_ps"][1:2] or e["ollama_ps"]))
    return "\n".join(lines)


# ------------------------------------------------------------------ вывод

def load_ledger():
    if not os.path.exists(LEDGER):
        return []
    out = []
    with open(LEDGER, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def cmd_show():
    runs = load_ledger()
    if not runs:
        print("Леджер пуст:", LEDGER)
        return 1
    print("| # | name | когда | decode | TTFT ms | prefill ток | кэш | round s |")
    print("|---|---|---|---:|---:|---:|---|---:|")
    for i, r in enumerate(runs, 1):
        c1 = r.get("c1") or {}
        cache = r.get("cache") or {}
        hit = ("да" if cache.get("cache_hit") else "нет") if cache else "—"
        print("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
            i, r.get("name"), (r.get("ts") or "")[5:16].replace("T", " "),
            c1.get("decode_tps"), c1.get("ttft_ms"), c1.get("prompt_tokens"),
            hit, (r.get("tool_round") or {}).get("tool_round_wall_s") or ""))
    return 0


def cmd_report():
    runs = load_ledger()
    if len(runs) < 2:
        print("Нужно минимум два прогона. Есть:", len(runs))
        return 1
    base, last = runs[0], runs[-1]
    print(row_table(last, base))
    print()
    print("baseline: %s" % base.get("name"))
    print("сейчас:   %s" % last.get("name"))
    if base.get("tag") or last.get("tag"):
        print("изменённое условие: %s" % (last.get("tag") or "—"))
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "env"
    args = [a for a in argv[2:] if not a.startswith("--")]

    def opt(flag, default=None, cast=str):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 < len(argv):
                return cast(argv[i + 1])
        return default

    if cmd == "env":
        return cmd_env()
    if cmd == "ceiling":
        bw = opt("--bw", None, float)
        return cmd_ceiling(bw)
    if cmd == "show":
        return cmd_show()
    if cmd == "report":
        return cmd_report()
    if cmd == "gate":
        return cmd_gate(num_ctx=opt("--num-ctx", None, int), tokens=opt("--tokens", None, int))
    if cmd == "prompt":
        return cmd_prompt(system_file=opt("--system-file"), num_ctx=opt("--num-ctx", None, int))
    if cmd == "first":
        return cmd_first(num_ctx=opt("--num-ctx", None, int),
                         system_file=opt("--system-file"))
    if cmd == "ab":
        return cmd_ab(opt("--control", ""), opt("--candidate", ""),
                      reps=opt("--reps", 3, int),
                      num_ctx=opt("--num-ctx", None, int),
                      system_file=opt("--system-file"))
    if cmd == "run":
        system = None
        sp = opt("--system-file")
        if sp and "--raw" in argv:
            # --raw: взять ровно этот файл, без карты vault. Нужно, чтобы отдельно
            # измерить вклад правил и вклад автозагружаемой памяти.
            with open(sp, encoding="utf-8") as f:
                system = f.read()
            log("системный промпт: файл %s как есть, %d символов" % (sp, len(system)))
        elif sp:
            try:
                from harness import build_system  # настоящий системный промпт Давида
                system = build_system()
                log("системный промпт взят из harness.build_system(): %d символов" % len(system))
            except Exception as e:
                log("build_system() недоступен (%s), читаю файл" % e)
                with open(sp, encoding="utf-8") as f:
                    system = f.read()
        elif opt("--system"):
            system = opt("--system")
        return run(
            name=args[0] if args else "run-%d" % int(time.time()),
            reps=opt("--reps", 4, int),
            conc=opt("--concurrency", 2, int),
            tag=opt("--tag", ""),
            think="--think" in argv,
            num_ctx=opt("--num-ctx", None, int),
            system=system,
        )
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        print("\nОстановлено.")
        sys.exit(130)
