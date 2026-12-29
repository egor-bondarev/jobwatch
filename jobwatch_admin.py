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
from jobwatch import event


DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DEFAULT_SCHEDULE = {"times": ["09:00"], "days": list(range(7))}
TIME = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d")
SOURCES = {"ats": "API доски вакансий", "recipe": "рецепт", "dom": "страница"}
NOTICES = {
    "saved": "Настройки сохранены.",
    "imported": "Настройки из YAML загружены. Проверьте их ниже.",
    "busy": "Обход уже идёт. Новый можно запустить, когда он закончится.",
}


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
    }
    # shortcut: lists are cut to 50 entries, or one import could exceed Docker's 16 KB line; log one event per company if that hides too much.
    return {key: value[:50] if isinstance(value, list) else value for key, value in changes.items() if value}


def schedule_text(schedule):
    return f"{', '.join(DAY_NAMES[day] for day in schedule['days'])} в {', '.join(schedule['times'])}"


CHANGE_NAMES = {
    "companies_added": "добавлены компании", "companies_removed": "удалены компании", "companies_changed": "изменены компании",
    "keywords_added": "добавлены слова", "keywords_removed": "удалены слова", "schedule": "расписание",
    "chat_id_changed": "изменён ID чата",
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
        self.process = self.started = self.finished = self.returncode = None
        self.output = ""
        with closing(jobwatch.open_db(db_path)) as db:
            self.last_attempt = utc(db.execute("SELECT max(coalesce(finished_at, started_at)) FROM runs").fetchone()[0])

    @property
    def running(self):
        return self.process is not None and self.returncode is None

    def start(self, config, trigger="manual"):
        with self.lock:
            if self.running:
                return False
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
                json.dump(config, file)
            self.started = self.last_attempt = datetime.now(timezone.utc)
            self.finished = self.returncode = None
            self.output = ""
            self.process = subprocess.Popen(
                [sys.executable, "-m", "jobwatch", "scan", "--config", file.name,
                 "--db", str(self.db_path), "--recipes", str(self.recipes)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                env={**os.environ, "JOBWATCH_SCAN_ID": f"{self.started:%Y%m%dT%H%M%SZ}", "JOBWATCH_SCAN_TRIGGER": trigger},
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
        # A slot that passed while this scan ran is covered by it, so the scan is not repeated right after.
        self.finished = self.last_attempt = datetime.now(timezone.utc)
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
    }
    return config, problems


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
a, button, summary, label, input[type=checkbox] { cursor: pointer; }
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

input[type=text], input[type=url], textarea { font: inherit; width: 100%; min-height: 40px; padding: .4375rem .75rem;
  border: 1px solid var(--frame); border-radius: 8px; background: var(--paper); color: var(--ink); }
input::placeholder, textarea::placeholder { color: var(--slate); }
input:hover, textarea:hover { border-color: var(--ink); }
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
th[aria-sort=descending] button.sort svg { transform: rotate(180deg); }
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

.savebar { position: sticky; bottom: 0; background: var(--paper); border-top: 1px solid var(--hairline);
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
SCRIPT = """
const form = document.querySelector('form.settings');
const unsaved = document.querySelector('.unsaved');
const changed = () => { unsaved.hidden = false; };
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
form.addEventListener('input', (event) => { if (event.target !== search) changed(); });
form.addEventListener('click', (event) => {
  const add = event.target.closest('[data-add]');
  const remove = event.target.closest('[data-remove]');
  if (add) {
    const item = document.getElementById(add.dataset.add + '-new').content.firstElementChild.cloneNode(true);
    const list = document.getElementById(add.dataset.add);
    if (add.dataset.at === 'start') list.prepend(item); else list.append(item);
    item.querySelector('input').focus();
  } else if (remove) {
    const list = remove.closest('[data-list]');
    remove.closest('[data-item]').remove();
    document.querySelector(`[data-add="${list.id}"]`).focus();
  } else {
    return;
  }
  changed();
  recount();
  filter();
});
"""

ICONS = {
    "settings": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></svg>',
    "results": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><rect x="3.5" y="4" width="17" height="16" rx="2"/><path d="M3.5 9.5h17M3.5 14.5h17M9 9.5V20"/></svg>',
    "info": '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg>',
    "plus": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>',
    "delete": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>',
    "sort": '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 15l6-6 6 6"/></svg>',
    "close": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>',
}


def invalid(field, errors):
    """Attributes that mark a field with a problem and tie the message to it."""
    return f' id="{field}"' + (f' aria-invalid="true" aria-describedby="{field}-error"' if field in errors else "")


def field_error(field, errors):
    return f'<p class="field-error" id="{field}-error">{e(errors[field])}</p>' if field in errors else ""


def keyword_item(word="", index=None, errors={}):
    field = "" if index is None else invalid(f"keyword_{index}", errors)
    label = f"Удалить слово {word}" if word else "Удалить слово"
    return (f'<div class="keyword" data-item><input type="text" name="keyword"{field} value="{e(word)}" '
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


def last_run(db):
    return db.execute("SELECT id, started_at FROM runs ORDER BY id DESC LIMIT 1").fetchone()


def document(title, current, body, script=""):
    active = ' aria-current="page"'
    nav = "".join(
        f'<li><a href="{href}"{active if href == current else ""}>{ICONS[icon]}{text}</a></li>'
        for href, icon, text in (("/", "settings", "Настройки"), ("/results", "results", "Результаты обхода")))
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<title>{e(title)}</title><style>{STYLE}</style></head>
<body><div class="shell">
<nav class="side" aria-label="Разделы"><p class="brand">Jobwatch</p><ul>{nav}</ul>
<p class="side-note">Новые вакансии и ошибки приходят в Telegram.</p></nav>
<main class="panel">{body}</main>
</div>{f"<script>{script}</script>" if script else ""}</body></html>"""


def results_document(current, title, body):
    tabs = "".join(f'<li><a href="{href}"{" aria-current=page" if href == current else ""}>{text}</a></li>'
                   for href, text in (("/results", "Системный лог"), ("/results/jobs", "Вакансии")))
    return document(f"Jobwatch: {title}", "/results", '<div class="head"><h1>Результаты обхода</h1></div>'
                    f'<nav class="tabs" aria-label="Результаты обхода"><ul>{tabs}</ul></nav>{body}')


def results_page(db):
    """The last scan, company by company; failures and unconfirmed lists first, since those need attention."""
    run = last_run(db)
    if run is None:
        body = '<p>Обходов ещё не было. Запустите обход на странице настроек или дождитесь расписания.</p>'
    else:
        checks = db.execute(
            "SELECT company, source, found, verified, error FROM checks WHERE run_id = ? "
            "ORDER BY error IS NULL, verified, company COLLATE NOCASE", (run[0],)).fetchall()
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
        body = (f'<p class="hint">Обход {e(when(utc(run[1])))}: компаний <span class="num">{len(checks)}</span>, '
                f'ошибок <span class="num">{failed}</span>, не подтверждено <span class="num">{unconfirmed}</span>. '
                'Сначала идут ошибки, потом списки, которые не удалось подтвердить.</p>'
                '<table class="results"><thead><tr><th>Компания</th><th>Источник</th><th>Позиций</th></tr></thead>'
                f"<tbody>{rows}</tbody></table>")
    return results_document("/results", "результаты обхода", body)


def jobs_page(db):
    """Every matching job that is open now, the newest first.

    A company whose last check failed keeps the jobs of its last good check, dated, so a network failure hides nothing.
    """
    run = last_run(db)
    jobs = [] if run is None else db.execute(
        "SELECT j.company, j.title, j.url, j.first_run, first.started_at, j.last_run, last.started_at FROM jobs j "
        "JOIN (SELECT company, max(run_id) AS run_id FROM checks WHERE error IS NULL GROUP BY company) good "
        "ON good.company = j.company AND good.run_id = j.last_run "
        "JOIN runs first ON first.id = j.first_run JOIN runs last ON last.id = j.last_run "
        "WHERE j.company IN (SELECT company FROM checks WHERE run_id = ?) "
        "ORDER BY j.first_run DESC, j.company COLLATE NOCASE, j.title COLLATE NOCASE", (run[0],)).fetchall()
    if run is None:
        body = '<p>Обходов ещё не было. Запустите обход на странице настроек или дождитесь расписания.</p>'
    elif not jobs:
        body = ('<p>Подходящих вакансий сейчас нет. Проверьте <a href="/results">системный лог</a> '
                'или добавьте ключевые слова в <a href="/">настройках</a>.</p>')
    else:
        rows = "".join(
            "<tr><td>" + (f'<a href="{e(url)}">{e(title)}</a>' if jobwatch.web_url(url) else e(title)) + f"</td><td>{e(company)}"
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
    return results_document("/results/jobs", "вакансии", body)


def missing_delivery(config):
    """What stops the digest from reaching Telegram, in the owner's words."""
    missing = []
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        missing.append("не задан токен бота (переменная окружения TELEGRAM_BOT_TOKEN)")
    if not str(config.get("telegram", {}).get("chat_id") or ""):
        missing.append("не указан ID чата в разделе Telegram")
    return missing


def page(db, scanner, notice=None, problems=(), draft=None):
    config, _ = load_settings(db)
    shown = draft or config or {"companies": [], "keywords": [], "telegram": {}, "schedule": DEFAULT_SCHEDULE}
    now = datetime.now().astimezone()
    run = last_run(db)

    if scanner.running:
        status = (f'<p class="next">Идёт обход, начат <time>{e(when(scanner.started, now))}</time>.</p>'
                  '<p class="hint">Результат появится здесь, когда обход закончится и вы обновите страницу.</p>')
    elif config:
        status = f'<p class="next">Следующий обход: <time>{e(when(next_slot(config["schedule"], now), now))}</time></p>'
    else:
        status = '<p class="next">Расписание не задано: сначала добавьте ключевые слова и компании и сохраните настройки.</p>'
    if scanner.returncode is not None and scanner.returncode != 0 and (run is None or utc(run[1]) < scanner.started):
        status += f'<p>Последний обход {e(when(scanner.started, now))} не завершился, вывод ниже.</p>'
    elif run is not None:
        failed = db.execute("SELECT count(*) FROM checks WHERE run_id = ? AND error IS NOT NULL", (run[0],)).fetchone()[0]
        status += (f'<p>Последний обход {e(when(utc(run[1]), now))}: '
                   f'{"без ошибок" if not failed else f"ошибок: {failed}"}. '
                   '<a href="/results">Результаты по компаниям</a></p>')
    else:
        status += '<p>Обходов ещё не было.</p>'
    missing = missing_delivery(config) if config else []
    if missing:
        status += f'<p class="warning">Обход не запустится: {e(", ".join(missing))}.</p>'
    button = ('<button disabled>Обход идёт</button>' if scanner.running
              else '<button disabled>Сканировать сейчас</button>' if not config or missing
              else '<button type="submit">Сканировать сейчас</button>')
    log = (f"<details><summary>Вывод последнего обхода</summary><pre>{e(scanner.output)}</pre></details>"
           if scanner.output and not scanner.running else "")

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

    return document("Jobwatch: настройки", "/", f"""
<div class="head"><h1>Настройки</h1><form method="post" action="/scan">{button}</form></div>
{notice_html}
<section class="banner" aria-label="Состояние">{ICONS["info"]}<div>{status}</div></section>
{log}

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
  <p class="hint">Время по часам сервера. Если Jobwatch не работал в момент обхода, обход пройдёт после запуска.</p>
  <div class="schedule">
    <fieldset><legend>Дни обхода</legend><div class="days">{days}</div>{field_error("day_0", errors)}</fieldset>
    <label class="field">Время, через запятую
      <input type="text" name="times"{invalid("times", errors)} value="{e(', '.join(schedule['times']))}" inputmode="numeric" placeholder="09:00, 18:00">
      {field_error("times", errors)}</label>
  </div>
</section>

<section class="block">
  <h2>Telegram</h2>
  <p class="hint">{e(token_line)}</p>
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
</details>""", SCRIPT)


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

    def redirect(self, notice):
        self.send_response(303)
        self.send_header("Location", f"/?done={notice}" if notice else "/")
        self.end_headers()

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path == "/healthz":
            with closing(jobwatch.open_db(self.db_path)) as db:
                db.execute("SELECT 1 FROM settings LIMIT 1").fetchall()
            return self.send_page("ok")
        if not self.authorized():
            return
        if path.path not in {"/", "/results", "/results/jobs"}:
            return self.send_error(404)
        done = parse_qs(path.query).get("done", [""])[0]
        with closing(jobwatch.open_db(self.db_path)) as db:
            self.send_page(jobs_page(db) if path.path == "/results/jobs" else results_page(db) if path.path == "/results" else page(db, self.scanner, NOTICES.get(done)))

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
            if self.path == "/scan":
                missing = missing_delivery(config) if config else ["настройки не заданы"]
                started = not missing and self.scanner.start(config)
                reason = None if started else "; ".join(missing) or "уже идёт другой обход"
                event("scan.requested", "Обход запущен кнопкой" if started else f"Обход кнопкой не запущен: {reason}",
                      logging.INFO if started else logging.WARNING, accepted=started, reason=reason)
                return self.redirect("" if started or missing else "busy")
            if self.path == "/settings":
                draft, problems = parse_form(form, config or {})
                if not problems:
                    save_settings(db, draft)
                    log_settings("settings.saved", "Настройки сохранены", config, draft)
                    return self.redirect("saved")
                event("settings.rejected", "Настройки не сохранены: " + " ".join(text for _, text in problems[:50]),
                      logging.WARNING, fields=[field for field, _ in problems[:50]])
                return self.send_page(page(db, self.scanner, problems=problems, draft=draft), 400)
            if self.path == "/import":
                try:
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
