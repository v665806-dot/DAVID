# vault_tools.py  инструменты David для Obsidian-vault.
# stdlib-only, детерминированно. Чтение везде; ЗАПИСЬ только в david/.
# audit_note: внутри david/  стандарт; вне david/  REFERENCE (read-only).
import re
from pathlib import Path

VAULT_ROOT = Path(r"D:\GOOD\Optimacros")
STANDARD_PATH = Path(__file__).resolve().parent / "knowledge" / "notes-standard.md"
DAVID_DIR = "david"


def _zone():
    return VAULT_ROOT / DAVID_DIR


def _safe(path):
    p = Path(path)
    if not p.is_absolute():
        p = VAULT_ROOT / p
    p = p.resolve()
    root = VAULT_ROOT.resolve()
    try:
        rel = p.relative_to(root)
    except ValueError:
        raise PermissionError("за пределами vault: %s" % path)
    if any(part.startswith(".") for part in rel.parts):
        raise PermissionError("скрытые папки запрещены (включая .obsidian)")
    return p


def _writable(path):
    p = _safe(path)
    z = _zone().resolve()
    try:
        p.relative_to(z)
    except ValueError:
        raise PermissionError("запись разрешена только в зоне david/: %s" % path)
    return p


def _require_md(p):
    if p.suffix.lower() != ".md":
        raise ValueError("разрешены только .md")


def list_notes(folder="", recursive=True):
    base = _safe(folder) if folder else VAULT_ROOT
    pattern = "**/*.md" if recursive else "*.md"
    out = []
    for f in sorted(base.glob(pattern)):
        rel = f.relative_to(VAULT_ROOT)
        if any(part.startswith(".") for part in rel.parts):
            continue
        out.append(str(rel).replace("\\", "/"))
    return out


def read_note(rel):
    p = _safe(rel)
    _require_md(p)
    if not p.exists():
        raise FileNotFoundError(rel)
    return p.read_text(encoding="utf-8-sig")


def create_note(rel, content):
    p = _writable(rel)
    _require_md(p)
    if p.exists():
        raise FileExistsError("перезапись запрещена: %s" % rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return str(p.relative_to(VAULT_ROOT)).replace("\\", "/")


def audit_note(rel):
    p = _safe(rel)
    _require_md(p)
    if not p.exists():
        raise FileNotFoundError(rel)

    try:
        p.relative_to(_zone().resolve())
        in_zone = True
    except ValueError:
        in_zone = False

    if not in_zone:
        return {
            "file": str(p.relative_to(VAULT_ROOT)).replace("\\", "/"),
            "verdict": "REFERENCE",
            "violations": [],
        }

    text = p.read_text(encoding="utf-8-sig")
    v = []

    lines = text.splitlines()
    if not lines:
        v.append("1: файл пуст")
    else:
        if not re.fullmatch(r"#\s+.+", lines[0]):
            v.append("1: первая строка должна быть H1 '# Название'")
        if len(lines) < 2 or lines[1].strip() != "---":
            v.append("1: frontmatter должен начинаться на второй строке (---)")
        else:
            close = None
            for i in range(2, len(lines)):
                if lines[i].strip() == "---":
                    close = i
                    break
            if close is None:
                v.append("1: frontmatter не закрыт (---)")
            else:
                fm = "\n".join(lines[2:close])
                for field in ("title", "created", "status", "purpose", "tags"):
                    if not re.search(rf"^{field}:\s*\S", fm, re.M):
                        v.append("1: нет поля frontmatter '%s'" % field)
                tm = re.search(r"^title:\s*(.+)$", fm, re.M)
                if tm and tm.group(1).strip().strip('"') != p.stem:
                    v.append("1: 'title' должен точно совпадать с именем файла")
                cr = re.search(r"^created:\s*(\S+)", fm, re.M)
                if cr and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cr.group(1)):
                    v.append("3: 'created' должен быть в формате YYYY-MM-DD")

    for sec in ("## Контекст", "## Содержание", "## Связи"):
        if sec not in text:
            v.append("1: нет обязательного раздела '%s'" % sec)

    stem = p.stem
    if stem != stem.lower():
        v.append("2: имя файла должно быть в нижнем регистре")
    if re.search(r"[^a-z0-9-]", stem):
        v.append("2: имя файла может содержать только a-z, 0-9 и дефисы")

    existing = {Path(x).stem for x in list_notes("david")}
    for link in re.findall(r"\[\[([^\]|#]+)", text):
        target = Path(link.strip()).stem
        if target and target not in existing:
            v.append("3: битая [[ссылка]] -> %s" % link.strip())

    return {
        "file": str(p.relative_to(VAULT_ROOT)).replace("\\", "/"),
        "verdict": "OK" if not v else "VIOLATIONS",
        "violations": v,
    }


def modify_note(rel, new_content, confirm=False):
    if not confirm:
        raise PermissionError("изменение требует confirm=True (Rule 6)")
    p = _writable(rel)
    _require_md(p)
    if not p.exists():
        raise FileNotFoundError(rel)
    backup = p.with_suffix(".md.bak")
    p.replace(backup)
    try:
        p.write_text(new_content, encoding="utf-8", newline="\n")
    except Exception:
        backup.replace(p)
        raise
    return {
        "file": str(p.relative_to(VAULT_ROOT)).replace("\\", "/"),
        "backup": str(backup.relative_to(VAULT_ROOT)).replace("\\", "/"),
    }
