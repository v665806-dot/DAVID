# task_nl.py v5
# PARSER_VERSION виден в логе бота при старте: по нему сразу понятно,
# какой код реально работает в памяти, а не какой лежит на диске.
PARSER_VERSION = "2026-12-17-dates"
import datetime
import json
import re

import tracker_tools as tracker

CREATE_TRIGGERS = (
    "создай задачу", "добавь задачу", "поставь задачу", "создай таск",
    "добавь таск", "новая задача", "заведи задачу", "создайте задачу",
)
LIST_TRIGGERS = (
    "покажи задачи", "мои задачи", "список задач", "покажи доску",
    "что с задачами", "какие задачи", "открой задачи",
)
WIP_TRIGGERS = (
    "загрузка", "загруженность", "wip", "лимиты", "нагрузка",
)
STATUS_KEYWORDS = {
    "doing": ("в работу", "в работе", "запусти", "начинаю", "начал", "делаю",
              "doing", "старт", "в процесс", "возьми в работу"),
    "review": ("на проверку", "проверку", "проверка", "на ревью", "ревью",
               "review", "проверить", "проверь"),
    "todo":  ("в todo", "в туду", "к выполнению", "верни",
              "заново", "открой заново", "вернуть", "откати", "в бэклог",
              "todo", "переоткрой", "переоткрыть"),
    "done":  ("в готово", "готово", "сделано", "заверши", "завершил", "закрой",
              "закрыл", "выполнил", "выполнено", "done", "закончил"),
}
MOVE_VERBS = (
    "перенеси", "перенес", "перемести", "переместил", "отправь", "отправил",
    "двинь", "двигай", "сдвинь", "поменяй", "смени",
    "переключи", "перекинь", "кинь", "переведи", "переводи",
    "верни", "вернуть", "заново", "откати", "переоткрой", "переоткрыть",
)
PROJECT_ALIASES = {
    "работа": "Работа", "рабочее": "Работа", "рабоч": "Работа",
    "job": "Работа", "work": "Работа",
    "личное": "Личное", "личн": "Личное", "personal": "Личное",
}
MONTHS = {
    "января": 1, "январь": 1, "февраля": 2, "февраль": 2,
    "марта": 3, "март": 3, "апреля": 4, "апрель": 4,
    "мая": 5, "май": 5, "июня": 6, "июнь": 6,
    "июля": 7, "июль": 7, "августа": 8, "август": 8,
    "сентября": 9, "сентябрь": 9, "октября": 10, "октябрь": 10,
    "ноября": 11, "ноябрь": 11, "декабря": 12, "декабрь": 12,
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
_VOICE_FIXES = (
    (r"\bиз отрачу\b", "задачу"),
    (r"\bиз-за дачу\b", "задачу"),
    (r"\bза дачу\b", "задачу"),
    (r"\bотрачу\b", "задачу"),
    (r"\bдаду\b", "дату"),
    (r"\bдада\b", "дата"),
    (r"\bназранием\b", "названием"),
    (r"\bволосом\b", "голосом"),
    (r"\bзавтро\b|\bзафтра\b", "завтра"),
    (r"\bпосле\s+завтра\b", "послезавтра"),
    (r"\bdata\b", "дата"),
    (r"\bproject\b", "проект"),
    (r"\btest\b", "тест"),
)
_EN_MONTHS = (
    ("January", "января"), ("February", "февраля"), ("March", "марта"),
    ("April", "апреля"), ("May", "мая"), ("June", "июня"),
    ("July", "июля"), ("August", "августа"), ("September", "сентября"),
    ("October", "октября"), ("November", "ноября"), ("December", "декабря"),
)
_INTENT_SYSTEM = (
    "Ты  нормализатор голосовых команд персонального ассистента. "
    "Пользователь диктует голосом, текст содержит ошибки распознавания (STT). "
    "Определи намерение и верни СТРОГО один JSON-объект, без пояснений, без markdown."
)
def _intent_rules():
    """Промт нормализатора. Сегодняшняя дата подставляется в момент вызова — иначе модель её выдумывает."""
    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)
    wd = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")[today.weekday()]
    return (
        'Возможные ответы:\n'
        '{"intent":"create_task","title":"...","description":"...","due":"YYYY-MM-DD","project":"...","priority":"medium"}\n'
        '{"intent":"list_tasks"}\n'
        '{"intent":"wip"}\n'
        '{"intent":"chat"}\n\n'
        "Правила:\n"
        "- создай задачу, добавь задачу, заведи задачу и их искажения = create_task.\n"
        "- Название очисти от мусорных слов и ошибок, оставь только суть.\n"
        "- СЕГОДНЯ %s, %s. ЗАВТРА %s. Послезавтра %s.\n"
        "- Даты приводи к ISO YYYY-MM-DD только по этой шкале. «завтра» = %s, «послезавтра» = %s.\n"
        "- Если в тексте НЕТ даты — due: \"\". Не подставляй дату из примеров и не угадывай её.\n"
        "- Если день и месяц уже прошли в этом году — следующий год.\n"
        "- Проект работа -> Работа, личное -> Личное.\n"
        "- Приоритет по умолчанию medium, срочно/высокий -> high, низкий -> low.\n"
        "- покажи задачи, какие задачи, доска = list_tasks.\n"
        "- загрузка, загруженность, лимиты = wip.\n"
        "- Всё остальное (вопрос, привет, болтовня) = chat.\n"
        "Текст пользователя: "
    ) % (
        wd, today.isoformat(),
        tomorrow.isoformat(),
        (today + datetime.timedelta(days=2)).isoformat(),
        tomorrow.isoformat(),
        (today + datetime.timedelta(days=2)).isoformat(),
    )


def _cleanup(text):
    if not text:
        return text
    for pat, rep in _VOICE_FIXES:
        text = re.sub(pat, rep, text, flags=re.IGNORECASE)
    for en, ru in _EN_MONTHS:
        text = re.sub(r"\b" + en + r"\b", ru, text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _find_quoted(text, keys):
    for k in keys:
        m = re.search(
            r"\b" + re.escape(k) + r"\b\s*:?\s*[\"]([^\"]+)[\"]",
            text, flags=re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
    return None


_WEEKDAY_IX = {
    "понедельник": 0, "понедельнику": 0, "пн": 0,
    "вторник": 1, "вторнику": 1, "вт": 1,
    "среду": 2, "среда": 2, "среды": 2, "ср": 2,
    "четверг": 3, "четвергу": 3, "чт": 3,
    "пятницу": 4, "пятница": 4, "пятницы": 4, "пт": 4,
    "субботу": 5, "суббота": 5, "субботы": 5, "сб": 5,
    "воскресенье": 6, "воскресенья": 6, "вс": 6,
}

_MONTH_NAMES = (
    "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря|"
    "январь|февраль|март|апрель|май|июнь|июль|август|сентябрь|октябрь|ноябрь|декабрь"
)

# Фраза с датой в свободном тексте: «на завтра», «через 3 дня», «в пятницу», «20 декабря», «18.12».
_NO_DATE_RE = re.compile(
    r"\bбез\s+(?:даты|дату|срока|срок|дедлайна|дедлайн|датой)\b", re.IGNORECASE
)

_DATE_PHRASE_RE = re.compile(
    r"(?:^|(?<=[\s,;.:]))"
    r"(?:(?:на|до|к|ко|во|в)\s+)?"
    r"(?P<p>"
    r"послезавтра|завтра|сегодня|позавчера|вчера"
    r"|через\s+\d{1,2}\s*(?:день|дня|дней|неделю|недели|недель|месяц|месяца|месяцев)"
    r"|через\s+(?:неделю|месяц)"
    r"|следующ\w*\s+недел\w*|на\s+следующей\s+неделе"
    r"|кон(?:ец|ца)\s+месяца"
    r"|(?:в|во|на)\s+(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)"
    r"|(?:к|ко)\s+(?:понедельнику|вторнику|среде|четвергу|пятнице|субботе|воскресенью)"
    r"|\d{1,2}\s+(?:" + _MONTH_NAMES + r")\b"
    r"|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?"
    r")",
    re.IGNORECASE,
)


def _num_dmy(flat):
    """«18.12», «18.12.26» -> (day, month, year|None) или None."""
    m = re.match(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?$", flat)
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return None
    y = m.group(3)
    y = None if not y else (int(y) + 2000 if int(y) < 100 else int(y))
    return d, mo, y


def _safe_date(y, m, d):
    try:
        return datetime.date(y, m, d)
    except ValueError:
        return None


def _relative_due(raw):
    """Дата по относительной фразе («завтра», «через 3 дня», «в пятницу»). None, если не распознали."""
    s = (raw or "").strip().lower().replace("ё", "е")
    if not s:
        return None
    today = datetime.date.today()
    if "позавчера" in s:
        return today - datetime.timedelta(days=2)
    if "послезавтра" in s:
        return today + datetime.timedelta(days=2)
    if "завтра" in s:
        return today + datetime.timedelta(days=1)
    if "вчера" in s:
        return today - datetime.timedelta(days=1)
    if "сегодня" in s:
        return today
    m = re.search(r"через\s+(\d{1,2})\s*(день|дня|дней|неделю|недели|недель|месяц|месяца|месяцев)", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if unit.startswith("недел"):
            days = 7 * n
        elif unit.startswith("месяц"):
            days = 30 * n
        else:
            days = n
        return today + datetime.timedelta(days=days)
    if re.search(r"через\s+неделю", s):
        return today + datetime.timedelta(days=7)
    if re.search(r"через\s+месяц", s):
        return today + datetime.timedelta(days=30)
    if re.search(r"следующ\w*\s+недел", s):
        # понедельник следующей недели
        return today + datetime.timedelta(days=7 - today.weekday())
    if re.search(r"кон(?:ец|ца)\s+месяца", s):
        nxt = (today.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        return nxt - datetime.timedelta(days=1)
    m = re.search(
        r"\b(?:в|во|на)\s+(понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)\b"
        r"|\b(?:к|ко)\s+(понедельнику|вторнику|среде|четвергу|пятнице|субботе|воскресенью)\b", s)
    if m:
        word = m.group(1) or m.group(2)
        base = {"понедельнику": "понедельник", "вторнику": "вторник", "среде": "среду",
                "четвергу": "четверг", "пятнице": "пятницу", "субботе": "субботу",
                "воскресенью": "воскресенье"}.get(word, word)
        delta = (_WEEKDAY_IX[base] - today.weekday()) % 7
        if delta == 0:          # «в пятницу», сказанное в пятницу — это следующая пятница
            delta = 7
        return today + datetime.timedelta(days=delta)
    return None


def parse_due(raw):
    """Любую дату приводит к ISO YYYY-MM-DD. Нераспознанное — None (мусор в frontmatter не пишем)."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    today = datetime.date.today()

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s

    rel = _relative_due(s)
    if rel:
        return rel.isoformat()

    flat = s.replace("/", ".").replace("-", ".")

    m = re.search(r"(\d{1,2})\s+([а-яёa-z]+)", flat, flags=re.IGNORECASE)
    if m:
        day, mon = int(m.group(1)), MONTHS.get(m.group(2).lower())
        if mon and 1 <= day <= 31:
            cand = _safe_date(today.year, mon, day)
            if cand is None:
                return None
            if cand < today:                      # «30 ноября», сказанное в декабре -> следующий год
                cand = _safe_date(today.year + 1, mon, day) or cand
            return cand.isoformat()

    dmy = _num_dmy(flat)
    if dmy:
        d, mo, y = dmy
        if y:
            cand = _safe_date(y, mo, d)
            return cand.isoformat() if cand else None
        cand = _safe_date(today.year, mo, d)
        if cand is None:
            return None
        if cand < today:
            cand = _safe_date(today.year + 1, mo, d) or cand
        return cand.isoformat()

    return None


_PREP_IN_MATCH = re.compile(r"^\s*(?:на|до|к|ко|во|в)\s", re.IGNORECASE)
_DATE_AFTER = re.compile(r"^\s*(?:числа|число|года|году|г\.|г\b)", re.IGNORECASE)


def _date_matches(text):
    """Все валидные фразы с датой в тексте.

    Числовую форму «18.12» берём только когда рядом есть опора: предлог («на 18.12»)
    или слово «числа»/«года». Иначе «1.5 кг» превращалось бы в 1 мая.
    """
    out = []
    text = text or ""
    for m in _DATE_PHRASE_RE.finditer(text):
        p = m.group("p").strip()
        if re.fullmatch(r"\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?", p):
            if not _num_dmy(p.replace("/", ".")):
                continue
            after = text[m.end():m.end() + 12]
            if not (_PREP_IN_MATCH.search(m.group(0)) or _DATE_AFTER.search(after)):
                continue
        out.append(m)
    return out


def _find_date_phrase(text):
    ms = _date_matches(text)
    return ms[0].group("p").strip() if ms else None


def _strip_date_phrase(text):
    """Убирает из названия «на завтра» / «20 декабря» / «в пятницу», чтобы не попадало в title."""
    text = text or ""
    ms = _date_matches(text)
    if not ms:
        return text
    out = text
    for m in reversed(ms):
        out = out[:m.start()] + " " + out[m.end():]
    out = re.sub(r"\s*([,.;:!?])\s*", r"\1 ", out)
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s+(?:на|до|к|ко|во|в)\s*$", "", out, flags=re.IGNORECASE)
    out = re.sub(r"^\s*(?:на|до|к|ко|во|в)\s+", "", out, flags=re.IGNORECASE)
    # «с датой …», «срок …», «дата: …» — служебное слово осталось без даты, в название ему нельзя
    out = re.sub(r"\b(?:с|со)\s+(?:датой|сроком|дедлайном)\b", " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\b(?:датой|сроком|дедлайном)\b", " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+", " ", out)
    return out.strip(" ,.;:")


def _due_from_text(text):
    """Единственный источник правды о дате: считаем её по тексту, а не спрашиваем модель."""
    phrase = _find_date_phrase(text)
    if not phrase:
        return None
    return parse_due(phrase)


def normalize_priority(raw):
    r = (raw or "").strip().lower()
    if r in ("high", "высокий", "высокая", "высоко", "срочно"):
        return "high"
    if r in ("low", "низкий", "низкая", "низко"):
        return "low"
    return "medium"


def normalize_project(raw):
    r = (raw or "").strip().strip("\" ")
    key = r.lower()
    if key in PROJECT_ALIASES:
        return PROJECT_ALIASES[key]
    return r or None


def is_create_request(text):
    return any(tr in text.strip().lower() for tr in CREATE_TRIGGERS)


def is_list_request(text):
    return any(tr in text.strip().lower() for tr in LIST_TRIGGERS)


def is_wip_request(text):
    return any(tr in text.strip().lower() for tr in WIP_TRIGGERS)


def detect_status(t):
    """Позиционный поиск статуса: побеждает наиболее позднее упоминание.

    Нужно для фраз вида «верни из done в todo» — должен сработать todo,
    а не порядок ключей в словаре.
    """
    if not t:
        return None
    low = t.lower()
    best = None
    best_pos = -1
    for status, kws in STATUS_KEYWORDS.items():
        for kw in kws:
            pos = low.find(kw)
            if pos != -1 and pos >= best_pos:
                best = status
                best_pos = pos
    return best


def _has_move_verb(low):
    """Глагол как отдельное слово (по границам), не подстрока.

    «перенесу» не должен срабатывать на «перенес».
    """
    return any(re.search(r"\b" + re.escape(v) + r"\b", low) for v in MOVE_VERBS)


def is_move_request(text):
    """Смена статуса: глагол перемещения + (статус или явное упоминание задачи).

    Строгий вариант, чтобы не глотать обычные вопросы с «перенесу/сменить».
    """
    low = (text or "").strip().lower()
    if not low:
        return False
    has_verb = _has_move_verb(low)
    has_status = detect_status(low) is not None
    mentions_task = bool(re.search(r"\b(задач|таск|карточк|task)\w*", low))

    if has_verb and (has_status or mentions_task):
        return True
    # без глагола — только явная связка «задача + статус»
    return has_status and mentions_task


def normalize_status(raw):
    r = (raw or "").strip().lower().rstrip(".,!")
    if r in tracker.STATUSES:
        return r
    return detect_status(r)


def _strip_status_phrases(s):
    phrases = []
    for kws in STATUS_KEYWORDS.values():
        phrases.extend(kws)
    phrases = sorted(set(phrases), key=len, reverse=True)
    for ph in phrases:
        s = re.sub(re.escape(ph), " ", s, flags=re.IGNORECASE)
    return s


def parse_move_nl(text):
    """Парсинг смены статуса без LLM. Возвращает (name, new_status) или None."""
    t = _cleanup((text or "").strip())
    if not t:
        return None

    status = detect_status(t)

    # явный /move <имя> <статус>
    m = re.match(r"^/move\s+(.+?)\s+(todo|doing|review|done)\b", t, re.IGNORECASE)
    if m:
        return m.group(1).strip().strip('"'), m.group(2).lower()

    rest = re.sub(r"^/move\s*", "", t, flags=re.IGNORECASE)
    for v in MOVE_VERBS:
        rest = re.sub(r"\b" + re.escape(v) + r"\b", " ", rest, flags=re.IGNORECASE)
    # убираем объект действия: «задачу/таск/карточку»
    rest = re.sub(r"\b(задач[ауеий]*|таск[а-яё]*|карточк[а-яё]*|task\w*)\b",
                  " ", rest, flags=re.IGNORECASE)
    rest = _strip_status_phrases(rest)

    # если статус не найден по фразам, но есть слово «в/на <статус>»
    if status is None:
        m = re.search(
            r"\b(?:в|на)\s+(работе|работу|проверке|проверку|ревью|todo|туду|готово|выполнен[аоы]?|сделан[аоы]?)\b",
            t, flags=re.IGNORECASE,
        )
        if m:
            status = normalize_status(m.group(1))
        else:
            tokens = rest.split()
            if tokens and tokens[-1].lower() in tracker.STATUSES:
                status = tokens[-1].lower()
                rest = " ".join(tokens[:-1])

    name = re.sub(r"\s+", " ", rest).strip().strip(" \"'.,")
    if not name:
        return None
    return name, status


_TASKY_HINTS = (
    "задач", "дачу", "дату", "таск", "создай", "добавь", "заведи",
    "проект", "срок", "дата", "дедлайн", "приорит", "название",
    "названием", "описание", "напомни", "дедла",
)


def _looks_tasky(text):
    low = text.lower()
    return any(h in low for h in _TASKY_HINTS)


_BOUNDARY = (
    r"\b(?:описание|опис|дата|дату|даты|срок|дедлайн|проект|"
    r"приоритет|приорит|важность|due|когда)\b"
)
_BOUNDARY_AND_DATE = r"\bи\s+(?:дату|дата|даты|срок|дедлайн)\b"


def _extract_title(t):
    for k in ("название", "названием", "названьем", "названия", "заголовок", "имя", "title"):
        m = re.search(r"\b" + re.escape(k) + r"\b\s*:?\s*[\"]([^\"]+)[\"]", t, flags=re.IGNORECASE)
        if m:
            return m.group(1).strip()
    m = re.search(
        r"\b(?:название|названием|названьем|названия|заголовок|имя|title)\b"
        r"\s*:?\s*[\"]?\s*([^\",]+)",
        t, flags=re.IGNORECASE,
    )
    if m:
        cand = m.group(1)
        cand = re.split(_BOUNDARY_AND_DATE + r"|" + _BOUNDARY + r"|,", cand,
                        maxsplit=1, flags=re.IGNORECASE)[0]
        cand = re.sub(r"\s+и\s*$", "", cand)
        return cand.strip().strip(" :.,\"").strip()
    return None


def parse_task_nl(text):
    t = _cleanup((text or "").strip())
    if not is_create_request(t):
        return None
    explicit_no_due = bool(_NO_DATE_RE.search(t))
    if explicit_no_due:
        t = _NO_DATE_RE.sub(" ", t)
        t = re.sub(r"\s+", " ", t).strip()

    title = _extract_title(t)
    desc = _find_quoted(t, ("описание", "description", "опис"))
    due_raw = _find_quoted(t, ("дата", "дату", "даты", "срок", "дедлайн", "due", "когда"))
    proj = _find_quoted(t, ("проект", "project"))
    prio = _find_quoted(t, ("приоритет", "приорит", "priority", "важность", "важное"))

    if not prio:
        m = re.search(
            r"\b(?:приоритет|priority|важность)\s*:?\s*(high|medium|low|высокий|средний|низкий|срочно)\b",
            t.lower(),
        )
        if m:
            prio = m.group(1)

    if not proj:
        m = re.search(r"\bпроект\s*:?\s*[\"]?([\wа-яёА-ЯЁ-]+)[\"]?", t, flags=re.IGNORECASE)
        if m:
            proj = m.group(1)

    if not due_raw and not explicit_no_due:
        due_raw = _find_date_phrase(t)

    if not due_raw:
        m = re.search(
            r"\b(?:дата|дату|даты|срок|дедлайн|due)\s*:?\s*(?:до\s+)?"
            r"(\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|"
            r"сентября|октября|ноября|декабря|январь|февраль|март|апрель|май|"
            r"июнь|июль|август|сентябрь|октябрь|ноябрь|декабрь)"
            r"|\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?)",
            t, flags=re.IGNORECASE,
        )
        if m:
            due_raw = m.group(1)

    # «проект работа, приоритет высокий, на завтра купить хлеб»: служебные поля стоят в начале
    # и режут заголовок в пустоту — вынимаем их из текста заранее.
    t_for_title = t
    if proj:
        t_for_title = re.sub(
            r"\bпроект\s*:?\s*[\"]?" + re.escape(str(proj)) + r"[\"]?[,.;]?",
            " ", t_for_title, flags=re.IGNORECASE)
    if prio:
        t_for_title = re.sub(
            r"\b(?:приоритет|важность|priority)\s*:?\s*[\"]?" + re.escape(str(prio)) + r"[\"]?[,.;]?",
            " ", t_for_title, flags=re.IGNORECASE)
    t_for_title = re.sub(r"\s+", " ", t_for_title).strip()

    if not title:
        rest = t_for_title
        for tr in CREATE_TRIGGERS:
            idx = t_for_title.lower().find(tr)
            if idx != -1:
                rest = t_for_title[idx + len(tr):]
                break
        # «создай задачу срок завтра купить хлеб»: служебное слово стоит в начале и даёт пустой
        # заголовок при первом же разрезе — режем по границам, пока слева не появится текст.
        for _ in range(4):
            head = re.split(_BOUNDARY_AND_DATE + r"|" + _BOUNDARY + r"|,", rest,
                            maxsplit=1, flags=re.IGNORECASE)[0]
            head_clean = head.strip().strip(" :.,\"").strip()
            if head_clean:
                title = head_clean
                break
            m_b = re.search(_BOUNDARY_AND_DATE + r"|" + _BOUNDARY + r"|,", rest, flags=re.IGNORECASE)
            if not m_b:
                break
            rest = rest[m_b.end():]

    title = _strip_date_phrase(title) if title else title

    # «создай задачу проект работа купить хлеб» / «… приоритет высокий купить хлеб»:
    # значение служебного поля остаётся в начале заголовка. Срезаем, если оно там стоит.
    if title:
        _lead = []
        if proj:
            _lead.append(str(proj))
        for k, v in PROJECT_ALIASES.items():
            _lead.append(k)
        _lead += ["высокий", "высокая", "средний", "средняя", "низкий", "низкая", "срочно",
                  "high", "medium", "low", "важность"]
        pat = (r"^\s*(?:" + "|".join(re.escape(x) for x in sorted(set(_lead), key=len, reverse=True))
               + r")\b\s*(?=\S)")
        for _ in range(3):
            new_title = re.sub(pat, "", title, flags=re.IGNORECASE)
            if new_title == title:
                break
            title = new_title.strip(" ,.;:")
        # и пустое «проект:» / «приоритет:» в начале, если значение не распознали
        title = re.sub(r"^\s*(?:проект|приоритет|важность|срок|дата)\s*:?\s*", "", title,
                       flags=re.IGNORECASE).strip(" ,.;:")

    if not title:
        return None

    return {
        "title": title,
        "description": desc or "",
        "due": parse_due(due_raw),
        "project": normalize_project(proj),
        "priority": normalize_priority(prio),
    }


def _extract_json(raw):
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        return json.loads(raw)
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(raw[start:end + 1])
    except Exception:
        return None


def _llm_normalize(text):
    try:
        from ollama_bridge import stream_chat
    except Exception:
        return None
    msgs = [
        {"role": "system", "content": _INTENT_SYSTEM},
        {"role": "user", "content": _intent_rules() + text},
    ]
    try:
        raw = "".join(stream_chat(msgs)).strip()
    except Exception:
        return None
    return _extract_json(raw)


def _fix_intent_due(intent, text):
    """Модель не имеет права поставить дату, которой нет в тексте: код всегда прав."""
    if not isinstance(intent, dict) or intent.get("intent") != "create_task":
        return intent
    due = _due_from_text(text)
    intent["due"] = due or ""
    return intent


def _fmt_task(d):
    title = (d.get("title") or "").strip()
    if not title:
        return None
    due = d.get("due") or None
    if due and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
        due = parse_due(due)
    project = normalize_project(d.get("project"))
    priority = normalize_priority(d.get("priority"))
    desc = d.get("description") or ""
    try:
        r = tracker.create_task(title, priority=priority, due=due, project=project, body=desc)
    except Exception:
        return None
    bits = ["OK, создал задачу: " + r["path"]]
    bits.append("приоритет: " + priority)
    if due:
        bits.append("срок: " + due)
    if project:
        bits.append("проект: " + project)
    return "\n".join(bits)


def _apply_intent(intent):
    intent = intent or {}
    ki = intent.get("intent", "chat")
    if ki == "list_tasks":
        return tracker.format_tasks()
    if ki == "wip":
        return tracker.format_wip()
    if ki == "create_task":
        return _fmt_task(intent)
    return None


_POLLUTED = re.compile(r"\b(дату|дата|даты|датой|дате|срок|сроком|дедлайн|дедлайном)\b", re.IGNORECASE)


def _title_ok(title):
    return title and not _POLLUTED.search(title)


def _normalize_move_status(raw):
    """LLM может вернуть русскую метку — приводим к ключу status."""
    if not raw:
        return None
    r = (raw or "").strip().lower().rstrip(".,!")
    if r in tracker.STATUSES:
        return r
    return detect_status(r)


_MOVE_INTENT_RULES = (
    'Верни СТРОГО один JSON-объект, без пояснений, без markdown.\n'
    'Разбери команду смены статуса задачи.\n'
    'Возможные поля: {"task":"...","status":"todo|doing|review|done"}\n'
    'status определяй так: в работу/начал/делаю/старт -> doing; '
    'на проверку/ревью -> review; в готово/сделано/завершил/закрой -> done; '
    'в todo/к выполнению/верни/заново/откати -> todo.\n'
    'Текст пользователя: '
)


def _intent_move_normalize(text):
    try:
        from ollama_bridge import stream_chat
    except Exception:
        return None
    msgs = [
        {"role": "system", "content": _INTENT_SYSTEM},
        {"role": "user", "content": _MOVE_INTENT_RULES + text},
    ]
    try:
        raw = "".join(stream_chat(msgs)).strip()
    except Exception:
        return None
    return _extract_json(raw)


def _apply_intent_move(intent):
    intent = intent or {}
    name = (intent.get("task") or intent.get("name") or intent.get("title") or "").strip()
    status = _normalize_move_status(intent.get("status") or intent.get("to_status"))
    if not name or not status:
        return None
    try:
        task = tracker.resolve_task(name)
        r = tracker.set_status(task["path"], status)
    except Exception as e:
        return "Не могу сменить статус: " + str(e)
    return "OK: %s -> %s" % (r["path"], tracker.STATUS_LABELS.get(r["status"], r["status"]))


def dispatch(text):
    t = _cleanup((text or "").strip())
    if is_list_request(t):
        return tracker.format_tasks()
    if is_wip_request(t):
        return tracker.format_wip()

    # свободная смена статуса: сначала правила, потом LLM-fallback
    if is_move_request(t):
        p = parse_move_nl(t)
        if p is not None:
            try:
                task = tracker.resolve_task(p[0])
                r = tracker.set_status(task["path"], p[1])
                return "OK: %s -> %s" % (r["path"], tracker.STATUS_LABELS.get(r["status"], r["status"]))
            except Exception as e:
                return "Не могу сменить статус: " + str(e)
        intent = _intent_move_normalize(t)
        if intent is not None:
            return _apply_intent_move(intent)

    # явные команды /move и /task — без LLM
    if t.lower().startswith("/move"):
        p = parse_move_nl(t)
        if p is not None:
            try:
                task = tracker.resolve_task(p[0])
                r = tracker.set_status(task["path"], p[1])
                return "OK: %s -> %s" % (r["path"], tracker.STATUS_LABELS.get(r["status"], r["status"]))
            except Exception as e:
                return "Не могу сменить статус: " + str(e)
    if t.lower().startswith("/task"):
        return tracker.create_task_parsed(t.split(" ", 1)[1] if " " in t else "")

    p = parse_task_nl(t)
    if p is not None:
        if _title_ok(p["title"]) and p["due"]:
            return _fmt_task(p)
        if not p["due"]:
            return _apply_intent(_fix_intent_due(_llm_normalize(t), t))

    if _looks_tasky(t):
        return _apply_intent(_fix_intent_due(_llm_normalize(t), t))
    return None