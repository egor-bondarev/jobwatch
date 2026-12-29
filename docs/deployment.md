# Running Jobwatch

Telegram delivery, the web admin, scheduling, and Docker.

- [Environment variables](#environment-variables)
- [Telegram](#telegram)
- [Web admin](#web-admin)
- [Docker](#docker)
- [Releases](#releases)

## Environment variables

| Variable | Used by | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | `scan`, `serve` | The bot that sends the digest |
| `TELEGRAM_CHAT_ID` | `scan` | The chat that receives it, unless the configuration sets `telegram.chat_id` |
| `JOBWATCH_ADMIN_PASSWORD` | `serve` | The admin password; `serve` does not start without it |
| `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` | `scan`, `serve` | Optional: lets scans [ask Claude Code for recipes](scanning.md#requests-made-by-a-scan) |
| `HIREHI_API_KEY` | `scan`, `serve` | Optional: the [HireHi](scanning.md#hirehi) API key; a key saved in the web admin takes its place |
| `TZ` | `serve` in a container | The time zone of the schedule |

## Telegram

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, and follow the prompts. It replies with the bot token. Anyone who has the token controls the bot, so keep it out of chats and Git.
2. Open a chat with your new bot and press **Start**.
3. In your terminal, run this command, paste the token, and press Enter. The token is not shown or saved in the shell history:

   ```sh
   read -rs TELEGRAM_BOT_TOKEN && export TELEGRAM_BOT_TOKEN
   ```

4. In the same terminal, print the IDs of the chats that wrote to the bot:

   ```sh
   curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getUpdates" | grep -o '"chat":{"id":-\{0,1\}[0-9]*' | sort -u
   ```

   If nothing is printed, send the bot any message and run the command again.

5. Put the number in `telegram.chat_id` in `jobwatch.local.yml`:

   ```yaml
   telegram:
     chat_id: "123456789"
   ```

6. Run the scan in the same terminal:

   ```sh
   .venv/bin/jobwatch scan
   ```

You can also set the token in `telegram.bot_token`, or name a different environment variable in `telegram.bot_token_env`. `TELEGRAM_CHAT_ID` sets the chat ID when the configuration does not.

Add `--only sites` or `--only hirehi` to scan just one of the two.

Add `--debug` to receive PNG screenshots of the job list and each matching job that has its own page. For jobs without a separate page, the digest includes the exact title and a link to the list.

To scan on a schedule, run the web admin, or add the command to cron using absolute paths to the executable and configuration file. Make sure the cron process has access to the bot token and chat ID.

## Web admin

`jobwatch serve` runs the web admin and the scan schedule in one process. The admin has three pages:

- **Сайты компаний** (Company sites): every matching job that is open now, the newest first, and the settings: companies, keywords, and, for HireHi too, the Telegram chat ID and the days and times to scan.
- **HireHi**: jobs from [HireHi](#hirehi) and its settings.
- **Системный лог** (System log): the last scan by source, failures first. If it covered only the sites or only HireHi, the last scan of the other follows.

Each settings tab starts a scan of its own source or a full scan. The schedule always runs a full scan. Each scan runs `jobwatch scan` as a child process, so Chromium runs only while a scan does. The settings are stored in the state database, next to the scan history.

```sh
JOBWATCH_ADMIN_PASSWORD=... TELEGRAM_BOT_TOKEN=... .venv/bin/jobwatch serve
```

![The settings page: the next scan, keywords, and the company table](admin-settings.png)

The page listens on `127.0.0.1:8090` by default; use `--host` and `--port` to change that. It asks for the password in `JOBWATCH_ADMIN_PASSWORD` (any user name). It does not use HTTPS, so expose it only on a network you trust. The bot token is read from `TELEGRAM_BOT_TOKEN` and is never stored or shown on the page. To start from an existing configuration, open **Сайты компаний**, then **Настройки** (Settings), and paste the YAML file under **Импорт из YAML** (Import from YAML); a `bot_token` in it is ignored.

Scan times use the local time zone of the process. If the admin was not running at a scheduled time, it scans once when it starts again. A scan still running at a scheduled time, such as one started from the page a minute earlier, counts for that time if it is a full scan. After a scan of one source, the scheduled scan still runs. Settings cannot be saved while a scan runs.

`/healthz` answers without a password.

The page is built for a desktop browser in a light theme. Adding and deleting keyword and company rows, and searching and sorting tables, need JavaScript; nothing changes until you save. Lists open under their field in browsers with customizable selects, such as Chrome 135 and later; others show the system menu.

### HireHi

The **HireHi** page searches [HireHi](scanning.md#hirehi). Save the companies and keywords under **Сайты компаний** first, then open **Настройки** (Settings) on the HireHi page, paste the API key, and save. Saving a key checks it and shows how many jobs each word found in the last week. The checkbox at the top adds HireHi to scheduled and full scans; **Запустить обход HireHi** (Scan HireHi) works without it, and starts only if HireHi accepts the key.

To replace the key, paste a new one and save. **Удалить ключ** (Delete the key) removes it.

The page never shows a saved key. The key is kept as plain text in the state database, apart from the other settings, and saving it makes the database readable only by its owner. Anyone who can read the database or its backups can read the key.

The other two tabs list the jobs of the last 30 days that the country table shows, and those it hides, with the reason. Changing the table changes both tabs at once, without a request to HireHi.

## Docker

The published image is built for Linux/amd64. Set `JOBWATCH_ADMIN_PASSWORD` and `TELEGRAM_BOT_TOKEN` in your shell, then run:

```sh
docker run -d --name jobwatch --platform linux/amd64 -p 127.0.0.1:8090:8090 -e TZ=Asia/Tashkent \
  -e JOBWATCH_ADMIN_PASSWORD -e TELEGRAM_BOT_TOKEN -v jobwatch-data:/data \
  ghcr.io/egor-bondarev/jobwatch:main
```

This publishes the admin on `127.0.0.1` only. To open it from other devices on a trusted network, use `-p 8090:8090`.

To build the image yourself, run `docker build -t jobwatch .` and use `jobwatch` as the image name.

The settings and the state are kept in `/data/jobwatch.db` on the `jobwatch-data` volume. Recipes are read from `/data/recipes`, and the recipes scans ask Claude Code for are kept in `/data/agent-recipes`. The image includes Claude Code, Node.js, and the Playwright MCP server; scans use them only if a Claude token or API key is passed.

To run one scan from a file instead, override the entry point:

```sh
docker run --rm -i --platform linux/amd64 -e TELEGRAM_BOT_TOKEN -e TELEGRAM_CHAT_ID -v jobwatch-data:/data \
  --entrypoint jobwatch ghcr.io/egor-bondarev/jobwatch:main \
  scan --db /data/jobwatch.db --recipes /data/recipes --config /dev/stdin --dry-run < jobwatch.local.yml
```

To write one recipe in Docker, pass the token and override the entry point:

```sh
docker run --rm -i --platform linux/amd64 -e CLAUDE_CODE_OAUTH_TOKEN -v jobwatch-data:/data \
  --entrypoint jobwatch ghcr.io/egor-bondarev/jobwatch:main \
  recipe --recipes /data/agent-recipes --config /dev/stdin "Acme Corp" < jobwatch.local.yml
```

## Releases

Each push to `main` builds the image, runs the tests inside it, and publishes it to GHCR as `main` and `sha-<commit>`. The workflow also saves a release manifest that names the image by digest. Deploying a published image is a separate, manual step.

## Logs

Jobwatch logs to stderr, one line per event. The messages are in Russian. By default the lines are plain text. `JOBWATCH_LOG=json`, which the Docker image sets, turns each into a JSON object with [Elastic Common Schema](https://www.elastic.co/docs/reference/ecs) field names; Jobwatch's own fields are under `jobwatch`.

| `event.action` | When |
| --- | --- |
| `scan.started`, `scan.finished`, `scan.exited` | A scan begins, ends, and its process exits with a code |
| `company.checked` | Each company: source, positions found and matched, or the reason it failed |
| `agent.attempt.started`, `agent.attempt.finished`, `agent.finished` | Claude Code looks for a recipe: attempts, cost, result |
| `digest.part` | Each Telegram message, with its full text and whether it was delivered |
| `schedule.skipped`, `schedule.failed` | A scheduled scan did not start, and why |
| `scan.requested` | The scan button, and whether the scan started |
| `hirehi.key`, `hirehi.checked` | The HireHi key was saved or deleted; the result of checking the key, on saving it and before a scan of HireHi alone |
| `settings.saved`, `settings.rejected`, `settings.imported`, `settings.import_rejected` | Changes to the settings: what changed, or why they were refused |
| `auth.failed`, `request.cross_site` | A wrong password, or a form sent from another site |
| `http.request`, `http.failed` | Each request to the admin, except successful `/healthz` checks |
| `job.capture` | A screenshot failed in a `--debug` scan |
| `scan.output` | Text the scan's process printed outside the log |
| `admin.started`, `command.failed` | The admin starts; a command stops on an error |

All events of one scan share `jobwatch.scan.id`. To follow one company or see the failures:

```sh
docker logs jobwatch 2>&1 | jq -c 'select(.jobwatch.company == "Linear")'
docker logs jobwatch 2>&1 | jq -r 'select(."log.level" == "error") | .message'
```

Tokens, the HireHi key, the admin password, the chat ID, headers, query strings of requests to the admin, and form data are not logged.
