import argparse
import io
import re
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import jobwatch


class ScanTest(unittest.TestCase):
    def test_digest_and_debug_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yml"
            config.write_text("""companies:
  - {name: Offline, url: 'https://offline.test'}
  - {name: Example, url: 'https://example.test/jobs'}
keywords: [QA]
telegram: {chat_id: 123}
""")
            args = argparse.Namespace(config=config, dry_run=False, debug=True)
            with patch.object(jobwatch, "sync_playwright") as driver, patch.object(jobwatch, "telegram_call") as send, patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test"), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                page = driver.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value
                page.locator.return_value.filter.return_value.count.return_value = 0
                page.locator.return_value.count.return_value = 0
                page.url = "https://example.test/jobs"
                page.goto.side_effect = [ValueError("offline"), None, None]
                page.locator.return_value.evaluate_all.return_value = [
                    ("Senior QA", ""), ("Senior QA", "https://example.test/1"),
                    ("QA Analyst", ""), ("Equal", ""),
                ]
                page.screenshot.side_effect = lambda path, **kwargs: path.write_bytes(b"PNG")
                self.assertEqual(jobwatch.scan(args), 1)
                digest, listing, detail = send.call_args_list
                self.assertEqual(digest.args[2]["text"], "Offline — ошибка проверки\n\nExample — Senior QA\nhttps://example.test/1\n\nExample — QA Analyst\nhttps://example.test/jobs")
                self.assertEqual([listing.args[1], detail.args[1]], ["sendDocument", "sendDocument"])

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
            result = jobwatch.collect(page, {"url": start}, re.compile("QA"))
        self.assertEqual(result, [
            ("QA One", base + "/one", True), ("QA Two", base + "/two", True),
            ("QA Three", second, False),
        ])

    def test_acronis_fallback_only_for_missing_listing(self):
        page = Mock()
        page.goto.side_effect = [Mock(status=404, ok=False), Mock(status=200, ok=True)]
        jobwatch.visit(page, "https://www.acronis.com/en/careers/jobs/")
        self.assertEqual(page.goto.call_args.args[0], "https://acronis.wd502.myworkdayjobs.com/acronis_careers")
        page.goto.side_effect = [Mock(status=404, ok=False)]
        with self.assertRaisesRegex(ValueError, "404"):
            jobwatch.visit(page, "https://example.test/jobs")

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
