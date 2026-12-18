# -*- coding: utf-8 -*-
"""Собрать текстовую сборку Qwen3.5-9B из уже скачанного GGUF — без vision-проектора.

    python build_text_model.py                 # посмотреть, что будет собрано
    python build_text_model.py --create        # собрать david-qwen35:9b

Зачем это нужно, три причины:

1. VRAM. `ollama pull hf.co/...` тянет ещё и mmproj (0.86 GiB). Ollama держит проектор
   в видеопамяти всегда — даже когда в чате только текст. На 8 ГБ это ровно та разница
   между «ctx 16384» и «ctx 32768».
2. Шаблон. У pull-сборок бывает битый TEMPLATE: модель отвечает «нормально» на один
   вопрос, но склеивает реплики в диалоге. В своей сборке рендерер и парсер указаны явно.
3. Имя. Сборка называется david-qwen35:9b — в config.py не нужно держать длинный путь hf.co,
   и её легко узнать в `ollama ps`.

Откуда берутся веса: blob, который Ollama уже положил при `ollama pull`. Ничего заново
не качаем — берём самый большой FROM-блоб из `ollama show --modelfile`.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
DEFAULT_SOURCE = "hf.co/unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL"
DEFAULT_TARGET = "david-qwen35:9b"
MODELFILE = HERE / "Modelfile.david-qwen35"


def opt(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def run(cmd, timeout=600, check=False):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        return 127, "", "команда не найдена: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "таймаут %s с" % timeout
    if check and r.returncode != 0:
        raise RuntimeError("%s -> %s\n%s" % (" ".join(cmd), r.returncode, (r.stderr or "").strip()))
    return r.returncode, r.stdout or "", r.stderr or ""


def show_modelfile(name):
    """`ollama show --modelfile NAME` -> текст Modelfile."""
    code, out, err = run(["ollama", "show", "--modelfile", name])
    if code != 0:
        raise RuntimeError("ollama show --modelfile %s: %s" % (name, (err or out).strip()))
    return out


def from_paths(modelfile_text):
    """Все FROM-пути Modelfile. У vision-модели их два: веса и проектор."""
    paths = []
    for line in modelfile_text.splitlines():
        m = re.match(r'\s*FROM\s+(.+?)\s*$', line, re.I)
        if not m:
            continue
        p = m.group(1).strip().strip('"')
        if re.match(r"^(sha256-|[A-Za-z]:[\\/]|/|\.)", p) and os.path.exists(p):
            paths.append(p)
    return paths


def pick_text_weights(paths):
    """Самый большой файл — это веса модели. Меньший (0.86 GiB) — проектор зрения."""
    if not paths:
        return None, []
    big = max(paths, key=lambda p: os.path.getsize(p))
    rest = [p for p in paths if p != big]
    return big, rest


def gib(n):
    return n / 1024 ** 3


PROJECTOR_HINT = re.compile(r"mmproj|projector|clip", re.I)


def strip_projector(modelfile_text):
    """Modelfile источника минус проектор зрения.

    Подход взят из обсуждения ollama#14503: `ollama show --modelfile` даёт уже
    рабочую сборку (TEMPLATE/RENDERER/PARSER/PARAMETER такими, какими их поставила
    сама Ollama), и всё, что нужно, — оставить FROM только с весами, убрав второй
    FROM, который тянет mmproj.

    Решаем по размеру: самый большой файл — веса, остальные — проекторы.
    Возвращает (новый_текст, список выброшенных строк).
    """
    froms = []
    for i, line in enumerate(modelfile_text.splitlines()):
        m = re.match(r'\s*FROM\s+(.+?)\s*$', line, re.I)
        if m:
            p = m.group(1).strip().strip('"')
            size = os.path.getsize(p) if os.path.exists(p) else 0
            froms.append((i, p, size))
    if len(froms) <= 1:
        return modelfile_text.rstrip() + "\n", []

    keep_idx = max(froms, key=lambda t: t[2])[0]
    lines = modelfile_text.splitlines()
    out, dropped = [], []
    for i, line in enumerate(lines):
        if line.strip().upper().startswith("FROM ") and i != keep_idx:
            dropped.append(line)
            continue
        out.append(line)
    return "\n".join(out).rstrip() + "\n", dropped


def set_param(text, key, value):
    """Заменить PARAMETER key ... или добавить в конец."""
    pat = re.compile(r"^\s*PARAMETER\s+%s\b.*$" % re.escape(key), re.M | re.I)
    if pat.search(text):
        return pat.sub("PARAMETER %s %s" % (key, value), text, count=1)
    return text.rstrip() + "\nPARAMETER %s %s\n" % (key, value)


def gib(n):
    return n / 1024 ** 3


def parse_capabilities(show_output):
    """Список capabilities из `ollama show`. Секция — после заголовка Capabilities."""
    caps = []
    inside = False
    for line in (show_output or "").splitlines():
        if re.match(r"^\s*Capabilities\s*$", line):
            inside = True
            continue
        if inside:
            if not line.strip():
                if caps:
                    break
                continue
            if re.match(r"^\s{0,4}[A-Za-zА-Я]", line) and not line.startswith(" " * 4):
                break
            caps.append(line.strip().split()[0].lower())
    return caps


def main(argv):
    src = opt(argv, "--source", DEFAULT_SOURCE)
    dst = opt(argv, "--name", DEFAULT_TARGET)
    create = "--create" in argv
    num_ctx = int(opt(argv, "--ctx", 16384))

    # --- 1. что уже есть в Ollama
    code, out, err = run(["ollama", "list"])
    if code != 0:
        print("ollama недоступна: %s" % (err or out).strip())
        print("Запусти: ollama serve")
        return 1

    names = [l.split()[0] for l in out.splitlines()[1:] if l.strip()]
    if src not in names and names:
        cands = [n for n in names if "qwen3.5" in n.lower() and "9b" in n.lower()]
        if not cands:
            print("Не нашёл %s. Установлены: %s" % (src, ", ".join(names)))
            print("Сначала: ollama pull %s" % src)
            return 1
        src = cands[-1]
        print("Использую источник: %s" % src)

    # --- 2. Modelfile источника и что в нём лишнее
    try:
        mf = show_modelfile(src)
    except RuntimeError as e:
        print(e)
        return 1

    paths = from_paths(mf)
    weights, others = pick_text_weights(paths)
    if not weights and paths:
        weights = paths[0]
    if not weights:
        print("Не нашёл ни одного FROM-блока в Modelfile источника.")
        print("Посмотри сам:  ollama show --modelfile \"%s\"" % src)
        return 1

    print("Источник: %s" % src)
    print("  веса: %s (%.2f GiB)" % (weights, gib(os.path.getsize(weights))))
    for p in others:
        print("  проектор: %s (%.2f GiB) — в сборку НЕ пойдёт" % (p, gib(os.path.getsize(p))))

    text, dropped = strip_projector(mf)
    if not dropped:
        print("  (отдельного проектора в Modelfile нет — сборка уже текстовая)")

    # Если TEMPLATE в источнике пустой («{{ .Prompt }}») — это признак битой pull-сборки.
    # Меняем на RENDERER/PARSER: шаблон из модели не берётся, роли ставит сам раннер.
    tpl_line = re.search(r"^\s*TEMPLATE\s+(.+)$", text, re.M)
    bad_template = False
    if tpl_line:
        tpl_val = tpl_line.group(1).strip()
        if len(tpl_val) < 60 or ".Prompt" in tpl_val and "range" not in tpl_val:
            bad_template = True
    if bad_template:
        print("  ! TEMPLATE в источнике пустой ({{ .Prompt }}) — заменяю на RENDERER/PARSER qwen3.5")
        text = re.sub(r"^\s*TEMPLATE\s+.*$\n?", "", text, flags=re.M)
        text = "FROM %s\n" % weights + "RENDERER qwen3.5\nPARSER qwen3.5\n" + \
               "\n".join(l for l in text.splitlines() if not l.strip().upper().startswith("FROM "))
        text = text.rstrip() + "\n"
        text = set_param(text, "num_ctx", num_ctx)

    # --- 3. контекст по умолчанию: если не задан флагом, ставь параметром модели
    text = set_param(text, "num_ctx", num_ctx)

    print("\n--- Modelfile (что будет у сборки) ---")
    shown = text.replace(weights, "<веса>")
    print("\n".join(shown.splitlines()[:14]))
    if len(shown.splitlines()) > 14:
        print("... ещё %d строк" % (len(shown.splitlines()) - 14))

    if not create:
        print("\nСобрать: python build_text_model.py --create")
        return 0

    # --- 4. создать модель
    MODELFILE.write_text(text, encoding="utf-8")
    if dst in names:
        run(["ollama", "rm", dst])

    print("\nollama create %s -f %s ..." % (dst, MODELFILE.name))
    code, out, err = run(["ollama", "create", dst, "-f", str(MODELFILE)], timeout=1800)
    if code != 0:
        print("не собралось:\n%s" % (err or out).strip())
        print("\nЧастая причина: Ollama старая и не знает какой-то директивы выше.")
        print("Обнови Ollama до 0.40+ и повтори.")
        return 1
    print((out or "").strip() or "собрано")

    # --- 5. проверить, что получилось
    code, out, _ = run(["ollama", "show", dst])
    caps = parse_capabilities(out)
    print("\ncapabilities: %s" % (", ".join(caps) or "(не разобрал)"))
    if "vision" in caps:
        print("! vision всё ещё в списке — проектор остался в манифесте")
        print("  Проверь: ollama show --modelfile %s | findstr FROM" % dst)
    elif caps:
        print("vision нет — 0.86 GiB освободились под контекст")

    print("\nДальше:")
    print("  python check_model.py --model %s" % dst)
    print("  python switch_model.py --model %s --ctx %d --apply" % (dst, num_ctx))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
