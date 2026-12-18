# -*- coding: utf-8 -*-
"""Проверка модели ДО переключения на неё Давида.

    python check_model.py                                  # последняя hf.co-модель
    python check_model.py --model "hf.co/unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL"

Что проверяется, и почему именно это:

1. Сборка. `ollama pull hf.co/...` для Qwen3.5 собирает TEMPLATE/PARSER автоматически,
   и известны случаи, когда шаблон получается битым: ответы идут, но разговора нет
   (реплики склеиваются, модель обрывается). Смотрим на шаблон и на реальный диалог.
2. Русский и глубина. Давид работает по-русски и на длинном системном промпте в 4K
   символов — проверяем, что модель это держит.
3. JSON-интент. create_task/intent разбирает код по JSON от модели. Проверяем, что
   JSON приходит чистым и разбирается без починки.
4. Скорость. Три коротких ответа — если модель уходит в thinking, это видно сразу.
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def opt(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


# -------------------------------------------------------------------- API

class Ollama:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def get(self, path, timeout=30):
        with urllib.request.urlopen(self.base + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def post(self, path, payload, timeout=300):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def chat(self, model, messages, think=False, num_ctx=16384, max_tokens=256, timeout=300):
        """Один запрос, без стрима. Возвращает (content, thinking, метрики)."""
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": think,
            "options": {"num_ctx": num_ctx, "num_predict": max_tokens, "temperature": 0.2},
        }
        t0 = time.time()
        try:
            data = self.post("/api/chat", payload, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            if e.code == 400 and think is False:
                # старые сборки не знают поля think
                payload.pop("think", None)
                data = self.post("/api/chat", payload, timeout=timeout)
            else:
                raise RuntimeError("HTTP %s: %s" % (e.code, body)) from e
        msg = data.get("message") or {}
        content = msg.get("content") or ""
        thinking = msg.get("thinking") or msg.get("reasoning") or ""
        return content, thinking, {
            "wall": time.time() - t0,
            "total": data.get("total_duration", 0) / 1e9,
            "load": data.get("load_duration", 0) / 1e9,
            "eval_count": data.get("eval_count") or 0,
            "prompt_eval": data.get("prompt_eval_count") or 0,
        }


# ------------------------------------------------------------------ проверки

GOOD_MARKERS = ("<|im_start|>", "im_start")


def check_template(info):
    """Возвращает (ok, детали). Ломается редко, но ломается необратимо заметно."""
    tpl = info.get("template") or ""
    modelfile = info.get("modelfile") or ""
    renderer = (info.get("renderer") or "").strip()
    parser = (info.get("parser") or "").strip()
    has_chat = any(m in tpl for m in GOOD_MARKERS) or "<|turn|>" in tpl or "user" in tpl
    problems = []
    if not tpl and not renderer:
        problems.append("нет ни template, ни renderer — модель будет отвечать без ролей")
    elif not has_chat and not renderer:
        problems.append("шаблон без известных обёрток реплик (ожидались <|im_start|> и т.п.)")

    m = re.search(r"(?:PARAMETER\s+stop|stop\s*\[|\"stop\")", modelfile or tpl)
    return {
        "ok": not problems,
        "problems": problems,
        "renderer": renderer,
        "parser": parser,
        "lines": len(tpl.splitlines()),
        "has_stop": bool(m),
    }


def check_caps(info):
    caps = info.get("capabilities") or []
    return {
        "tools": "tools" in caps,
        "thinking": "thinking" in caps,
        "vision": "vision" in caps,
        "raw": caps,
    }


PROBES = [
    ("русский, коротко",
     [{"role": "user", "content": "Ответь одним предложением: зачем нужен дедлайн в задаче?"}],
     lambda t: bool(re.search(r"[а-яё]", t, re.I)) and 20 < len(t) < 600),
    ("логика, коротко",
     [{"role": "user", "content": "Сколько будет 17 + 25? Ответь только числом."}],
     lambda t: t.strip().strip(".") == "42"),
    ("JSON-интент",
     [{"role": "system", "content": (
         "Верни ТОЛЬКО JSON без пояснений: {\"intent\": \"create_task\", \"title\": \"...\", "
         "\"due\": \"YYYY-MM-DD\"}")},
      {"role": "user", "content": "Создай задачу на завтра купить корм для кота"}],
     None),  # разбираем отдельно
]


def main(argv):
    try:
        import switch_model as sw
    except Exception:
        sw = None

    cfg = {}
    if sw:
        cfg = sw.read_config()
    base = opt(argv, "--url", (cfg.get("OLLAMA_URL") if cfg else None) or "http://127.0.0.1:11434")
    api = Ollama(base)

    try:
        ver = api.get("/api/version").get("version")
    except Exception as e:
        print("Ollama недоступна по %s: %s" % (base, e))
        return 1

    tags = [m.get("name") for m in (api.get("/api/tags").get("models") or [])]
    model = opt(argv, "--model") or cfg.get("MODEL")
    if not model or (tags and model not in tags):
        cands = [t for t in tags if "qwen3.5" in t.lower() or "Qwen3.5" in t]
        if not cands:
            print("Модель не найдена. Установлены: " + ", ".join(tags or ["(ни одной)"]))
            print("Сначала: ollama pull hf.co/unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL")
            return 1
        model = cands[-1]

    print("Ollama %s | %s" % (ver, base))
    print("Проверяю: %s\n" % model)

    try:
        info = api.get("/api/tags")  # разогрев, чтобы /api/show не отвалился
        info = api.post("/api/show", {"model": model})
    except Exception as e:
        print("не прочитал /api/show: %s" % e)
        return 1

    det = info.get("details") or {}
    mi = info.get("model_info") or {}
    print("--- сборка ---")
    print("  семейство: %s | квант: %s | параметры: %s" % (
        det.get("family"), det.get("quantization_level"), det.get("parameter_size")))
    arch = mi.get("general.architecture") or "?"
    print("  архитектура: %s" % arch)

    tpl = check_template(info)
    print("  шаблон: %s%s" % ("ok" if tpl["ok"] else "ПРОБЛЕМА",
                             (" | renderer=%s parser=%s" % (tpl["renderer"], tpl["parser"]))
                             if (tpl["renderer"] or tpl["parser"]) else ""))
    for p in tpl["problems"]:
        print("     ! " + p)

    caps = check_caps(info)
    print("  capabilities: %s" % (", ".join(caps["raw"]) or "-"))
    if caps["vision"]:
        print("     ! vision-проектор забирает ~0.86 GiB VRAM даже без картинок.")

    # --- геометрия и VRAM
    if sw:
        g = sw.geometry(mi)
        weights = sw.model_bytes(model, base) or int(5.6 * 1024 ** 3)
        projector = 0.86 * 1024 ** 3 if caps["vision"] else 0
        ctx_req = int(opt(argv, "--ctx", cfg.get("NUM_CTX") or 16384))
        kv8 = sw.kv_per_token(g, q8=True) * ctx_req
        total = weights + kv8 + g["recurrent"] + projector + sw.CUDA_OVERHEAD
        vram = sw.gpu_total_bytes() or 8 * 1024 ** 3
        print("\n--- VRAM ---")
        print("  веса %.2f + KV(q8) %.2f + состояние %.2f + проектор %.2f + буферы %.2f = %.2f GiB из %.2f"
              % (weights / 1024 ** 3, kv8 / 1024 ** 3, g["recurrent"] / 1024 ** 3,
                 projector / 1024 ** 3, sw.CUDA_OVERHEAD / 1024 ** 3,
                 total / 1024 ** 3, vram / 1024 ** 3))
        print("  контекст в проверке: %d | attention-слоёв: %d из %d | KV на токен: %.0f КиБ"
              % (ctx_req, g["attn_layers"], g["blocks"], sw.kv_per_token(g) / 1024))
        if total > vram:
            print("  ! НЕ ВЛЕЗАЕТ целиком — часть слоёв уйдёт на CPU")

    # --- живая проверка
    print("\n--- живые запросы (think=false, num_ctx=%s) ---" % (opt(argv, "--ctx") or cfg.get("NUM_CTX") or 16384))
    ctx_req = int(opt(argv, "--ctx", cfg.get("NUM_CTX") or 16384))
    results = []
    for name, msgs, check in PROBES:
        try:
            content, thinking, m = api.chat(model, msgs, think=False, num_ctx=ctx_req)
        except Exception as e:
            print("  %-20s ОШИБКА: %s" % (name, e))
            results.append(False)
            continue

        tok_s = (m["eval_count"] / m["total"]) if m["total"] else 0
        head = content.strip().replace("\n", " ")[:80]
        ok = bool(content.strip())
        note = ""
        if check is not None:
            ok = ok and bool(check(content))
        if name == "JSON-интент":
            try:
                start = content.find("{")
                end = content.rfind("}")
                obj = json.loads(content[start:end + 1])
                ok = ok and obj.get("intent") == "create_task" and bool(obj.get("title"))
                note = " JSON распарсен, title=%r" % obj.get("title")
            except Exception as e:
                ok = False
                note = " JSON не распарсен: %s" % e
        if thinking and not content:
            ok = False
            note += " | модель ушла в thinking и не выдала content"
        print("  %-20s %5.1fs %5.0f tok/s  %s  «%s»%s" % (
            name, m["wall"], tok_s, "OK " if ok else "FAIL", head, note))
        results.append(ok)

    # --- диалог из двух реплик: ловим склейку реплик при битом шаблоне
    print("\n--- диалог (2 хода) ---")
    try:
        c1, _, _ = api.chat(model, [
            {"role": "system", "content": "Ты — краткий ассистент. Отвечай одной строкой."},
            {"role": "user", "content": "Меня зовут Александр. Запомни."},
        ], think=False, num_ctx=ctx_req)
        c2, _, m2 = api.chat(model, [
            {"role": "system", "content": "Ты — краткий ассистент. Отвечай одной строкой."},
            {"role": "user", "content": "Меня зовут Александр. Запомни."},
            {"role": "assistant", "content": c1},
            {"role": "user", "content": "Как меня зовут? Ответь одним словом."},
        ], think=False, num_ctx=ctx_req)
        dialog_ok = "александр" in c2.lower()
        print("  1) «%s»" % c1.strip().replace("\n", " ")[:90])
        print("  2) «%s»  →  %s" % (c2.strip().replace("\n", " ")[:90],
                                   "OK, помнит имя" if dialog_ok else "FAIL: имя потерялось (шаблон?)"))
    except Exception as e:
        print("  ОШИБКА: %s" % e)
        dialog_ok = False

    # --- вердикт
    print("\n--- итог ---")
    passed = sum(1 for r in results if r)
    ok = passed == len(results) and dialog_ok and tpl["ok"]
    if ok:
        print("  Модель готова: %d/%d проб, диалог держит. Можно переключать." % (passed, len(results)))
        print("  python switch_model.py --model %s --apply" % model)
    else:
        print("  НЕ ГОТОВА: %d/%d проб, диалог=%s, шаблон=%s" % (
            passed, len(results), "ok" if dialog_ok else "fail", "ok" if tpl["ok"] else "fail"))
        if not dialog_ok or not tpl["ok"]:
            print("  Похоже на битый шаблон после ollama pull hf.co — пересобери из GGUF:")
            print("    (см. MODELFIX в конце check_model.py)")
        if caps["vision"]:
            print("  Плюс vision-проектор в VRAM — снизь NUM_CTX или собери текстовую сборку.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
