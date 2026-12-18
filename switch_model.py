# -*- coding: utf-8 -*-
"""Переключение Давида на новую модель: считает VRAM и правит config.py.

    python switch_model.py                 # что сейчас стоит и что влезет
    python switch_model.py --apply         # вписать рекомендованные MODEL и NUM_CTX
    python switch_model.py --model NAME --ctx 16384 --apply

Считает по-настоящему: читает геометрию из /api/show, учитывает гибридные
архитектуры (attention только в каждом N-м слое — у Qwen3.5 это 8 слоёв из 32)
и фиксированное рекуррентное состояние. Для Qwen3-4B это ничего не меняет,
для Qwen3.5-9B даёт разницу в 4 раза по KV-кэшу.

Зачем отдельный скрипт, а не правка руками: VRAM 8 ГБ — граница, где ошибка
на 0,5 GiB означает CPU-split и падение с 60 до 5 tok/s. Пусть считает код.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.py"
GIB = 1024 ** 3
MIB = 1024 ** 2

# Буферы CUDA-контекста и графов на 8 ГБ карте. Замеров на этой сборке нет,
# поэтому цифра завышена намеренно: лучше оставить 0.5 GiB пустыми, чем словить CPU-split.
CUDA_OVERHEAD = 0.7 * GIB


def die(msg):
    print("ОШИБКА: " + msg)
    sys.exit(1)


def api(base, path, payload=None, timeout=20):
    url = base.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def read_config():
    """Значения из config.py без импорта: модуль может тянуть Path-зависимости."""
    out = {"MODEL": None, "NUM_CTX": None, "OLLAMA_URL": "http://127.0.0.1:11434"}
    if not CONFIG_PATH.exists():
        return out
    src = CONFIG_PATH.read_text(encoding="utf-8")
    for key in ("MODEL", "NUM_CTX", "OLLAMA_URL"):
        m = re.search(r"^%s\s*=\s*(.+?)\s*$" % key, src, re.M)
        if m:
            raw = m.group(1).strip()
            if raw[:1] in "'\"":
                out[key] = raw.strip("'\"")
            else:
                try:
                    out[key] = int(raw)
                except ValueError:
                    out[key] = raw
    return out


def gpu_total_bytes():
    """Сколько всего VRAM. nvidia-smi -> реестр через powershell -> None (спросим)."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            first = r.stdout.strip().splitlines()[0].strip()
            return int(first) * MIB
    except Exception:
        pass
    return None


def pick(mi, suffix):
    for k, v in mi.items():
        if k.endswith(suffix):
            return v
    return None


def geometry(mi):
    """Слои attention, kv-головы, head_dim, рекуррентное состояние, контекст."""
    g = {"blocks": 0, "attn_layers": 0, "kv_heads": 0, "head_dim": 0,
         "recurrent": 0, "ctx": 0, "interval": 1}
    blocks = pick(mi, "block_count") or 0
    kv_heads = pick(mi, "attention.head_count_kv") or pick(mi, "attention.head_count") or 0
    emb = pick(mi, "embedding_length") or 0
    heads = pick(mi, "attention.head_count") or 0
    ctx = pick(mi, "context_length") or 0
    if isinstance(kv_heads, list):
        kv_heads = max(kv_heads) if kv_heads else 0
    head_dim = emb // heads if heads else 0

    interval = pick(mi, "full_attention_interval") or 1
    if isinstance(interval, list):
        interval = max(interval) or 1
    attn_layers = blocks // interval if interval > 1 and blocks else blocks
    ssm_layers = blocks - attn_layers

    ssm_state = pick(mi, "ssm.state_size") or 0
    ssm_inner = pick(mi, "ssm.inner_size") or 0
    ssm_conv = pick(mi, "ssm.conv_kernel") or 0
    recurrent = 0
    if ssm_layers and ssm_state and ssm_inner:
        recurrent = ssm_layers * (ssm_state * ssm_inner * 4 +
                                  max(ssm_conv - 1, 0) * ssm_inner * 2)

    g.update(blocks=blocks, attn_layers=attn_layers, kv_heads=kv_heads,
             head_dim=head_dim, recurrent=recurrent, ctx=ctx, interval=interval)
    return g


def model_bytes(name, base):
    for path in ("/api/ps", "/api/tags"):
        try:
            for e in api(base, path).get("models") or []:
                if e.get("name") == name or e.get("model") == name:
                    if e.get("size"):
                        return int(e["size"])
        except Exception:
            continue
    return 0


def plan(weights, g, projector, vram_total, kv_bytes_per_token):
    """Для каждого ctx — сколько выйдет (q8) и влезает ли с запасом."""
    rows = []
    budget = vram_total - VRAM_RESERVE
    for ctx in (8192, 16384, 32768, 65536):
        kv = kv_bytes_per_token * ctx
        total = weights + kv + g["recurrent"] + projector + CUDA_OVERHEAD
        rows.append((ctx, total, total <= budget))
    return rows


def kv_per_token(g, q8=True):
    b = 1 if q8 else 2          # q8_0 — 1 байт на элемент, f16 — 2
    return g["attn_layers"] * 2 * g["kv_heads"] * g["head_dim"] * b


# Запас, который нельзя отдавать модели: рабочий стол, браузер, ollama-демон.
# 8 ГБ карта никогда не бывает пустой, и «7.98 из 8.00» на практике даёт CPU-split.
VRAM_RESERVE = 0.4 * GIB

# Верхняя граница рекомендации. Считать «влезет 65536» — одно, а гонять Давида
# с окном в 64K на 8 ГБ карте — другое: каждый лишний GiB контекста это ещё и
# медленнее prefill. Разумному ассистенту с промптом 4K хватает 32K с запасом.
MAX_REC_CTX = 32768


def main(argv):
    apply = "--apply" in argv

    def opt(flag, default=None):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 < len(argv):
                return argv[i + 1]
        return default

    cfg = read_config()
    base = opt("--url", cfg["OLLAMA_URL"] or "http://127.0.0.1:11434")

    try:
        ver = api(base, "/api/version").get("version")
    except Exception as e:
        die("Ollama недоступна по %s (%s). Запусти: ollama serve" % (base, e))

    model = opt("--model", cfg["MODEL"])
    if not model:
        die("в config.py нет MODEL, и --model не задан")

    print("Ollama %s  |  %s" % (ver, base))
    print("В config.py сейчас: MODEL=%s  NUM_CTX=%s" % (cfg["MODEL"], cfg["NUM_CTX"]))

    try:
        tags = [m.get("name") for m in (api(base, "/api/tags").get("models") or [])]
    except Exception:
        tags = []
    if model not in tags and tags:
        print("\n! модели %s в списке нет. Есть:" % model)
        for t in tags:
            print("    " + t)
        print("  Подсказка: ollama pull hf.co/unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL")
        return 1

    try:
        info = api(base, "/api/show", {"model": model})
    except Exception as e:
        die("не прочитал /api/show для %s: %s" % (model, e))

    g = geometry(info.get("model_info") or {})
    caps = info.get("capabilities") or []
    weights = model_bytes(model, base)
    if not weights:
        print("\n! размер весов не определён — модель ни разу не загружалась. "
              "VRAM-план будет неполным.")
        weights = 5.6 * GIB
    projector = 0.86 * GIB if "vision" in caps else 0

    vram = gpu_total_bytes()
    vram_src = "nvidia-smi"
    if not vram:
        vram = 8 * GIB
        vram_src = "предположение 8 GiB (nvidia-smi не ответил)"

    print("\n--- модель ---")
    print("  семейство: %s, квант: %s, capabilities: %s" % (
        (info.get("details") or {}).get("family"),
        (info.get("details") or {}).get("quantization_level"),
        ", ".join(caps) or "-"))
    print("  веса на диске/в памяти: %.2f GiB" % (weights / GIB))
    print("  geometry: %d слоёв, attention в %d (шаг %d), kv_heads=%d, head_dim=%d" % (
        g["blocks"], g["attn_layers"], g["interval"], g["kv_heads"], g["head_dim"]))
    print("  рекуррентное состояние: %.0f MiB (не растёт с контекстом)" % (g["recurrent"] / MIB))
    print("  нативный контекст: %d" % g["ctx"])
    if projector:
        print("  vision-проектор: %.2f GiB — Ollama держит его в VRAM и без картинок" % (projector / GIB))

    kv8 = kv_per_token(g, q8=True)
    print("\n--- VRAM: %.2f GiB (%s) ---" % (vram / GIB, vram_src))
    print("  KV-кэш q8_0: %.1f КиБ/токен | f16: %.1f КиБ/токен" % (kv8 / 1024, kv8 * 2 / 1024))

    print("\n  запас на рабочий стол: %.1f GiB, буферы CUDA: %.1f GiB" % (VRAM_RESERVE / GIB, CUDA_OVERHEAD / GIB))
    print("\n  ctx    KV f16   всего f16   KV q8    всего q8   влезает(q8)")
    best = None
    for ctx, total8, ok in plan(weights, g, projector, vram, kv8):
        total16 = total8 + kv8 * ctx          # f16 = вдвое больше KV
        flag = "да" if ok else "НЕТ"
        if ok and ctx <= MAX_REC_CTX:
            best = ctx
        print("  %-6d %7.2f   %7.2f   %7.2f   %7.2f   %s" % (
            ctx, kv8 * ctx * 2 / GIB, total16 / GIB, kv8 * ctx / GIB, total8 / GIB, flag))

    rec_ctx = best or 8192
    print("\n  рекомендация: NUM_CTX=%d, OLLAMA_KV_CACHE_TYPE=q8_0" % rec_ctx)
    if any(ok and ctx > MAX_REC_CTX for ctx, _, ok in plan(weights, g, projector, vram, kv8)):
        print("  (по памяти влезло бы и больше, но выше %d не рекомендую: растёт prefill, "
              "а выигрыша для Давида нет)" % MAX_REC_CTX)
    if projector:
        print("  (проектор ест %.2f GiB; без vision-сборки сюда влез бы ctx вдвое больше)" % (projector / GIB))

    # --- что ещё в окружении Ollama
    print("\n--- переменные окружения ---")
    need_fa = False
    for k in ("OLLAMA_FLASH_ATTENTION", "OLLAMA_KV_CACHE_TYPE", "OLLAMA_CONTEXT_LENGTH"):
        v = os.environ.get(k, "(не задано)")
        print("  %s=%s" % (k, v))
        if k == "OLLAMA_KV_CACHE_TYPE" and v != "q8_0":
            need_fa = True
    if need_fa:
        print("\n  Чтобы посчитанный q8_0-кэш включился, нужны две переменные (q8_0 требует flash attention):")
        print("    setx OLLAMA_FLASH_ATTENTION 1")
        print("    setx OLLAMA_KV_CACHE_TYPE q8_0")
        print("  Затем полностью перезапусти Ollama (трей -> Quit, потом ollama serve).")
        print("  Без них KV-кэш останется f16 — колонка «всего f16» и есть реальность.")

    if not apply:
        print("\nЧтобы вписать это в config.py:  python switch_model.py --apply")
        return 0

    if not CONFIG_PATH.exists():
        die("config.py не найден рядом со скриптом (%s)" % CONFIG_PATH)

    src = CONFIG_PATH.read_text(encoding="utf-8")
    new_src = src
    m = re.search(r"^MODEL\s*=\s*.*$", new_src, re.M)
    if m:
        new_src = new_src[:m.start()] + 'MODEL = "%s"' % model + new_src[m.end():]
    else:
        new_src += '\nMODEL = "%s"\n' % model

    m = re.search(r"^NUM_CTX\s*=\s*.*$", new_src, re.M)
    ctx_value = opt("--ctx", rec_ctx)
    if best and int(ctx_value) > best:
        print("\n  ! ctx=%s в рекомендацию не входит (влезает до %d). "
              "Модель может уехать частично на CPU." % (ctx_value, best))
    if m:
        new_src = new_src[:m.start()] + "NUM_CTX = %d" % int(ctx_value) + new_src[m.end():]
    else:
        new_src += "NUM_CTX = %d\n" % int(ctx_value)

    shutil.copy2(CONFIG_PATH, CONFIG_PATH.with_suffix(".py.bak"))
    CONFIG_PATH.write_text(new_src, encoding="utf-8")
    print("\nconfig.py обновлён (бэкап: config.py.bak)")
    print("  MODEL = \"%s\"" % model)
    print("  NUM_CTX = %d" % int(ctx_value))
    print("\nДальше: перезапусти бота и проверь ollama ps — должно быть 100% GPU.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
