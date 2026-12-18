# extract_inbox.py  извлекает задачу из лога. Толерантно к отсутствию INBOX:.
import json
import re
from pathlib import Path
from config import LOG_DIR

VERBS = ("настроить", "проверить", "создать", "добавить", "уточнить", "провести", "задокументировать")

logf = Path(LOG_DIR) / "session.jsonl"
assert logf.exists(), "нет лога сессии: %s" % logf

entries = [json.loads(l) for l in logf.read_text(encoding="utf-8").splitlines() if l.strip()]
msgs = [e for e in entries if e.get("role") == "assistant"]
assert msgs, "в логе нет ответов ассистента"

task = None
for m in reversed(msgs):
    hits = re.findall(r"INBOX:\s*(.+)", m["text"])
    if hits:
        task = hits[-1].strip().strip('"').strip()
        break

if task is None:
    for m in reversed(msgs):
        for line in reversed(m["text"].splitlines()):
            line = line.strip().lstrip("-* ").strip()
            if line and any(line.lower().startswith(v) for v in VERBS):
                task = line
                break
        if task:
            break

assert task, "не удалось извлечь задачу (нет INBOX: и нет строки-глагола)"

Path("staging_inbox.txt").write_text(task, encoding="utf-8")
print("TASK_LINE:", task)
print("STAGED:", Path("staging_inbox.txt").resolve())
print("EXTRACT_INBOX PASS")
