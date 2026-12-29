# Scanning reference

How the scanner finds jobs, how to help it on a difficult site, and what it remembers between runs.

- [Configuration](#configuration)
- [How a page is read](#how-a-page-is-read)
- [Recipes](#recipes)
- [Writing recipes with Claude Code](#writing-recipes-with-claude-code)
- [Tracking changes](#tracking-changes)
- [HireHi](#hirehi)

## Configuration

The scanner looks for `jobwatch.local.yml` in the current directory and falls back to `jobwatch.yml`. Use `--config` to select a different file. The selected file supplies the entire configuration.

Keywords are case-insensitive and match at word boundaries. A job is included when its title matches at least one keyword. The digest has only the matches that no earlier digest included; the [web admin](deployment.md#web-admin) lists every current match.

If a site is unavailable, the scanner continues with the remaining companies and exits with status 1.

## How a page is read

For a supported job board, the scanner reads the board's public API, or for PeopleForce its job list page, and ignores `title_selector`:

| Board | Address to put in the configuration |
| --- | --- |
| Ashby | `jobs.ashbyhq.com/<company>` |
| Greenhouse | `boards.greenhouse.io/<company>` or `job-boards.greenhouse.io/<company>` |
| Lever | `jobs.lever.co/<company>` |
| Workday | `<tenant>.wdN.myworkdayjobs.com/<site>` |
| BambooHR | `<company>.bamboohr.com/careers` |
| PeopleForce | `<company>.peopleforce.io/careers` |

If a company's careers page embeds a Greenhouse, Lever, or Ashby board, the scanner notices the board when the page loads it and from then on reads the board's API instead of the page.

On other sites, the scanner opens the page in headless Chromium:

- It checks links, headings, and buttons by default. To target a specific job title element, set the company's `title_selector` to a CSS selector.
- It follows links to the full job list, clicks `Load more`, and follows `Next` buttons or `rel="next"` links, collecting matches at each step. If a button changes nothing, the scanner keeps the jobs it has, and the digest says so.
- It reads job lists from the JSON responses the page loads, which adds jobs that the page keeps hidden, such as those behind tabs or collapsed sections. A JSON list counts only when its field name, or the request path for generic fields such as `data`, mentions jobs, vacancies, positions, openings, postings, or careers.

For a job list embedded in an iframe, use the iframe URL.

## Recipes

When the automatic scan misses jobs on a site, describe how to reveal its full list in a recipe. Save it in the `recipes` directory as the company name in lowercase, with each run of other characters replaced by `-`. For example, `Acme Corp` uses `recipes/acme-corp.yml`. Use `--recipes` to choose a different directory. A company on a supported job board ignores its recipe.

```yaml
titles: .vacancy-card h3          # the job titles; required
expect_count: '#vacancies-total'  # optional: an element with the total number of jobs
no_jobs: 'p:has-text("No open roles")'  # optional: the message a page shows when it has no openings
steps:                            # optional, run in order
  - click_each: '[role="tab"]'    # click every match once, such as department tabs
  - click_each: details > summary # or collapsed sections
  - click_until_gone: button:has-text("Load more")
  - scroll_to_end: .vacancy-card  # scroll until no more cards load
```

Selectors use [Playwright syntax](https://playwright.dev/docs/locators), so CSS and `:has-text()` both work. The scanner collects titles after the page loads and after every click or scroll.

If `expect_count` is set and the recipe collects a different number of titles, the digest reports both numbers. If `no_jobs` is set, a page that shows that message has no openings; a page with neither titles nor the message fails the check. A recipe that is invalid or that fails is reported as a failed check for that company.

## Writing recipes with Claude Code

If [Claude Code](https://claude.com/claude-code) is installed and signed in, it can write a recipe for you:

```sh
.venv/bin/jobwatch recipe "Acme Corp"
```

Claude Code opens the company's page in a headless browser through the [Playwright MCP server](https://github.com/microsoft/playwright-mcp), which `npx` downloads on first use (Node.js 20 or later). It gets the browser tools and no others, so it cannot run commands or edit files.

The scanner then tests the proposed recipe. It saves the recipe only if the recipe:

- collects at least one job, or finds the page's no-openings message;
- matches `expect_count` when set;
- finds at least as many jobs as Claude Code counted.

Otherwise, the scanner tells Claude Code what went wrong and asks again, up to `--attempts` times (3 by default). If the site refuses the page with an HTTP error, such as a rate limit, the scanner stops without asking again. Each attempt may spend up to `--budget` US dollars (2 by default). If the company already has a recipe, Claude Code is asked to fix it. Review the saved file before relying on it.

### Requests made by a scan

A scan can also ask Claude Code by itself. This happens when `claude` is installed, `CLAUDE_CODE_OAUTH_TOKEN` (create one with `claude setup-token`) or `ANTHROPIC_API_KEY` is set, and the scan cannot confirm a company's job list, or a recipe Claude Code wrote during an earlier scan stops working: it collects no jobs, or fewer than `expect_count`.

A scan asks about each page without a recipe once, whatever the outcome. It asks to fix a recipe only if there were fewer than two requests about that page in the last seven days; if the fix fails, the old recipe stays. A scan asks about at most five pages. With three attempts per page and up to $2 per attempt, one scan can spend at most $30. These limits are fixed; to turn the requests off, leave both variables unset.

The recipes are saved in `agent-recipes` next to the state database; a recipe of the same name in the recipes directory takes precedence, and scans never ask to change it. When no recipe is found, the digest says so under **Ошибки** (Errors), with the number of attempts and the reason. The log has every request. A request is remembered only when the digest is delivered, so a dry run asks again.

## Tracking changes

The scanner keeps its state in `jobwatch.db`, an SQLite file in the current directory that is created on the first run. Use `--db` to choose a different file. A dry run or a failed delivery saves nothing, so its jobs stay marked as new.

The digest has the jobs that no earlier digest included, then the failed checks and other problems under **Ошибки** (Errors). It is one Telegram message, unless it exceeds Telegram's limit: then it continues in the next one. If a site returns less than half the positions of its previous successful check from the same source, the digest warns that the source may need attention.

The **Подходящие** (Matching) tab of the **Сайты компаний** (Company sites) page in the web admin lists every match that is open now, the newest first. If a company's last check failed, the tab keeps the jobs of its last successful check and says when that was.

The **Системный лог** (System log) page marks a site whose job list cannot be confirmed: no supported job board, recipe, `title_selector`, or JSON job list found it, so the jobs come only from guessing at links and headings, and some matches may not be jobs. Adding a recipe usually confirms the list.

## HireHi

A scan can also search the catalog of [HireHi](https://hirehi.ru), a job aggregator, through its API. It needs a PRO subscription and an API key with the **Вакансии** (Jobs) permission. Set it up on the [HireHi page of the web admin](deployment.md#hirehi), or in the configuration file with the key in `HIREHI_API_KEY`:

```yaml
hirehi:
  enabled: true
  words: [qa, sdet, automation, test engineer]
  countries:
    - {country: Россия, remote: false, office: false}
    - {country: Португалия, remote: true, office: true}
  other: {remote: true, office: false}
```

Each entry of `words` is a separate search over the whole catalog, and a job must contain every word of the entry, in any order, in its title or company name. The `keywords` for company pages do not apply here.

`countries` and `other` are the only reason to hide a job. `true` shows remote jobs, or office and hybrid ones, in that country; `other` covers every country not listed. Country names are HireHi's own, in Russian. In doubt a job is shown: one open to several countries needs only one that is allowed, and a job with no known place is never hidden. An office job that names a city outside the listed countries follows `other`.

### What a scan reads

- A new word reads the last 7 days. Its jobs go only to the admin, and the digest says how many there are.
- After that, a scan reads from two days before the word's last successful scan, however long ago that was. Only jobs not seen before are news.
- HireHi does not name the country of an office job, or of a remote job without one. The scan finds it by repeating the search with HireHi's country filter, once per listed country, and only when there are new jobs to place. Countries whose rule equals `other` are not asked about.
- When HireHi asks to slow down, the scan waits as long as it says, up to 15 minutes per request.
- If anything fails, the scan keeps nothing it read from HireHi, reports the reason, and reads the same days next time. Company pages are not affected.

Whenever a scan covers HireHi, the digest says so, even with no new jobs. It lists up to 30 new jobs; the rest are in the admin. A job that a company page also lists can appear twice.
