import argparse
import io
import json
import logging
import re
import tempfile
import unittest
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import yaml

import jobwatch


NEW = "<b>🆕 Новые вакансии</b>\n\n"
NONE = "Новых вакансий нет."


def link(url, title):
    return f'• <a href="{url}">{title}</a>'


class ScanTest(unittest.TestCase):
    def test_digest_and_debug_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("""companies:
  - {name: Offline, url: 'https://offline.test'}
  - {name: Example, url: 'https://example.test/jobs'}
keywords: [QA, Test]
telegram: {chat_id: 123}
""")
            args = argparse.Namespace(config=config, dry_run=False, debug=True, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
            with patch.object(jobwatch, "sync_playwright") as driver, patch.object(jobwatch, "telegram_call") as send, patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test"), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                page = driver.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value
                page.locator.return_value.filter.return_value.count.return_value = 0
                page.locator.return_value.count.return_value = 0
                page.url = "https://example.test/jobs"
                page.goto.side_effect = [ValueError("offline"), None, None]
                page.locator.return_value.evaluate_all.return_value = [
                    ("Senior QA", ""), ("Senior QA", "https://example.test/1"),
                    ("QA Analyst", ""), ("Equal", ""), (" TEST ", "https://example.test/2"),
                ]
                page.screenshot.side_effect = lambda path, **kwargs: path.write_bytes(b"PNG")
                self.assertEqual(jobwatch.scan(args), 1)
                digest, listing, detail = send.call_args_list
                self.assertEqual(digest.args[2]["text"], NEW + "<b>Example</b>\n" + link("https://example.test/1", "Senior QA") + "\n"
                                 + link("https://example.test/jobs", "QA Analyst") + "\n\n<b>Ошибки</b>\nOffline — ошибка проверки")
                self.assertEqual(digest.args[2]["parse_mode"], "HTML")
                self.assertEqual([listing.args[1], detail.args[1]], ["sendDocument", "sendDocument"])

    def test_scan_events_tell_what_happened(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("""companies:
  - {name: Offline, url: 'https://offline.test'}
  - {name: Example, url: 'https://jobs.lever.co/example'}
keywords: [QA]
telegram: {chat_id: 123}
""")
            args = argparse.Namespace(config=config, dry_run=False, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
            boards = [ValueError("ATS API request failed: HTTP 503 (https://offline.test)"), [("QA Lead", "https://e.test/1"), ("Designer", "https://e.test/2")]]
            with patch.object(jobwatch, "sync_playwright"), patch.object(jobwatch, "ats_jobs", side_effect=boards), \
                    patch.object(jobwatch, "telegram_call", side_effect=ValueError("Telegram sendMessage: ConnectTimeout")), \
                    patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test", JOBWATCH_LOG="json", JOBWATCH_SCAN_ID="S1", JOBWATCH_SCAN_TRIGGER="schedule"), \
                    self.assertLogs("jobwatch") as logged, redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(ValueError, "ConnectTimeout"):
                jobwatch.scan(args)
        started, offline, example, part = records = [record.__dict__ for record in logged.records]
        self.assertEqual({tuple(record["jobwatch.scan"].values()) for record in records}, {("S1", "schedule")})
        self.assertEqual([record["event.action"] for record in records], ["scan.started", "company.checked", "company.checked", "digest.part"])
        self.assertEqual((offline["levelname"], offline["event.outcome"]), ("ERROR", "failure"))
        self.assertIn("HTTP 503", offline["jobwatch.problem"])
        self.assertEqual((example["jobwatch.source"], example["jobwatch.found"], example["jobwatch.matched"]), ("ats", 2, 1))
        # Nothing was delivered or saved, so the log keeps the digest.
        self.assertIn("QA Lead", part["jobwatch.digest"]["text"])
        self.assertEqual(part["event.outcome"], "failure")
        self.assertEqual(out.getvalue(), "")

    def test_json_line_keeps_cyrillic_and_fits_a_docker_line(self):
        out = io.StringIO()
        with redirect_stderr(out), patch.dict("os.environ", JOBWATCH_LOG="json"), patch.object(jobwatch, "log", logging.Logger("test")), \
                patch.dict(jobwatch.SCAN, {"scan": {"id": "S1"}}, clear=True):
            jobwatch.setup_logging()
            jobwatch.event("digest.part", "Отчёт", digest={"text": "Ж" * 4000}, found=2, problem=None)
        line = out.getvalue()
        record = json.loads(line)
        self.assertLess(len(line.encode()), 16 * 1024)
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual((record["message"], record["log.level"], record["service"]["name"], record["event"]["action"]),
                         ("Отчёт", "info", "jobwatch", "digest.part"))
        self.assertEqual(record["jobwatch"], {"scan": {"id": "S1"}, "digest": {"text": "Ж" * 4000}, "found": 2})

    def test_request_errors_name_the_cause_without_the_url(self):
        failed = requests.HTTPError("https://api.telegram.org/botSECRET/x", response=Mock(status_code=503))
        self.assertEqual(jobwatch.request_problem(failed), "HTTP 503")
        with patch.object(jobwatch.requests, "post", side_effect=requests.ConnectTimeout("https://api.telegram.org/botSECRET/x")), \
                self.assertRaises(ValueError) as raised:
            jobwatch.telegram_call("SECRET", "sendMessage", {})
        self.assertEqual(str(raised.exception), "Telegram sendMessage: ConnectTimeout")

    def test_digest_has_only_new_jobs_and_names_each_company_once(self):
        digest = jobwatch.digest_text([
            (False, "Alpha", "QA One", "https://a.test/1"),
            (True, "Beta", "QA & <Ops>", "https://b.test/?a=1&b=2"),
            (False, "Alpha", "QA Two", "https://a.test/2"),
            (True, "Alpha", "QA Three", "https://a.test/3"),
        ], ["Gamma — ошибка проверки"])
        self.assertEqual(digest, NEW
                         + "<b>Beta</b>\n" + link("https://b.test/?a=1&amp;b=2", "QA &amp; &lt;Ops&gt;") + "\n\n"
                         + "<b>Alpha</b>\n" + link("https://a.test/3", "QA Three")
                         + "\n\n<b>Ошибки</b>\nGamma — ошибка проверки")

    def test_long_digest_continues_in_more_messages_and_loses_nothing(self):
        jobs = [(True, f"Company {n // 3}", "QA & Test", f"https://example.test/{n}") for n in range(300)]
        with patch.object(jobwatch, "telegram_call") as send, self.assertLogs("jobwatch"):
            jobwatch.send_digest("token", "1", jobwatch.digest_text(jobs, ["Gamma — ошибка проверки"]))
        parts = [call.args[2]["text"] for call in send.call_args_list]
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), 4096)
            self.assertEqual(part.count("<a "), part.count("</a>"))
        for _, _, title, url in jobs:
            self.assertEqual("".join(parts).count(f'"{url}"'), 1)
        self.assertTrue(parts[-1].endswith("Gamma — ошибка проверки"))

    def test_scan_asks_the_agent_once_about_each_unreadable_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("""companies:
  - {name: Example, url: 'https://example.test/jobs'}
  - {name: Other, url: 'https://other.test/jobs'}
keywords: [QA]
telegram: {chat_id: 123}
""")
            args = argparse.Namespace(config=config, dry_run=False, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
            answers = [([("QA Engineer", "https://example.test/1", True), ("Designer", "https://example.test/2", True)], 2, "2 jobs"),
                       ValueError("Claude Code failed: not logged in")]
            with patch.object(jobwatch, "sync_playwright") as driver, patch.object(jobwatch, "telegram_call") as send, \
                    patch.object(jobwatch, "write_recipe", side_effect=answers) as agent, \
                    patch.object(jobwatch.shutil, "which", return_value="/bin/claude"), \
                    patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test", CLAUDE_CODE_OAUTH_TOKEN="token"), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                page = driver.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value
                page.locator.return_value.filter.return_value.count.return_value = 0
                page.locator.return_value.count.return_value = 0
                page.url = "https://example.test/jobs"
                page.locator.return_value.evaluate_all.return_value = [("Build the future of QA", "")]
                self.assertEqual(jobwatch.scan(args), 0)
                digest = send.call_args.args[2]["text"]
                self.assertIn("<b>Example</b>\n" + link("https://example.test/1", "QA Engineer") + "\n\n<b>Other</b>", digest)
                self.assertNotIn("Example — рецепт", digest)
                self.assertNotIn("Designer", digest)
                self.assertTrue(digest.endswith("<b>Ошибки</b>\n"
                                                "Other — рецепт не подобран, попыток: 1. Claude Code failed: not logged in"))
                self.assertEqual(agent.call_args_list[0].args[3], Path(tmp) / "agent-recipes" / "example.yml")
                jobwatch.scan(args)
                self.assertEqual(agent.call_count, 2)
                self.assertNotIn("рецепт не подобран", send.call_args.args[2]["text"])

    def test_scan_has_the_agent_fix_its_own_stale_recipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("companies:\n  - {name: Example, url: 'https://example.test/jobs'}\nkeywords: [QA]\ntelegram: {chat_id: 123}\n")
            args = argparse.Namespace(config=config, dry_run=False, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
            for directory in ("recipes", "agent-recipes"):
                (Path(tmp) / directory).mkdir()
            (Path(tmp) / "agent-recipes" / "example.yml").write_text("titles: .job\n")
            lead, tester = ("QA Lead", "https://example.test/1", True), ("QA Engineer", "https://example.test/2", True)

            def run(collected, fixed=(None, 3, "no luck"), status=0):
                with patch.object(jobwatch, "sync_playwright"), patch.object(jobwatch, "telegram_call") as send, \
                        patch.object(jobwatch, "run_recipe", side_effect=[collected]), \
                        patch.object(jobwatch, "write_recipe", return_value=fixed) as agent, \
                        patch.object(jobwatch.shutil, "which", return_value="/bin/claude"), \
                        patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test", CLAUDE_CODE_OAUTH_TOKEN="token"), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(jobwatch.scan(args), status)
                return agent.call_count, send.call_args.args[2]["text"]

            # Working recipes, a page with no openings and a counter that shows too few are left alone.
            for healthy in (([lead], 2, 2), ([lead], 2, None), ([], 0, 0), ([lead], 3, 2)):
                self.assertEqual(run(healthy)[0], 0)
            asked, digest = run(([lead], 1, 2), ([lead, tester], 2, "2 jobs"))
            self.assertEqual(asked, 1)
            self.assertIn("QA Engineer", digest)
            self.assertNotIn("Ошибки", digest)
            # A failed repair keeps the old recipe's jobs and says what is wrong.
            asked, digest = run(([lead], 1, 2))
            self.assertEqual(asked, 1)
            self.assertNotIn("QA Lead", digest)  # reported before
            self.assertIn("рецепт не подобран, попыток: 3. no luck", digest)
            self.assertIn("рецепт собрал 1 позиций из 2", digest)
            # Two requests in a week are the limit; later the page may be asked about again.
            self.assertEqual(run(([], 0, None))[0], 0)
            with closing(jobwatch.open_db(args.db)) as db:
                db.execute("UPDATE runs SET started_at = datetime('now', '-8 days')")
                db.commit()
            asked, digest = run(jobwatch.NoJobsError("No jobs collected"), status=1)
            self.assertEqual(asked, 1)
            self.assertIn("Example — ошибка проверки", digest)
            self.assertEqual(run(([], 0, None), ([tester], 1, "1 job"))[0], 1)
            # The user's own recipe is never replaced.
            with closing(jobwatch.open_db(args.db)) as db:
                db.execute("DELETE FROM agent_runs")
                db.commit()
            (Path(tmp) / "recipes" / "example.yml").write_text("titles: .mine\n")
            asked, digest = run(([lead], 1, 2))
            self.assertEqual(asked, 0)
            self.assertIn("рецепт собрал 1 позиций из 2", digest)

    def test_embedded_boards(self):
        cases = {
            "https://boards-api.greenhouse.io/v1/boards/toloka/jobs?content=true": "https://job-boards.greenhouse.io/toloka",
            "https://job-boards.eu.greenhouse.io/embed/job_board?for=veeam&b=x": "https://job-boards.greenhouse.io/veeam",
            "https://api.lever.co/v0/postings/airslate?mode=json": "https://jobs.lever.co/airslate",
            "https://api.eu.lever.co/v0/postings/acme": "https://jobs.eu.lever.co/acme",
            "https://jobs.ashbyhq.com/salmon-group?embed=js": "https://jobs.ashbyhq.com/salmon-group",
            "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams": None,
            "https://jobs.ashbyhq.com/salmon-group/9f1c": None,
            "https://cdn.ashbyprd.com/frontend_non_user/x.js": None,
        }
        self.assertEqual({url: jobwatch.embedded_board(url) for url in cases}, cases)

    def test_scan_reads_an_embedded_board_through_its_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("companies:\n  - {name: Example, url: 'https://example.test/jobs'}\nkeywords: [QA]\ntelegram: {chat_id: 123}\n")
            args = argparse.Namespace(config=config, dry_run=False, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
            board = [("QA Engineer", "https://jobs.lever.co/example/1"), ("Designer", "https://jobs.lever.co/example/2")]

            def collect(page, company, pattern):
                handler = next(call.args[1] for call in page.on.call_args_list if call.args[0] == "request")
                handler(Mock(url="https://api.lever.co/v0/postings/example?mode=json"))
                raise ValueError("После нажатия список вакансий не изменился")

            boards = lambda url: board if url == "https://jobs.lever.co/example" else None
            with patch.object(jobwatch, "sync_playwright"), patch.object(jobwatch, "collect", side_effect=collect) as scraped, \
                    patch.object(jobwatch, "ats_jobs", side_effect=boards), patch.object(jobwatch, "telegram_call") as send, \
                    patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test"), redirect_stdout(io.StringIO()):
                self.assertEqual(jobwatch.scan(args), 0)
                self.assertEqual(send.call_args.args[2]["text"], NEW + "<b>Example</b>\n" + link(*reversed(board[0])))
                jobwatch.scan(args)
                self.assertEqual(scraped.call_count, 1)
                self.assertEqual(send.call_args.args[2]["text"], NONE)

    def test_full_list_link_load_more_and_next(self):
        page = Mock()
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.filter.return_value.locator.return_value.all.return_value = []
        base = "https://company.test"
        start, board, second = base, base + "/jobs", base + "/jobs?page=2"
        rows = {start: [], board: [["QA One", base + "/one"]], second: [["QA Three", ""]]}
        more = Mock()
        def expand(**kwargs):
            rows[board] = rows[board] + [["QA Two", base + "/two"]]
        more.click.side_effect = expand

        def visit(url, **kwargs):
            page.url = url
            return None
        page.goto.side_effect = visit
        page.locator.return_value.evaluate_all.side_effect = lambda *_: rows[page.url]

        def action(page, visited):
            if page.url == start:
                return Mock(), board
            if page.url == board and len(rows[board]) == 1:
                return more, None
            if page.url == board:
                return Mock(), second
            return None
        with patch.object(jobwatch, "next_listing_control", side_effect=action):
            result, found, verified, _ = jobwatch.collect(page, {"url": start}, re.compile("QA"))
        self.assertEqual((found, verified), (3, False))
        self.assertEqual(result, [
            ("QA One", base + "/one", True), ("QA Two", base + "/two", True),
            ("QA Three", second, False),
        ])

    def test_state_marks_new_jobs_and_count_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("companies:\n  - {name: Example, url: 'https://example.test/jobs'}\nkeywords: [QA]\ntelegram: {chat_id: 123}\n")

            def run(jobs, found, dry_run=False, verified=True):
                args = argparse.Namespace(config=config, dry_run=dry_run, debug=False, only=None, db=Path(tmp) / "state.db", recipes=Path(tmp) / "recipes")
                out = io.StringIO()
                with patch.object(jobwatch, "sync_playwright"), patch.object(jobwatch, "collect", return_value=(jobs, found, verified, False)), \
                        patch.object(jobwatch, "telegram_call"), patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test", JOBWATCH_LOG=""), redirect_stdout(out):
                    self.assertEqual(jobwatch.scan(args), 0)
                return out.getvalue().strip()

            one, two = ("QA One", "https://example.test/1", True), ("QA Two", "https://example.test/2", True)
            item = lambda job: "<b>Example</b>\n" + link(job[1], job[0])
            self.assertEqual(run([one], 10), NEW + item(one))
            self.assertEqual(run([two], 2, dry_run=True),
                             NEW + item(two) + "\n\n<b>Ошибки</b>\nExample — проверьте источник: было 10 позиций, стало 2")
            # The dry run did not save QA Two, so it is still new.
            self.assertEqual(run([one, two], 9), NEW + item(two))
            self.assertEqual(run([two], 9), NONE)

            # An unconfirmed list is shown on the results page, not in the digest.
            self.assertEqual(run([], 9, verified=False), NONE)
            self.assertEqual(run([], 9), NONE)
            # A recipe that replaces the page guess counts only jobs, so its smaller count is no drop.
            recipes = Path(tmp) / "recipes"
            recipes.mkdir()
            (recipes / "example.yml").write_text("titles: .job\n")
            with patch.object(jobwatch, "run_recipe", return_value=([], 2, None)):
                self.assertEqual(run([], 9), NONE)

    def test_json_job_lists(self):
        jobs = lambda data, url: list(jobwatch.json_jobs(data, url))
        page = {"pageProps": {"data": {
            "vacancies": [{"id": 1, "title": "QA", "careers_url": "https://x.test/o/qa", "locations": [{"name": "Remote"}]}],
            "blogPosts": [{"title": "QA tips", "url": "https://x.test/blog/1"}],
        }}}
        self.assertEqual(jobs(page, "https://x.test/_next/data/v1/vacancies.json"), [("QA", "https://x.test/o/qa")])
        directus = {"data": [{"name": "QA", "slug": "qa", "image_url": "/qa.png"}]}
        self.assertEqual(jobs(directus, "https://admin.x.test/items/Vacancies"), [("QA", "")])
        self.assertEqual(jobs(directus, "https://admin.x.test/items/Footer"), [])
        self.assertEqual(jobs({"data": {"what_to_expect__items": [{"title": "QA"}]}}, "https://admin.x.test/items/Jobs_Home"), [])
        self.assertEqual(jobs({"jobs": [{"title": "QA", "absolute_url": "/jobs/1"}]}, "https://x.test/api/jobs/"), [("QA", "https://x.test/jobs/1")])

    def test_json_jobs_fill_in_what_the_page_hides(self):
        page = Mock()
        page.url = "https://company.test/jobs"
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.evaluate_all.return_value = [["QA One", "https://company.test/1"]]
        response = Mock(headers={"content-type": "application/json"}, url="https://company.test/api/jobs")
        response.json.return_value = {"jobs": [
            {"title": "QA One", "url": "/1?ref=api"}, {"title": "QA Two", "url": "/2"}, {"title": "QA Three"}, {"title": "Designer"},
        ]}
        page.goto.side_effect = lambda *args, **kwargs: page.on.call_args.args[1](response)
        with patch.object(jobwatch, "next_listing_control", return_value=None):
            jobs, found, verified, _ = jobwatch.collect(page, {"url": page.url}, re.compile("QA"))
        self.assertTrue(verified)
        self.assertEqual(jobs, [
            ("QA One", "https://company.test/1", True), ("QA Two", "https://company.test/2", True),
            ("QA Three", "https://company.test/jobs", False),
        ])
        self.assertEqual(found, 4)

    def test_recipe_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(jobwatch.load_recipe(tmp, "Acme Corp"))
            Path(tmp, "acme-corp.yml").write_text("titles: .job\nsteps:\n  - click_each: '[role=tab]'\n")
            self.assertEqual(jobwatch.load_recipe(tmp, "Acme Corp")["steps"], [{"click_each": "[role=tab]"}])
            for bad in ["steps: []", "titles: .job\nsteps:\n  - evaluate: alert(1)", "titles: .job\nexpect_count: 5", "titles: [.job"]:
                Path(tmp, "acme-corp.yml").write_text(bad)
                with self.assertRaises(ValueError):
                    jobwatch.load_recipe(tmp, "Acme Corp")

    def test_recipe_opens_tabs_sections_and_load_more(self):
        html = """<p id="total">Open positions: 6</p>
<button role="tab" onclick="show('a')">Engineering</button><button role="tab" onclick="show('b')">Support</button>
<div id="panel"></div>
<details><summary>Operations</summary><a class="job" href="/3">QA Three</a></details>
<div id="list"></div><button id="more" onclick="more()">Load more</button>
<script>
const tabs = {a: '<a class="job" href="/1">QA One</a><a class="job" href="/5">Designer</a>', b: '<span class="job">QA Two</span>'};
function show(tab) { document.getElementById('panel').innerHTML = tabs[tab]; }
let page = 0;
function more() {
  document.getElementById('list').insertAdjacentHTML('beforeend', ['<a class="job" href="/4">QA Four</a>', '<a class="job" href="/6">Backend</a>'][page++]);
  if (page == 2) document.getElementById('more').hidden = true;
}
</script>"""
        recipe = {"titles": ".job", "expect_count": "#total", "steps": [
            {"click_each": "[role=tab]"}, {"click_each": "details > summary"}, {"click_until_gone": "#more"},
        ]}
        with jobwatch.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.route("https://jobs.test/**", lambda route: route.fulfill(content_type="text/html", body=html))
            jobs, found, expected = jobwatch.run_recipe(page, {"url": "https://jobs.test/careers"}, recipe, re.compile("QA"))
            browser.close()
        self.assertEqual(sorted(jobs), [
            ("QA Four", "https://jobs.test/4", True), ("QA One", "https://jobs.test/1", True),
            ("QA Three", "https://jobs.test/3", True), ("QA Two", "https://jobs.test/careers", False),
        ])
        self.assertEqual((found, expected), (6, 6))

    def test_animated_counter_and_unrelated_next_button(self):
        jobs = '<h3><a href="/jobs/1">QA One</a></h3><h3><a href="/jobs/2">Designer</a></h3>'
        pages = {
            "https://jobs.test/counter": f'''<b id="total">0</b><div class="jobs">{jobs}</div><button id="more">Load more</button><script>
document.getElementById('more').onclick = event => {{ event.target.remove(); document.getElementById('total').textContent = 2; }}</script>''',
            "https://jobs.test/carousel": jobs + "<button>Next</button>",
            "https://jobs.test/nothing": "<button>Next</button>",
        }
        recipe = {"titles": ".jobs a", "expect_count": "#total", "steps": [{"click_until_gone": "#more"}]}
        clock = iter(range(0, 10000, 6))  # skips the ten-second wait for the list to change
        with jobwatch.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.route("https://jobs.test/**", lambda route: route.fulfill(content_type="text/html", body=pages[route.request.url]))
            counted = jobwatch.run_recipe(page, {"url": "https://jobs.test/counter"}, recipe, re.compile("QA"))
            with patch.object(jobwatch.time, "monotonic", side_effect=lambda: next(clock)):
                kept = jobwatch.collect(page, {"url": "https://jobs.test/carousel", "title_selector": "h3"}, re.compile("QA"))
                with self.assertRaisesRegex(ValueError, "не изменился"):
                    jobwatch.collect(page, {"url": "https://jobs.test/nothing", "title_selector": "h3"}, re.compile("QA"))
            browser.close()
        self.assertEqual(counted[1:], (2, 2))
        self.assertEqual(kept, ([("QA One", "https://jobs.test/jobs/1", True)], 2, False, True))

    def test_recipe_for_a_page_without_openings(self):
        recipe = {"titles": "#roles a", "no_jobs": 'p:has-text("No open roles")', "steps": []}
        pages = {"https://jobs.test/empty": '<div id="roles"></div><p>No open roles right now</p>',
                 "https://jobs.test/hiring": '<div id="roles"><a href="/1">QA Engineer</a></div>',
                 "https://jobs.test/changed": '<ul class="roles"><li>QA Engineer</li></ul>'}
        with jobwatch.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.route("https://jobs.test/**", lambda route: route.fulfill(content_type="text/html", body=pages[route.request.url]))
            empty = jobwatch.run_recipe(page, {"url": "https://jobs.test/empty"}, recipe, re.compile("QA"))
            hiring = jobwatch.run_recipe(page, {"url": "https://jobs.test/hiring"}, recipe, re.compile("QA"))
            # The message is gone but the titles selector no longer matches: an error, not a quiet zero.
            with self.assertRaisesRegex(ValueError, "No jobs collected"):
                jobwatch.run_recipe(page, {"url": "https://jobs.test/changed"}, recipe, re.compile("QA"))
            browser.close()
        self.assertEqual(empty, ([], 0, 0))
        self.assertEqual(hiring, ([("QA Engineer", "https://jobs.test/1", True)], 1, None))

    def test_cookie_banner_is_refused(self):
        banner = """<div id="{id}" style="position:fixed;inset:0"><p>We use cookies</p>
<button onclick="document.title='accepted'">Allow all cookies</button>
<button onclick="document.title='rejected'; this.parentNode.remove()">{reject}</button></div>"""
        with jobwatch.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            titles = []
            for html in (banner.format(id="cookie-consent", reject="Reject all cookies"),
                         banner.format(id="cookieBanner", reject="Отклонить"),
                         banner.format(id="cookie-consent", reject="Settings"), "<h1>No banner</h1>"):
                page.set_content(html)
                jobwatch.reject_cookies(page)
                titles.append(page.title())
            browser.close()
        self.assertEqual(titles, ["rejected", "rejected", "", ""])

    def test_agent_recipe_is_tested_before_saving(self):
        answers = [
            {"titles": ".nothing", "steps": [], "jobs_seen": 2, "notes": "first try"},
            {"titles": ".job", "steps": [{"action": "click_until_gone", "selector": "#more"}], "jobs_seen": 2, "notes": "Load more."},
        ]
        calls = []

        def claude(command, **kwargs):
            calls.append(command)
            return Mock(stdout=json.dumps({"is_error": False, "structured_output": answers[len(calls) - 1], "total_cost_usd": 0.1}), stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("companies:\n  - {name: Acme Corp, url: 'https://acme.test/careers'}\nkeywords: [QA]\n")
            args = argparse.Namespace(config=config, recipes=Path(tmp) / "recipes", company="Acme Corp", attempts=3, budget=1.0)
            tested = [([], 0, None), ([("QA", "https://acme.test/1", True), ("Designer", "https://acme.test/2", True)], 2, None)]
            with patch.object(jobwatch.subprocess, "run", side_effect=claude), patch.object(jobwatch, "sync_playwright") as driver, \
                    patch.object(jobwatch, "run_recipe", side_effect=tested), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                driver.return_value.__enter__.return_value.chromium.executable_path = "/chromium"
                self.assertEqual(jobwatch.make_recipe(args), 0)
            saved = yaml.safe_load((Path(tmp) / "recipes" / "acme-corp.yml").read_text())
        self.assertEqual(saved, {"titles": ".job", "steps": [{"click_until_gone": "#more"}]})
        first, second = calls
        self.assertEqual(first[first.index("--tools") + 1], "")
        self.assertEqual(first[first.index("--allowedTools") + 1], "mcp__playwright")
        self.assertIn("Testing it failed: it collected no jobs", second[second.index("-p") + 1])

    def test_agent_stops_when_the_site_refuses_the_page(self):
        answer = {"titles": ".job", "steps": [], "jobs_seen": 2, "notes": ""}
        claude = lambda command, **kwargs: Mock(stdout=json.dumps({"is_error": False, "structured_output": answer, "total_cost_usd": 0.1}))
        refused = ValueError("HTTP 429 (https://acme.notion.site/Jobs)")
        with tempfile.TemporaryDirectory() as tmp, patch.object(jobwatch.subprocess, "run", side_effect=claude) as asked, \
                patch.object(jobwatch, "run_recipe", side_effect=refused), redirect_stderr(io.StringIO()):
            result = jobwatch.write_recipe({"name": "Acme", "url": "https://acme.notion.site/Jobs"}, Mock(), "/chromium",
                                           Path(tmp) / "acme.yml", 3, 1.0)
        self.assertEqual(result, (None, 1, "HTTP 429 (https://acme.notion.site/Jobs) ($0.10)"))
        self.assertEqual(asked.call_count, 1)

    def test_agent_accepts_a_page_without_openings(self):
        answer = {"titles": "#roles a", "no_jobs": "p.empty", "steps": [], "jobs_seen": 0, "notes": "Not hiring."}
        claude = lambda command, **kwargs: Mock(stdout=json.dumps({"is_error": False, "structured_output": answer, "total_cost_usd": 0.1}))
        with tempfile.TemporaryDirectory() as tmp, patch.object(jobwatch.subprocess, "run", side_effect=claude), \
                patch.object(jobwatch, "run_recipe", return_value=([], 0, 0)), redirect_stderr(io.StringIO()):
            result = jobwatch.write_recipe({"name": "Acme", "url": "https://acme.test/jobs"}, Mock(), "/chromium",
                                           Path(tmp) / "acme.yml", 3, 1.0)
            saved = yaml.safe_load((Path(tmp) / "acme.yml").read_text())
        self.assertEqual(result, ([], 1, "0 jobs, $0.10. Not hiring."))
        self.assertEqual(saved, {"titles": "#roles a", "no_jobs": "p.empty", "steps": []})

    def test_missing_listing_fails(self):
        page = Mock()
        page.goto.side_effect = [Mock(status=429, ok=False)]
        page.url = "https://example.test/jobs?__cf_chl_rt_tk=long-token"
        with self.assertRaisesRegex(ValueError, r"^HTTP 429 \(https://example.test/jobs\)$"):
            jobwatch.visit(page, "https://example.test/jobs")

    def test_ats_boards(self):
        responses = {
            "https://api.ashbyhq.com/posting-api/job-board/linear": {"jobs": [{"title": "QA", "jobUrl": "https://a/1"}]},
            "https://boards-api.greenhouse.io/v1/boards/gitlab/jobs": {"jobs": [{"title": "QA", "absolute_url": "https://g/1"}]},
            "https://api.eu.lever.co/v0/postings/acme?mode=json": [{"text": "QA", "hostedUrl": "https://l/1"}],
            "https://acme.bamboohr.com/careers/list": {"result": [{"id": 7, "jobOpeningName": "QA"}]},
        }
        pages = [[{"title": f"Job {i}", "externalPath": f"/job/{i}"} for i in range(20)], [{"title": "QA", "externalPath": "/job/qa"}]]
        get = lambda url, **_: Mock(json=lambda: responses[url])
        post = lambda url, json, **_: Mock(json=lambda: {"total": 21, "jobPostings": pages[json["offset"] // 20]})
        with patch.object(jobwatch.requests, "get", side_effect=get), patch.object(jobwatch.requests, "post", side_effect=post) as sent:
            self.assertEqual(jobwatch.ats_jobs("https://jobs.ashbyhq.com/linear"), [("QA", "https://a/1")])
            for board in ("https://job-boards.greenhouse.io/gitlab", "https://job-boards.eu.greenhouse.io/gitlab"):
                self.assertEqual(jobwatch.ats_jobs(board), [("QA", "https://g/1")])
            self.assertEqual(jobwatch.ats_jobs("https://jobs.eu.lever.co/acme"), [("QA", "https://l/1")])
            for board in ("https://acme.bamboohr.com/careers", "https://acme.bamboohr.com"):
                self.assertEqual(jobwatch.ats_jobs(board), [("QA", "https://acme.bamboohr.com/careers/7")])
            workday = jobwatch.ats_jobs("https://acme.wd5.myworkdayjobs.com/en-US/careers")
            self.assertEqual(len(workday), 21)
            self.assertEqual(workday[-1], ("QA", "https://acme.wd5.myworkdayjobs.com/careers/job/qa"))
            self.assertEqual(sent.call_args.args[0], "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/careers/jobs")
        self.assertIsNone(jobwatch.ats_jobs("https://example.test/jobs"))
        with patch.object(jobwatch.requests, "get", return_value=Mock(json=lambda: {"wrong": []})):
            with self.assertRaisesRegex(ValueError, "Unexpected ATS"):
                jobwatch.ats_jobs("https://jobs.ashbyhq.com/linear")

    def test_peopleforce_board_reads_every_page(self):
        pages = {
            1: '<a href="/careers">Careers</a><a class="tw-stretched-link" href="/careers/v/1-qa">QA &amp; <b>Test</b></a>',
            2: '<a class="tw-stretched-link" href="/careers/v/2-sdet">SDET</a>',
            3: '<a class="tw-stretched-link" href="/careers/v/2-sdet">SDET</a>',  # past the end: the last page again
        }
        get = lambda url, params, **_: Mock(text=pages[params["page"]])
        with patch.object(jobwatch.requests, "get", side_effect=get) as sent:
            self.assertEqual(jobwatch.ats_jobs("https://acme.peopleforce.io/careers"), [
                ("QA & Test", "https://acme.peopleforce.io/careers/v/1-qa"), ("SDET", "https://acme.peopleforce.io/careers/v/2-sdet"),
            ])
        self.assertEqual(sent.call_count, 3)

    def test_counted_all_jobs_link(self):
        self.assertRegex("All jobs\n44", jobwatch.MORE)

    def test_config_precedence(self):
        template = Path("jobwatch.yml").read_text()
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("jobwatch.yml").write_text(template)
            self.assertEqual(jobwatch.load_config()["companies"][0]["name"], "Linear")
            Path("jobwatch.local.yml").write_text(template.replace("Linear", "Local"))
            self.assertEqual(jobwatch.load_config()["companies"][0]["name"], "Local")
            self.assertEqual(jobwatch.load_config("jobwatch.yml")["companies"][0]["name"], "Linear")

    def test_example_config(self):
        self.assertEqual(jobwatch.load_config("jobwatch.yml")["companies"][0]["name"], "Linear")
