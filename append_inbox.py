# append_inbox.py  добавляет задачу из staging_inbox.txt в david/tasks/inbox.md.
import sys
from pathlib import Path
import vault_tools as vt
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

task = Path("staging_inbox.txt").read_text(encoding="utf-8").strip()
assert task, "staging_inbox.txt пуст"
verbs = ("настроить", "проверить", "создать", "добавить", "уточнить", "провести", "задокументировать")
low = task.lower()
assert any(low.startswith(v) for v in verbs), "текст не глагол действия: " + task[:80]

rel = "david/tasks/inbox.md"
text = vt.read_note(rel)
start = "## Содержание"
end = "## Связи"
assert start in text and end in text, "структура inbox нарушена"
i = text.index(start)
j = text.index(end)
new_text = text[:i] + start + "\n\n- " + task + "\n\n" + text[j:]

res = vt.modify_note(rel, new_text, confirm=True)
rep = vt.audit_note(rel)
assert rep["verdict"] == "OK", rep
print("APPENDED:", task)
print("file:", res["file"])
print("backup:", res["backup"])
print("аудит:", rep["verdict"])
print("APPEND_INBOX PASS")
