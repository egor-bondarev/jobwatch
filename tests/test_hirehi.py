import argparse
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import jobwatch
import jobwatch_admin as admin
import jobwatch_hirehi as hirehi


KEY = "hhk_test-only"
SETTINGS = {**hirehi.DEFAULTS, "enabled": True, "words": ["qa"]}
CONFIG = {
    "companies": [{"name": "Linear", "url": "https://jobs.lever.co/linear"}], "keywords": ["QA"],
    "telegram": {"chat_id": "1"}, "schedule": {"times": ["09:00"], "days": [0]}, "hirehi": SETTINGS,
}


def job(number, title="QA Engineer", format="удалённо", days=0, where=(), **fields):
    """A job as HireHi sends it; `where` is what only its country filter knows."""
    published = (date.today() - timedelta(days=days)).strftime("%d.%m.%Y")
    return {"id": number, "title": title, "company": "Acme", "format": format, "level": "senior", "published": published,
            "salary": "зп не указана", "url": f"https://hirehi.ru/qa/{number}", "where": where, **fields}


class HireHi:
    """Stands in for requests.post: searches titles and pages through the result like HireHi."""

    def __init__(self, *jobs):
        self.jobs, self.asked = list(jobs), []

    def __call__(self, url, json, headers, timeout):
        assert headers == {"Authorization": f"Bearer {KEY}"}
        filters = json["filters"]
        self.asked.append((filters["search"], *filters.get("country", [])))
        found = [{key: value for key, value in job.items() if key != "where"} for job in self.jobs
                 if filters["search"] in job["title"].lower()
                 and ("country" not in filters or set(filters["country"]) & set(job["where"]))]
        if url.endswith("/jobs/count"):
            return reply({"count": len(found)})
        start = int(json.get("cursor", 0))
        end = start + json["size"]
        return reply({"jobs": found[start:end], "next_cursor": str(end) if end < len(found) else None})


def reply(body=None, status=200, headers={}):
    return Mock(status_code=status, headers=headers, json=Mock(return_value=body))


class RulesTest(unittest.TestCase):
    def reason(self, format, location="", remote_countries=(), countries=()):
        found = {"format": format, "location": location, "remote_countries": list(remote_countries), "countries": list(countries)}
        return hirehi.hidden_by(found, SETTINGS)

    def test_russia_is_hidden_in_every_format(self):
        self.assertEqual(self.reason("удалённо по РФ", "Москва"), "Россия: удалённо")
        self.assertEqual(self.reason("удалённо", "Москва", countries=["Россия"]), "Россия: удалённо")
        self.assertEqual(self.reason("удалённо Россия", remote_countries=["Россия"]), "Россия: удалённо")
        self.assertEqual(self.reason("гибрид Москва", "Москва", countries=["Россия"]), "Россия: офис и гибрид")
        self.assertEqual(self.reason("офис", countries=["Россия"]), "Россия: офис и гибрид")

    def test_one_suitable_country_is_enough(self):
        self.assertIsNone(self.reason("удалённо Россия, Грузия", remote_countries=["Россия", "Грузия"]))

    def test_unknown_place_is_shown(self):
        for format in ("удалённо", "удалённо по Европе", "офис", "гибрид", "", "вахта"):
            self.assertIsNone(self.reason(format), format)

    def test_other_countries_follow_the_last_row(self):
        self.assertIsNone(self.reason("удалённо Бельгия", remote_countries=["Бельгия"]))
        self.assertEqual(self.reason("офис Лондон", "Лондон"), "Остальные страны: офис и гибрид")
        rule = {"country": "Португалия", "remote": False, "office": True}
        found = {"format": "гибрид Порту", "location": "Порту", "remote_countries": [], "countries": ["Португалия"]}
        self.assertIsNone(hirehi.hidden_by(found, {**SETTINGS, "countries": [rule]}))

    def test_settings_are_checked(self):
        hirehi.check_settings(SETTINGS)
        for wrong in ({"words": []}, {"enabled": "yes"}, {"other": {}}, {"countries": SETTINGS["countries"] * 2},
                      {"countries": [{"country": "Нарния", "remote": True, "office": True}]}):
            with self.assertRaises(ValueError):
                hirehi.check_settings({**SETTINGS, **wrong})


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = jobwatch.open_db(Path(tmp.name) / "state.db")
        self.addCleanup(db.close)
        self.db = db

    def sync(self, site, **settings):
        run = self.db.execute("INSERT INTO runs (started_at) VALUES (datetime('now'))").lastrowid
        site.asked.clear()
        with patch.object(hirehi.requests, "post", side_effect=site):
            return hirehi.sync(self.db, KEY, {**SETTINGS, **settings}, run)

    def test_first_scan_only_fills_the_admin_then_each_job_is_news_once(self):
        site = HireHi(job(1), job(2, format="офис Уфа", location="Уфа", where=["Russia"]))
        first = self.sync(site)
        self.assertIn("HireHi подключён</b>\nПодходящих вакансий: 1, скрыто по странам: 1.", hirehi.digest(first))
        self.assertEqual(hirehi.news(first), [])
        site.jobs.insert(0, job(3, "Senior QA", "удалённо Грузия", remote_countries=["Грузия", "Армения", "Польша", "Кипр"]))
        second = hirehi.digest(self.sync(site))
        self.assertIn("🆕 HireHi: 1 новая", second)
        self.assertIn('<b>Acme</b>\n• <a href="https://hirehi.ru/qa/3">Senior QA</a>\nудалённо: Грузия, Армения, Польша и ещё 1, senior', second)
        self.assertNotIn("qa/1", second)
        self.assertEqual(hirehi.digest(self.sync(site)), "<b>HireHi: 0 новых</b>\n\nПроверено вакансий: 3, новых скрыто по странам: 0.")

    def test_no_request_is_wasted(self):
        site = HireHi(job(1, where=["Russia"]), job(2, format="удалённо Бельгия", remote_countries=["Бельгия"]))
        georgia = {"country": "Грузия", "remote": True, "office": False}  # the same as the other countries
        self.sync(site, countries=[*SETTINGS["countries"], georgia])
        self.assertEqual(site.asked, [("qa",), ("qa", "Russia")])
        self.sync(site)
        self.assertEqual(site.asked, [("qa",)])
        site.jobs.insert(0, job(3, format="удалённо Польша", remote_countries=["Польша"]))
        self.sync(site)
        self.assertEqual(site.asked, [("qa",)])
        uk = {"country": "Великобритания", "remote": True, "office": True}
        self.sync(site, countries=[*SETTINGS["countries"], uk])
        self.assertEqual(site.asked, [("qa",), ("qa", "UK", "United Kingdom")])

    def test_every_page_of_the_period_is_read_past_pinned_jobs(self):
        pinned = [job(900 + n, days=20) for n in range(3)]
        site = HireHi(*pinned, *(job(n, days=n // 20) for n in range(1, 200)))
        self.sync(site)
        saved = {row[0] for row in self.db.execute("SELECT id FROM hirehi_jobs")}
        self.assertLessEqual({n for n in range(1, 200) if n // 20 <= hirehi.FIRST_DAYS}, saved)
        self.assertNotIn(199, saved)

    def test_a_pause_loses_nothing(self):
        site = HireHi()
        self.sync(site)
        self.db.execute("UPDATE hirehi_words SET read_at = ?", ((date.today() - timedelta(days=50)).isoformat(),))
        site.jobs = [job(n, days=n) for n in range(1, 60)]
        self.assertLessEqual(set(range(1, 53)), {found["id"] for found in hirehi.news(self.sync(site))})

    def test_a_new_word_does_not_flood_telegram(self):
        site = HireHi(job(1), job(2, "SDET"))
        self.sync(site)
        site.jobs.append(job(3, "SDET and QA"))
        result = self.sync(site, words=["sdet", "qa"])
        self.assertEqual([found["id"] for found in hirehi.news(result)], [3])
        self.assertIn("По новым словам (sdet) в веб добавлено: 1.", hirehi.digest(result))

    def test_long_news_are_cut_with_a_count(self):
        site = HireHi()
        self.sync(site)
        site.jobs = [job(n) for n in range(1, 36)]
        text = hirehi.digest(self.sync(site))
        self.assertIn("HireHi: 35 новых", text)
        self.assertEqual(text.count("<a href"), 30)
        self.assertIn("И ещё 5, они в вебе.", text)


class CallTest(unittest.TestCase):
    def call(self, *replies):
        with patch.object(hirehi.requests, "post", side_effect=replies) as post, patch.object(hirehi.time, "sleep") as sleep:
            try:
                return hirehi.call(KEY, "/jobs/search", {}), [wait.args[0] for wait in sleep.call_args_list]
            except ValueError as exc:
                self.assertNotIn(KEY, str(exc))
                return str(exc), post.call_count

    def test_waits_as_long_as_asked(self):
        self.assertEqual(self.call(reply(status=429, headers={"Retry-After": "7"}), requests.ConnectionError(), reply({"ok": 1})),
                         ({"ok": 1}, [7, 5]))

    def test_problems_are_named(self):
        self.assertEqual(self.call(reply(status=401)), ("ключ API не подходит или отозван", 1))
        self.assertIn("суточный лимит", self.call(reply(status=429, headers={"Retry-After": "40000"}))[0])
        self.assertEqual(self.call(*[reply(status=503)] * 9), ("HireHi недоступен: HTTP 503", 4))
        with self.assertRaisesRegex(ValueError, "ключ API не задан"):
            hirehi.call("", "/jobs/search", {})


class ScanTest(unittest.TestCase):
    def test_scan_delivers_hirehi_and_a_failure_is_read_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps(CONFIG))
            args = argparse.Namespace(config=config, dry_run=False, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp))
            texts, environments = [], []
            site = HireHi(job(1))

            def scan(answer):
                with patch.object(jobwatch, "sync_playwright"), patch.object(jobwatch, "ats_jobs", side_effect=lambda url: environments.append("HIREHI_API_KEY" in os.environ) or []), \
                        patch.object(jobwatch, "telegram_call", side_effect=lambda token, method, data, files=None: texts.append(data["text"])), \
                        patch.object(hirehi.requests, "post", side_effect=answer), patch.dict("os.environ", TELEGRAM_BOT_TOKEN="t", HIREHI_API_KEY=KEY), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    return jobwatch.scan(args)

            self.assertEqual(scan(site), 0)
            self.assertIn("На сайтах компаний новых вакансий нет.\n\n<b>HireHi подключён</b>", texts[-1])
            site.jobs.insert(0, job(2))

            def breaks(url, json, **kwargs):  # the word is read, then the country request fails
                return site(url, json, **kwargs) if "country" not in json["filters"] else reply(status=401)

            self.assertEqual(scan(breaks), 1)
            self.assertIn("<b>Ошибки</b>\nHireHi: ключ API не подходит или отозван", texts[-1])
            self.assertEqual(scan(site), 0)
            self.assertIn("HireHi: 1 новая", texts[-1])
            self.assertFalse(any(environments))
            with closing(jobwatch.open_db(args.db)) as db:
                page = admin.log_page(db)
            self.assertIn("API HireHi", page)

            # One connector at a time: each keeps its own last scan, and the digest speaks only of what was scanned.
            args.only = "sites"
            asked = len(site.asked)
            self.assertEqual(scan(site), 0)
            self.assertEqual((texts[-1], len(site.asked)), ("На сайтах компаний новых вакансий нет.", asked))
            args.only, visited = "hirehi", len(environments)
            self.assertEqual(scan(site), 0)
            self.assertTrue(texts[-1].startswith("<b>HireHi: 0 новых</b>"), texts[-1])
            self.assertEqual(len(environments), visited)
            with closing(jobwatch.open_db(args.db)) as db:
                self.assertEqual((admin.last_run(db, "sites")[0], admin.last_run(db, "hirehi")[0]), (4, 5))
                self.assertEqual(admin.log_page(db).count("<h2>Обход"), 2)


class AdminTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "state.db"
        self.scanner = admin.Scanner(self.db_path, Path(tmp.name) / "recipes")
        handler = type("TestHandler", (admin.Handler,), {"db_path": self.db_path, "scanner": self.scanner, "password": "pw"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        environment = patch.dict("os.environ")
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("HIREHI_API_KEY", None)
        with closing(jobwatch.open_db(self.db_path)) as db:
            admin.save_settings(db, {key: value for key, value in CONFIG.items() if key != "hirehi"})
        counts = patch.object(hirehi, "week_counts", return_value=[("qa", 2), ("sdet", 1)])
        self.counts = counts.start()
        self.addCleanup(counts.stop)

    def get(self, path):
        return requests.get(self.url + path, auth=("owner", "pw"), timeout=5).text

    def save(self, path="/hirehi/settings", **form):
        base = {"enabled": "on", "word": ["QA", "", "sdet"], "country": ["Россия", "", "Португалия"], "remote": ["hide", "hide", "show"],
                "office": ["hide", "hide", "show"], "other_remote": "show", "other_office": "hide", "key": ""}
        return requests.post(self.url + path, data={**base, **form}, auth=("owner", "pw"), allow_redirects=False,
                             headers={"Origin": self.url}, timeout=5)

    def config(self):
        with closing(jobwatch.open_db(self.db_path)) as db:
            return admin.load_settings(db)[0], admin.load_key(db)

    def test_settings_and_key_are_saved_apart(self):
        with self.assertLogs("jobwatch") as logs:
            self.assertIn("Ключ работает. Вакансий за неделю: qa: 2, sdet: 1.", self.save(key=KEY).text)
        config, key = self.config()
        self.assertEqual(key, KEY)
        self.assertEqual(config["hirehi"], {
            "enabled": True, "words": ["qa", "sdet"], "other": {"remote": True, "office": False},
            "countries": [{"country": "Россия", "remote": False, "office": False}, {"country": "Португалия", "remote": True, "office": True}]})
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)
        for text in (json.dumps(config), self.get("/hirehi/settings"), "\n".join(logs.output)):
            self.assertNotIn(KEY, text)
        self.assertEqual(self.save().headers["Location"], "/hirehi/settings?done=saved")
        self.assertEqual(self.config()[1], KEY)
        self.counts.assert_called_once()
        with patch.object(admin.subprocess, "Popen") as popen, patch.object(admin.threading, "Thread"):
            self.scanner.start(config)
        self.addCleanup(os.unlink, popen.call_args.args[0][5])
        self.assertEqual(popen.call_args.kwargs["env"]["HIREHI_API_KEY"], KEY)
        self.assertNotIn(KEY, Path(popen.call_args.args[0][5]).read_text())
        self.scanner.process = None
        self.assertEqual(self.save("/hirehi/key/delete").headers["Location"], "/hirehi/settings?done=key_deleted")
        self.assertEqual(self.config()[1], "")

    def test_main_form_and_import_keep_hirehi(self):
        self.save()
        saved = self.config()[0]["hirehi"]
        form = {"keyword": "QA", "name": "A", "url": "https://a.test", "selector": "", "times": "09:00", "day": "0", "chat_id": "1"}
        for path, data in (("/settings", form), ("/import", {"yaml": "companies: [{name: A, url: 'https://a.test'}]\nkeywords: [QA]"})):
            requests.post(self.url + path, data=data, auth=("owner", "pw"), headers={"Origin": self.url}, timeout=5)
            config = self.config()[0]
            self.assertEqual((config["companies"][0]["name"], config["hirehi"]), ("A", saved))

    def test_problems_point_at_their_fields(self):
        answer = self.save(word="", country=["Россия", "Россия", "Нарния"], key="bad key")
        self.assertEqual(answer.status_code, 400)
        for field in ("word_0", "country_1", "country_2", "key"):
            self.assertIn(f'href="#{field}"', answer.text)
            self.assertIn(f'id="{field}" aria-invalid="true"', answer.text)
        self.assertNotIn("bad key", answer.text)
        self.assertNotIn("hirehi", self.config()[0])
        self.scanner.process = Mock()
        self.assertIn("Идёт обход", self.save().text)
        self.assertEqual(self.save("/hirehi/key/delete").status_code, 400)

    def test_shown_and_hidden_jobs_follow_the_rules_without_requests(self):
        self.save(key=KEY)
        site = HireHi(job(1, "QA <Lead>"), job(2, "QA Уфа", "офис Уфа", location="Уфа", where=["Russia"]), job(3, "QA Лондон", "офис Лондон", location="Лондон"))
        with closing(jobwatch.open_db(self.db_path)) as db, patch.object(hirehi.requests, "post", side_effect=site):
            run = db.execute("INSERT INTO runs (started_at) VALUES (datetime('now'))").lastrowid
            hirehi.sync(db, KEY, self.config()[0]["hirehi"], run)
            db.execute("INSERT INTO checks (run_id, company, source, found, verified) VALUES (?, 'HireHi', 'hirehi', 3, 1)", (run,))
            db.commit()
        shown, hidden = self.get("/hirehi"), self.get("/hirehi/hidden")
        self.assertIn("QA &lt;Lead&gt;</a>, <strong>новая</strong>", shown)
        self.assertNotIn("QA Лондон", shown)
        self.assertIn("Россия: офис и гибрид", hidden)
        self.assertIn("Остальные страны: офис и гибрид", hidden)
        self.save(other_office="show")
        self.assertIn("QA Лондон", self.get("/hirehi"))

    def test_scan_starts_only_with_a_working_key(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "t"
        with patch.object(self.scanner, "start", return_value=True) as start:
            self.assertEqual(self.save("/hirehi/scan", only="hirehi").headers["Location"], "/hirehi/settings")
            self.save()
            self.counts.side_effect = ValueError("ключ API не подходит или отозван")
            answer = self.save("/hirehi/scan", only="hirehi")
            self.assertEqual(answer.status_code, 400)
            self.assertIn('<p class="notice bad" role="alert">Обход не запущен: ключ API не подходит или отозван.</p>', answer.text)
            start.assert_not_called()
            self.assertIn("ключ не прошёл проверку: ключ API не подходит", self.save(key=KEY).text)
            self.counts.side_effect = None
            self.assertEqual(self.save("/hirehi/scan", only="hirehi").headers["Location"], "/hirehi/settings?done=hirehi_started")
            self.assertEqual(start.call_args.kwargs["only"], "hirehi")


if __name__ == "__main__":
    unittest.main()
