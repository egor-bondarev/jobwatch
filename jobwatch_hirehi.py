"""The HireHi connector: searches HireHi's catalog by words and sorts what it finds by country and work format.

It knows nothing about the scan around it: problems are raised as ValueError with a text for the digest.
"""

import html
import json
import re
import time
from datetime import date, timedelta

import requests


API = "https://hirehi.ru/api/v1"
KEY = re.compile(r"[\x21-\x7e]{8,300}")
PAGE = 20  # the most HireHi returns at once
FIRST_DAYS = 7  # how far back a new search word looks
OVERLAP_DAYS = 2  # read again on every scan, so a job HireHi lists late is not missed
HISTORY_DAYS = 30  # how long the admin shows a job
LONGEST_WAIT = 900  # seconds one request may wait for HireHi in total
DIGEST_JOBS = 30
RUSSIA = "Россия"
REST = "Остальные страны"
KINDS = {"remote": "удалённо", "office": "офис и гибрид"}
DEFAULTS = {
    "enabled": False,
    "words": ["qa", "sdet", "automation", "test engineer"],
    "countries": [{"country": RUSSIA, "remote": False, "office": False}],
    "other": {"remote": True, "office": False},
}
# Copied from HireHi's site on 2026-12-29: its API filters by the first name and shows the second, but lists neither.
COUNTRIES = {
    "Afghanistan": "Афганистан", "Albania": "Албания", "Algeria": "Алжир", "Andorra": "Андорра", "Angola": "Ангола",
    "Argentina": "Аргентина", "Armenia": "Армения", "Australia": "Австралия", "Austria": "Австрия",
    "Azerbaijan": "Азербайджан", "Bahamas": "Багамы", "Bahrain": "Бахрейн", "Bangladesh": "Бангладеш",
    "Barbados": "Барбадос", "Belarus": "Беларусь", "Belgium": "Бельгия", "Belize": "Белиз", "Benin": "Бенин",
    "Bhutan": "Бутан", "Bolivia": "Боливия", "Bosnia and Herzegovina": "Босния и Герцеговина",
    "Botswana": "Ботсвана", "Brazil": "Бразилия", "Brunei": "Бруней", "Bulgaria": "Болгария",
    "Burkina Faso": "Буркина-Фасо", "Burundi": "Бурунди", "Cambodia": "Камбоджа", "Cameroon": "Камерун",
    "Canada": "Канада", "Cape Verde": "Кабо-Верде", "Central African Republic": "ЦАР", "Chad": "Чад",
    "Chile": "Чили", "China": "Китай", "Colombia": "Колумбия", "Comoros": "Коморы", "Congo": "Конго",
    "Costa Rica": "Коста-Рика", "Croatia": "Хорватия", "Cuba": "Куба", "Cyprus": "Кипр", "Czech Republic": "Чехия",
    "Czechia": "Чехия", "Denmark": "Дания", "Djibouti": "Джибути", "Dominica": "Доминика",
    "Dominican Republic": "Доминиканская Республика", "Ecuador": "Эквадор", "Egypt": "Египет",
    "El Salvador": "Сальвадор", "Equatorial Guinea": "Экваториальная Гвинея", "Eritrea": "Эритрея",
    "Estonia": "Эстония", "Ethiopia": "Эфиопия", "Fiji": "Фиджи", "Finland": "Финляндия", "France": "Франция",
    "Gabon": "Габон", "Gambia": "Гамбия", "Georgia": "Грузия", "Germany": "Германия", "Ghana": "Гана",
    "Greece": "Греция", "Grenada": "Гренада", "Guatemala": "Гватемала", "Guinea": "Гвинея",
    "Guinea-Bissau": "Гвинея-Бисау", "Guyana": "Гайана", "Haiti": "Гаити", "Honduras": "Гондурас",
    "Hong Kong": "Гонконг", "Hungary": "Венгрия", "Iceland": "Исландия", "India": "Индия", "Indonesia": "Индонезия",
    "Iran": "Иран", "Iraq": "Ирак", "Ireland": "Ирландия", "Israel": "Израиль", "Italy": "Италия",
    "Jamaica": "Ямайка", "Japan": "Япония", "Jordan": "Иордания", "Kazakhstan": "Казахстан", "Kenya": "Кения",
    "Kuwait": "Кувейт", "Kyrgyzstan": "Киргизия", "Laos": "Лаос", "Latvia": "Латвия", "Lebanon": "Ливан",
    "Lesotho": "Лесото", "Liberia": "Либерия", "Libya": "Ливия", "Liechtenstein": "Лихтенштейн",
    "Lithuania": "Литва", "Luxembourg": "Люксембург", "Madagascar": "Мадагаскар", "Malawi": "Малави",
    "Malaysia": "Малайзия", "Maldives": "Мальдивы", "Mali": "Мали", "Malta": "Мальта", "Mauritania": "Мавритания",
    "Mauritius": "Маврикий", "Mexico": "Мексика", "Moldova": "Молдова", "Monaco": "Монако", "Mongolia": "Монголия",
    "Montenegro": "Черногория", "Morocco": "Марокко", "Mozambique": "Мозамбик", "Myanmar": "Мьянма",
    "Namibia": "Намибия", "Nepal": "Непал", "Netherlands": "Нидерланды", "New Zealand": "Новая Зеландия",
    "Nicaragua": "Никарагуа", "Niger": "Нигер", "Nigeria": "Нигерия", "North Korea": "Северная Корея",
    "North Macedonia": "Северная Македония", "Norway": "Норвегия", "Oman": "Оман", "Pakistan": "Пакистан",
    "Palestine": "Палестина", "Panama": "Панама", "Papua New Guinea": "Папуа — Новая Гвинея",
    "Paraguay": "Парагвай", "Peru": "Перу", "Philippines": "Филиппины", "Poland": "Польша",
    "Portugal": "Португалия", "Qatar": "Катар", "Romania": "Румыния", "Russia": "Россия", "Rwanda": "Руанда",
    "Saint Lucia": "Сент-Люсия", "Samoa": "Самоа", "San Marino": "Сан-Марино", "Saudi Arabia": "Саудовская Аравия",
    "Senegal": "Сенегал", "Serbia": "Сербия", "Seychelles": "Сейшелы", "Sierra Leone": "Сьерра-Леоне",
    "Singapore": "Сингапур", "Slovakia": "Словакия", "Slovenia": "Словения",
    "Solomon Islands": "Соломоновы Острова", "Somalia": "Сомали", "South Africa": "ЮАР",
    "South Korea": "Южная Корея", "South Sudan": "Южный Судан", "Spain": "Испания", "Sri Lanka": "Шри-Ланка",
    "Sudan": "Судан", "Suriname": "Суринам", "Sweden": "Швеция", "Switzerland": "Швейцария", "Syria": "Сирия",
    "Taiwan": "Тайвань", "Tajikistan": "Таджикистан", "Tanzania": "Танзания", "Thailand": "Таиланд",
    "Timor-Leste": "Восточный Тимор", "Togo": "Того", "Tonga": "Тонга", "Trinidad and Tobago": "Тринидад и Тобаго",
    "Tunisia": "Тунис", "Turkey": "Турция", "Turkmenistan": "Туркменистан", "UAE": "ОАЭ", "UK": "Великобритания",
    "USA": "США", "Uganda": "Уганда", "Ukraine": "Украина", "United Kingdom": "Великобритания",
    "Uruguay": "Уругвай", "Uzbekistan": "Узбекистан", "Vanuatu": "Вануату", "Vatican City": "Ватикан",
    "Venezuela": "Венесуэла", "Vietnam": "Вьетнам", "Yemen": "Йемен", "Zambia": "Замбия", "Zimbabwe": "Зимбабве",
}


def names():
    """Country names as HireHi shows them, in Russian alphabetical order."""
    return sorted(set(COUNTRIES.values()))


def is_words(words):
    return isinstance(words, list) and bool(words) and all(isinstance(w, str) and w.strip() and len(w) <= 120 for w in words)


def check_settings(settings):
    def rule(value):
        return isinstance(value, dict) and all(isinstance(value.get(kind), bool) for kind in KINDS)

    if not isinstance(settings, dict) or not isinstance(settings.get("enabled"), bool):
        raise ValueError("hirehi must be a mapping with enabled: true or false")
    if not is_words(settings.get("words")):
        raise ValueError("hirehi.words must be a non-empty list of strings up to 120 characters")
    countries = settings.get("countries")
    if not isinstance(countries, list) or not all(rule(row) and row.get("country") in names() for row in countries):
        raise ValueError("Each of hirehi.countries needs a country from HireHi's list, and remote and office: true or false")
    if len({row["country"] for row in countries}) < len(countries):
        raise ValueError("hirehi.countries must not repeat a country")
    if not rule(settings.get("other")):
        raise ValueError("hirehi.other needs remote and office: true or false")


def call(key, path, payload, patience=LONGEST_WAIT):
    if not KEY.fullmatch(key):
        raise ValueError("ключ API не задан или содержит лишние символы")
    waited = failures = 0
    while True:
        try:
            response = requests.post(API + path, json=payload, headers={"Authorization": f"Bearer {key}"}, timeout=30)
            status = response.status_code
        except requests.RequestException as exc:
            response, status, reason = None, None, type(exc).__name__
        else:
            reason = f"HTTP {status}"
        if status == 200:
            try:
                return response.json()
            except ValueError:
                raise ValueError("HireHi прислал ответ не в формате JSON") from None
        if status == 401:
            raise ValueError("ключ API не подходит или отозван")
        if status == 403:
            raise ValueError("у ключа API нет разрешения «Вакансии» или закончился PRO")
        if status is not None and status != 429 and status < 500:
            raise ValueError(f"HireHi отклонил запрос: {reason}")
        failures += status != 429
        if failures > 3:
            raise ValueError(f"HireHi недоступен: {reason}")
        asked = response.headers.get("Retry-After", "") if response is not None else ""
        wait = max(1, int(asked)) if asked.isdecimal() else 5
        if waited + wait > patience:
            raise ValueError(f"HireHi просит подождать {wait // 60 + 1} мин, возможно, закончился суточный лимит запросов")
        time.sleep(wait)
        waited += wait


def parse_job(job):
    day = re.fullmatch(r"(\d\d)\.(\d\d)\.(\d{4})", job.get("published") or "")
    salary = job.get("salary_display") or job.get("salary") or ""
    return {
        "id": int(job["id"]), "title": job["title"], "url": job["url"], "company": job.get("company") or "",
        "format": job.get("format") or "", "location": job.get("location") or "", "level": job.get("level") or "",
        "salary": "" if "не указана" in salary else salary,
        "published": "-".join(reversed(day.groups())) if day else date.today().isoformat(),
        "remote_countries": job.get("remote_countries") or [],
    }


def listing(key, filters, since):
    """Jobs published on `since` or later, and whatever else shares their pages."""
    jobs, cursor, used = {}, None, set()
    while True:
        data = call(key, "/jobs/search", {"filters": {**filters, "sort": "date"}, "size": PAGE, **({"cursor": cursor} if cursor else {})})
        try:
            page = [parse_job(job) for job in data["jobs"]]
            cursor = data.get("next_cursor")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"неожиданный ответ HireHi: {type(exc).__name__}") from None
        jobs |= {job["id"]: job for job in page}
        # Employers pin old jobs above new ones, so one old date does not end the list, a whole page of them does.
        if not cursor or not page or all(job["published"] < since for job in page):
            return jobs
        if cursor in used:
            raise ValueError("HireHi повторяет одну и ту же страницу поиска")
        used.add(cursor)


def week_counts(key, words):
    """How many jobs HireHi published for each word in the last week: checks the key and the words at once.

    The owner waits for the answer in the browser, so it gives up soon.
    """
    try:
        return [(word, int(call(key, "/jobs/count", {"filters": {"search": word}, "mode": "published", "days": 7}, patience=10)["count"]))
                for word in words]
    except (KeyError, TypeError):
        raise ValueError("неожиданный ответ HireHi") from None


def kind(job):
    return "remote" if job["format"].startswith("удалённо") else "office" if job["format"].startswith(("офис", "гибрид")) else None


def named_countries(job):
    """The countries the job itself names; an office job names only its city."""
    return job["remote_countries"] or ([RUSSIA] if job["format"].startswith("удалённо по РФ") else [])


def hidden_by(job, settings):
    """The rule that hides the job, or None. Whatever is not known for certain is shown."""
    work = kind(job)
    countries = named_countries(job) or job["countries"]
    if not work:
        return None
    if not countries:
        if work == "remote" or not job["location"] or settings["other"]["office"]:
            return None
        return f"{REST}: {KINDS[work]}"
    rules = {row["country"]: row for row in settings["countries"]}
    if any(rules.get(country, settings["other"])[work] for country in countries):
        return None
    reasons = dict.fromkeys(country if country in rules else REST for country in countries)
    return f"{', '.join(reasons)}: {KINDS[work]}"


def place(job):
    work, countries = kind(job), job["remote_countries"]
    if work == "remote" and countries:
        return f"удалённо: {', '.join(countries[:3])}" + (f" и ещё {len(countries) - 3}" if len(countries) > 3 else "")
    if work == "remote" and job["format"] == "удалённо":
        return "удалённо, " + (f"{job['location']}" if job["location"] else "страна не указана")
    if work == "office" and not job["location"]:
        return f"{job['format']}, место не указано"
    return job["format"] or "формат не указан"


COLUMNS = ("id", "title", "url", "company", "format", "location", "level", "salary", "published", "remote_countries")


def history(db, run=None):
    """The last days' jobs, the newest first, with all that `run` found, however old: after a long pause none is lost."""
    since = (date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    fields = (*COLUMNS, "word", "countries", "asked", "first_run")
    jobs = [dict(zip(fields, row)) for row in db.execute(
        f"SELECT {', '.join(fields)} FROM hirehi_jobs WHERE published >= ? OR first_run = ? "
        "ORDER BY published DESC, id DESC", (since, run))]
    for job in jobs:
        for field in ("remote_countries", "countries", "asked"):
            job[field] = json.loads(job[field])
    return jobs


def sync(db, key, settings, run):
    """Read what HireHi published since the last scan and save it. Returns what the digest needs."""
    today = date.today()
    words = list(dict.fromkeys(word.strip().lower() for word in settings["words"]))
    read = dict(db.execute("SELECT word, read_at FROM hirehi_words"))
    known = {row[0] for row in db.execute("SELECT id FROM hirehi_jobs")}
    seen, quiet = set(), set()
    # Known words go first: a job they find is news, while a new word only fills the admin.
    for word in sorted(words, key=lambda word: word not in read):
        since = date.fromisoformat(read[word]) - timedelta(days=OVERLAP_DAYS) if word in read else today - timedelta(days=FIRST_DAYS)
        jobs = listing(key, {"search": word}, since.isoformat())
        seen |= jobs.keys()
        for job in jobs.values():
            if job["id"] in known:
                continue
            known.add(job["id"])
            if word not in read:
                quiet.add(job["id"])
            values = [json.dumps(job[c], ensure_ascii=False) if c == "remote_countries" else job[c] for c in COLUMNS]
            db.execute(f"INSERT INTO hirehi_jobs ({', '.join(COLUMNS)}, word, countries, asked, first_run) "
                       f"VALUES ({', '.join('?' * len(COLUMNS))}, ?, '[]', '[]', ?)", (*values, word, run))
        db.execute("INSERT OR REPLACE INTO hirehi_words VALUES (?, ?)", (word, today.isoformat()))
    find_countries(db, key, settings, run)
    fresh = [job for job in history(db, run) if job["first_run"] == run]
    return {
        "checked": len(seen), "first": not read, "new_words": [word for word in words if read and word not in read],
        "jobs": [{**job, "quiet": job["id"] in quiet, "hidden": hidden_by(job, settings)} for job in fresh],
    }


def find_countries(db, key, settings, run):
    """Ask HireHi which jobs are in the table's countries: its answers name no country, only its filter knows them.

    Each job is asked about once per country, so a scan without new jobs asks nothing.
    """
    open_jobs = [job for job in history(db, run) if kind(job) and not named_countries(job)]
    for row in settings["countries"]:
        country = row["country"]
        if all(row[work] == settings["other"][work] for work in KINDS):
            continue
        pending = [job for job in open_jobs if country not in job["asked"]]
        for word in dict.fromkeys(job["word"] for job in pending):
            mine = [job for job in pending if job["word"] == word]
            values = [value for value, name in COUNTRIES.items() if name == country]
            there = listing(key, {"search": word, "country": values}, min(job["published"] for job in mine))
            for job in mine:
                job["asked"].append(country)
                if job["id"] in there:
                    job["countries"].append(country)
                db.execute("UPDATE hirehi_jobs SET countries = ?, asked = ? WHERE id = ?",
                           (json.dumps(job["countries"], ensure_ascii=False), json.dumps(job["asked"], ensure_ascii=False), job["id"]))


def news(result):
    return [job for job in result["jobs"] if not job["quiet"] and not job["hidden"]]


def digest(result):
    """HireHi's part of the digest as Telegram HTML. It is sent without new jobs too, to show that the check ran."""
    hidden = sum(1 for job in result["jobs"] if job["hidden"])
    if result["first"]:
        return (f"<b>HireHi подключён</b>\nПодходящих вакансий: {len(result['jobs']) - hidden}, скрыто по странам: {hidden}. "
                "Они в вебе, сюда будут приходить только новые.")
    jobs = news(result)
    count = len(jobs)
    ending = ("новая" if count % 10 == 1 and count % 100 != 11 else
              "новые" if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else "новых")
    parts = [f"<b>{'🆕 ' if jobs else ''}HireHi: {count} {ending}</b>"]
    for job in jobs[:DIGEST_JOBS]:
        details = ", ".join(filter(None, (place(job), job["level"], job["salary"])))
        parts.append(f"<b>{html.escape(job['company'] or 'Компания не указана')}</b>\n"
                     f'• <a href="{html.escape(job["url"])}">{html.escape(job["title"])}</a>\n{html.escape(details)}')
    if count > DIGEST_JOBS:
        parts.append(f"И ещё {count - DIGEST_JOBS}, они в вебе.")
    total = f"Проверено вакансий: {result['checked']}, новых скрыто по странам: {hidden}."
    if result["new_words"]:
        added = sum(1 for job in result["jobs"] if job["quiet"] and not job["hidden"])
        total += f"\nПо новым словам ({html.escape(', '.join(result['new_words']))}) в веб добавлено: {added}."
    return "\n\n".join([*parts, total])
