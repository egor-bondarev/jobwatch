"""Web admin for one owner on the home network: settings, the scan schedule and scans on demand.

Settings live in the scan database. Each scan runs `jobwatch scan` as a child process, so Chromium
runs only while a scan does, and a browser crash cannot take the admin down.
"""

import base64
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import yaml

import jobwatch
import jobwatch_hirehi
from jobwatch import event


DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DEFAULT_SCHEDULE = {"times": ["09:00"], "days": list(range(7))}
TIME = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d")
SOURCES = {"ats": "API доски вакансий", "hirehi": "API HireHi", "recipe": "рецепт", "dom": "страница"}
NOTICES = {
    "saved": "Настройки сохранены.",
    "imported": "Настройки из YAML загружены. Проверьте их ниже.",
    "busy": "Обход уже идёт. Новый можно запустить, когда он закончится.",
    "hirehi_started": "Ключ работает. Обход HireHi запущен.",
    "key_deleted": "Ключ удалён.",
}
SCANS = {"sites": "Запустить обход сайтов", "hirehi": "Запустить обход HireHi"}
# A scan keeps the database locked until its digest is delivered.
LOCKED = "Идёт обход. Сохраните настройки, когда он закончится."


def check_schedule(schedule):
    if not isinstance(schedule, dict):
        raise ValueError("Расписание задано неверно.")
    times, days = schedule.get("times"), schedule.get("days")
    if not isinstance(times, list) or not times or not all(isinstance(t, str) and TIME.fullmatch(t) for t in times):
        raise ValueError("Укажите время обхода в формате ЧЧ:ММ, например 09:00.")
    if not isinstance(days, list) or not days or not all(day in range(7) for day in days):
        raise ValueError("Отметьте хотя бы один день недели.")
    return {"times": sorted({f"{int(t[:-3]):02d}:{t[-2:]}" for t in times}), "days": sorted(set(days))}


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc) if text else None


def load_settings(db):
    row = db.execute("SELECT config, saved_at FROM settings").fetchone()
    return (json.loads(row[0]), utc(row[1])) if row else (None, None)


def save_settings(db, config):
    jobwatch.check_config(config)
    config["schedule"] = check_schedule(config["schedule"])
    db.execute(
        "INSERT INTO settings VALUES (1, ?, datetime('now')) "
        "ON CONFLICT(id) DO UPDATE SET config = excluded.config, saved_at = excluded.saved_at",
        (json.dumps(config, ensure_ascii=False),),
    )
    db.commit()


def load_key(db):
    row = db.execute("SELECT value FROM secrets WHERE name = 'hirehi'").fetchone()
    return row[0] if row else ""


def save_key(db, db_path, key):
    """Keep HireHi's API key in the database, which only its owner may then read; an empty key deletes it."""
    db.execute("DELETE FROM secrets WHERE name = 'hirehi'")
    if key:
        for path in (f"{db_path}", f"{db_path}-wal", f"{db_path}-shm"):
            if os.path.exists(path):
                os.chmod(path, 0o600)
        db.execute("INSERT INTO secrets VALUES ('hirehi', ?)", (key,))
    db.commit()


def hirehi_key(db):
    return load_key(db) or os.environ.get("HIREHI_API_KEY", "").strip()


def settings_changes(old, new):
    """What a save changed, for the log. The chat ID is private, so only the fact that it changed is told."""
    was = {company["name"]: company for company in (old or {}).get("companies", [])}
    now = {company["name"]: company for company in new["companies"]}
    words, new_words = (old or {}).get("keywords", []), new["keywords"]
    chat = lambda config: str((config or {}).get("telegram", {}).get("chat_id") or "")
    changes = {
        "companies_added": [f"{name} ({now[name]['url']})" for name in now if name not in was],
        "companies_removed": [name for name in was if name not in now],
        "companies_changed": [f"{name}: {was[name].get(key) or 'пусто'} → {now[name].get(key) or 'пусто'}"
                              for name in now if name in was for key in ("url", "title_selector")
                              if was[name].get(key) != now[name].get(key)],
        "keywords_added": [word for word in new_words if word not in words],
        "keywords_removed": [word for word in words if word not in new_words],
        "schedule": schedule_text(new["schedule"]) if (old or {}).get("schedule") != new["schedule"] else None,
        "chat_id_changed": chat(old) != chat(new) or None,
        "hirehi": hirehi_text(new["hirehi"]) if "hirehi" in new and (old or {}).get("hirehi") != new["hirehi"] else None,
    }
    # shortcut: lists are cut to 50 entries, or one import could exceed Docker's 16 KB line; log one event per company if that hides too much.
    return {key: value[:50] if isinstance(value, list) else value for key, value in changes.items() if value}


def schedule_text(schedule):
    return f"{', '.join(DAY_NAMES[day] for day in schedule['days'])} в {', '.join(schedule['times'])}"


def hirehi_text(settings):
    told = lambda rule: ", ".join(f"{name} {'показывать' if rule[kind] else 'скрывать'}" for kind, name in jobwatch_hirehi.KINDS.items())
    rules = [f"{row['country']}: {told(row)}" for row in settings["countries"][:50]]
    return (f"{'включён' if settings['enabled'] else 'выключен'}; слова: {', '.join(settings['words'][:50])}; "
            + "; ".join([*rules, f"{jobwatch_hirehi.REST}: {told(settings['other'])}"]))


CHANGE_NAMES = {
    "companies_added": "добавлены компании", "companies_removed": "удалены компании", "companies_changed": "изменены компании",
    "keywords_added": "добавлены слова", "keywords_removed": "удалены слова", "schedule": "расписание",
    "chat_id_changed": "изменён ID чата", "hirehi": "HireHi",
}


def log_settings(action, title, old, new):
    changes = settings_changes(old, new)
    told = [CHANGE_NAMES[key] + ("" if value is True else ": " + (", ".join(value) if isinstance(value, list) else value))
            for key, value in changes.items()]
    event(action, f"{title}: {'; '.join(told) or 'без изменений'}", changes=changes or None)


def slots(schedule, now, days):
    """Scheduled moments from `days` days before now to `days` days after, in local time."""
    local = now.astimezone()
    for offset in range(-days, days + 1):
        date = local.date() + timedelta(days=offset)
        if date.weekday() in schedule["days"]:
            for moment in schedule["times"]:
                hour, minute = map(int, moment.split(":"))
                yield datetime(date.year, date.month, date.day, hour, minute).astimezone()


def latest_slot(schedule, now):
    return max((slot for slot in slots(schedule, now, 8) if slot <= now), default=None)


def next_slot(schedule, now):
    return min((slot for slot in slots(schedule, now, 8) if slot > now), default=None)


def when(moment, now=None):
    if moment is None:
        return ""
    moment, today = moment.astimezone(), (now or datetime.now().astimezone()).date()
    day = {0: "сегодня", -1: "вчера", 1: "завтра"}.get((moment.date() - today).days)
    return f"{day or DAY_NAMES[moment.weekday()] + ' ' + moment.strftime('%d.%m')} в {moment:%H:%M}"


class Scanner:
    """Runs one scan at a time as `jobwatch scan` and keeps the tail of its output."""

    def __init__(self, db_path, recipes):
        self.db_path, self.recipes = db_path, recipes
        self.lock = threading.Lock()
        self.process = self.started = self.finished = self.returncode = self.only = None
        self.output = ""
        # shortcut: after a restart a partial scan counts as a full one; store what each run covered if a slot is ever lost to that.
        with closing(jobwatch.open_db(db_path)) as db:
            self.last_attempt = utc(db.execute("SELECT max(coalesce(finished_at, started_at)) FROM runs").fetchone()[0])

    @property
    def running(self):
        return self.process is not None and self.returncode is None

    def start(self, config, trigger="manual", only=None):
        with self.lock:
            if self.running:
                return False
            with closing(jobwatch.open_db(self.db_path)) as db:
                key = hirehi_key(db)
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
                json.dump(config, file)
            self.started, self.only = datetime.now(timezone.utc), only
            if not only:
                self.last_attempt = self.started
            self.finished = self.returncode = None
            self.output = ""
            self.process = subprocess.Popen(
                [sys.executable, "-m", "jobwatch", "scan", "--config", file.name,
                 "--db", str(self.db_path), "--recipes", str(self.recipes), *(["--only", only] if only else [])],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                env={**os.environ, "JOBWATCH_SCAN_ID": f"{self.started:%Y%m%dT%H%M%SZ}", "JOBWATCH_SCAN_TRIGGER": trigger,
                     "HIREHI_API_KEY": key},
            )
            threading.Thread(target=self._follow, args=(self.process, file.name), daemon=True).start()
            return True

    def _follow(self, process, config_path):
        for line in process.stdout:
            self.output = (self.output + self._pass_on(line))[-6000:]
        returncode = process.wait()
        event("scan.exited", f"Процесс обхода завершён с кодом {returncode}", logging.WARNING if returncode else logging.INFO,
              scan={"id": f"{self.started:%Y%m%dT%H%M%SZ}"} if self.started else None, returncode=returncode)
        os.unlink(config_path)
        self.finished = datetime.now(timezone.utc)
        # A slot that passed while a full scan ran is covered by it, so the scan is not repeated right after.
        if not self.only:
            self.last_attempt = self.finished
        self.returncode = returncode


    @staticmethod
    def _pass_on(line):
        """Log one line of the scan's output and return what the page shows of it: as JSON, only the problems."""
        if not jobwatch.json_logs():
            sys.stderr.write(line)
            return line
        try:
            record = json.loads(line)
            level, message = record["log.level"], record["message"]
        except (ValueError, KeyError, TypeError):
            # Printed around the logger, by Chromium or the interpreter: wrapped, so the log stays JSON.
            if line.strip():
                event("scan.output", line.rstrip(), logging.WARNING)
            return line
        sys.stderr.write(line)
        return "" if level == "info" else message + "\n"


def due(config, saved, last_attempt, now):
    """A slot passed since the settings were saved and since the last scan started.

    A slot missed while the admin was down runs once when it starts again, as systemd's Persistent=true did.
    """
    slot = config and latest_slot(config["schedule"], now)
    return bool(slot) and slot > max(filter(None, [saved, last_attempt]))


def run_due_scan(db_path, scanner, skipped=None):
    """Start the scan if a slot is due. Returns the slot last logged as skipped, so each is logged once."""
    with closing(jobwatch.open_db(db_path)) as db:
        config, saved = load_settings(db)
    now = datetime.now(timezone.utc)
    if not due(config, saved, scanner.last_attempt, now):
        return skipped
    # Without a token or chat the digest cannot go out; the page says what is missing.
    missing = missing_delivery(config)
    if not missing and scanner.start(config, "schedule"):
        return skipped
    slot = latest_slot(config["schedule"], now)
    if slot != skipped:
        reason = "; ".join(missing) or "уже идёт другой обход"
        event("schedule.skipped", f"Обход по расписанию на {when(slot)} не запущен: {reason}",
              logging.WARNING if missing else logging.INFO, slot=slot.isoformat(), reason=reason)
    return slot


def schedule_loop(db_path, scanner, interval=30):
    skipped = None
    while True:
        try:
            skipped = run_due_scan(db_path, scanner, skipped)
        except (OSError, ValueError, sqlite3.Error) as exc:
            event("schedule.failed", f"Проверка расписания не удалась: {exc}", logging.ERROR)
        time.sleep(interval)


def parse_form(form, current):
    """Turn the settings form into a configuration, or problems in the owner's words.

    Each problem is (field id, message); company fields are numbered as the form shows them again.
    Every table row sends name, url and selector, so the three lists line up; a deleted row sends nothing.
    """
    problems, companies, names = [], [], set()
    keywords = [word.strip() for word in form.get("keyword", []) if word.strip()]
    if not keywords:
        problems.append(("keyword_0", "Добавьте хотя бы одно ключевое слово."))
    for name, url, selector in zip(*(form.get(field, []) for field in ("name", "url", "selector"))):
        name, url, selector = name.strip(), url.strip(), selector.strip()
        if not (name or url or selector):
            continue
        row = len(companies)
        if not name:
            problems.append((f"name_{row}", f"Компания с адресом {url or 'без адреса'}: укажите название."))
        elif not jobwatch.web_url(url):
            problems.append((f"url_{row}", f"{name}: адрес должен начинаться с http:// или https://."))
        elif name.lower() in names:
            problems.append((f"name_{row}", f"{name}: такое название уже есть, названия не должны повторяться."))
        names.add(name.lower())
        companies.append({"name": name, "url": url, **({"title_selector": selector} if selector else {})})
    if not companies:
        problems.append(("name_0", "Добавьте хотя бы одну компанию."))
    schedule = {"times": re.split(r"[\s,;]+", form.get("times", [""])[0].strip()),
                "days": [int(day) for day in form.get("day", []) if day.isdigit()]}
    try:
        schedule = check_schedule(schedule)
    except ValueError as exc:
        problems.append(("day_0" if "день" in str(exc) else "times", str(exc)))
    config = {
        "companies": companies, "keywords": keywords, "schedule": schedule,
        "telegram": {**current.get("telegram", {}), "chat_id": form.get("chat_id", [""])[0].strip()},
        **({"hirehi": current["hirehi"]} if "hirehi" in current else {}),
    }
    return config, problems


def parse_hirehi(form):
    """Turn the HireHi form into its settings, or problems as in parse_form. Its lists line up by row in the same way."""
    problems, countries = [], []
    words = list(dict.fromkeys(word.strip().lower() for word in form.get("word", []) if word.strip()))
    if not jobwatch_hirehi.is_words(words):
        problems.append(("word_0", "Слово для поиска не может быть длиннее 120 символов." if words else "Добавьте хотя бы одно слово для поиска."))
    for country, remote, office in zip(*(form.get(field, []) for field in ("country", "remote", "office"))):
        if not country:
            continue
        row = len(countries)
        if country not in jobwatch_hirehi.names():
            problems.append((f"country_{row}", f"{country}: такой страны нет в списке HireHi."))
        elif country in {other["country"] for other in countries}:
            problems.append((f"country_{row}", f"{country}: страна уже есть в таблице, оставьте одну строку."))
        countries.append({"country": country, "remote": remote == "show", "office": office == "show"})
    other = {kind: form.get(f"other_{kind}", [""])[0] == "show" for kind in jobwatch_hirehi.KINDS}
    key = form.get("key", [""])[0].strip()
    if key and not jobwatch_hirehi.KEY.fullmatch(key):
        problems.append(("key", "Ключ неполный или содержит лишние символы. Скопируйте его из профиля HireHi ещё раз."))
    return {"enabled": "enabled" in form, "words": words, "countries": countries, "other": other}, key, problems


def import_yaml(text, current):
    loaded = jobwatch.check_config(yaml.safe_load(text))
    telegram = loaded.get("telegram", {})
    companies = [{key: company[key] for key in ("name", "url", "title_selector") if key in company}
                 for company in loaded["companies"]]
    # The token stays in the environment: the admin never stores or shows it.
    return {
        "companies": companies, "keywords": loaded["keywords"],
        "telegram": {"chat_id": str(telegram.get("chat_id") or current.get("telegram", {}).get("chat_id", ""))},
        "schedule": current.get("schedule", DEFAULT_SCHEDULE),
        **({"hirehi": loaded.get("hirehi") or current["hirehi"]} if "hirehi" in loaded or "hirehi" in current else {}),
    }, bool(telegram.get("bot_token"))


e = html.escape


STYLE = """
:root { color-scheme: light; --mist:#EDF0F7; --paper:#FFFFFF; --ink:#1E2433; --slate:#596079; --frame:#8A91A8;
  --hairline:#DADFEA; --blue:#1F5BD8; --blue-hover:#1848AE; --tint:#E3EBFC;
  --error:#B3261E; --error-tint:#FDECEA; --ok:#1F7A47; --ok-tint:#E8F4EC; }
html { scroll-padding: 2.5rem 0 6rem; }
* { box-sizing: border-box; }
body { margin: 0; min-width: 60rem; background: var(--mist); color: var(--ink);
  font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
p { margin: 0 0 .75rem; }
.hint { color: var(--slate); }
time, .num { font-variant-numeric: tabular-nums; }
a { color: var(--blue); text-underline-offset: 2px; }
a:hover { color: var(--blue-hover); text-decoration-thickness: 2px; }
a, button, summary, label, select, input[type=checkbox] { cursor: pointer; }
button:disabled { cursor: not-allowed; }
:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
svg { flex: none; }

.shell { display: grid; grid-template-columns: 15rem minmax(0, 1fr); min-height: 100vh; }
.side { padding: 1.75rem 1rem; display: flex; flex-direction: column; gap: 1.5rem; }
.brand { font-size: 1.375rem; font-weight: 700; margin: 0 .75rem; }
.side ul { list-style: none; margin: 0; padding: 0; display: grid; gap: .25rem; }
.side a { display: flex; align-items: center; gap: .75rem; padding: .625rem .75rem; border-radius: 8px;
  color: var(--ink); text-decoration: none; font-size: 1rem; }
.side a:hover { background: var(--paper); color: var(--ink); }
.side a[aria-current=page] { background: var(--tint); color: var(--blue); font-weight: 600; }
.side-note { margin: auto .75rem 0; color: var(--slate); font-size: .875rem; }
.panel { background: var(--paper); border-radius: 12px; margin: 1rem 1rem 1rem 0; padding: 2rem 2.5rem;
  max-width: 68rem; }

.head { display: flex; align-items: center; justify-content: space-between; gap: 1rem; margin-bottom: 1.25rem; }
h1 { font-size: 1.75rem; line-height: 1.2; margin: 0; }
h2 { font-size: 1.125rem; font-weight: 650; margin: 0 0 .25rem; }
section.block { padding: 1.75rem 0; border-top: 1px solid var(--hairline); }
section.block > .hint { margin-bottom: 1rem; }
.title-row { display: flex; align-items: baseline; gap: .5rem; }
.count { color: var(--slate); font-weight: 400; }

button { font: inherit; display: inline-flex; align-items: center; gap: .5rem; min-height: 40px;
  padding: .5rem 1rem; border-radius: 8px; border: 1px solid var(--frame); background: var(--paper); color: var(--ink); }
button:hover { border-color: var(--ink); background: var(--mist); }
button:active { transform: translateY(1px); }
button.primary { background: var(--blue); border-color: var(--blue); color: #FFFFFF; font-weight: 600; }
button.primary:hover { background: var(--blue-hover); border-color: var(--blue-hover); }
button.add { border-color: transparent; background: none; color: var(--blue); padding-left: .5rem; }
button.add:hover { background: var(--tint); }
button.icon { min-height: 36px; width: 36px; padding: 0; justify-content: center; border-color: transparent;
  background: none; color: var(--slate); }
button.icon:hover { background: var(--error-tint); color: var(--error); border-color: transparent; }
button:disabled, button:disabled:hover { background: var(--mist); color: var(--slate); border-color: var(--hairline);
  transform: none; }

.banner { display: flex; gap: .75rem; padding: 1rem 1.25rem; border-radius: 8px; background: var(--tint);
  margin-bottom: 1.5rem; }
.banner svg { color: var(--blue); margin-top: .125rem; }
.banner p { margin: 0; }
.banner .next { font-size: 1.0625rem; font-weight: 600; }
.notice { padding: .75rem 1rem; border-radius: 8px; background: var(--ok-tint); color: var(--ok); margin-bottom: 1rem; }
.problems { padding: .75rem 1rem; border-radius: 8px; background: var(--error-tint); color: var(--error); margin-bottom: 1.5rem; }
.problems ul { margin: .25rem 0 0; padding-left: 1.25rem; }
.problems a, .warning { color: var(--error); }
.warning { font-weight: 600; }
.field-error { color: var(--error); font-size: .875rem; margin: .25rem 0 0; }
[aria-invalid=true] { border-color: var(--error) !important; box-shadow: inset 0 0 0 1px var(--error); }

input[type=text], input[type=url], input[type=password], select, textarea { font: inherit; width: 100%; min-height: 40px; padding: .4375rem .75rem;
  border: 1px solid var(--frame); border-radius: 8px; background: var(--paper); color: var(--ink); }
select { appearance: none; padding-right: 2.25rem;
  background: var(--paper) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='%23596079' stroke-width='2'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E") no-repeat right .75rem center; }
/* The system menu on macOS covers the field; this one opens under it. Browsers without base-select keep the system menu. */
@supports (appearance: base-select) {
  select, ::picker(select) { appearance: base-select; }
  select { align-items: center; }
  select::picker-icon { display: none; }
  /* Under the field, as tall as the room there; above it only when not even min-height fits. */
  ::picker(select) { position-try-order: normal; margin: .25rem 0; padding: .25rem; box-sizing: border-box;
    min-height: 5.25rem; max-height: min(20rem, 100% - .5rem); border: 1px solid var(--frame); border-radius: 8px;
    background: var(--paper); color: var(--ink); }
  select[name=country]::picker(select) { min-height: 10rem; }
  option { min-height: 36px; padding: .25rem .75rem .25rem .5rem; border-radius: 6px; }
  option:hover, option:focus-visible { background: var(--tint); }
  option::checkmark { color: var(--blue); }
}
input::placeholder, textarea::placeholder { color: var(--slate); }
input:hover, select:hover, textarea:hover { border-color: var(--ink); }
label.field { display: grid; gap: .375rem; max-width: 22rem; color: var(--slate); }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
legend { color: var(--slate); padding: 0; margin-bottom: .375rem; }

.keywords { display: flex; flex-wrap: wrap; gap: .5rem; align-items: flex-start; }
.keyword { display: flex; align-items: center; width: 13rem; position: relative; }
.keyword input { padding-right: 2.5rem; }
.keyword button.icon { position: absolute; right: 2px; }

table { width: 100%; border-collapse: collapse; }
th { text-align: left; font-weight: 500; font-size: .875rem; color: var(--slate); padding: .5rem .5rem .625rem;
  border-bottom: 1px solid var(--hairline); }
td { padding: .5rem; border-bottom: 1px solid var(--hairline); vertical-align: top; }
th:first-child, td:first-child { padding-left: 0; }
th:last-child, td:last-child { padding-right: 0; text-align: right; }
col.name { width: 14rem; } col.selector { width: 13rem; } col.found { width: 13rem; } col.del { width: 3.25rem; }
thead th { position: sticky; top: 0; z-index: 1; background: var(--paper); }

.table-tools { display: flex; align-items: center; gap: .75rem; margin-bottom: .75rem; }
.table-tools label { color: var(--slate); }
.table-tools input[type=search] { font: inherit; width: 18rem; min-height: 40px; padding: .4375rem .75rem;
  border: 1px solid var(--frame); border-radius: 8px; background: var(--paper); color: var(--ink); }
.table-tools input[type=search]:hover { border-color: var(--ink); }
.table-tools .add { margin-left: auto; }
/* Company cells read as table text and turn into a field under the pointer or the keyboard. */
.companies td { padding-top: .25rem; padding-bottom: .25rem; }
.companies tbody tr:hover td { background: var(--mist); }
.companies input { border-color: transparent; background: transparent; }
.companies input:hover { border-color: var(--frame); background: var(--paper); }
.companies input:focus { border-color: var(--frame); background: var(--paper); }
/* An empty selector is the usual case; its hint shows only on the cell being edited, not on every row. */
.companies input[name=selector]:not(:hover):not(:focus)::placeholder { color: transparent; }
button.sort { min-height: 32px; padding: 0 .25rem 0 0; border: 0; background: none; color: inherit; font-weight: inherit; gap: .25rem; }
button.sort:hover { background: none; color: var(--ink); }
th[aria-sort=ascending] .down, th[aria-sort=descending] .up { display: none; }
.run + .run { margin-top: 2.5rem; }
.none { padding: 1rem 0 0; color: var(--slate); }
.tabs { border-bottom: 1px solid var(--hairline); margin-bottom: 1.25rem; }
.tabs ul { list-style: none; margin: 0; padding: 0; display: flex; gap: 1.5rem; }
.tabs a { display: block; padding: .625rem 0; border-bottom: 2px solid transparent; margin-bottom: -1px;
  color: var(--slate); text-decoration: none; }
.tabs a:hover { color: var(--ink); border-color: var(--frame); }
.tabs a[aria-current=page] { color: var(--ink); font-weight: 600; border-color: var(--blue); }
.results td { padding-top: .75rem; padding-bottom: .75rem; }
.results th:last-child, .results td:last-child { text-align: left; }
td.error { color: var(--error); }
col.place { width: 15rem; } col.reason { width: 13rem; } col.day { width: 7.5rem; }
.rules { max-width: 43rem; }
.rules td { vertical-align: middle; }
.rules td:nth-child(4) { text-align: right; }
.rules th:nth-child(4) { text-align: right; }
col.rule { width: 10rem; } col.hidden { width: 5rem; }
label.check { display: inline-flex; align-items: center; gap: .5rem; min-height: 40px; }
label.check.first { margin-bottom: 1.25rem; }
.key { display: flex; align-items: flex-end; gap: .5rem; }
.key .field { flex: 0 1 22rem; }
.actions { display: flex; gap: .5rem; }
.notice.bad { background: var(--error-tint); color: var(--error); }
label.check input { width: 1.125rem; height: 1.125rem; margin: 0; accent-color: var(--blue); }

.days { display: flex; gap: .5rem; }
.day { position: relative; }
.day input { position: absolute; opacity: 0; width: 100%; height: 100%; margin: 0; }
.day span { display: grid; place-items: center; width: 3rem; height: 2.5rem; border: 1px solid var(--frame);
  border-radius: 8px; font-weight: 600; }
.day input:hover + span { border-color: var(--ink); }
.day input:checked + span { background: var(--blue); border-color: var(--blue); color: #FFFFFF; }
.day input:checked:hover + span { background: var(--blue-hover); border-color: var(--blue-hover); }
.day input:focus-visible + span { outline: 2px solid var(--blue); outline-offset: 2px; }
.day input[aria-invalid=true] + span { border-color: var(--error); }
.schedule { display: flex; gap: 2.5rem; align-items: flex-start; }

.savebar { position: sticky; bottom: 0; z-index: 2; background: var(--paper); border-top: 1px solid var(--hairline);
  padding: 1rem 0; display: flex; align-items: center; gap: 1rem; }
.unsaved { color: var(--slate); }
details { padding: 1.25rem 0 0; border-top: 1px solid var(--hairline); }
summary { font-weight: 650; padding: .375rem 0; }
summary:hover { color: var(--blue); }
details form { margin-top: .75rem; max-width: 44rem; }
details textarea { min-height: 10rem; margin: .375rem 0 .75rem; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: var(--mist); border-radius: 8px;
  padding: .75rem; font-size: .8125rem; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
"""

# Adding a row clones its <template>; deleting removes it. Nothing is stored until the form is saved.
LIST_SCRIPT = """
const form = document.querySelector('form.settings');
const unsaved = document.querySelector('.unsaved');
const changed = () => { unsaved.hidden = false; };
form.addEventListener('input', (event) => { if (event.target.type !== 'search') changed(); });
form.addEventListener('click', (event) => {
  const add = event.target.closest('[data-add]');
  const remove = event.target.closest('[data-remove]');
  if (add) {
    const item = document.getElementById(add.dataset.add + '-new').content.firstElementChild.cloneNode(true);
    const list = document.getElementById(add.dataset.add);
    if (add.dataset.at === 'start') list.prepend(item); else list.append(item);
    item.querySelector('input, select').focus();
  } else if (remove) {
    const list = remove.closest('[data-list]');
    remove.closest('[data-item]').remove();
    document.querySelector(`[data-add="${list.id}"]`).focus();
  } else {
    return;
  }
  changed();
  form.dispatchEvent(new Event('rows'));
});
// In a styled select Enter would send the form; it opens the list instead, as Space does.
form.addEventListener('keydown', (event) => {
  if (event.key !== 'Enter' || event.target.tagName !== 'SELECT') return;
  event.preventDefault();
  event.target.showPicker();
});
// The other forms leave the page, and with it what is not saved yet.
for (const other of document.querySelectorAll('form:not(.settings)')) {
  other.addEventListener('submit', (event) => {
    const question = [other.dataset.confirm, unsaved.hidden ? '' : 'Несохранённые изменения на странице пропадут.'].filter(Boolean).join(' ');
    if (question && !confirm(question + ' Продолжить?')) event.preventDefault();
  });
}
"""
SORT_SCRIPT = """
const table = document.querySelector('table.results');
const headers = table ? [...table.querySelectorAll('th[aria-sort]')] : [];
const body = table && table.tBodies[0];
const rows = body ? [...body.rows] : [];
const collator = new Intl.Collator('ru', {sensitivity: 'base', numeric: true});
for (const header of headers) {
  header.querySelector('button').addEventListener('click', () => {
    const was = header.getAttribute('aria-sort');
    const direction = was === 'none' ? header.dataset.first : was === 'ascending' ? 'descending' : 'ascending';
    for (const other of headers) other.setAttribute('aria-sort', other === header ? direction : 'none');
    const sign = direction === 'ascending' ? 1 : -1;
    const value = (row) => {
      const cell = row.cells[header.cellIndex];
      return (cell.querySelector('time')?.dateTime ?? cell.textContent).trim();
    };
    // From the page's own order each time, so jobs of one company stay the newest first.
    body.append(...[...rows].sort((a, b) => {
      const [x, y] = [value(a), value(b)];
      return !x || !y ? Number(!x) - Number(!y) : sign * collator.compare(x, y);
    }));
  });
}
"""
SCRIPT = LIST_SCRIPT + """
const recount = () => {
  const count = document.querySelector('#companies-count');
  if (count) count.textContent = document.querySelectorAll('#companies tr').length;
};
const search = document.getElementById('company-search');
const companies = () => [...document.querySelectorAll('#companies tr')];
const nameOf = (row) => row.querySelector('input[name=name]').value.trim();
// A row without a name is a new one, so the search never hides it.
const filter = () => {
  const query = search.value.trim().toLocaleLowerCase('ru');
  let shown = 0;
  for (const row of companies()) {
    row.hidden = Boolean(query) && Boolean(nameOf(row)) && !nameOf(row).toLocaleLowerCase('ru').includes(query);
    if (!row.hidden) shown++;
  }
  document.getElementById('companies-shown').textContent = query ? `Показано ${shown} из ${companies().length}` : '';
  const none = document.getElementById('companies-none');
  none.hidden = !query || shown > 0;
  none.querySelector('q').textContent = search.value.trim();
};
const header = document.querySelector('th[aria-sort]');
const collator = new Intl.Collator('ru', {sensitivity: 'base', numeric: true});
// Sorting moves rows only; the saved order follows the table as it is when saved.
const sort = (direction) => {
  header.setAttribute('aria-sort', direction);
  const sign = direction === 'ascending' ? 1 : -1;
  const body = document.getElementById('companies');
  companies().sort((a, b) => {
    const [x, y] = [nameOf(a), nameOf(b)];
    return !x || !y ? Number(!x) - Number(!y) : sign * collator.compare(x, y);
  }).forEach((row) => body.append(row));
};
header.querySelector('button').addEventListener('click', () =>
  sort(header.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending'));
sort('ascending');
search.addEventListener('input', filter);
search.addEventListener('keydown', (event) => {
  if (event.key === 'Enter') event.preventDefault();
  if (event.key === 'Escape' && search.value) { search.value = ''; filter(); }
});
document.getElementById('companies-none').querySelector('button').addEventListener('click', () => {
  search.value = '';
  filter();
  search.focus();
});
form.addEventListener('rows', () => {
  recount();
  filter();
});
"""

ICONS = {
    "sites": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></svg>',
    "log": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><rect x="3.5" y="4" width="17" height="16" rx="2"/><path d="M3.5 9.5h17M3.5 14.5h17M9 9.5V20"/></svg>',
    "hirehi": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><rect x="3.5" y="7.5" width="17" height="12" rx="2"/><path d="M9 7.5V5h6v2.5M3.5 12.5h17"/></svg>',
    "info": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>',
    "plus": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>',
    "delete": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>',
    "sort": '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path class="up" d="M7 10l5-5 5 5"/><path class="down" d="M7 14l5 5 5-5"/></svg>',
    "close": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>',
}


def invalid(field, errors):
    """Attributes that mark a field with a problem and tie the message to it."""
    return f' id="{field}"' + (f' aria-invalid="true" aria-describedby="{field}-error"' if field in errors else "")


def field_error(field, errors):
    return f'<p class="field-error" id="{field}-error">{e(errors[field])}</p>' if field in errors else ""


def keyword_item(word="", index=None, errors={}, name="keyword"):
    field = "" if index is None else invalid(f"{name}_{index}", errors)
    label = f"Удалить слово {word}" if word else "Удалить слово"
    return (f'<div class="keyword" data-item><input type="text" name="{name}"{field} value="{e(word)}" '
            f'aria-label="Ключевое слово" placeholder="Например, QA">'
            f'<button type="button" class="icon" data-remove aria-label="{e(label)}">{ICONS["close"]}</button></div>')


def company_row(company={}, index=None, errors={}):
    name, url = (f"name_{index}", f"url_{index}") if index is not None else ("", "")
    label = f"Удалить компанию {company['name']}" if company.get("name") else "Удалить строку"
    return f"""<tr data-item>
  <td><input type="text" name="name"{invalid(name, errors) if name else ""} value="{e(company.get('name', ''))}" aria-label="Название" placeholder="Название">{field_error(name, errors)}</td>
  <td><input type="url" name="url"{invalid(url, errors) if url else ""} value="{e(company.get('url', ''))}" aria-label="Адрес страницы вакансий" placeholder="https://">{field_error(url, errors)}</td>
  <td><input type="text" name="selector" value="{e(company.get('title_selector', ''))}" aria-label="CSS-селектор" placeholder="необязательно"></td>
  <td><button type="button" class="icon" data-remove aria-label="{e(label)}">{ICONS["delete"]}</button></td>
</tr>"""


def last_run(db, connector):
    """The last scan that covered the company sites, or HireHi: a scan may cover only one of them."""
    return db.execute("SELECT id, started_at FROM runs WHERE id = "
                      f"(SELECT max(run_id) FROM checks WHERE company {'=' if connector == 'hirehi' else '!='} 'HireHi')").fetchone()


def job_link(url, title):
    return f'<a href="{e(url)}" target="_blank" rel="noopener noreferrer">{e(title)}</a>' if jobwatch.web_url(url) else e(title)


def document(title, current, body, script=""):
    active = ' aria-current="page"'
    nav = "".join(
        f'<li><a href="{href}"{active if href == current else ""}>{ICONS[icon]}{text}</a></li>'
        for href, icon, text in (("/", "sites", "Сайты компаний"), ("/hirehi", "hirehi", "HireHi"), ("/log", "log", "Системный лог")))
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<title>{e(title)}</title><style>{STYLE}</style></head>
<body><div class="shell">
<nav class="side" aria-label="Разделы"><p class="brand">Jobwatch</p><ul>{nav}</ul>
<p class="side-note">Новые вакансии и ошибки приходят в Telegram.</p></nav>
<main class="panel">{body}</main>
</div>{f"<script>{script}</script>" if script else ""}</body></html>"""


def tabbed(section, heading, tabs, current, title, body, script="", actions=""):
    links = "".join(f'<li><a href="{href}"{" aria-current=page" if href == current else ""}>{text}</a></li>' for href, text in tabs)
    return document(f"Jobwatch: {title}", section, f'<div class="head"><h1>{heading}</h1>{actions}</div>'
                    f'<nav class="tabs" aria-label="{heading}"><ul>{links}</ul></nav>{body}', script)


def sites_document(current, title, body, script="", actions=""):
    return tabbed("/", "Сайты компаний", (("/", "Подходящие"), ("/settings", "Настройки")),
                  current, f"Сайты компаний, {title}", body, script, actions)


def hirehi_document(current, title, body, script="", actions=""):
    return tabbed("/hirehi", "HireHi", (("/hirehi", "Подходящие"), ("/hirehi/hidden", "Скрытые"), ("/hirehi/settings", "Настройки")),
                  current, f"HireHi, {title}", body, script, actions)


def log_page(db):
    """The last scan, company by company; failures and unconfirmed lists first, since those need attention.

    When the last scan covered only one connector, the last scan of the other follows.
    """
    runs = sorted({run for run in (last_run(db, "sites"), last_run(db, "hirehi")) if run}, reverse=True)
    body = "" if runs else '<p>Обходов ещё не было. Запустите обход в <a href="/settings">настройках</a> или дождитесь расписания.</p>'
    for run_id, started in runs:
        checks = db.execute(
            "SELECT company, source, found, verified, error FROM checks WHERE run_id = ? "
            "ORDER BY error IS NULL, verified, company COLLATE NOCASE", (run_id,)).fetchall()
        failed = sum(1 for check in checks if check[4])
        unconfirmed = sum(1 for check in checks if not check[4] and not check[3])
        rows = "".join(
            f'<tr><td>{e(name)}</td>'
            + (f'<td class="error" colspan="2">Ошибка: {e(error)}</td>' if error else
               f'<td>{e(SOURCES.get(source, source or ""))}</td>'
               f'<td class="num">{found}{"" if verified else ", не подтверждено"}</td>')
            + "</tr>"
            for name, source, found, verified, error in checks
        )
        body += (f'<section class="run"><h2>Обход {e(when(utc(started)))}</h2>'
                 f'<p class="hint">Проверено источников: <span class="num">{len(checks)}</span>, '
                 f'ошибок <span class="num">{failed}</span>, не подтверждено <span class="num">{unconfirmed}</span>. '
                 'Сначала идут ошибки, потом списки, которые не удалось подтвердить.</p>'
                 '<table class="results"><thead><tr><th>Источник</th><th>Как прочитан</th><th>Позиций</th></tr></thead>'
                 f"<tbody>{rows}</tbody></table></section>")
    return document("Jobwatch: системный лог", "/log", f'<div class="head"><h1>Системный лог</h1></div>{body}')


def jobs_page(db):
    """Every matching job that is open now, the newest first.

    A company whose last check failed keeps the jobs of its last good check, dated, so a network failure hides nothing.
    """
    run = last_run(db, "sites")
    jobs = [] if run is None else db.execute(
        "SELECT j.company, j.title, j.url, j.first_run, first.started_at, j.last_run, last.started_at FROM jobs j "
        "JOIN (SELECT company, max(run_id) AS run_id FROM checks WHERE error IS NULL GROUP BY company) good "
        "ON good.company = j.company AND good.run_id = j.last_run "
        "JOIN runs first ON first.id = j.first_run JOIN runs last ON last.id = j.last_run "
        "WHERE j.company IN (SELECT company FROM checks WHERE run_id = ?) "
        "ORDER BY j.first_run DESC, j.company COLLATE NOCASE, j.title COLLATE NOCASE", (run[0],)).fetchall()
    if run is None:
        body = '<p>Обходов сайтов ещё не было. Запустите обход в <a href="/settings">настройках</a> или дождитесь расписания.</p>'
    elif not jobs:
        body = ('<p>Подходящих вакансий сейчас нет. Проверьте <a href="/log">системный лог</a> '
                'или добавьте ключевые слова в <a href="/settings">настройках</a>.</p>')
    else:
        rows = "".join(
            f"<tr><td>{job_link(url, title)}</td><td>{e(company)}"
            + (f'<div class="hint">Последняя проверка не удалась, данные: {e(when(utc(seen)))}</div>' if last != run[0] else "")
            + f'</td><td><time>{e(when(utc(found)))}</time>{", <strong>новая</strong>" if first == run[0] else ""}</td></tr>'
            for company, title, url, first, found, last, seen in jobs
        )
        new = sum(1 for job in jobs if job[3] == run[0])
        body = (f'<p class="hint">Обход {e(when(utc(run[1])))}: вакансий <span class="num">{len(jobs)}</span>, '
                f'новых <span class="num">{new}</span>. Сначала идут найденные недавно.</p>'
                '<table class="results"><colgroup><col><col class="name"><col class="found"></colgroup>'
                "<thead><tr><th>Вакансия</th><th>Компания</th><th>Впервые найдена</th></tr></thead>"
                f"<tbody>{rows}</tbody></table>")
    return sites_document("/", "подходящие", body)


def hirehi_jobs_page(db, hidden):
    """HireHi's jobs of the last days that the country table shows, or those it hides, with the rule that did it."""
    config, _ = load_settings(db)
    settings = (config or {}).get("hirehi", jobwatch_hirehi.DEFAULTS)
    current, title = ("/hirehi/hidden", "скрытые") if hidden else ("/hirehi", "подходящие")
    found = [(job, jobwatch_hirehi.hidden_by(job, settings)) for job in jobwatch_hirehi.history(db)]
    jobs = [(job, reason) for job, reason in found if bool(reason) == hidden]
    off = "" if settings["enabled"] else '<p class="warning">HireHi выключен в расписании и полном обходе. <a href="/hirehi/settings">Включить в настройках</a></p>'
    if not found:
        body = '<p>Вакансий HireHi пока нет. Они появятся после первого обхода HireHi, запустить его можно в <a href="/hirehi/settings">настройках</a>.</p>'
    elif not jobs:
        body = ('<p>Скрытых вакансий нет: таблица стран пропустила все.</p>' if hidden else
                '<p>Подходящих вакансий нет: все найденные скрыла таблица стран. Посмотрите <a href="/hirehi/hidden">скрытые</a> '
                'или измените правила в <a href="/hirehi/settings">настройках</a>.</p>')
    else:
        last = (last_run(db, "hirehi") or [None])[0]
        rows = "".join(
            "<tr><td>" + job_link(job["url"], job["title"])
            + (", <strong>новая</strong>" if job["first_run"] == last else "")
            + "".join(f'<div class="hint">{e(text)}</div>' for text in [", ".join(filter(None, (job["level"], job["salary"])))] if text)
            + f'</td><td>{e(job["company"])}</td><td>{e(jobwatch_hirehi.place(job))}</td>'
            + (f"<td>{e(reason)}</td>" if hidden else "")
            + f'<td><time datetime="{job["published"]}">{datetime.fromisoformat(job["published"]):%d.%m.%Y}</time></td></tr>'
            for job, reason in jobs)
        counted = (f'Скрыто: <span class="num">{len(jobs)}</span>. Правила меняются в <a href="/hirehi/settings">настройках</a>.' if hidden else
                   f'Подходящих: <span class="num">{len(jobs)}</span>. Среди них могут быть уже закрытые.')
        body = (f'<p class="hint">Опубликованы за последние {jobwatch_hirehi.HISTORY_DAYS} дней. {counted}</p>'
                f'<table class="results"><colgroup><col><col class="name"><col class="place">{"<col class=reason>" if hidden else ""}<col class="day"></colgroup>'
                f'<thead><tr><th>Вакансия</th>{sort_header("Компания", "none", "ascending")}<th>Формат и место</th>{"<th>Почему скрыта</th>" if hidden else ""}{sort_header("Дата", "descending", "descending")}</tr></thead>'
                f"<tbody>{rows}</tbody></table>")
    return hirehi_document(current, title, off + body, SORT_SCRIPT)


def sort_header(text, now, first):
    return f'<th aria-sort="{now}" data-first="{first}"><button type="button" class="sort">{text}{ICONS["sort"]}</button></th>'


def rule_select(name, label, show, field=""):
    options = "".join(f'<option value="{value}"{" selected" if chosen else ""}>{text}</option>'
                      for value, text, chosen in (("show", "показывать", show), ("hide", "скрывать", not show)))
    return f'<select name="{name}"{field} aria-label="{e(label)}">{options}</select>'


def country_row(row=None, index=None, errors={}, hidden=0):
    country = row["country"] if row else ""
    field = "" if index is None else invalid(f"country_{index}", errors)
    options = "".join(f'<option{" selected" if name == country else ""}>{e(name)}</option>' for name in jobwatch_hirehi.names())
    row = row or {"remote": False, "office": False}
    return f"""<tr data-item>
  <td><select name="country"{field} aria-label="Страна"><option value="">Выберите страну</option>{options}</select>{field_error(f"country_{index}", errors)}</td>
  <td>{rule_select("remote", f"Удалённо, {country or 'новая страна'}", row["remote"])}</td>
  <td>{rule_select("office", f"Офис и гибрид, {country or 'новая страна'}", row["office"])}</td>
  <td class="num">{hidden or ""}</td>
  <td><button type="button" class="icon" data-remove aria-label="{e(f'Удалить страну {country}' if country else 'Удалить строку')}">{ICONS["delete"]}</button></td>
</tr>"""


def hirehi_settings_page(db, scanner, notice=None, problems=(), draft=None, failure=None):
    config, _ = load_settings(db)
    settings = draft or (config or {}).get("hirehi", jobwatch_hirehi.DEFAULTS)
    errors = {field: message for field, message in problems if field}
    reasons = [jobwatch_hirehi.hidden_by(job, settings) or "" for job in jobwatch_hirehi.history(db)]
    hidden = lambda name: sum(name in reason.partition(":")[0].split(", ") for reason in reasons)
    words = "".join(keyword_item(word, index, errors, "word") for index, word in enumerate(settings["words"] or [""]))
    countries = "".join(country_row(row, index, errors, hidden(row["country"])) for index, row in enumerate(settings["countries"]))
    saved, inherited = bool(load_key(db)), bool(os.environ.get("HIREHI_API_KEY", "").strip())
    state = ("Ключ сохранён. Чтобы заменить его, вставьте новый и сохраните настройки." if saved else
             "Сейчас берём ключ из переменной окружения HIREHI_API_KEY. Ключ, сохранённый здесь, её заменит." if inherited else
             "Ключ не задан, без него поиск не работает.")
    notice_html = (f'<p class="notice bad" role="alert">{e(failure)}</p>' if failure else
                   f'<p class="notice" role="status">{e(notice)}</p>' if notice else "")
    problems_html = ("" if not problems else '<div class="problems" role="alert"><strong>Настройки не сохранены.</strong><ul>'
                     + "".join(f'<li><a href="#{field}">{e(message)}</a></li>' if field else f"<li>{e(message)}</li>"
                               for field, message in problems) + "</ul></div>")
    missing = [*(["сначала сохраните настройки HireHi"] if config and "hirehi" not in config else []),
               *([] if saved or inherited else ["не задан ключ API"])]
    status, actions = scan_state(db, scanner, config, "hirehi", missing)
    return hirehi_document("/hirehi/settings", "настройки", f"""{notice_html}
{status}
<form class="settings" method="post" action="/hirehi/settings">
{problems_html}
<label class="check first"><input type="checkbox" name="enabled"{" checked" if settings["enabled"] else ""}>Искать вакансии на HireHi по расписанию и при полном обходе</label>

<section class="block">
  <h2>Ключ API</h2>
  <p class="hint">{e(state)} Создайте ключ в <a href="https://hirehi.ru/profile/api" target="_blank" rel="noopener noreferrer">профиле HireHi</a>, нужна подписка PRO. Достаточно разрешения «Вакансии».</p>
  <div class="key"><label class="field">Ключ
    <input type="password" name="key"{invalid("key", errors)} autocomplete="new-password" placeholder="{"Сохранён, не показываем" if saved else "hhk_..."}">
    </label>{'<button type="submit" form="delete-key">Удалить ключ</button>' if saved else ""}</div>
  {field_error("key", errors)}
</section>

<section class="block">
  <h2>Слова для поиска</h2>
  <p class="hint">Ищем каждое слово по всему каталогу HireHi. Если в строке несколько слов, в вакансии должны быть все. Вакансии по новому слову за прошлую неделю попадут только на эту страницу, не в Telegram.</p>
  <div class="keywords" id="words" data-list>{words}
  </div>{field_error("word_0", errors)}
  <button type="button" class="add" data-add="words">{ICONS["plus"]}Добавить слово</button>
  <template id="words-new">{keyword_item(name="word")}</template>
</section>

<section class="block">
  <h2>Страны</h2>
  <p class="hint">Вакансию на несколько стран показываем, если подходит хотя бы одна. Если место неизвестно, тоже показываем. Для недавно добавленной страны офисы распознает следующий обход.</p>
  <table class="rules">
    <colgroup><col><col class="rule"><col class="rule"><col class="hidden"><col class="del"></colgroup>
    <thead><tr><th>Страна</th><th>Удалённо</th><th>Офис и гибрид</th><th>Скрыто</th><th><span class="sr-only">Удалить</span></th></tr></thead>
    <tbody id="countries" data-list>{countries}</tbody>
    <tbody><tr><td>{jobwatch_hirehi.REST}</td>
      <td>{rule_select("other_remote", "Удалённо, остальные страны", settings["other"]["remote"])}</td>
      <td>{rule_select("other_office", "Офис и гибрид, остальные страны", settings["other"]["office"])}</td>
      <td class="num">{hidden(jobwatch_hirehi.REST) or ""}</td><td></td></tr></tbody>
  </table>
  <button type="button" class="add" data-add="countries">{ICONS["plus"]}Добавить страну</button>
  <template id="countries-new">{country_row()}</template>
</section>

<div class="savebar"><button type="submit" class="primary">Сохранить настройки</button>
<span class="unsaved" role="status"{"" if draft else " hidden"}>Есть несохранённые изменения</span></div>
</form>

{'<form id="delete-key" method="post" action="/hirehi/key/delete" data-confirm="Удалить ключ HireHi?"></form>' if saved else ""}""", LIST_SCRIPT, actions)


def missing_delivery(config):
    """What stops the digest from reaching Telegram, in the owner's words."""
    missing = []
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        missing.append("не задан токен бота (переменная окружения TELEGRAM_BOT_TOKEN)")
    if not str(config.get("telegram", {}).get("chat_id") or ""):
        missing.append("не указан ID чата в разделе Telegram")
    return missing


def scan_state(db, scanner, config, connector, blocked=()):
    """The banner and the two scan buttons of a connector's settings. `blocked` is what stops only its own scan."""
    now, run = datetime.now().astimezone(), last_run(db, connector)
    what = "HireHi" if connector == "hirehi" else "сайтов"
    if scanner.running:
        going = {"sites": "Идёт обход сайтов", "hirehi": "Идёт обход HireHi"}.get(scanner.only, "Идёт полный обход")
        status = (f'<p class="next">{going}, начат <time>{e(when(scanner.started, now))}</time>.</p>'
                  '<p class="hint">Результат появится здесь, когда обход закончится и вы обновите страницу.</p>')
    elif config:
        status = f'<p class="next">Следующий полный обход: <time>{e(when(next_slot(config["schedule"], now), now))}</time></p>'
    else:
        status = ('<p class="next">Расписание не задано: сначала добавьте ключевые слова и компании в '
                  '<a href="/settings">настройках сайтов</a> и сохраните их.</p>')
    crashed = scanner.returncode and scanner.only in (None, connector) and (run is None or utc(run[1]) < scanner.started)
    if crashed:
        status += f'<p>Последний обход {e(when(scanner.started, now))} не завершился, вывод ниже.</p>'
    elif run is not None:
        errors = [error for error, in db.execute(
            f"SELECT error FROM checks WHERE run_id = ? AND error IS NOT NULL AND company {'=' if connector == 'hirehi' else '!='} 'HireHi'", (run[0],))]
        result = ("без ошибок" if not errors else f"ошибок: {len(errors)}") if connector == "sites" else (
            f'<span class="warning">{e(errors[0])}</span>' if errors else "без ошибок")
        status += f'<p>Последний обход {what} {e(when(utc(run[1]), now))}: {result}. <a href="/log">Системный лог</a></p>'
    else:
        status += f"<p>Обходов {what} ещё не было.</p>"
    missing = missing_delivery(config) if config else []
    if missing or blocked:
        status += (f'<p class="warning">{"Обход" if missing else f"Обход {what}"} не запустится: '
                   f'{e(", ".join([*missing, *blocked]))}.</p>')
    stopped = scanner.running or not config or missing
    log = (f"<details><summary>Вывод последнего обхода</summary><pre>{e(scanner.output)}</pre></details>"
           if scanner.output and not scanner.running else "")
    actions = (f'<form class="actions" method="post" action="{"/hirehi/scan" if connector == "hirehi" else "/scan"}">'
               f'<button name="only" value="{connector}"{" disabled" if stopped or blocked else ""}>{SCANS[connector]}</button>'
               f'<button name="only" value=""{" disabled" if stopped else ""}>Запустить полный обход</button></form>')
    return f'<section class="banner" aria-label="Состояние">{ICONS["info"]}<div>{status}</div></section>\n{log}', actions


def page(db, scanner, notice=None, problems=(), draft=None):
    config, _ = load_settings(db)
    shown = draft or config or {"companies": [], "keywords": [], "telegram": {}, "schedule": DEFAULT_SCHEDULE}
    status, actions = scan_state(db, scanner, config, "sites")
    errors = {field: message for field, message in problems if field}
    keywords = "".join(keyword_item(word, index, errors) for index, word in enumerate(shown["keywords"] or [""]))
    companies = "".join(company_row(company, index, errors)
                        for index, company in enumerate(shown["companies"] or [{}]))
    schedule = shown.get("schedule", DEFAULT_SCHEDULE)
    days = "".join(
        f'<label class="day"><input type="checkbox" name="day" value="{index}"{invalid(f"day_{index}", errors)}'
        f'{" checked" if index in schedule["days"] else ""}>'
        f'<span>{name}</span></label>'
        for index, name in enumerate(DAY_NAMES)
    )
    token_line = ("Токен бота задан в переменной окружения TELEGRAM_BOT_TOKEN." if os.environ.get("TELEGRAM_BOT_TOKEN") else
                  "Токен бота не задан: добавьте переменную окружения TELEGRAM_BOT_TOKEN и перезапустите Jobwatch, иначе дайджест не отправится.")
    notice_html = f'<p class="notice" role="status">{e(notice)}</p>' if notice else ""
    problems_html = ("" if not problems else '<div class="problems" role="alert"><strong>Настройки не сохранены.</strong><ul>'
                     + "".join(f'<li><a href="#{field}">{e(message)}</a></li>' if field else f"<li>{e(message)}</li>"
                               for field, message in problems) + "</ul></div>")
    first_run = "" if shown["companies"] else (
        'Компаний пока нет. Заполните строку или загрузите готовый jobwatch.yml в разделе «Импорт из YAML» внизу. ')

    return sites_document("/settings", "настройки", f"""
{notice_html}
{status}

<form class="settings" method="post" action="/settings">
{problems_html}
<section class="block">
  <h2>Ключевые слова</h2>
  <p class="hint">Вакансия попадает в дайджест, если в названии есть одно из слов. Регистр не важен, слово ищется целиком.</p>
  <div class="keywords" id="keywords" data-list>{keywords}
  </div>{field_error("keyword_0", errors)}
  <button type="button" class="add" data-add="keywords">{ICONS["plus"]}Добавить слово</button>
  <template id="keywords-new">{keyword_item()}</template>
</section>

<section class="block">
  <div class="title-row"><h2>Компании</h2><span class="count num" id="companies-count">{len(shown["companies"] or [{}])}</span></div>
  <p class="hint">{first_run}Чтобы изменить название, адрес или селектор, нажмите на ячейку. Для Ashby, Greenhouse, Lever, Workday, BambooHR и PeopleForce укажите адрес доски вакансий: их читают через API, селектор не нужен.</p>
  <div class="table-tools">
    <label for="company-search">Найти по названию</label>
    <input type="search" id="company-search" autocomplete="off">
    <span class="hint num" id="companies-shown" role="status"></span>
    <button type="button" class="add" data-add="companies" data-at="start">{ICONS["plus"]}Добавить компанию</button>
  </div>
  <table class="companies">
    <colgroup><col class="name"><col><col class="selector"><col class="del"></colgroup>
    <thead><tr><th aria-sort="none"><button type="button" class="sort">Название{ICONS["sort"]}</button></th><th>Адрес страницы вакансий</th><th>CSS-селектор</th><th><span class="sr-only">Удалить</span></th></tr></thead>
    <tbody id="companies" data-list>{companies}</tbody>
  </table>
  <p class="none" id="companies-none" hidden>Нет компаний, в названии которых есть <q></q>. <button type="button" class="add" data-clear>Сбросить поиск</button></p>
  <template id="companies-new">{company_row()}</template>
</section>

<section class="block">
  <h2>Расписание</h2>
  <p class="hint">Общее для сайтов и HireHi. Время по часам сервера. Если Jobwatch не работал в момент обхода, обход пройдёт после запуска.</p>
  <div class="schedule">
    <fieldset><legend>Дни обхода</legend><div class="days">{days}</div>{field_error("day_0", errors)}</fieldset>
    <label class="field">Время, через запятую
      <input type="text" name="times"{invalid("times", errors)} value="{e(', '.join(schedule['times']))}" inputmode="numeric" placeholder="09:00, 18:00">
      {field_error("times", errors)}</label>
  </div>
</section>

<section class="block">
  <h2>Telegram</h2>
  <p class="hint">Общий чат для сайтов и HireHi. {e(token_line)}</p>
  <label class="field">ID чата для дайджеста
    <input type="text" name="chat_id" value="{e(str(shown.get('telegram', {}).get('chat_id', '') or ''))}" inputmode="numeric"></label>
</section>

<div class="savebar"><button type="submit" class="primary">Сохранить настройки</button>
<span class="unsaved" role="status"{"" if draft else " hidden"}>Есть несохранённые изменения</span></div>
</form>

<details>
<summary>Импорт из YAML</summary>
<form method="post" action="/import">
<label class="hint" for="yaml">Вставьте содержимое jobwatch.yml. Ключевые слова, компании и ID чата заменят текущие, расписание останется.</label>
<textarea id="yaml" name="yaml" rows="10"></textarea>
<button type="submit">Загрузить YAML</button>
</form>
</details>""", SCRIPT, actions)


class Handler(BaseHTTPRequestHandler):
    db_path = scanner = password = None

    def handle_one_request(self):
        started, self.status = time.monotonic(), None
        super().handle_one_request()
        path = urlsplit(self.path).path if self.status is not None else None
        # Successful health checks are noise. No headers, query or form data, so the password cannot get logged.
        if path is not None and not (path == "/healthz" and self.status == 200):
            event("http.request", f"{self.command} {path} {self.status}", started=started, ecs={
                "http.request.method": self.command, "url.path": path, "http.response.status_code": self.status,
                "client.ip": self.client_address[0], "event.outcome": "failure" if self.status >= 400 else "success"})

    def log_request(self, code="-", size="-"):
        self.status = int(code)

    def log_message(self, format, *args):
        pass

    def authorized(self):
        header = self.headers.get("Authorization", "")
        try:
            _, _, given = base64.b64decode(header.removeprefix("Basic "), validate=True).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            given = ""
        if header.startswith("Basic ") and hmac.compare_digest(given.encode(), self.password.encode()):
            return True
        if header:  # a browser's first request comes without a password, that is not an attempt
            event("auth.failed", "Вход в админку отклонён: неверный пароль", logging.WARNING, ecs={
                "client.ip": self.client_address[0], "event.outcome": "failure"})
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Jobwatch", charset="UTF-8"')
        self.end_headers()
        return False

    def same_origin(self):
        # Browsers send credentials for Basic auth on cross-site posts too, so a post must come from this page.
        source = self.headers.get("Origin") or self.headers.get("Referer") or ""
        return urlsplit(source).netloc == self.headers.get("Host")

    def send_page(self, body, status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, notice, path="/settings"):
        self.send_response(303)
        self.send_header("Location", f"{path}?done={notice}" if notice else path)
        self.end_headers()

    def check_key(self, db, words):
        """Ask HireHi about the words with the key in use: what it counted, and what went wrong."""
        try:
            counts = jobwatch_hirehi.week_counts(hirehi_key(db), words)
        except ValueError as exc:
            event("hirehi.checked", f"Проверка HireHi не прошла: {exc}", logging.WARNING, problem=str(exc))
            return "", str(exc)
        told = ", ".join(f"{word}: {count}" for word, count in counts)
        event("hirehi.checked", f"Проверка HireHi прошла: {told}")
        return told, None

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == "/healthz":
            with closing(jobwatch.open_db(self.db_path)) as db:
                db.execute("SELECT 1 FROM settings LIMIT 1").fetchall()
            return self.send_page("ok")
        if not self.authorized():
            return
        notice = NOTICES.get(parse_qs(path.query).get("done", [""])[0])
        pages = {
            "/": jobs_page,
            "/settings": lambda db: page(db, self.scanner, notice),
            "/log": log_page,
            "/hirehi": lambda db: hirehi_jobs_page(db, hidden=False),
            "/hirehi/hidden": lambda db: hirehi_jobs_page(db, hidden=True),
            "/hirehi/settings": lambda db: hirehi_settings_page(db, self.scanner, notice),
        }
        if path.path not in pages:
            return self.send_error(404)
        with closing(jobwatch.open_db(self.db_path)) as db:
            self.send_page(pages[path.path](db))

    def do_POST(self):
        if not self.authorized():
            return
        if not self.same_origin():
            event("request.cross_site", f"Отклонён запрос с чужого сайта: POST {urlsplit(self.path).path}", logging.WARNING, ecs={
                "client.ip": self.client_address[0], "event.outcome": "failure"})
            return self.send_error(403, "Cross-site request")
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            return self.send_error(413)
        form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
        with closing(jobwatch.open_db(self.db_path)) as db:
            config, _ = load_settings(db)
            if self.path in ("/scan", "/hirehi/scan"):
                only = form.get("only", [""])[0] or None
                if only and only not in SCANS:
                    return self.send_error(400)
                missing = missing_delivery(config) if config else ["настройки не заданы"]
                if only == "hirehi" and config and "hirehi" not in config:
                    missing.append("настройки HireHi не сохранены")
                if only == "hirehi" and not missing and not self.scanner.running:
                    _, problem = self.check_key(db, config["hirehi"]["words"][:1])
                    if problem:
                        return self.send_page(hirehi_settings_page(db, self.scanner, failure=f"Обход не запущен: {problem}."), 400)
                started = not missing and self.scanner.start(config, only=only)
                reason = None if started else "; ".join(missing) or "уже идёт другой обход"
                event("scan.requested", "Обход запущен кнопкой" if started else f"Обход кнопкой не запущен: {reason}",
                      logging.INFO if started else logging.WARNING, accepted=started, only=only, reason=reason)
                return self.redirect("busy" if not started and not missing else "hirehi_started" if started and only == "hirehi" else "",
                                     "/settings" if self.path == "/scan" else "/hirehi/settings")
            if self.path == "/settings":
                draft, problems = parse_form(form, config or {})
                if self.scanner.running:
                    problems.append((None, LOCKED))
                if not problems:
                    save_settings(db, draft)
                    log_settings("settings.saved", "Настройки сохранены", config, draft)
                    return self.redirect("saved")
                event("settings.rejected", "Настройки не сохранены: " + " ".join(text for _, text in problems[:50]),
                      logging.WARNING, fields=[field for field, _ in problems[:50]])
                return self.send_page(page(db, self.scanner, problems=problems, draft=draft), 400)
            if self.path == "/hirehi/settings":
                draft, key, problems = parse_hirehi(form)
                if not config:
                    problems.append((None, "Сначала сохраните компании и ключевые слова в разделе «Сайты компаний», вкладка «Настройки»."))
                elif self.scanner.running:
                    problems.append((None, LOCKED))
                if problems:
                    if key and "key" not in dict(problems):
                        problems.append(("key", "Вставьте ключ ещё раз: он не сохранён, и мы его не показываем."))
                    event("settings.rejected", "Настройки HireHi не сохранены: " + " ".join(text for _, text in problems[:50]),
                          logging.WARNING, fields=[field for field, _ in problems[:50] if field])
                    return self.send_page(hirehi_settings_page(db, self.scanner, problems=problems, draft=draft), 400)
                changed = {**config, "hirehi": draft}
                save_settings(db, changed)
                log_settings("settings.saved", "Настройки сохранены", config, changed)
                if not key:
                    return self.redirect("saved", "/hirehi/settings")
                save_key(db, self.db_path, key)
                event("hirehi.key", "Ключ HireHi сохранён", saved=True)
                counts, problem = self.check_key(db, draft["words"])
                return self.send_page(hirehi_settings_page(
                    db, self.scanner, notice=f"Настройки сохранены. Ключ работает. Вакансий за неделю: {counts}.",
                    failure=problem and f"Настройки сохранены, но ключ не прошёл проверку: {problem}."))
            if self.path == "/hirehi/key/delete":
                if self.scanner.running:
                    return self.send_page(hirehi_settings_page(db, self.scanner, failure="Идёт обход. Удалите ключ, когда он закончится."), 400)
                save_key(db, self.db_path, "")
                event("hirehi.key", "Ключ HireHi удалён", saved=False)
                return self.redirect("key_deleted", "/hirehi/settings")
            if self.path == "/import":
                try:
                    if self.scanner.running:
                        raise ValueError(LOCKED)
                    imported, had_token = import_yaml(form.get("yaml", [""])[0], config or {})
                    save_settings(db, imported)
                except (ValueError, yaml.YAMLError) as exc:
                    # A YAML error quotes the line it is about, which may hold the bot token.
                    problem = type(exc).__name__ if isinstance(exc, yaml.YAMLError) else str(exc)
                    event("settings.import_rejected", f"YAML не загружен: {problem}", logging.WARNING, problem=problem)
                    return self.send_page(page(db, self.scanner, problems=[(None,
                        "YAML не загружен: нужны companies (название и адрес у каждой) и keywords. "
                        f"Подробности: {exc}")]), 400)
                log_settings("settings.imported", "Настройки загружены из YAML", config, imported)
                if had_token:
                    return self.send_page(page(db, self.scanner, notice=(
                        NOTICES["imported"] + " Токен бота из YAML не сохранён: задайте его в jobwatch.env.")))
                return self.redirect("imported")
        self.send_error(404)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        event("http.failed", "Ошибка при обработке запроса", logging.ERROR, exc_info=True, ecs={"client.ip": client_address[0]})


def serve(args):
    password = os.environ.get("JOBWATCH_ADMIN_PASSWORD")
    if not password:
        raise ValueError("Set JOBWATCH_ADMIN_PASSWORD: the admin does not start without a password")
    scanner = Scanner(args.db, args.recipes)
    Handler.db_path, Handler.scanner, Handler.password = args.db, scanner, password
    threading.Thread(target=schedule_loop, args=(args.db, scanner), daemon=True).start()
    server = Server((args.host, args.port), Handler)
    with closing(jobwatch.open_db(args.db)) as db:
        config, _ = load_settings(db)
    upcoming = next_slot(config["schedule"], datetime.now(timezone.utc)) if config else None
    agent = bool(os.getenv("CLAUDE_CODE_OAUTH_TOKEN") or os.getenv("ANTHROPIC_API_KEY"))
    event("admin.started", f"Jobwatch admin on http://{args.host}:{args.port}, следующий обход: {when(upcoming) if upcoming else 'не задан'}",
          next_scan=upcoming and upcoming.isoformat(), telegram_token=bool(os.getenv("TELEGRAM_BOT_TOKEN")), agent_token=agent)
    server.serve_forever()
