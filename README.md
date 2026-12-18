# Twitter Summary Agent

A daily **don't-miss digest** of tweets from the accounts you follow on X/Twitter.

It reuses your logged-in Chrome session (Playwright), scrapes recent tweets (everything since
your last digest, at least 24 hours) from your following list (minus any accounts you've
excluded), and — by default — scores every tweet with a local LLM (Ollama `gemma4:e4b`) to
surface the handful worth your time (the **radar** style), each with a one-line *why it matters*.
It delivers the result by email, Telegram, and as a saved HTML file. Everything is configurable
through a small web UI (including three older summary-style alternatives).

Architecture is inspired by the [inquiro](../poddebugger/inquiro) multi-agent framework:
a shared **State** object flows through a pipeline of role-agents
(`Collector → Filter → Summarizer → Reporter`), and each stage is snapshotted so a run
can be replayed or debugged without re-scraping.

## Features

- 🌐 **Browser-based collection** — no API key; reuses your Chrome X session (cookies decrypted locally).
- 🔑 **Two ways to provide the X session** — `import-profile` (decrypts Chrome cookies via the host keyring) or, for containers/no-keyring, upload a browser cookie export on the **Session** page (`import-cookies`). Built-in **session status + test**.
- 📋 **Following-list scraping** with a per-account **exclude list** (blocklist).
- 🧠 **Local LLM summarization** via Ollama (`gemma4:e4b`) — private, free.
- 📡 **Radar digest (default)** — scores every tweet 0–10 on "would you regret missing it?", keeps only the top picks, and writes one punchy *why-it-matters* line each. A **sanity gate** drops any support/spam/off-topic pick the scorer let slip; your ⭐ important accounts get a reserved section. Ruthless selection over coverage.
- 📰 **Four digest styles** — **radar** (default), themed newsletter, per-account summaries, or ranked highlights.
- 🧩 **Two clustering modes** — one-prompt LLM grouping, or embedding-based clustering (`nomic-embed-text`).
- 🧵 **Thread stitching** — merges an author's rapid self-replies into one item before summarizing.
- ♻️ **Re-run any past run** — replay captured tweets (no re-scrape) with a different style, clustering, model, or topics; per-run detail page shows what each run did.
- ⭐ **Important accounts** — mark VIP accounts to color-highlight their tweets (with a legend), guarantee they appear, and float them to the top; ⭐-marked in Telegram.
- 🎚️ **Per-account tweet limits** — cap how many tweets to capture for specific accounts (others use the global default).
- 🔖 **Bookmark drip**: each morning it checks your X bookmarks and sends a few to Telegram. Each one has a TL;DR, the whole thread (it opens the post's page), the reading time, an **Open ↗** button and ✅ Read / ⏰ Later / 🗑 Drop buttons. On the first run the whole pile is scored "still worth reading today?" against your topics and 👍/👎 votes. The drip then serves your newest unseen bookmark plus the best-scored ones. Older bookmarks that score low are archived (kept, not deleted). Later snoozes a bookmark for 3 days, and the third Later archives it. `/bookmarks` in the bot sends one more on demand, and `python main.py bookmarks [--dry-run]` runs the drip by hand. Nothing is changed on X.
- 📧 **Email + Telegram + saved HTML** delivery.
- ⚙️ **Web config UI** (FastAPI + HTML) backed by **SQLite**.
- ⏰ **Built-in scheduler** (APScheduler, in-process) — either one daily run, or a decoupled **collect (every few hours) → live "Today" draft → evening delivery** pipeline so the portal shows the day as it builds up while email/Telegram still goes out once a day. The daily send fires at your configured time in a **configurable timezone** (not the container's UTC clock). The collect/draft intervals are **anchored to local midnight** (so restarts don't reset the clock) and **jittered ±20 min** so the scrape cadence looks human. The evening delivery **waits for any in-flight scrape** to finish rather than skipping itself, so a collision with the collect schedule can't drop a day's send. The collector early-stops on already-seen tweets so frequent scraping stays light. CLI: `ingest` / `process` / `deliver`.
- 📜 **Activity log** — an **Activity** page logging every background-schedule cycle — both **collection** (scrape) and **processing** (live-draft refresh) — with status, trigger (schedule vs manual), and counts, plus the **next run time** for each. Includes idle cycles that found nothing new, so the real cadence is visible. Each draft refresh links to the **interim digest it rendered**, so you can revisit the digest as it looked at any point in the day — not just the current draft.
- 🔁 **Crash-resilient runs** — every stage is snapshotted, so a run that fails after scraping can be **resumed** without re-scraping.
- 🗄️ **Raw tweet archive** — every collected tweet (pre-filter) is stored for later analysis, surviving filtering and failures.
- 🗑️ **Run management** — delete a run and all of its data (tweets, archive rows, digest, snapshots) from the CLI or UI.
- 📈 **Trends dashboard** — a **Trends** page (and dashboard sparkline) charting tweets & engagement over time (Chart.js), an account leaderboard, top tweets, **recurring topics** tracked across runs via title embeddings, and a weekly **"This week in your feed"** LLM retrospective. Backfill with `python main.py trends-rebuild`.

## Quick start

```bash
# 1. Install
pip install -e .
playwright install chromium          # real Chrome is auto-used if installed

# 2. Initialize the database
python main.py init-db

# 3. Import your X session from Chrome (be logged into X in Chrome first)
python main.py import-profile

# 4. Run once on demand (add --max-accounts N to test quickly)
python main.py run

# 5. Or start the web UI + daily scheduler
python main.py serve   # then open http://localhost:8000
```

See **[QUICKSTART.md](QUICKSTART.md)** for the full 5-minute setup.

Bootstrap secrets (SMTP creds, Ollama URL/model) live in `.env` (see `.env.example`).
Everything else — schedule, excluded accounts, topics, digest style — is edited in the UI
and stored in SQLite.

> **Auth note:** On Linux, Chrome encrypts cookies with a desktop-keyring key, so a scripted
> login or a copied profile gets flagged ("temporarily limited"). Instead, `import-profile`
> decrypts your X cookies locally and reuses that session. Rerun it if cookies expire.

## Run in a container (Podman / Docker)

The container runs the web UI + scheduler. For a **pure-Podman** setup (no host Chrome/keyring),
start it, open the **Session** page, and upload a browser cookie export — `import-cookies` writes
the session into the writable `auth/` mount. Or, on a host with Chrome, run `import-profile` first
and the container reuses it. The `auth/` mount is read-write so the UI can write the session.

```bash
# On the host, once:
./venv/bin/python main.py import-profile      # creates auth/storage_state.json
cp .env.example .env                           # set SMTP / Telegram if wanted

# Then build + run with Podman:
./run-podman.sh             # or: ./run.sh deploy   (same thing, via the launcher menu)
# → UI at http://localhost:8765   (set APP_PORT=… to change it)

# Or with compose (podman-compose or docker compose):
podman-compose up -d        # docker compose up -d
```

Uses **host networking** so the container reaches Ollama on the host at `localhost:11434`.
Keep Ollama running on the host with the models pulled. Re-run `import-profile` on the host
when the X session expires; the read-only `auth/` mount picks it up. Follow logs with
`./run.sh logs`; one-off run: `podman exec twitter-summary-agent python main.py run`.

**Data lives separately from the project.** The container keeps its own DB, run snapshots, and
digests in `~/.local/share/twitter-summary-agent` (override with `TSA_DATA_DIR`), so it never
writes the same SQLite file as a host `serve`. It starts empty (schema auto-created). Check auth
with `podman exec twitter-summary-agent python main.py collect --max-accounts 2`. To seed it from
your own data later, stop the container and copy your data in:

```bash
podman stop twitter-summary-agent
cp -a data/. ~/.local/share/twitter-summary-agent/    # carries config + runs + archive
./run-podman.sh
```

> **Launcher:** `./run.sh` is an interactive menu (and pass-through) for every `main.py`
> command plus container ops — `./run.sh deploy` builds + (re)deploys, `./run.sh logs` tails
> the container.

## Tests

```bash
pip install -e ".[dev]"
pytest -q
```
Unit tests cover the JSON parser, Telegram formatter/chunking, filter, thread stitcher,
summarizer styles (incl. malformed-index hardening), embedding clusterer, per-account limit
resolution, snapshot round-trip / resume planning, the raw archive, and run deletion — no
network or LLM calls (all mocked; DB-touching tests use an isolated in-memory engine).

## Documentation

- [QUICKSTART.md](QUICKSTART.md) — 5-minute setup, command reference, troubleshooting.
- [ARCHITECTURE.md](ARCHITECTURE.md) — components, data flow, agent pipeline, DB schema.
- [ROADMAP.md](ROADMAP.md) — phased build plan and status.
- [SETUP.md](SETUP.md) — detailed install, session import, and configuration guide.

## Status

✅ Feature-complete (all 5 phases). Import session → scrape → filter → summarize → render →
email/save — either as one daily run or split into a **collect → live draft → evening deliver**
pipeline, all configurable via the web UI. See [ROADMAP.md](ROADMAP.md).

## Disclaimer

Browser scraping of X is unofficial and may break when X changes its UI, and may be subject
to X's Terms of Service. Use a session you're comfortable automating. Selectors are isolated
in one module so breakage is a one-file fix.
