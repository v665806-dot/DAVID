"""Инструменты Давида: чтение базы знаний и доступ к Obsidian-vault."""
import re
from pathlib import Path

from config import KNOWLEDGE_DIR, SKILLS_DIR, MAX_TOOL_FILE_KB, TOOL_PREVIEW_LINES
import vault_tools as vault

# Маркер может стоять в начале строки, в списке («- VAULT_READ …») или в цитате.
# Путь берём до конца строки: он может содержать пробелы и кириллицу.
# Двоеточие необязательно — модель иногда пишет «READ_FILE путь» без него.
_BULLET = r"^[ \t]*(?:[-*•>][ \t]+)?"

READ_MARKER = re.compile(_BULLET + r"READ_FILE\b\s*[:：]?\s*(.+?)\s*$", re.M)

# Папка может называться «6. БИЗНЕС-ПРОЦЕССЫ» — с пробелами и точкой.
VAULT_LIST_MARKER = re.compile(_BULLET + r"VAULT_LIST\b\s*[:：]?\s*(.*?)\s*$", re.I | re.M)
VAULT_READ_MARKER = re.compile(_BULLET + r"VAULT_READ\b\s*[:：]?\s*(.+?)\s*$", re.I | re.M)
VAULT_AUDIT_MARKER = re.compile(_BULLET + r"VAULT_AUDIT\b\s*[:：]?\s*(.+?)\s*$", re.I | re.M)
VAULT_FIND_MARKER = re.compile(_BULLET + r"VAULT_FIND\b\s*[:：]?\s*(.+?)\s*$", re.I | re.M)


def search_notes(query, folder="", limit=30):
    """Поиск заметок vault по имени файла и по тексту. Возвращает список строк."""
    q = (query or "").strip().lower()
    if not q:
        return []
    try:
        notes = vault.list_notes(folder or "", recursive=True)
    except Exception as e:
        return ["ОШИБКА: %s" % e]

    hits = []
    for rel in notes:
        if rel.endswith(".bak"):
            continue
        name_hit = q in rel.lower()
        text_hit = False
        if not name_hit:
            try:
                text_hit = q in vault.read_note(rel).lower()
            except Exception:
                text_hit = False
        if name_hit or text_hit:
            hits.append(rel + ("   [имя]" if name_hit else "   [текст]"))
        if len(hits) >= limit:
            hits.append("... найдено больше %d, уточни запрос" % limit)
            break
    return hits


def resolve_path(name):
    name = name.strip().replace("\\", "/").rstrip(".,;:")
    candidates = [
        KNOWLEDGE_DIR / (name + ".md"),
        KNOWLEDGE_DIR / name,
        SKILLS_DIR / (name + ".md"),
        SKILLS_DIR / name / "SKILL.md",
    ]
    allowed = [p.resolve() for p in (KNOWLEDGE_DIR, SKILLS_DIR)]
    for cand in candidates:
        try:
            res = cand.resolve()
        except OSError:
            continue
        if (res == allowed[0] or allowed[0] in res.parents or
                res == allowed[1] or allowed[1] in res.parents):
            if res.exists() and res.is_file():
                return res
    return None


def read_file(name):
    path = resolve_path(name)
    if path is None:
        return None
    data = path.read_bytes()
    if len(data) > MAX_TOOL_FILE_KB * 1024:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        head = "\n".join(lines[:TOOL_PREVIEW_LINES])
        return (f"[файл {path.name}: показаны первые {TOOL_PREVIEW_LINES} "
                f"строк из {len(lines)}]\n\n{head}")
    return path.read_text(encoding="utf-8", errors="replace")


def _in_vault(token):
    """True, если путь указывает на существующий .md внутри vault (любая папка)."""
    t = token.strip().strip('"').strip("'").replace("\\", "/")
    if not t.lower().endswith(".md"):
        return False
    try:
        p = vault._safe(t)
    except Exception:
        return False
    return p.exists() and p.is_file()


def _is_vault_token(token):
    """Оставлено для совместимости: путь внутри vault (не только david/)."""
    return _in_vault(token)


def fetch_marked(text):
    results = []
    for token in READ_MARKER.findall(text):
        token = token.strip().strip('"').strip("'").rstrip(".,;:")
        content = ""
        # 1) Сначала пробуем как заметку vault — в любой папке, не только david/.
        if _in_vault(token):
            try:
                content = vault.read_note(token)
            except Exception:
                content = ""
        # 2) Иначе — как файл базы знаний / навыков.
        if not content:
            content = read_file(token) or ""
        if content:
            results.append((token, content))
    return results


def _clip(text, limit=6000):
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[обрезано инструментом]"


def fetch_vault_marked(text):
    results = []
    seen = set()

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        m = VAULT_LIST_MARKER.match(line)
        if m:
            folder = (m.group(1) or "").strip().strip('"').strip("'")
            key = ("VAULT_LIST", folder)
            if key in seen:
                continue
            seen.add(key)
            try:
                notes = vault.list_notes(folder or "")
                body = "\n".join(notes) if notes else "(вложенных .md нет)"
            except Exception as e:
                body = "ОШИБКА: %s" % e
            label = "VAULT_LIST" + ((" " + folder) if folder else "")
            results.append((label, _clip(body)))
            continue

        m = VAULT_READ_MARKER.match(line)
        if m:
            path = m.group(1).strip().strip('"').strip("'")
            key = ("VAULT_READ", path)
            if key in seen:
                continue
            seen.add(key)
            try:
                body = vault.read_note(path)
            except Exception as e:
                body = "ОШИБКА: %s" % e
            results.append(("VAULT_READ " + path, _clip(body)))
            continue

        m = VAULT_AUDIT_MARKER.match(line)
        if m:
            path = m.group(1).strip().strip('"').strip("'")
            key = ("VAULT_AUDIT", path)
            if key in seen:
                continue
            seen.add(key)
            try:
                rep = vault.audit_note(path)
                body = ("verdict: %s\nнарушений: %d\nfile: %s\n" % (
                    rep["verdict"], len(rep["violations"]), rep["file"]))
                if rep["violations"]:
                    body += "\n".join("- " + v for v in rep["violations"])
            except Exception as e:
                body = "ОШИБКА: %s" % e
            results.append(("VAULT_AUDIT " + path, _clip(body)))
            continue

        m = VAULT_FIND_MARKER.match(line)
        if m:
            query = m.group(1).strip().strip('"').strip("'")
            key = ("VAULT_FIND", query)
            if key in seen:
                continue
            seen.add(key)
            hits = search_notes(query)
            body = "\n".join(hits) if hits else "(ничего не найдено)"
            results.append(("VAULT_FIND " + query, _clip(body)))
            continue

    return results
