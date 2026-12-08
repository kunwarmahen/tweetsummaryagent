# Architecture

The Twitter Summary Agent borrows the **multi-agent + shared-state** pattern from
[inquiro](../poddebugger/inquiro): a single `DigestRun` state object flows through a
linear pipeline of role-agents. Each agent reads the state, does its job, and writes back.
After every stage the state is snapshotted to `data/` so a run can be inspected or replayed
without re-scraping.

Unlike inquiro (which loops with verify/adjudicate steps for debugging), this is a clean
**linear pipeline** — no investigation loop is needed for summarization.

## Process model

A single FastAPI process does everything:

- Serves the **config UI** (HTML pages).
- Hosts **APScheduler** (started in the FastAPI lifespan) which fires the scheduled phases.
- Exposes **"Run now"** plus **"Collect now" / "Refresh digest" / "Deliver now"** actions that
  trigger the same code paths on demand.

The CLI (`main.py`) can also run any piece headlessly (`init-db`, `login`, `run`, `ingest`,
`process`, `deliver`, `resume`, `delete-run`, `reset-runs`, `archive-backfill`, `serve`).

## Scheduling: collect / process / deliver

The pipeline can run as one daily job or be split into **three independently-scheduled phases**
so the portal shows the day as it builds up while delivery stays once-a-day:

| Phase | When | What it does |
|-------|------|--------------|
| **Collect** (`pipeline.collect`) | every *N* hours (`collection_interval_hours`) | Scrape new tweets → `raw_tweets`. No filter/summary/delivery. The Collector early-stops on already-archived tweets, so frequent runs stay light and avoid re-hammering X. |
| **Process** (`pipeline.refresh_draft`) | every *M* hours (`process_interval_hours`) | Rebuild the **live "Today" draft** digest from the archive window (Filter → Thread → Cluster → Summarize → render). `deliver=False`; **does not** persist tweets. Reuses one open `draft` run row so the portal shows a single growing digest. Uses the same since-last-delivery window as delivery (below). |

Both background phases log a `job_runs` row per fire (even on no-op/error) so each schedule's real
cadence is auditable on the **Activity** page, independent of the `digest_runs`/`draft` row a process
cycle reuses or the `raw_tweets` a collect cycle appends to.
| **Deliver** (`pipeline.deliver`) | once daily (`schedule_hour`/`minute`, in `timezone`) | Re-process the window to be current, **send** (email/Telegram), `_persist_tweets` (commit cross-day dedup), index theme continuity, and finalize the draft → `success`. Restamps the run's `started_at` to the delivery time so it's dated by its send day, not by when the draft first opened. |

The key invariant: **`_persist_tweets` runs only at delivery, never during processing.** So delivery
is the dedup boundary — everything collected since the last delivery is "pending" and shown in every
intraday refresh (a growing daily view, not disjoint slices); delivering flushes it so it won't
repeat tomorrow. Theme continuity is likewise indexed only for the *finalized* (delivered) digest.

**Window = since the last delivery, not a fixed 24h.** `_delivery_window_hours()` sizes the
look-back to span the gap since the last emailed/Telegram send, with `time_window_hours` as a
*floor*. Both `deliver()` and `refresh_draft()` apply it to the archive load **and** the Filter
cutoff, so a tweet collected between two runs can never age out of a fixed window and be silently
dropped. A `min_window_hours` arg forces a wider one-off catch-up (e.g. to recover tweets a past
run dropped); cross-day dedup still prevents re-sending anything already delivered.

**Modes** (`scheduler.reschedule`, re-applied live on settings save):
- *Collection enabled* → the evening job is delivery-from-archive (`_deliver_job`); Collect and
  Process run on their own `IntervalTrigger`s.
- *Collection disabled* (default) → the evening job is the **legacy all-in-one** `run()` (scrape +
  summarize + deliver inline) — unchanged behavior, so single-job setups are unaffected.

**Shared run-lock — scheduled phases *wait*, don't drop.** All pipeline entry points (collect,
process, deliver, run, resume, replay) serialize on a single `pipeline.locks._run_lock` so the scraper,
draft refresh, and the UI "Run now" never touch the DB/archive concurrently. Each *scheduled* phase
acquires it via `_acquire_run_lock(job, wait_seconds, critical=)` with a **bounded wait** so a
collision runs the loser back-to-back instead of skipping it: deliver waits ~30 min (once-daily
critical send), process ~25 min (so the draft is rebuilt *with* the fresh scrape rather than going
stale), collect ~10 min. On timeout they skip and the next fire self-heals (collect early-stops to
catch up; the draft rebuilds from the archive). This is safe because APScheduler runs each job with
`max_instances=1`, so the same phase never overlaps itself — lock contention is *always* between
different phases. A `collect` scrape holds the lock ~20 min and runs every few hours, so it
periodically lands on the evening `CronTrigger` or a process tick; without waiting, that fire would
be silently dropped (the cron has no jobstore and won't retry until the next interval). The manual
`run`/`resume`/`replay` guards still acquire **non-blocking** and skip if busy (the user sees it).
*(Delivery wait added 2026-06-20 after a collect/deliver collision ate a nightly send; collect &
process waits added 2026-06-21.)*

The daily delivery + weekly meta-digest `CronTrigger`s are built with the `timezone` setting
(IANA, default `America/New_York`) so `schedule_hour`/`minute` mean local wall-clock time, not the
container's UTC clock. The Collect/Process `IntervalTrigger`s (`scheduler._interval_trigger`) are
**anchored to local midnight** so their fire grid (e.g. every 2 h → 00:00, 02:00, …) is stable
across restarts — a bare `IntervalTrigger` fires at *now + interval* and resets that clock on every
restart, so a frequently-restarting or sleeping host could starve the job. A ±20-minute `jitter`
then wobbles each fire so the scrape cadence looks human rather than an on-the-hour beacon.

The same `timezone` also drives **display**: stored timestamps stay UTC in the DB, but the UI
renders them in that zone via the `localtime` Jinja filter (dashboard, runs, run detail, trends),
and the Reporter stamps the digest's "Generated by" line using it. The filter caches the zone and
refreshes it on settings save.

## Pipeline

```
Collector ─► Filter ─► [Threader] ─► [Clusterer] ─► Summarizer ─► Reporter
   │           │            │             │              │            │
 Playwright  window      stitch        embedding       Ollama      email +
 scrape      +exclude     threads       grouping        gemma4      Telegram +
 following   +dedup       (optional)    (optional)      themes      saved HTML + DigestRun
```

- **Threader** runs when `stitch_threads` is on — merges an author's rapid self-replies.
- **Clusterer** runs only for `digest_style = themed` **and** `clustering_method = embedding`.
- **Summarizer** branches on `digest_style`: `radar` (default — score, select, one why-line each),
  `themed` (LLM one-prompt or per-embedding-cluster), `per_account` (one summary per account),
  `highlights` (top tweets, one line each).

| Agent | Responsibility |
|-------|----------------|
| **Collector** | Reuse saved browser session; enumerate the following list (minus the blocklist); scrape each account's tweets in the time window (text, timestamp, links, metrics) into the state. **Early-stop dedup** (`skip_known`, on by default): loads the set of already-archived `tweet_id`s and stops scrolling an account once it reaches a known tweet (timelines are newest-first), so it fetches only genuinely new tweets — essential for the every-few-hours collection schedule. **Round-robin coverage** (`collect_cursor`): each run starts where the last one stopped and advances the cursor past the accounts it reached, so a run that ends early never permanently starves the tail of the following list. **Throttle handling:** a run of `_EMPTY_STREAK_LIMIT` (8) consecutive empty timelines triggers a cooldown-and-continue (up to `_MAX_COOLDOWNS`); only sustained emptiness stops the run early — and the cursor then resumes those accounts next time. |
| **Filter** | Drop exclude-keyword hits and empties; keep the effective time window (the since-last-delivery window, not a hard 24h); dedup within batch and against the `tweets` table (cross-day). |
| **Threader** *(optional)* | Merge an author's self-reply chain into one item (text joined, max engagement, `member_ids` kept for dedup). `reply` mode (default) chains tweets flagged `is_self_reply` — accurate and gap-independent; `time` mode falls back to merging within `thread_gap_minutes`. Retweets / undated tweets pass through. |

> **Reply metadata & the `with_replies` timeline.** X's default "Posts" tab hides thread
> continuations (they're replies). So in `reply` mode the Collector scrapes each account's
> `with_replies` timeline, detects the "Replying to @handle" context (via `innerText`), and keeps
> only that author's **originals + self-replies** (dropping conversation parents and replies to
> others). The Threader then chains the self-replies onto their root. Other modes use the cleaner
> Posts tab.
| **Clusterer** *(optional)* | Themed + embedding mode only. Embeds each tweet (`nomic-embed-text`), greedily groups by cosine similarity (pure-Python, no numpy) against running centroids, caps to `max_themes`. Produces tweet groups for the Summarizer to title. |
| **Summarizer** | Branches on `digest_style`. **`radar` (default):** batch-scores every tweet 0–10 ("would you regret missing it?") against the reader's topics (`_score_tweets`), reserves up to `_RADAR_VIP_SLOTS` (3) for important accounts, drops non-VIP tweets below `_RADAR_MIN_SCORE` (5), runs a **sanity gate** (`_radar_sanity_filter` — one cheap call that removes support/spam/off-topic picks the scorer let slip; VIPs spared; fails open), then writes one *why-it-matters* line per pick (`_why_lines`). Each pick is stored as a one-tweet `ThemeCluster` (why-line in `.summary`, model rating in `.score`). `themed`: one `gemma4:e4b` prompt clusters + narrates (index-referenced), or summarizes pre-made embedding clusters. `per_account`: one summary per account (most active first, capped). `highlights`: top tweets by engagement, one line each. Every Ollama call sizes `num_ctx` to the prompt (`_ctx_window`) — Ollama silently truncates oversized prompts, which otherwise collapses a whole-day themed digest to 0 themes; if the single-prompt themed path still yields 0 themes, it falls back to `_summarize_chunked` (batch, then keep the strongest themes). |
| **Reporter** | Resolve theme tweet-IDs to full tweets, apply **important-account** highlighting (`agents/priority.py`: float VIP tweets to the top within/across themes, guarantee orphaned VIP tweets via a synthetic "⭐" section, pass colors + legend to the template), render the newsletter and deliver. For `radar`, `_render_radar` skips the float/guarantee logic (radar orders itself) and renders `web/templates/radar.html` with three sections — hero ("if you read nothing else", top 3 by score) → ⭐ must-follows → radar; otherwise `web/templates/digest.html`. Saves to `data/digests/`, then delivers: email via SMTP (STARTTLS) and Telegram (auto-split, VIPs ⭐-marked; radar sends a 💡 why-line + linked tweet per pick) — each gated on creds + themes + the `deliver` flag. |

## Run lifecycle, snapshots & recovery

Each stage writes a snapshot to `data/runs/<run_id>/` (`1_collected`, `2_filtered`,
`2a_threaded`, `2b_clustered`, `3_summarized`, `4_reported`). These make a run replayable and
power three operations:

- **Raw archive** — immediately after collection, every scraped tweet is appended to `raw_tweets`
  (`pipeline.archive.archive_raw`, idempotent by `tweet_id`). Because it runs before the filter and before
  any later stage can fail, the scrape is never lost even if summarization crashes.
- **Resume** (`pipeline.resume`) — loads the *furthest-along* snapshot for a run and re-runs only
  the remaining stages, reusing the same `digest_runs` row (no re-scrape). The post-collection
  stages are defined once (`_stage_plan`) and shared by `run()` and `resume()`. `_persist_tweets`
  is idempotent so a resume can't double-insert. CLI `resume [id]` / UI "Resume" on failed runs.
- **Delete** (`pipeline.delete_run`) — removes a run and *all* its data: the `digest_runs` row, its
  `tweets` and `raw_tweets`, the saved digest HTML (only if under `data/`), and the snapshot dir.
  Refuses while the run is in progress. CLI `delete-run <id>` / UI "Delete".
- **Reset** (`pipeline.reset_runs`) — start fresh: wipes *all* run data (the `digest_runs`, `tweets`,
  `raw_tweets`, and trends tables — `daily_stats`, `theme_clusters`, `theme_history`, `meta_digests`)
  plus the `data/runs/` snapshots and `data/digests/` HTML, while **keeping** configuration
  (`settings`, `excluded_accounts`, `account_settings`, `topics`). Backs up `agent.db` first and
  refuses while a run is in progress. CLI `reset-runs [--yes] [--no-backup]`.

`backfill_raw_archive()` (CLI `archive-backfill`) seeds `raw_tweets` from existing `1_collected`
snapshots — a one-time historical import for DBs created before the archive existed.

## Browser collection & auth

On Linux, Chrome encrypts cookies with a key held in the desktop keyring. A scripted
Playwright login or a copied profile can't reproduce that key and gets flagged by X
("temporarily limited"). So:

- **Session import** (`main.py import-profile`): decrypts your X/Twitter cookies straight from
  Chrome's cookie DB using `browser_cookie3`, and writes a Playwright `storage_state`
  (`auth/storage_state.json`). No scripted login, nothing for X to flag. Your handle is saved
  to `auth/session_meta.json`. **Host-only** — needs the desktop keyring.
- **Cookie import** (`main.py import-cookies <file>`, or the UI **Session** page): the
  keyring-free / container-friendly path. The user exports their `x.com` cookies with a browser
  extension (Netscape `cookies.txt` or JSON); `agents/cookies.py` parses it, keeps the x.com /
  twitter.com cookies (requiring `auth_token`), and writes the same `storage_state.json`. Because
  the export is already plaintext, no keyring is involved — so it runs **inside the container**.
  `agents/session.py` exposes a status summary and a live login **Test session** check.
- **Runs**: launch a hardened browser (real Google Chrome via `channel="chrome"` when present,
  automation flags dropped, JS fingerprint patched), load the `storage_state`, visit
  `x.com/{handle}`, scroll, and extract `article[data-testid="tweet"]` nodes via in-page JS.
- **Resilience**: all DOM selectors live in one module (`agents/selectors.py`) so X UI changes
  are a one-file fix. Cookies expire periodically → rerun `import-profile`.
- `main.py login` remains as a manual, headed login fallback.

## Runs, replay & history

Every run snapshots its state per stage to `data/runs/{id}/` and records its **parameters** on the
`digest_runs` row (style, clustering, model, time window, topics, account count, and — for a
replay — the `source_run_id`). The UI exposes this:

- **Runs list** — each run links to a detail page; replays are marked.
- **Activity list** (`/activity`) — history of both background schedules (`job_runs`): type
  (collection / draft refresh), status, trigger (schedule vs manual), start time, and per-type
  counts (collect: scraped/new; process: tweets/themes), plus the **next run time** for each
  schedule (`scheduler.next_run_times`). Includes idle cycles that found nothing new, so the real
  cadence is visible (unlike `raw_tweets` or the reused draft row, which hide idle fires). Each
  draft-refresh row links (`/activity/{id}/digest`, containment-guarded to `data/digests/`) to the
  **interim digest it rendered** — frozen in time — so you can revisit the digest as it looked at
  any point in the day, not just the current draft. A **Backfill old snapshots** button
  (`pipeline.backfill_job_runs`) registers on-disk snapshots that predate per-cycle logging:
  it attaches each to the process run that produced it (matched by render time) or, if none,
  adds a `trigger='backfill'` row (counts unrecoverable → shown as "—").
- **Run detail** (`/runs/{id}`) — shows what the run did (params, theme titles/summaries from the
  `3_summarized` snapshot, accounts captured, delivery), the digest, and a **re-run form**.
- **Re-run (replay)** — `replay()` reloads the source run's post-thread snapshot (`2a_threaded` /
  `2_filtered`) and re-runs **clustering → summarize → report** with chosen overrides
  (digest style, clustering method, model, topics). It **does not re-scrape, re-filter, or
  re-persist** (so cross-day dedup can't blank it), creates a **new run** linked via
  `source_run_id`, and leaves delivery **off** unless you opt in. Per-run overrides ride on a
  detached settings namespace (`_to_namespace`) so transient flags like `topics_override`/`deliver`
  don't touch the DB. Failed runs can still be **resumed** from their furthest snapshot.

## Data model (SQLite via SQLModel)

| Table | Purpose |
|-------|---------|
| `settings` | Schedule (+ delivery `timezone`), Ollama model, digest style, time-window, max tweets/themes, include-retweets, exclude-keywords, thread stitching (+ gap), clustering method + embedding model + similarity threshold. |
| `excluded_accounts` | Handles to skip when scraping the following list (the blocklist). |
| `account_settings` | Per-account overrides keyed by handle — `max_tweets` (falls back to `settings.max_tweets_per_account`), plus `important` + highlight `color` for VIP accounts. |
| `topics` | Optional themes to bias/filter toward. |
| `digest_runs` | Run history: timestamp (stored UTC, shown in the configured `timezone`), status, tweet count, error — shown in the UI. |
| `tweets` | Per-run cache of **digested** tweets; enables cross-day dedup and digest archives. |
| `raw_tweets` | Append-only archive of **every** collected tweet (pre-filter), deduped by `tweet_id`; for analysis. Written right after collection, so it survives filtering and failures. |
| `job_runs` | One row per background-schedule cycle — `job` (`collect`/`process`), start/finish, trigger (schedule/manual), status (`ok`/`skipped`/`error`), and two contextual counts (collect: scraped & newly-archived; process: tweets & themes). Written even on no-op or error, so each schedule's cadence is auditable on the **Activity** page. |
| `daily_stats` | Per-UTC-date aggregate over `raw_tweets` (tweets, accounts, likes/RTs, engagement), materialized for the trends charts. Rebuilt wholesale after each real run (idempotent). |
| `theme_clusters` | Persistent cross-run **topic identity** for theme continuity — a label + first/last-seen + appearance count. A theme joins the cluster of its nearest prior theme (single-linkage on title embeddings). |
| `theme_history` | One row per theme of every **original** run (title, summary, member count, engagement, unit title-embedding, `cluster_id`) — the raw material for trends. |
| `meta_digests` | Stored weekly **"this week in your feed"** LLM narratives (markdown) over recent theme history. |

### Trends & analytics (`agents/analytics.py`)

Built mostly on `raw_tweets`. `recompute_daily_stats()` materializes the daily series; the
account **leaderboard** and **top tweets** are live windowed queries. **Theme continuity**:
`index_run_themes()` embeds each themed-run title (`nomic-embed-text`) and matches it
single-linkage against the nearest *prior* theme (cosine > 0.62) — deliberately **not** an
averaging centroid, which would collapse all themes into one blob since short title embeddings
share a high baseline cosine. `trending_themes()` ranks clusters by distinct days seen then
engagement. `generate_meta_digest()` feeds recent topics to the digest LLM for a markdown
retrospective. Trends refresh after `run()`/`resume()` (replays skipped); the scheduler also
runs the meta-digest **weekly** (Sundays). The **Trends** page renders charts via Chart.js (CDN)
and the narrative via marked.js (CDN); the dashboard shows a 14-day sparkline + trending teaser.

## Directory layout

```
twitter_summary_agent/
├── pyproject.toml
├── .env.example                 # bootstrap secrets only (SMTP, ollama url)
├── config.py                    # pydantic-settings for bootstrap
├── db/
│   ├── models.py                # SQLModel tables
│   └── session.py               # engine, init_db, get_session
├── state.py                     # DigestRun + TweetItem + ThemeCluster dataclasses
├── agents/
│   ├── base.py                  # Agent base + AgentContext
│   ├── browser.py               # hardened launcher + import_chrome_cookies()
│   ├── selectors.py             # ALL X DOM selectors (one-file fix point)
│   ├── collector.py             # Playwright scrape (session check, retry/backoff, paced,
│   │                            #   per-account tweet limits)
│   ├── filter.py                # keyword / window / dedup
│   ├── threader.py              # stitch rapid self-reply threads (optional)
│   ├── priority.py              # important-account colors + lookups
│   ├── clusterer.py             # embedding-based clustering (optional mode)
│   ├── summarizer.py            # Ollama summary — radar / themed / per-account / highlights
│   ├── reporter.py              # render + save + email (SMTP) + Telegram
│   ├── telegram.py              # Telegram Bot API client + formatter
│   ├── analytics.py             # trends: daily_stats, leaderboard, theme continuity, meta-digest
│   └── util.py                  # extract_json helper
├── auth/login.py                # capture_handle() + manual login fallback
├── pipeline.py                  # orchestrator, run-lock, DigestRun row; resume / delete_run /
│                                 #   raw archive + backfill
├── scheduler.py                 # APScheduler (started in FastAPI lifespan)
├── web/
│   ├── app.py                   # FastAPI app + lifespan starts scheduler
│   ├── routes.py                # dashboard, trends, accounts (+ per-account limits), settings,
│   │                            #   topics, runs (run-now / resume / delete), activity, digest
│   └── templates/               # base, index, trends, accounts, settings, runs, activity, digest
├── db/
│   ├── models.py                # SQLModel tables + enums
│   └── session.py               # engine, init_db, additive column migrations
├── tests/                       # pytest suite (util, telegram, filter, threader, summarizer
│                                #   styles, clusterer, collector, recovery, archive, delete,
│                                #   analytics) — no network/LLM; DB tests use an in-memory engine
├── data/                        # state snapshots (runs/) + saved digests (digests/) + agent.db
└── main.py                      # CLI: init-db | import-profile | login | collect | run |
                                 #      resume | delete-run | archive-backfill | trends-rebuild |
                                 #      telegram-chatid | telegram-test | serve
```

## Configuration split

- **`.env`** — only bootstrap secrets/endpoints needed before the DB exists: Ollama URL/model,
  SMTP creds, Telegram bot token + chat id, paths.
- **SQLite** — everything else (schedule, collection, summarization, clustering, excludes, topics),
  editable live in the UI without restarting.

## Containerization (Podman / Docker)

`Dockerfile` builds an image (Python 3.12 + **real Google Chrome** via
`playwright install --with-deps chrome`) that runs `main.py serve`. Branded Chrome — not Chromium /
"Chrome for Testing" — is installed on purpose: X fingerprints the testing build and flags it, and
the collector's launcher prefers `channel="chrome"` (the same hardened path as the host). The
container intentionally has **no host keyring access**, so it never imports cookies itself:

- The session is provided either by `import-profile` on the **host** (keyring), or by uploading a
  cookie export on the **Session** page / `import-cookies` (no keyring — works in-container).
- `auth/` is mounted **read-write** (`TSA_AUTH_DIR`, default the project's `./auth`) so the UI can
  write the session; the collector reuses it. When running as root the launcher adds
  `--no-sandbox`/`--disable-dev-shm-usage` (Chrome refuses to run as root otherwise).
- The container keeps its **own** data store (DB, snapshots, digests) mounted read-write — by
  default `~/.local/share/twitter-summary-agent` (override `TSA_DATA_DIR`; same default for
  `run-podman.sh` and compose), deliberately **separate from the project's `./data`** so a host
  `serve` and the container never write the same SQLite file. It starts empty (schema auto-created); seed it
  later by stopping the container and copying `./data` into that dir.
- **Host networking** lets the container reach Ollama at `localhost:11434` and serves the UI on
  host `:8765` by default (set via `APP_PORT`; chosen to avoid the common `:8000` clash). Bind
  host/port come from `APP_HOST`/`APP_PORT` (env), with an explicit `serve --port` overriding. See
  `docker-compose.yml` and `run-podman.sh` (the latter also reachable as `./run.sh deploy`;
  `./run.sh logs` tails the container).
