import base64
import io
import re
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import jobwatch
import jobwatch_admin as admin


WEEKDAYS = {"times": ["09:00"], "days": [0, 1, 2, 3, 4]}
CONFIG = {
    "companies": [{"name": "Linear", "url": "https://jobs.ashbyhq.com/linear"}],
    "keywords": ["QA"], "telegram": {"chat_id": "1"}, "schedule": WEEKDAYS,
}


def local(*args):
    return datetime(*args).astimezone()


class ScheduleTest(unittest.TestCase):
    def test_slots_follow_days_and_times(self):
        monday = local(2026, 12, 7, 10, 0)
        self.assertEqual(admin.latest_slot(WEEKDAYS, monday), local(2026, 12, 7, 9, 0))
        self.assertEqual(admin.next_slot(WEEKDAYS, monday), local(2026, 12, 8, 9, 0))
        self.assertEqual(admin.next_slot(WEEKDAYS, local(2026, 12, 12, 10, 0)), local(2026, 12, 14, 9, 0))

    def test_missed_slot_runs_once(self):
        now = local(2026, 12, 7, 10, 0)
        saved = local(2026, 12, 1, 12, 0)
        self.assertTrue(admin.due(CONFIG, saved, local(2026, 12, 4, 9, 0), now))
        self.assertFalse(admin.due(CONFIG, saved, local(2026, 12, 7, 9, 0), now))
        # Saving the settings after a slot does not trigger a scan for it.
        self.assertFalse(admin.due(CONFIG, now - timedelta(minutes=5), None, now))
        self.assertFalse(admin.due(None, None, None, now))

    def test_scan_running_at_a_slot_covers_it(self):
        stamp = lambda moment: moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        started, finished = local(2026, 12, 7, 8, 59), local(2026, 12, 7, 9, 9)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            with closing(jobwatch.open_db(db_path)) as db, db:
                # A manual scan started a minute before the 09:00 slot and ended after it.
                db.execute("INSERT INTO runs (started_at, finished_at) VALUES (?, ?)", (stamp(started), stamp(finished)))
            scanner = admin.Scanner(db_path, Path(tmp) / "recipes")
        self.assertFalse(admin.due(CONFIG, None, scanner.last_attempt, finished))
        # The same while the admin keeps running: the scan's end counts, not only its start.
        scanner.last_attempt = started
        with patch.object(admin.os, "unlink"):
            scanner._follow(Mock(stdout=[], wait=Mock(return_value=0)), "config.json")
        self.assertFalse(admin.due(CONFIG, None, scanner.last_attempt, datetime.now(timezone.utc)))

    def test_schedule_is_checked_and_normalized(self):
        self.assertEqual(admin.check_schedule({"times": ["18:30", "9:00", "09:00"], "days": [4, 0]}),
                         {"times": ["09:00", "18:30"], "days": [0, 4]})
        for schedule in ({"times": ["25:00"], "days": [0]}, {"times": ["09:00"], "days": []}, {"times": [], "days": [0]}):
            with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                admin.check_schedule(schedule)


class FormTest(unittest.TestCase):
    def form(self, companies, **fields):
        """Table rows in order, as the browser sends them: every row has a name, a url and a selector."""
        base = {"keyword": ["QA", " SDET ", "", "Test Automation"], "times": "09:00, 18:30", "chat_id": " 42 "}
        rows = {"name": [c[0] for c in companies], "url": [c[1] for c in companies],
                "selector": [c[2] if len(c) > 2 else "" for c in companies]}
        return {key: value if isinstance(value, list) else [value] for key, value in {**base, **rows, **fields}.items()}

    def test_rows_become_companies(self):
        config, problems = admin.parse_form(self.form(
            [("Linear", "https://jobs.ashbyhq.com/linear"), ("Acme", "https://acme.test/jobs", "a h3"), ("", "")],
            day=["0", "2"]), {"telegram": {"chat_id": "old"}})
        self.assertEqual(problems, [])
        self.assertEqual([c["name"] for c in config["companies"]], ["Linear", "Acme"])
        self.assertEqual(config["companies"][1]["title_selector"], "a h3")
        self.assertEqual(config["keywords"], ["QA", "SDET", "Test Automation"])
        self.assertEqual(config["schedule"], {"times": ["09:00", "18:30"], "days": [0, 2]})
        self.assertEqual(config["telegram"], {"chat_id": "42"})

    def test_problems_are_listed_in_page_order(self):
        _, problems = admin.parse_form(self.form(
            [("Linear", "jobs.ashbyhq.com"), ("", "https://x.test"), ("Same", "https://a.test"), ("same", "https://b.test")],
            keyword=["", " "]), {})
        self.assertEqual([field for field, _ in problems], ["keyword_0", "url_0", "name_1", "name_3", "day_0"])

    def test_deleted_rows_are_gone(self):
        config, _ = admin.parse_form(self.form([("Acme", "https://acme.test")], day="0"),
                                     {"companies": [{"name": "Linear", "url": "https://jobs.ashbyhq.com/linear"}]})
        self.assertEqual([c["name"] for c in config["companies"]], ["Acme"])

    def test_import_keeps_the_schedule_and_drops_the_token(self):
        config, had_token = admin.import_yaml(
            "companies: [{name: A, url: 'https://a.test', extra: 1}]\nkeywords: [QA]\n"
            "telegram: {bot_token: secret, chat_id: 7}\n", CONFIG)
        self.assertTrue(had_token)
        self.assertEqual(config["companies"], [{"name": "A", "url": "https://a.test"}])
        self.assertEqual(config["telegram"], {"chat_id": "7"})
        self.assertEqual(config["schedule"], WEEKDAYS)


class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "state.db"
        self.scanner = admin.Scanner(db_path, Path(tmp.name) / "recipes")
        handler = type("TestHandler", (admin.Handler,), {"db_path": db_path, "scanner": self.scanner, "password": "pw"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.db_path = db_path

    def post(self, path, data, origin=None):
        return requests.post(self.url + path, data=data, auth=("owner", "pw"), allow_redirects=False,
                             headers={"Origin": origin or self.url}, timeout=5)

    def test_password_and_same_origin_are_required(self):
        self.assertEqual(requests.get(self.url + "/healthz", timeout=5).status_code, 200)
        self.assertEqual(requests.get(self.url + "/", timeout=5).status_code, 401)
        self.assertEqual(requests.get(self.url + "/", auth=("owner", "nope"), timeout=5).status_code, 401)
        self.assertIn("Jobwatch", requests.get(self.url + "/", auth=("owner", "pw"), timeout=5).text)
        self.assertEqual(self.post("/scan", {}, origin="http://evil.test").status_code, 403)

    def test_requests_are_logged_without_secrets(self):
        with self.assertLogs("jobwatch") as logged:
            requests.get(self.url + "/settings?done=saved", auth=("owner", "pw"), timeout=5)
            requests.get(self.url + "/healthz", timeout=5)
            requests.get(self.url + "/", timeout=5)
            requests.get(self.url + "/", auth=("owner", "wrong-pw"), timeout=5)
            self.post("/settings", {"chat_id": "secret-chat"}, origin="http://evil.test")
            time.sleep(0.1)  # the server thread writes its line after the response
        self.assertEqual([(r.__dict__["event.action"], r.__dict__.get("http.response.status_code")) for r in logged.records], [
            ("http.request", 200), ("http.request", 401), ("auth.failed", None), ("http.request", 401),
            ("request.cross_site", None), ("http.request", 403)])
        everything = str([record.__dict__ for record in logged.records])
        for secret in ("secret-chat", "pw", "Basic", "done=saved"):
            self.assertNotIn(secret, everything)

    def test_owner_actions_are_logged(self):
        form = {"name": "Linear", "url": "https://jobs.ashbyhq.com/linear", "selector": "", "keyword": "QA",
                "times": "09:00", "day": "0", "chat_id": "secret-chat"}
        broken = "companies: [\ntelegram: {bot_token: 'secret-token'"
        with self.assertLogs("jobwatch") as logged, patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test"), \
                patch.object(self.scanner, "start", side_effect=[True, False]):
            self.post("/settings", form)
            self.post("/settings", {**form, "url": "https://linear.app/careers", "keyword": ["QA", "SDET"]})
            self.post("/settings", {**form, "url": "linear.app"})
            self.assertEqual(self.post("/import", {"yaml": broken}).status_code, 400)
            self.post("/scan", {})
            self.assertEqual(self.post("/scan", {}).headers["Location"], "/settings?done=busy")
        actions = [record for record in logged.records if record.__dict__["event.action"] != "http.request"]
        self.assertEqual([record.__dict__["event.action"] for record in actions], [
            "settings.saved", "settings.saved", "settings.rejected", "settings.import_rejected", "scan.requested", "scan.requested"])
        first, second = (record.__dict__["jobwatch.changes"] for record in actions[:2])
        self.assertEqual(first, {"companies_added": ["Linear (https://jobs.ashbyhq.com/linear)"], "keywords_added": ["QA"],
                                 "schedule": "Пн в 09:00", "chat_id_changed": True})
        self.assertEqual(second, {"companies_changed": ["Linear: https://jobs.ashbyhq.com/linear → https://linear.app/careers"],
                                  "keywords_added": ["SDET"]})
        self.assertEqual([record.__dict__["jobwatch.accepted"] for record in actions[4:]], [True, False])
        everything = str([record.__dict__ for record in logged.records])
        self.assertNotIn("secret-chat", everything)
        self.assertNotIn("secret-token", everything)

    def test_skipped_slot_is_logged_once(self):
        with closing(jobwatch.open_db(self.db_path)) as db:
            admin.save_settings(db, {**CONFIG, "schedule": {"times": ["00:00"], "days": list(range(7))}, "telegram": {"chat_id": "1"}})
            db.execute("UPDATE settings SET saved_at = '2026-01-01 00:00:00'")
            db.commit()
        with self.assertLogs("jobwatch") as logged, patch.dict("os.environ", TELEGRAM_BOT_TOKEN=""):
            skipped = admin.run_due_scan(self.db_path, self.scanner)
            self.assertEqual(admin.run_due_scan(self.db_path, self.scanner, skipped), skipped)
        self.assertEqual(len(logged.records), 1)
        self.assertIn("не задан токен бота", logged.output[0])
        with patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test"), patch.object(self.scanner, "start", return_value=True) as start:
            admin.run_due_scan(self.db_path, self.scanner, skipped)
        self.assertEqual(start.call_args.args[1], "schedule")

    def test_scan_output_stays_json_and_the_page_shows_only_problems(self):
        lines = ['{"log.level":"info","message":"Обход начат"}\n', '{"log.level":"error","message":"Gett: ошибка проверки"}\n',
                 "Segmentation fault\n", "\n"]
        written = io.StringIO()
        with patch.dict("os.environ", JOBWATCH_LOG="json"), redirect_stderr(written), patch.object(admin.os, "unlink"), \
                self.assertLogs("jobwatch") as logged:
            self.scanner._follow(Mock(stdout=lines, wait=Mock(return_value=1)), "config.json")
        self.assertEqual(written.getvalue(), "".join(lines[:2]))
        self.assertEqual([record.getMessage() for record in logged.records], ["Segmentation fault", "Процесс обхода завершён с кодом 1"])
        self.assertEqual(self.scanner.output, "Gett: ошибка проверки\nSegmentation fault\n\n")

    def test_log_opens_on_its_own_page_with_problems_first(self):
        get = lambda path: requests.get(self.url + path, auth=("owner", "pw"), timeout=5).text
        self.assertIn("Обходов ещё не было", get("/log"))
        with closing(jobwatch.open_db(self.db_path)) as db:
            run = db.execute("INSERT INTO runs (started_at) VALUES (datetime('now'))").lastrowid
            db.executemany("INSERT INTO checks (run_id, company, source, found, verified, error) VALUES (?, ?, ?, ?, ?, ?)", [
                (run, "Alpha", "ats", 5, 1, None), (run, "Beta", "dom", 3, 0, None), (run, "Gamma", None, None, None, "Timeout")])
            db.commit()
        page = get("/log")
        self.assertLess(page.index("Gamma"), page.index("Beta"))
        self.assertLess(page.index("Beta"), page.index("Alpha"))
        main = get("/settings")
        self.assertIn('href="/log"', main)
        self.assertNotIn("Alpha", main)

    def test_jobs_tab_lists_open_jobs_and_keeps_those_of_a_failed_check(self):
        get = lambda: requests.get(self.url + "/", auth=("owner", "pw"), timeout=5).text
        self.assertEqual(requests.get(self.url + "/", timeout=5).status_code, 401)
        self.assertIn("Обходов сайтов ещё не было", get())
        with closing(jobwatch.open_db(self.db_path)) as db:
            db.executemany("INSERT INTO runs (id, started_at) VALUES (?, datetime('now'))", [(1,), (2,)])
            db.executemany("INSERT INTO checks (run_id, company, found, error) VALUES (?, ?, ?, ?)", [
                (1, "Alpha", 5, None), (1, "Beta", 5, None), (1, "Removed", 5, None),
                (2, "Alpha", 5, None), (2, "Beta", None, "Timeout")])
            db.commit()
            self.assertIn("Подходящих вакансий сейчас нет", get())
            db.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?, ?)", [
                ("Alpha", "QA Closed", "https://a.test/1", 1, 1), ("Alpha", "QA Open", "https://a.test/2", 1, 2),
                ("Alpha", "QA <New>", "https://a.test/3", 2, 2), ("Alpha", "QA Unsafe", "javascript:alert(1)", 1, 2),
                ("Beta", "QA Beta", "https://b.test/1", 1, 1), ("Removed", "QA Removed", "https://r.test/1", 1, 1)])
            db.commit()
        page = get()
        self.assertLess(page.index("QA &lt;New&gt;"), page.index("QA Open"))
        self.assertEqual(page.count("<strong>новая</strong>"), 1)
        self.assertEqual(page.count("Последняя проверка не удалась"), 1)
        self.assertIn("QA Beta", page)
        self.assertIn('<a href="/" aria-current=page>', page)
        self.assertIn('<a href="/" aria-current="page">', page)  # the sidebar
        self.assertIn('<a href="https://a.test/2" target="_blank" rel="noopener noreferrer">QA Open</a>', page)
        for absent in ("QA Closed", "QA Removed", "javascript:"):
            self.assertNotIn(absent, page)

    def test_settings_are_saved_and_scans_start(self):
        response = self.post("/settings", {"name": "Linear", "url": "https://jobs.ashbyhq.com/linear", "selector": "",
                                           "keyword": "QA", "times": "09:00", "day": "0", "chat_id": "1"})
        self.assertEqual(response.headers["Location"], "/settings?done=saved")
        with closing(jobwatch.open_db(self.db_path)) as db:
            self.assertEqual(admin.load_settings(db)[0]["companies"][0]["name"], "Linear")
        self.assertEqual(self.post("/settings", {"keyword": "QA"}).status_code, 400)
        with patch.object(self.scanner, "start", return_value=True) as start:
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": ""}):
                self.assertEqual(self.post("/scan", {}).headers["Location"], "/settings")
                start.assert_not_called()
                self.assertIn("Обход не запустится: не задан токен бота",
                              requests.get(self.url + "/settings", auth=("owner", "pw"), timeout=5).text)
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test"}):
                self.assertEqual(self.post("/scan", {"only": ""}).headers["Location"], "/settings")
                self.assertIsNone(start.call_args.kwargs["only"])
                self.assertEqual(self.post("/scan", {"only": "sites"}).headers["Location"], "/settings")
                self.assertEqual(start.call_args.kwargs["only"], "sites")
                self.assertEqual(self.post("/scan", {"only": "--debug"}).status_code, 400)
        self.assertEqual(start.call_args.args[0]["keywords"], ["QA"])

    def test_only_a_full_scan_covers_the_schedule(self):
        with patch.object(admin.subprocess, "Popen") as popen, patch.object(admin.threading, "Thread"), patch.object(admin, "event"):
            for only in ("sites", "hirehi", None):
                self.scanner.start(CONFIG, only=only)
                command = popen.call_args.args[0]
                self.assertEqual(command[command.index("--only") + 1] if "--only" in command else None, only)
                self.scanner._follow(Mock(stdout=[], wait=Mock(return_value=0)), command[5])
                self.assertEqual(self.scanner.last_attempt, None if only else self.scanner.finished)

    def test_settings_wait_for_the_scan_to_end(self):
        self.scanner.process = Mock()
        form = {"name": "A", "url": "https://a.test", "selector": "", "keyword": "QA", "times": "09:00", "day": "0", "chat_id": "1"}
        for path, data in (("/settings", form), ("/import", {"yaml": "companies: [{name: A, url: 'https://a.test'}]\nkeywords: [QA]"})):
            answer = self.post(path, data)
            self.assertEqual(answer.status_code, 400)
            self.assertIn(admin.LOCKED, answer.text)

    def test_problems_point_at_their_fields(self):
        page = self.post("/settings", {"name": "Linear", "url": "linear.app", "selector": "", "keyword": "QA",
                                       "times": "09:00", "day": "0"}).text
        self.assertIn('href="#url_0"', page)
        self.assertIn('id="url_0" aria-invalid="true" aria-describedby="url_0-error"', page)
        self.assertIn('id="url_0-error"', page)
        page = self.post("/settings", {"name": "Linear", "url": "https://linear.app", "selector": "", "keyword": "",
                                       "times": "09:00", "day": "0"}).text
        self.assertIn('aria-describedby="keyword_0-error"', page)
        self.assertIn('id="keyword_0-error"', page)


if __name__ == "__main__":
    unittest.main()
