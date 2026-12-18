# -*- coding: utf-8 -*-
"""Патч tools.py: маршрутизация READ_FILE с david/-путём в vault.read_note."""
import io
import sys

p = "tools.py"
src = io.open(p, encoding="utf-8").read()

old = '''def fetch_marked(text):
    results = []
    for token in READ_MARKER.findall(text):
        content = read_file(token)
        if content:
            results.append((token, content))
    return results
'''

new = '''def _is_vault_token(token):
    t = token.replace("\\\\", "/")
    return t.startswith("david/")


def fetch_marked(text):
    results = []
    for token in READ_MARKER.findall(text):
        token = token.strip()
        if _is_vault_token(token):
            try:
                content = vault.read_note(token)
            except Exception:
                content = ""
        else:
            content = read_file(token)
        if content:
            results.append((token, content))
    return results
'''

if old not in src:
    print("PATTERN_NOT_FOUND")
    sys.exit(1)

src = src.replace(old, new, 1)
io.open(p, "w", encoding="utf-8", newline="\n").write(src)
print("PATCHED_OK")