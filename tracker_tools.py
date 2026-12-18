# tracker_tools.py  интерфейс David к task-tracker-pro (Obsidian-плагин).
# Формат задачи: заметка .md с frontmatter "type: task" внутри david/tasks/.
# stdlib-only. Все ЗАПИСИ только в зоне david/ через vault_tools (Rule 6, .bak).
import datetime
import re

import vault_tools as vt

TASKS_DIR = "david/tasks"
STATUSES = ("todo", "doing", "review", "done")
STATUS_LABELS = {
    "todo": "К выполнению",
    "doing": "В работе",
    "review": "Проверка",
    "done": "Готово",
}
DEFAULT_WIP = {"todo": 0, "doing": 5, "review": 3, "done": 0}
PRIORITIES = ("high", "medium", "low")


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _front_bounds(text):
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return 0, i
    return None, None


def _parse_frontmatter(text):
    start, end = _front_bounds(text)
    fm = {}
    if start is None:
        return fm, text
    lines = text.split("\n")
    for line in lines[start + 1:end]:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", line)
        if m:
            fm[m.group(1)] = m.group(2).strip()
    body = "\n".join(lines[end + 1:])
    return fm, body


def _set_field(text, key, value):
    start, end = _front_bounds(text)
    lines = text.split("\n")
    if start is None:
        return "\n".join(["---", "%s: %s" % (key, value), "---"] + lines)
    for i in range(start + 1, end):
        if re.match(r"^" + re.escape(key) + r"\s*:", lines[i]):
            lines[i] = "%s: %s" % (key, value)
            return "\n".join(lines)
    lines.insert(end, "%s: %s" % (key, value))
    return "\n".join(lines)


def _remove_field(text, key):
    start, end = _front_bounds(text)
    if start is None:
        return text
    lines = text.split("\n")
    out = [l for i, l in enumerate(lines)
           if not (start < i < end and re.match(r"^" + re.escape(key) + r"\s*:", l))]
    return "\n".join(out)


def _slug(title):
    s = title.strip().lower()
    s = re.sub(r"[^a-z0-9а-яё-]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:60] or ("task-" + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))


def _unique_task_path(title):
    base = _slug(title)
    existing = set(vt.list_notes(TASKS_DIR, recursive=False))
    path = TASKS_DIR + "/" + base + ".md"
    i = 2
    while path in existing:
        path = TASKS_DIR + "/" + base + "-" + str(i) + ".md"
        i += 1
    return path


def list_tasks(status=None):
    tasks = []
    for rel in vt.list_notes(TASKS_DIR, recursive=False):
        if rel.endswith(".bak"):
            continue
        try:
            text = vt.read_note(rel)
        except Exception:
            continue
        fm, _ = _parse_frontmatter(text)
        if fm.get("type", "").strip().lower() != "task":
            continue
        st = fm.get("status", "todo").strip().lower()
        st = st if st in STATUSES else "todo"
        if status and st != status:
            continue
        tasks.append({
            "path": rel,
            "name": rel.rsplit("/", 1)[-1][:-3],
            "status": st,
            "priority": fm.get("priority", "medium").strip().lower(),
            "project": fm.get("project", "").strip().strip('"'),
            "due": fm.get("due", "").strip(),
        })
    order = {s: i for i, s in enumerate(STATUSES)}
    tasks.sort(key=lambda t: (order.get(t["status"], 99), t["name"]))
    return tasks


def get_wip():
    counts = {s: 0 for s in STATUSES}
    for t in list_tasks():
        counts[t["status"]] += 1
    return counts, dict(DEFAULT_WIP)


def format_tasks():
    tasks = list_tasks()
    lines = ["ЗАДАЧИ (type: task)"]
    for st in STATUSES:
        items = [t for t in tasks if t["status"] == st]
        if not items:
            lines.append("")
            lines.append("%s: пусто" % STATUS_LABELS[st])
            continue
        lines.append("")
        lines.append("%s (%d):" % (STATUS_LABELS[st], len(items)))
        for t in items:
            meta = []
            meta.append("p:" + t["priority"])
            if t["due"]:
                meta.append("срок " + t["due"])
            if t["project"]:
                meta.append(t["project"])
            suffix = " | " + ", ".join(meta) if meta else ""
            lines.append("  - %s%s" % (t["name"], suffix))
    lines.append("")
    lines.append("Двинуть: /move <имя> <todo|doing|review|done>")
    return "\n".join(lines)


def format_wip():
    counts, limits = get_wip()
    lines = ["WIP (выполнено / лимит)"]
    for st in STATUSES:
        mark = " ВНИМАНИЕ: превышен" if counts[st] > limits[st] else ""
        lines.append("%s: %d/%d%s" % (STATUS_LABELS[st], counts[st], limits[st], mark))
    return "\n".join(lines)


def create_task(title, priority="medium", due=None, project=None,
                body="", status="todo"):
    title = (title or "").strip()
    if not title:
        raise ValueError("пустое название задачи")
    if priority not in PRIORITIES:
        priority = "medium"
    if status not in STATUSES:
        status = "todo"
    now = _now()
    path = _unique_task_path(title)
    front = [
        "---",
        "type: task",
        "status: " + status,
        "priority: " + priority,
    ]
    if due:
        front.append("due: " + due)
    if project:
        front.append('project: "%s"' % project)
    front.append("created: " + now)
    front.append("stage_since: " + now)
    if status == "done":
        front.append("done: " + now)
    front.append("---")
    parts = front + ["", "## Описание"]
    if body.strip():
        parts += ["", body.strip()]
    content = "\n".join(parts) + "\n"
    vt.create_note(path, content)
    return {"ok": True, "path": path, "status": status, "priority": priority}


def set_status(name_or_path, new_status):
    new_status = (new_status or "").strip().lower()
    if new_status not in STATUSES:
        raise ValueError("статус должен быть: " + ", ".join(STATUSES))
    rel = _resolve_task_path(name_or_path)
    text = vt.read_note(rel)
    now = _now()
    text = _set_field(text, "status", new_status)
    text = _set_field(text, "stage_since", now)
    if new_status == "done":
        text = _set_field(text, "done", now)
    else:
        text = _remove_field(text, "done")
    vt.modify_note(rel, text, confirm=True)
    return {"ok": True, "path": rel, "status": new_status}


def _resolve_task_path(name_or_path):
    s = (name_or_path or "").strip()
    if s.endswith(".md"):
        s = s[:-3]
    if s.startswith(TASKS_DIR + "/"):
        cand = s + ".md"
        try:
            vt.read_note(cand)
            return cand
        except Exception:
            raise FileNotFoundError("задача не найдена: " + name_or_path)
    for rel in vt.list_notes(TASKS_DIR, recursive=False):
        if rel.endswith(s + ".md"):
            return rel
    raise FileNotFoundError("задача не найдена: " + name_or_path)


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

# Флексии после транслитерации: «тестовую» -> testovuyu -> testov, «тестовая» -> testovaya -> testov.
_LAT_SUFFIXES = sorted(
    {
        "yuyu", "uyu", "aya", "yaya", "yeyu", "iyu", "oyu", "yemu", "uemu",
        "omu", "emu", "ogo", "ego", "schaya", "shaya", "chaya", "iyami",
        "uyutsya", "ayutsya", "yey", "iy", "uy", "yy", "ye", "oe", "ee",
        "a", "ya", "u", "yu", "o", "e", "y", "i", "s",
    },
    key=len,
    reverse=True,
)


def _translit(s):
    return "".join(_TRANSLIT.get(ch, ch) for ch in (s or "").lower())


def _name_stems(s):
    """Основы слов: «тестовую задачу» -> ['testov', 'zadach']."""
    toks = re.findall(r"[a-z0-9]{2,}", _translit(s))
    res = []
    for tok in toks:
        w = tok
        for suf in _LAT_SUFFIXES:
            if len(w) - len(suf) >= 2 and w.endswith(suf):
                w = w[:len(w) - len(suf)]
                break
        if len(w) >= 2:
            res.append(w)
    return res


def resolve_task(name):
    """Поиск задачи по имени/подстроке/основам слов (с транслитерацией).

    Возвращает dict из list_tasks() с полем "path" (для set_status).
    """
    s = (name or "").strip()
    if not s:
        raise ValueError("укажи имя задачи")
    tasks = list_tasks()
    if not tasks:
        raise ValueError("задач нет")
    target = _slug(s)
    tkey = _translit(s)

    # 1) точное совпадение slug
    for t in tasks:
        if t["name"] == target:
            return t

    # 2) вхождение подстроки в обе стороны (по slug и по транслитерации)
    matches = [t for t in tasks
               if target in t["name"] or t["name"] in target
               or tkey in t["name"] or t["name"] in tkey]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(t["name"] for t in matches)
        raise ValueError("Несколько задач подходят: " + names + ". Уточни название.")

    # 3) морфологическое совпадение по основам («тестовую» -> «тестовая»)
    qstems = set(_name_stems(s))
    if qstems:
        stem_matches = [t for t in tasks if qstems & set(_name_stems(t["name"]))]
        if len(stem_matches) == 1:
            return stem_matches[0]
        if len(stem_matches) > 1:
            full = [t for t in stem_matches if qstems <= set(_name_stems(t["name"]))]
            if len(full) == 1:
                return full[0]
            names = ", ".join(t["name"] for t in stem_matches)
            raise ValueError("Несколько задач подходят: " + names + ". Уточни название.")

    raise ValueError("Задача не найдена: " + s)


def create_task_parsed(arg):
    text = (arg or "").strip()
    if not text:
        return "Укажи текст: /task <текст> [p:high|medium|low] [due:ГГГГ-ММ-ДД] [prj:Проект]"
    priority = "medium"
    m = re.search(r"\bp:(high|medium|low)\b", text)
    if m:
        priority = m.group(1)
    text = re.sub(r"\bp:(high|medium|low)\b", "", text)
    due = None
    m = re.search(r"\bdue:(\d{4}-\d{2}-\d{2})\b", text)
    if m:
        due = m.group(1)
    text = re.sub(r"\bdue:\d{4}-\d{2}-\d{2}\b", "", text)
    project = None
    m = re.search(r"\bprj:(\S+)", text)
    if m:
        project = m.group(1)
    text = re.sub(r"\bprj:\S+", "", text)
    title = re.sub(r"\s{2,}", " ", text).strip()
    if not title:
        return "Укажи текст задачи."
    r = create_task(title, priority=priority, due=due, project=project)
    return "OK: создана задача %s [%s]" % (r["path"], r["priority"])


def move_parsed(arg):
    parts = (arg or "").strip().split()
    if len(parts) < 2:
        return "Формат: /move <имя> <todo|doing|review|done>"
    r = set_status(parts[0], parts[1])
    return "OK: %s -> %s" % (r["path"], r["status"])