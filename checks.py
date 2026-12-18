"""Детерминированные проверки качества ответа Давида.

Слой контроля, не зависящий от модели. Работает на тексте финального ответа.

Проверки:
  - secret-scan: маскирует известные форматы секретов;
  - deferred: ловит явные маркеры незавершённой работы;
  - tool: ловит необработанный READ_FILE.

ВАЖНО: раньше в UNRESOLVED были слова «потом», «позже» и «TODO» в любом
регистре. Из-за этого КАЖДЫЙ список задач (status: todo) и любая фраза
«сделаю позже» давали предупреждение. Теперь ловятся только явные маркеры
вида TODO:, TBD:, FIXME:.
"""
import re

_CREDS = [
    ("yandex-oauth", re.compile(r"y0__[A-Za-z0-9_-]{30,}")),
    ("oauth-header", re.compile(r"OAuth\s+[A-Za-z0-9_-]{30,}")),
    ("bearer-header", re.compile(r"Bearer\s+[A-Za-z0-9._-]{30,}")),
    ("github-pat", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("aws-akid", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_-]{30,}")),
    ("openai-key", re.compile(r"sk-[A-Za-z0-9]{32,}")),
    ("telegram-token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("pem-private-key", re.compile(r"-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
]

ALLOW_MARKERS = ("REDACTED", "deny-list", "<REDACTED")

# Только явные маркеры. Одиночные слова вроде «потом» больше не считаются.
_DEFERRED = re.compile(
    r"\b(?:TODO|TBD|FIXME|XXX)\s*[:：]|\bзаглушк\w*|\bplaceholder\b",
    re.IGNORECASE,
)

_TOOL_LEFT = re.compile(r"^\s*(?:READ_FILE\b|VAULT_(?:LIST|READ|AUDIT|FIND)\b)", re.M)


def mask(value):
    return value[:6] + "[" + str(len(value)) + " символов скрыто]"


def scan_and_mask_secrets(text):
    warnings = []
    lines = []
    for line in text.splitlines():
        clean = line
        if not any(m in line for m in ALLOW_MARKERS):
            for name, rx in _CREDS:
                m = rx.search(clean)
                if m:
                    warnings.append("secret-scan: " + name + " -> " + mask(m.group(0)))
                    clean = rx.sub(lambda x: mask(x.group(0)), clean)
        lines.append(clean)
    return "\n".join(lines), warnings


def run_checks(text):
    clean, warnings = scan_and_mask_secrets(text)

    for m in _DEFERRED.finditer(clean):
        warnings.append("deferred: найден маркер " + m.group(0).strip())

    if _TOOL_LEFT.search(clean):
        warnings.append("tool: в ответе остался необработанный маркер инструмента")

    return clean, warnings
