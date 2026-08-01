# books-scraping-bot

Looks up books by title and author on a bookstore site and writes them to CSV - as a
CLI for one book, or as a Telegram bot that takes a list and sends the finished CSV
back.

Fetching is tiered: a cheap HTTP request carrying a real browser's TLS fingerprint
(`curl_cffi`) first, escalating to a stealth browser (SeleniumBase UC Mode, headful
under Xvfb) only when the target actually blocks it. Sites are described in YAML.

## Run it

Copy `.env.example` to `.env` first - it is read on startup, and real environment
variables win over it.

```bash
docker compose build                 # the app is baked in; rebuild after editing bot/
docker compose up -d                 # the telegram bot; what deploy.sh starts
docker compose run --rm bot lookup --book "Дюна" --author "Френк Герберт"
```

Or locally:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m bot lookup --book "Дюна" --author "Френк Герберт"
```

```bash
--force-tier http          # skip escalation; all Yakaboo needs
--force-tier browser --screenshot --headed
--annotate --research      # ask the models for a blurb and the extra fields
diagnose --url URL         # what is this site protected by, tier by tier
```

## Commands

```
lookup --book TITLE        --author NAME
                           --site --config --config-dir
                           --force-tier {http,browser}
                           --fresh-profile --profile-dir --screenshot
                           --headed --threshold --results-file
                           --annotate --research

diagnose --url URL         --screenshot --headed

telegram                   (no flags - see TELEGRAM_* in .env.example)

global (either side of the subcommand):
                           --log-level --seed --proxy --data-dir
```

Exit codes - `0` found · `1` no match · `2` config/usage · `3` blocked at every tier
· `4` fetch/driver error. Blocking has its own code because it means the harness
needs tuning, whereas `1` just means the book isn't there.

## Data

| Host       | Container     | Mode       | Holds                                                      |
|------------|---------------|------------|------------------------------------------------------------|
| `./config` | `/app/config` | read-only  | site YAML and prompts - edits need no rebuild              |
| `./data`   | `/data`       | read-write | results CSV, browser profiles, throttle state, screenshots |

## Pointing it at a new site

Add `config/<yoursite>.yaml` and run with `--site <yoursite>`. It needs `name`,
`base_url`, `results`, `roles`, and at least one of `http:` / `browser:`; `detail:` is
optional. `config/yakaboo.yaml` is the worked example, annotated throughout with the
reasoning behind each selector.

`roles:` names which declared field is the title, the author, the link to follow and
the site's own blurb, so scoring and the detail fetch stay out of the business of
knowing a site's field names - and a role pointing at a field that doesn't exist fails
at config load instead of silently matching nothing. The CSV header
(`bot/results.py:COLUMNS`) is a fixed downstream contract, so a new site's fields still
have to be named after the columns they feed.

## Being a good citizen

Rate limiting is on by default and persists to disk between runs; `respect_robots`
defaults to true and is checked once per lookup against the search URL and again
before a detail page; `Retry-After` on a 429 is honoured. Built for low-volume
personal use - check for an official API before scraping.
