# Reddit Lead Tracker: Architecture and Task Briefs

Prepared December 2, 2026 for a developer or AI agent implementing from the `marwanism/monitor-notify-skeleton` template.

## 1. How to use this document

- **Part 1 (sections 2 to 7)** explains what is being built and why. Read all of it before starting any brief.
- **Part 2 (section 8)** is a step-by-step credentials and account guide. It is done by the project owner (a human), in parallel with development. The developer needs the results to run anything end to end.
- **Part 3 (briefs 1 to 7)** are the implementation tasks. Do them in order. Each brief ends with acceptance criteria that must all pass before moving on. Commit once per brief.
- **Part 4** lists risks, future hooks (LLM rating, Reddit inbox) and open items.

**Important caveat about the skeleton.** The template's README was readable when this document was written, but its `docs/` pages and the `implementations/` folder were not. The briefs therefore use the README's vocabulary (adapter, evaluator, `SourceProfile`, `SERVICE_ROLE`, `POLL_INTERVAL_SECONDS`, `IMPLEMENTATION`). Before starting, read `docs/architecture.md`, `docs/writing_an_adapter.md`, `docs/writing_an_evaluator.md` and `implementations/_template_stream/`. Where a brief names something differently from the real code, the real code wins. Record each such mapping in `docs/DESIGN_NOTES.md` so the owner can review it.

## 2. What we are building

A personal tracker that watches Reddit for posts matching saved criteria and delivers them to a private Discord server, where the owner triages them with buttons. The first use is finding leads for freelance software development gigs, but nothing is specific to that: any topic is just a different set of criteria.

**Criteria are called feeds.** A feed is one of:

- a keyword search across all of Reddit (example: the phrase "looking for developer" from the last day);
- every new post in a list of subreddits;
- a keyword search restricted to a list of subreddits (example: posts in one subreddit containing a certain word).

There can be many feeds. A post found by any feed is recorded once, and the owner is notified.

### Decisions already made by the owner

- Reddit data source: a **Devvit app** (Reddit's own developer platform), because Reddit's other routes are closed (section 3).
- Run mode: skeleton's `combined` role (one process), **SQLite**, on a home machine first, later possibly a small VPS or Railway free tier.
- The image must stay **light**. Remove Playwright, browser management, WAF recovery, Postgres, multi-container leases, Stripe and anything else not needed.
- The developer **may change the framework** code, not just the implementation folder.
- Configuration is managed with **Discord slash commands**, stored in the database, with **export and import** for backup. An import overwrites existing data.
- Discord layout: one message per post. Channels: New Posts, Active, Archive. Dismissed posts are deleted.
- One private Discord server, one user (the owner).
- Posts only, not comments. A **configurable maximum post age**, default 7 days.
- Version 1 uses simple criteria matching only. The LLM rating layer and the Reddit inbox integration are later versions (Part 4 describes hooks to leave for them).

### Assumptions made in this document (the owner can change these)

1. The very first check (empty database) records matching posts from the last max-age window, capped at 15 per feed, and posts them to Discord **silently** (no ping). Posts found after that ping the owner.
2. The shortest allowed feed interval is **5 minutes** (the Devvit scheduler tick). Default is 15 minutes.
3. Dismissing deletes the Discord message and the post's content, but a small **tombstone row** (Reddit post ID and timestamp only) is kept so the same post is never recorded again.
4. The system sends an hourly heartbeat so the owner can tell "nothing new" apart from "the feeder is dead".
5. Only the owner's Discord user can press buttons or run commands.

## 3. Why this architecture (the facts behind it)

As of December 2, 2026, from Reddit's own changelog and announcements:

- New requests for public API access stopped being accepted on October 31, 2026. API removal for unregistered apps begins January 12, 2027 and the remaining public API ends in March 2027.
- RSS feeds ended on November 13, 2026, with no replacement for feeds outside a community you moderate.
- Signed-out JSON access is blocked.
- Reddit's Developer Platform (Devvit) is the supported route. A Devvit app runs on Reddit's servers, needs no API keys (it authenticates itself), can search all of Reddit and read new posts from public subreddits, can run scheduled jobs, and can make HTTPS calls to approved domains. `discord.com` is on Devvit's global fetch allowlist, but each app must still request it. Personal domains (such as your own server) are not approved by default, so the Devvit app cannot call the Python backend directly.

**The solution:** use Discord as the pipe in both directions. The Devvit app (the "Feeder") reads feed configuration from a private Discord channel and writes matched posts to another. The Python app (the "Tracker") owns the database and the user interface.

**Do not** build any scraping, guest-token, or browser-automation access to Reddit. It violates Reddit's rules, is actively blocked, and is the reason the skeleton's browser machinery gets removed.

## 4. Architecture

```
 You (slash commands + buttons)
          |
          v
 +------------------------+   writes feed config    +-----------+
 | Python "Tracker" bot   | ----------------------> | #config   |
 | skeleton, combined     |                         +-----+-----+
 | SQLite                 |                               | read every 5 min
 |                        | <--- reads new messages ----+ |
 +-----------+------------+                             | v
             |  posts / edits / deletes        +--------------------+
             v                                 | Devvit "Feeder"    |
  #new-posts  #active  #archive                | (on Reddit's       |
                                               |  servers, cron)    |
                                               +---------+----------+
                                                         |
          +-----------+   posts matches                  | searchPosts /
          | #ingest   | <--------------------------------+ getNewPosts
          +-----------+                                  v
                                                       Reddit
```

**Two Discord bot applications** are used so the Reddit-hosted code only holds a low-privilege token:

- **Tracker** (main bot, token in the Python `.env`): full workflow, slash commands, buttons.
- **Feeder** (second bot, token stored as a Devvit secret): can only read `#config` and send to `#ingest`.

**Discord server channels** (all private to the owner):

| Channel | Written by | Read by | Purpose |
| --- | --- | --- | --- |
| `#new-posts` | Tracker | owner | Newly recorded posts with buttons: Open on Reddit, Responded, Dismiss |
| `#active` | Tracker | owner | Posts marked Responded, with buttons: Open on Reddit, Done, Dismiss |
| `#archive` | Tracker | owner | Posts marked Done (no action buttons) |
| `#ingest` | Feeder | Tracker | Machine messages: matched posts, heartbeats, errors |
| `#config` | Tracker | Feeder | Machine messages: current feed configuration |

**Two different intervals, do not confuse them:**

- *Feed interval* (per feed, set with `/feed`, minimum 5 minutes): how often the Feeder asks Reddit for that feed. Runs on Reddit's servers.
- *Ingest poll* (`POLL_INTERVAL_SECONDS`, default 30): how often the Python app checks `#ingest` for new messages. This is the skeleton's polling loop, with `#ingest` as its "source".

**Crash safety comes from the ingest channel acting as a durable queue.** The Tracker stores the ID of the last ingest message it processed. After any downtime it simply reads everything after that ID. The database's unique Reddit post ID makes reprocessing harmless.

## 5. Data contracts

All machine messages are plain Discord message text: a fixed prefix, one space, then compact JSON. Each message must be 2000 characters or fewer (Discord's limit). Every message sent by Python must use `allowed_mentions` with nothing allowed, so post text can never ping anyone.

### 5.1 Config messages (Tracker writes, Feeder reads)

`#config` always contains exactly one **global** message and one message **per feed**. The Tracker keeps it in sync by creating, editing and deleting messages (see brief 6). The Feeder reads the channel's latest 100 messages with `GET /channels/{id}/messages?limit=100`, so there is a hard limit of 50 feeds.

Global message:

```
RTCFG1 {"t":"global","epoch":3,"max_age_days":7}
```

Feed message:

```
RTCFG1 {"t":"feed","id":"f_k3x9","name":"Looking for dev","q":"\"looking for developer\"","subs":[],"every":15,"on":true,"age":1}
```

| Field | Meaning |
| --- | --- |
| `epoch` | Integer. When it changes, the Feeder forgets everything it has already sent and does a fresh backfill. The Tracker increases it when the database is empty at startup, after an import, and on `/reset`. |
| `max_age_days` | Global maximum post age. |
| `id` | Short stable feed ID, `f_` plus 4 lowercase letters or digits. |
| `q` | Search query, may be empty if `subs` is not. Passed to Reddit search as-is. |
| `subs` | List of subreddit names without `r/`. May be empty if `q` is not. |
| `every` | Interval in minutes, integer 5 or more. |
| `on` | Enabled flag. |
| `age` | Optional per-feed override of max age in days. Omit to use the global value. |

A feed must have `q` or `subs` (or both). A feed with both searches `q` inside each listed subreddit.

### 5.2 Ingest messages (Feeder writes, Tracker reads)

The Tracker must only trust messages whose author ID equals `DISCORD_FEEDER_BOT_ID`.

```
RTRACK1 {"v":1,"t":"post","feed":"f_k3x9","id":"t3_1abcde","sr":"forhire","title":"...","author":"someone","url":"https://www.reddit.com/r/forhire/comments/1abcde/...","created":1796200000,"score":4,"comments":2,"body":"first 400 characters","bf":false}
RTRACK1 {"v":1,"t":"hb","ts":1796203600,"feeds_run":3,"posts_sent":1}
RTRACK1 {"v":1,"t":"err","ts":1796203700,"feed":"f_k3x9","msg":"search failed: ..."}
```

- `t=post`: one matched post. `created` is epoch seconds (UTC). `bf` is true when the post was found during a backfill (no ping). `score` and `comments` are snapshots at detection time and are never updated. `body` is truncated so the whole message stays under 1900 characters; truncate `body` first, then `title` (250 characters maximum).
- `t=hb`: heartbeat, sent at the first tick of every hour.
- `t=err`: a feed failed in this run.
- Unknown prefixes, unknown `v`, or malformed JSON must be logged at WARNING and skipped, never crash the consumer.

## 6. Post lifecycle

| Status | Where it lives | Buttons | Transition |
| --- | --- | --- | --- |
| `new` | message in `#new-posts` | Open on Reddit (link), Responded, Dismiss | Responded: `active`. Dismiss: `dismissed`. |
| `active` | message in `#active` | Open on Reddit (link), Done, Dismiss | Done: `done`. Dismiss: `dismissed`. |
| `done` | message in `#archive` | none (an Open on Reddit link button is fine) | terminal |
| `dismissed` | no message; tombstone row only | none | terminal |

Discord cannot move a message between channels, so a transition means: post the new message, save its ID in the database, then delete the old message, in that order, so a crash never loses the post. The Discord message ID and channel ID of each post are stored in the database.

## 7. Environment variables (final `.env.example`)

Variables the skeleton already defines keep their meaning. Check its `.env.example` for the exact database path variable name.

```
# --- skeleton ---
SERVICE_ROLE=combined
IMPLEMENTATION=reddit_leads
DATABASE_BACKEND=sqlite
# (database file path variable: use the skeleton's name, default under /data)
POLL_INTERVAL_SECONDS=30
LOG_LEVEL=INFO

# --- Discord: Tracker bot ---
DISCORD_TOKEN=
DISCORD_GUILD_ID=
DISCORD_OWNER_ID=
DISCORD_NEW_CHANNEL_ID=
DISCORD_ACTIVE_CHANNEL_ID=
DISCORD_ARCHIVE_CHANNEL_ID=
DISCORD_INGEST_CHANNEL_ID=
DISCORD_CONFIG_CHANNEL_ID=
DISCORD_FEEDER_BOT_ID=

# --- behaviour ---
DEFAULT_MAX_POST_AGE_DAYS=7
BACKFILL_MAX_POSTS_PER_FEED=15
BACKFILL_NOTIFY=false
NOTIFY_PING=true
```

There are **no Reddit credentials** in this file. The Feeder's Discord token and channel IDs live in Devvit settings (section 8, step F).

## 8. Guide: obtaining every credential and account (for the project owner)

Do these in order. Keep the values in a private note until they go into `.env` or Devvit settings. Never paste a token into chat, a ticket, or a Git commit.

### Step A. Create the Discord server and channels

1. In Discord, create a new server (private, only you). Name it anything.
2. Create five text channels: `new-posts`, `active`, `archive`, `ingest`, `config`.
3. Make `ingest` and `config` private: channel settings, Permissions, deny **View Channel** for `@everyone`. (A one-person server is already private, but this keeps the bots' channel permissions in step D simple.)
4. Turn on **Developer Mode**: User Settings, Advanced, Developer Mode. This adds a **Copy ID** option to right-click menus.
5. Copy and note: the server ID (right-click the server icon), your own user ID (right-click your name), and each channel's ID (right-click the channel).

### Step B. Create the Tracker bot

1. Go to the Discord Developer Portal (discord.com/developers/applications) and click **New Application**. Name it "Reddit Tracker".
2. Open the **Bot** page. Click **Reset Token**, then copy the token. This is `DISCORD_TOKEN`. It is shown once.
3. On the same page, under **Privileged Gateway Intents**, turn on **Message Content Intent** (needed so the Tracker can read the Feeder's messages). Leave the others off.
4. Open **OAuth2**, then **URL Generator**. Tick scopes `bot` and `applications.commands`. Under bot permissions tick: View Channels, Send Messages, Embed Links, Attach Files, Read Message History.
5. Open the generated URL, choose your server, and authorize.

### Step C. Create the Feeder bot

1. Create a second application, "Reddit Feeder". Reset and copy its token. This is `discordFeederToken` (a Devvit secret, not part of `.env`).
2. Leave all privileged intents **off**.
3. OAuth2, URL Generator: scope `bot` only. Permissions: View Channels, Send Messages, Read Message History.
4. Authorize it to your server.
5. In Discord, right-click the Feeder in the member list and **Copy User ID**. This is `DISCORD_FEEDER_BOT_ID`.

### Step D. Limit the Feeder's access

For each of the `new-posts`, `active` and `archive` channels, add a permission override for the Feeder's role and deny **View Channel**. In `config`, allow View Channel and Read Message History but deny Send Messages. In `ingest`, allow View Channel and Send Messages. The result: if the Feeder's token ever leaks, it can only read your feed list and write to the ingest channel.

### Step E. Reddit account and a private subreddit

1. Use (or create) a Reddit account with a verified email. This account owns the Devvit app.
2. Create a subreddit at reddit.com/subreddits/create. Choose **Private** and a name such as `yourname_leadfeeder`. This is only a place to install the app; nobody will use it. If Reddit refuses because the account is too new or has too little karma, the owner needs to wait or use an older account. Tell the developer if this happens, because it blocks the install step.

### Step F. Devvit: install tools, upload, request the Discord domain

1. Install **Node.js 22 or newer**.
2. The developer creates the app in brief 3 (`npm create devvit@latest`). The setup wizard asks you to sign in to Reddit and accept the Reddit Developers terms. Complete this with the owner account from step E.
3. `npx devvit login` signs the command line in to Reddit (opens a browser).
4. `npx devvit upload` uploads a private version and submits the **fetch-domain request for `discord.com`**. Reddit reviews each domain request. This can take time and is the biggest schedule risk (Part 4). An uploaded, unlisted app is visible only to you and can only be installed on small subreddits, which is exactly what is needed here.
5. On the app's page in the Reddit developer portal (developers.reddit.com/apps/your-app-slug/developer-settings) set the **Terms and Privacy Policy links**. Reddit requires them for apps that use fetch. Plain GitHub links to short `TERMS.md` and `PRIVACY.md` files in the repo are enough (brief 3 creates them).
6. Install the app on your private subreddit: `npx devvit install yourname_leadfeeder`.
7. Set the Feeder's settings (each command prompts for the value, secrets are not echoed back):

```
npx devvit settings set discordFeederToken
npx devvit settings set discordIngestChannelId
npx devvit settings set discordConfigChannelId
```

### Step G. Fill in `.env`

Copy `.env.example` to `.env` and fill in every value from steps A to C. Never commit `.env` (the skeleton's `.gitignore` already excludes it; confirm this).

### Step H. Security checklist

- If a token is ever exposed, reset it in the Developer Portal and update `.env` or `npx devvit settings set discordFeederToken`.
- The Tracker token controls the main bot; it lives only on the machine running the Python app.
- Back up regularly with `/export` (brief 6).
- Before the later LLM version, re-read Reddit's Responsible Builder Policy. It restricts commercializing Reddit data and using it to train models.

## Part 3: Task briefs

Conventions for every brief:

- Languages: Python for the Tracker (use the version the skeleton's Dockerfile uses) and TypeScript on Node 22 for the Devvit Feeder.
- Anything that touches the network, Discord or the clock must be injectable (passed in as a parameter or a small interface) so tests need no network.
- Tests: `pytest` for Python (in `requirements-dev.txt`), `vitest` for TypeScript. A brief is done only when its tests pass and `docker compose up` still starts.
- Logging: use the skeleton's logger. Never log tokens, the contents of `.env`, or full post bodies (log Reddit IDs instead).
- Add no dependency without a one-line reason in the commit message. The image must stay light.
- If this document is ambiguous or contradicts the real code, write the question under "Open questions" in `docs/DESIGN_NOTES.md`, choose the simplest option, and carry on.
- Tip for less experienced developers: run the app after every small step. Small steps that run beat large steps that do not.

## Brief 1: Prepare and slim the repository

**Goal.** A new repository created from the template that runs in `combined` mode with SQLite, contains none of the unneeded features, and has an empty `reddit_leads` implementation that starts cleanly and connects the Tracker bot to Discord.

**Prerequisites.** The owner has completed Part 2 steps A and B (server, channels, Tracker bot, `.env` filled in for the Discord variables).

**Steps.**

1. On GitHub, use **Use this template** on the skeleton to create a new private repository (suggested name `reddit-lead-tracker`). Clone it.
2. Read the README, `docs/architecture.md`, `docs/writing_an_adapter.md`, `docs/writing_an_evaluator.md`, and everything in `implementations/_template_stream/`. Create `docs/DESIGN_NOTES.md` with three headings: **Terminology mapping** (this document's words versus the real class and file names), **Open questions**, and **Size measurements**.
3. Prove the baseline works before changing anything: copy `.env.example` to `.env`, set `DISCORD_TOKEN` and `SERVICE_ROLE=combined`, run `docker compose up` with the stream template, and run one of its slash commands in Discord. Record the image size (`docker images`) and idle memory (`docker stats`) in DESIGN\_NOTES.md as the "before" numbers.
4. Remove the following, **one item per commit**, running the app after each: the Playwright dependency, the whole `monitor_notify/core/browser/` package and every Chromium install line in the Dockerfiles; WAF recovery and the browser-loop watchdog (keep a watchdog only if it is independent of the browser and tiny); the lease manager and the `monitor` and `discord` roles, plus `MONITOR_PEER_URLS`; the Postgres backend and its driver; the `subscriptions/` module, Stripe dependency and `ENABLE_SUBSCRIPTIONS`; the per-role Dockerfiles in `services/` and `railway.toml` (brief 7 adds one new Dockerfile); the `_template_watchlist` implementation and the Hacker News specific Discord commands.
5. Keep the SQLite repository and migration system, the polling engine, the notification queue, the Discord client factory and command scaffolding, and a minimal `/health` HTTP endpoint if it is small. Keep `_template_stream` until brief 4 is finished, as a reference, then delete it.
6. Rule of thumb: if removing a module forces changes of more than about 50 lines in code you are keeping, stop, write the problem under "Open questions", and ask the owner instead of rewriting framework internals.
7. Make the config validator accept only `SERVICE_ROLE=combined` and `DATABASE_BACKEND=sqlite`, and fail with a clear message otherwise.
8. Split requirements into runtime and dev files, pin versions, and remove unused packages. Confirm the pinned Discord library version supports dynamic (regex-matched) persistent buttons; in discord.py that means version 2.4 or newer. If not, upgrade it and note it.
9. Create `implementations/reddit_leads/` exporting the four functions the README describes, as stubs: one source (for example `reddit_ingest`) whose profile declares no WAF statuses, an adapter that returns an empty list, an evaluator that never notifies, and no discovery modules. Set `IMPLEMENTATION=reddit_leads` as the default.
10. Replace `.env.example` with the file in section 7 of this document, with a one-line comment above each variable.
11. Measure image size and idle memory again and record the "after" numbers.

**Acceptance criteria.**

- [ ] `docker compose up --build` starts one container, the Tracker bot appears online in the Discord server, and the log shows the poller running with an empty source and no errors.
- [ ] `grep -ri playwright .` finds nothing except DESIGN\_NOTES.md. Same for `stripe`, `psycopg` and `asyncpg`.
- [ ] Image size is under 200 MB (aim for under 150 MB) and idle memory is under 150 MB. Both numbers are recorded in DESIGN\_NOTES.md. If a target is missed, the file says why.
- [ ] Starting with `SERVICE_ROLE=monitor` or `DATABASE_BACKEND=postgres` fails fast with a readable error.
- [ ] The remaining framework tests pass, and tests for deleted modules are deleted with them.
- [ ] `.env` is git-ignored and `.env.example` matches section 7.

**Out of scope.** Any Reddit or Devvit work, database tables, slash commands.

## Brief 2: Database and domain layer

**Goal.** A tested, Discord-free Python module that stores feeds, posts and settings, enforces the post lifecycle, and can export and import everything. Nothing in later briefs should write SQL directly.

**Where.** `implementations/reddit_leads/` (suggested files: `models.py`, `repository.py`, `validation.py`, `backup.py`). Use the skeleton's migration system to create the tables. Where the framework's own tables (items, notifications) already fit, reuse them; otherwise add the tables below and note the decision in DESIGN\_NOTES.md.

**Schema (logical).** Timestamps are integer epoch seconds in UTC.

```
feeds(
  id TEXT PRIMARY KEY,            -- f_ + 4 lowercase letters/digits
  name TEXT NOT NULL,
  query TEXT NOT NULL DEFAULT '',
  subreddits TEXT NOT NULL DEFAULT '',   -- comma separated, lowercase
  interval_minutes INTEGER NOT NULL DEFAULT 15,
  enabled INTEGER NOT NULL DEFAULT 1,
  max_age_days INTEGER NULL,      -- per-feed override
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  config_message_id TEXT NULL     -- Discord message in #config
)

posts(
  reddit_id TEXT PRIMARY KEY,     -- like t3_1abcde
  status TEXT NOT NULL CHECK (status IN ('new','active','done','dismissed')),
  subreddit TEXT, title TEXT, author TEXT, url TEXT, body TEXT,
  score INTEGER, num_comments INTEGER,
  created_utc INTEGER, recorded_at INTEGER,
  responded_at INTEGER, done_at INTEGER, dismissed_at INTEGER,
  discord_channel_id TEXT, discord_message_id TEXT,
  silent INTEGER NOT NULL DEFAULT 0
)

post_feeds(reddit_id TEXT, feed_id TEXT, PRIMARY KEY (reddit_id, feed_id))

kv(key TEXT PRIMARY KEY, value TEXT)
-- keys: max_age_days, epoch, last_ingest_message_id, last_heartbeat_ts,
--       last_error, config_global_message_id, schema_version
```

Content columns (`title`, `body`, and so on) are nullable because **dismissed posts keep only a tombstone**: `reddit_id`, `status='dismissed'` and `dismissed_at`. The tombstone is what stops Reddit from re-recording a dismissed post.

**Functions to implement** (names are suggestions; keep them in one repository class):

- Settings: `get_setting(key)`, `set_setting(key, value)`, `get_max_age_days()` (default from `DEFAULT_MAX_POST_AGE_DAYS`), `bump_epoch()`.
- Feeds: `create_feed(...)`, `update_feed(id, **fields)`, `delete_feed(id)`, `list_feeds()`, `get_feed(id)`. IDs are generated with a collision check.
- `validate_feed_input(...)` raising a `ValidationError` with a human-readable message. Rules: name 1 to 60 characters; at least one of `query` or `subreddits`; query at most 200 characters; subreddits are normalised by removing a leading `r/` or `/r/` and lowercasing, each must match `^[a-z0-9_]{2,21}$`, at most 25, no duplicates; interval is an integer from 5 to 1440; per-feed max age is 1 to 365 or empty; at most 50 feeds in total.
- `record_post(incoming, feed_id, now) -> RecordResult` where `RecordResult.inserted` is true only for a brand-new post. If `reddit_id` already exists in **any** status (including the tombstone), do not insert; just add the `post_feeds` link if missing. Reject posts older than the effective max age (the feed's override, else the global value) with `reason='too_old'`.
- `set_message_ref(reddit_id, channel_id, message_id)`.
- Transitions, each returning `TransitionResult(ok, old_status, new_status, reason)`:
  - `mark_responded(id)`: allowed only from `new`. Sets `responded_at`.
  - `mark_done(id)`: allowed only from `active`. Sets `done_at`.
  - `dismiss(id)`: allowed from `new` or `active`. Sets `dismissed_at`, clears all content columns and message references, keeps the tombstone.
  - Any transition from a state that does not allow it returns `ok=False, reason='invalid_state'` and changes nothing. This makes double-clicks and stale buttons harmless.
- Queries: `list_by_status(status)`, `count_by_status()`, `get_post(id)`.
- `prune(now)`: delete tombstones older than the larger of 30 days and twice the global max age.

**Export format.** `export_all()` returns a dict that the Discord layer turns into a JSON file. It includes `schema_version`, `exported_at`, global settings, all feeds, and all posts in all statuses (tombstones as short rows). It excludes Discord message and channel IDs, the ingest cursor, and heartbeat data, because those describe the live server, not the data.

```
{
  "schema_version": 1,
  "exported_at": 1796200000,
  "settings": {"max_age_days": 7},
  "feeds": [{"id": "f_k3x9", "name": "Looking for dev", "query": "\"looking for developer\"",
             "subreddits": [], "interval_minutes": 15, "enabled": true, "max_age_days": 1}],
  "posts": [
    {"reddit_id": "t3_1abcde", "status": "active", "subreddit": "forhire", "title": "...",
     "author": "someone", "url": "...", "body": "...", "score": 4, "num_comments": 2,
     "created_utc": 1796200000, "recorded_at": 1796201000, "responded_at": 1796202000,
     "done_at": null, "feed_ids": ["f_k3x9"]},
    {"reddit_id": "t3_1zzzzz", "status": "dismissed", "dismissed_at": 1796203000}
  ]
}
```

**Import rules.** `import_all(data)` first **validates the entire document** (schema version, every field type, every feed with `validate_feed_input`, every status value, no duplicate IDs) without touching the database. Then, in **one transaction**, it deletes all feeds, posts, `post_feeds` and the `max_age_days` setting, inserts the imported data, and bumps the epoch. If anything fails, the transaction rolls back and the old data is untouched. The ingest cursor stays as it was. It returns counts of feeds and posts by status. Imported posts have no Discord message IDs; brief 5 rebuilds the messages.

**Tests** (in-memory SQLite, no network):

- [ ] Creating, editing and deleting feeds, and every validation rule above (one test per rule, including the 50-feed limit).
- [ ] `record_post`: new post inserts; a duplicate does not; a duplicate from a second feed adds a `post_feeds` link; a too-old post is rejected; a post whose tombstone exists is not re-recorded.
- [ ] All transitions, including every invalid transition and a double call, and that `dismiss` wipes content but keeps the tombstone.
- [ ] Export then import into an empty database gives identical data.
- [ ] Import into a populated database replaces everything.
- [ ] A deliberately corrupt import file (bad status, missing field, bad feed) changes nothing.
- [ ] `prune` removes only old tombstones.

**Acceptance criteria.** All tests above pass; no module outside the repository executes SQL for these tables; the migration runs on a fresh database and on one created by the previous commit.

**Out of scope.** Discord messages, commands, the Feeder.

## Brief 3: The Devvit Feeder app

**Goal.** A small TypeScript app, running on Reddit's servers, that every 5 minutes reads the feed configuration from the `#config` Discord channel, queries Reddit for the feeds that are due, and sends each new matching post to the `#ingest` channel in the format of section 5.2.

**Prerequisites.** Node.js 22 or newer. The owner has completed Part 2 steps A to E (the Feeder bot and its token, a private subreddit, a Reddit account). Briefs 1 and 2 are not required, so this brief can run in parallel with them.

**Where.** A new folder `devvit-feeder/` in the same repository. Add it to `.dockerignore` so it never ends up in the Python image.

### 3.1 Spike: the go or no-go gate (do this first, stop if it fails)

Reddit has to approve the `discord.com` fetch domain for this app, and several platform limits are not documented where I could read them. Find out before building anything else.

1. Scaffold with `npm create devvit@latest` inside `devvit-feeder/`, choosing the smallest template (a server-only or "hello world" template). The wizard asks you to sign in to Reddit with the owner account. Use a short, lowercase app name such as `lead-feeder`. Delete any client, game or UI code the template includes; this app has no user interface.
2. Build `devvit.json` from the sketch below, **using the generated file's own `$schema` and structure as the source of truth** wherever the sketch differs (the `server` entry and build scripts in particular).

```
{
  "$schema": "https://developers.reddit.com/schema/config-file.v1.json",
  "name": "lead-feeder",
  "server": { "entry": "dist/server/index.cjs" },
  "permissions": {
    "reddit": true,
    "redis": true,
    "http": { "domains": ["discord.com"] }
  },
  "scheduler": {
    "tasks": {
      "tick": { "endpoint": "/internal/scheduler/tick", "cron": "*/5 * * * *" }
    }
  },
  "settings": {
    "global": {
      "discordFeederToken":     { "type": "string", "label": "Discord Feeder bot token", "isSecret": true },
      "discordIngestChannelId": { "type": "string", "label": "Ingest channel ID" },
      "discordConfigChannelId": { "type": "string", "label": "Config channel ID" }
    }
  }
}
```

3. Write a throwaway handler for `/internal/scheduler/tick` that (a) calls `GET https://discord.com/api/v10/channels/{configChannelId}/messages?limit=1` with the headers `Authorization: Bot <token>` and `User-Agent: DiscordBot (https://github.com/<owner>/<repo>, 1.0)`, and (b) posts `RTRACK1 {"v":1,"t":"hb","ts":<now>,"feeds_run":0,"posts_sent":0}` to the ingest channel with `POST /channels/{id}/messages`, a JSON body, and `allowed_mentions: {"parse": []}`.
4. Run `npx devvit upload`, ask the owner to install it (`npx devvit install <subreddit>`) and set the three settings (Part 2, step F), then run it in playtest. The owner also needs to confirm the Discord domain request status in the developer portal.
5. Write a short "Spike results" section in `devvit-feeder/README.md` answering these four questions with evidence:
   - Is the `discord.com` domain approved? What did Reddit say, and how long did it take?
   - Does the scheduler really run every 5 minutes? (Check timestamps in the heartbeat messages over at least 30 minutes.) If not, what is the smallest cron interval that works?
   - What is the maximum run time of one scheduler call? (Read the docs and/or test with a deliberately slow handler.)
   - What are the exact property names on the Reddit post object returned by `reddit.searchPosts()` and `reddit.getNewPosts()` (check the SDK's type definitions)? Expected: id, title, body, author name, subreddit name, permalink, created date, score, comment count. Is the permalink relative or absolute?
6. **If the domain is denied or cannot be approved, stop here and report to the owner.** Do not build around it. (Possible alternatives exist but each needs an owner decision.)

### 3.2 Build

Structure the code so the logic is testable without Devvit: the tick function takes its dependencies (Discord client, Reddit client, Redis, clock, settings) as one object.

Files under `devvit-feeder/src/server/`:

- `discord.ts`: `readConfigMessages()` (reads the latest 100 messages of the config channel), `sendIngest(text)`. On HTTP 429 wait for the `retry_after` value and retry, at most 3 times. On 5xx retry with short backoff, then throw. Never log the token. Never send more than 2000 characters.
- `config.ts`: parse every message that starts with ` RTCFG1  ` into the global settings and a list of feeds, validating per section 5.1. Invalid feed messages are skipped with a logged warning that includes the message's feed ID. Missing global message means: log a warning and do nothing this tick.
- `reddit.ts`: `fetchFeedPosts(feed, maxAgeDays)` (below).
- `state.ts`: Redis helpers. Keys: `epoch`, `lastrun:{feedId}` (epoch seconds), `seen:{feedId}` (a sorted set of post IDs scored by created time), `lock` (set with an expiry), `lasthb`, `errsent:{feedId}` (expiry 3600), `counters` (feeds run and posts sent since the last heartbeat).
- `format.ts`: `buildPostMessage(post, feedId, backfill)` which guarantees the final string is at most 1900 characters by truncating `body` first and then `title` (250 maximum). Collapse whitespace in `body` to single spaces. Make the permalink absolute (prefix `https://www.reddit.com` if it is relative).
- `tick.ts`: the orchestration below.
- `index.ts`: the HTTP server with `POST /internal/scheduler/tick`. Optional but recommended: a subreddit menu item **Run feeder now** calling `/internal/menu/run-now`, which runs the same tick ignoring the "is this feed due" check (declare it in `devvit.json`), so the owner can test without waiting.

### 3.3 The tick algorithm

1. Try to take the `lock` (set if not present, 240 second expiry). If it is already held, exit. Always release it at the end.
2. Read and parse the config. If the `epoch` differs from the stored one: delete all `seen:*` and `lastrun:*` keys, store the new epoch. Every feed is then treated as never run.
3. Build the list of enabled feeds that are **due**: no `lastrun`, or now minus `lastrun` is at least `every` minutes minus 30 seconds. Sort by oldest `lastrun`. Limits per tick: at most **5 feeds**, at most **25 posts sent**, and stop starting new work once about **20 seconds** have passed. Feeds not reached are simply handled on the next tick.
4. For each feed, compute the effective max age (`age` if present, else the global value) and the Reddit search window: 1 day or less maps to `day`, up to 7 to `week`, up to 31 to `month`, otherwise `year`. Fetch:
   - `q` and no `subs`: `reddit.searchPosts({ query: q, sort: 'new', timeframe, limit: 50 })` (searches all of Reddit).
   - `q` and `subs`: the same call once per subreddit with `subredditName` set, `limit: 25`.
   - `subs` and no `q`: `reddit.getNewPosts({ subredditName, limit: 25 })` once per subreddit.
5. Discard posts older than the effective max age, posts already in `seen:{feedId}`, and duplicates within the batch. Sort what remains **oldest first** so Discord shows them in order.
6. **Backfill mode** applies when the feed has no `lastrun`. In backfill mode, mark every eligible post as seen, but send only the newest `15` of them, each with `bf: true`. This prevents the older ones from trickling in later.
7. In normal mode send each remaining post with `bf: false`. Mark a post as seen **only after Discord accepted it** (HTTP success). A post that fails to send stays unseen and is retried next tick.
8. After a feed finishes, set its `lastrun` to now and trim old entries: remove from `seen:{feedId}` everything scored earlier than now minus (effective max age plus 1 day).
9. If a feed throws, catch the error, continue with the other feeds, and send one `err` message for that feed (at most one per feed per hour, using `errsent:{feedId}`). Do not update that feed's `lastrun`.
10. If at least 55 minutes have passed since `lasthb`, send a heartbeat (feeds run and posts sent since the last one) and reset the counters.

### 3.4 Reddit's review requirements

Reddit asks apps that use fetch to list and justify each domain. Create in `devvit-feeder/`:

- `README.md` with a **Fetch Domains** section: "`discord.com`: used to read this app's feed configuration from, and to send matched Reddit posts to, the owner's private Discord server. Only the channel IDs and bot token configured by the owner are used." Include the spike results (section 3.1) and the owner-facing setup commands from Part 2, step F.
- `TERMS.md` and `PRIVACY.md`, each under one page, saying plainly: the app reads only public posts that match the owner's configured searches; matched posts are sent only to the owner's private Discord server; no user profiling, no selling or licensing of data, no training of AI models; the app stores only post IDs for de-duplication and the feed schedule, in Devvit's own storage.

### 3.5 Tests (vitest, no network, no Devvit)

- [ ] Config parsing: valid global and feed messages; ignored non-config messages; a bad feed skipped while the others load; missing global message.
- [ ] `buildPostMessage`: output is at most 1900 characters for a 10,000-character body and an oversized title; the JSON stays valid; mentions inside the body are present as text only.
- [ ] Window mapping from days to `day`, `week`, `month`, `year`.
- [ ] Due-feed selection, including the 5-feed and 25-post limits and the time budget (use a fake clock).
- [ ] Backfill: a new feed with 40 eligible posts sends exactly the newest 15 with `bf` true and marks all 40 as seen.
- [ ] Normal mode: already-seen posts are not resent; a failed send leaves the post unseen; an epoch change wipes state and triggers backfill again.
- [ ] A failing feed does not stop the others and sends one error message, not several.
- [ ] The lock prevents two overlapping ticks.

### 3.6 Acceptance criteria

- [ ] The spike questions are answered in the README, and the domain request is approved.
- [ ] All unit tests pass and `npm run type-check` (or the template's equivalent) is clean.
- [ ] With one feed configured by hand in `#config` (an example message pasted by the owner), the heartbeat and then real `RTRACK1` post messages appear in `#ingest` within two ticks.
- [ ] Running the tick twice in a row sends no duplicates.
- [ ] Changing the epoch in the global config message causes a fresh backfill of at most 15 posts per feed.
- [ ] Removing the Feeder bot's access to `#config` produces a logged warning and no crash.
- [ ] No secret appears in the repository or in logs.

**Out of scope.** Updating scores or comment counts after a post is sent, reading comments, the user's Reddit inbox, anything that needs the Python app.

## Brief 4: The ingest consumer (adapter and evaluator)

**Goal.** The Tracker reliably reads `#ingest`, records new posts in the database exactly once, notices heartbeats and errors, and handles the first-run backfill rule. This replaces the stub adapter and evaluator from brief 1.

**Prerequisites.** Briefs 1 and 2 done. Brief 3 is not required for development (use the test aid below), but it is required for the final end-to-end check.

**Where.** `implementations/reddit_leads/` (suggested: `adapter.py`, `evaluator.py`, `ingest.py` for the parser, `startup.py`).

**Mapping to the framework.** The skeleton's polling loop calls an adapter to fetch items and an evaluator to decide whether to notify. Here the "source" is the `#ingest` channel. The poll interval is `POLL_INTERVAL_SECONDS`. If the framework's real interfaces make this awkward, record the chosen mapping in DESIGN\_NOTES.md. The behaviour below is what matters.

### Steps

1. **Parser** (`ingest.py`, pure function, no Discord objects). `parse_ingest_message(text) -> IngestItem | None`. Accept only text starting with ` RTRACK1  `. Parse the JSON, require `v == 1`, and validate by type: `post` (all fields in section 5.2, with `id` matching `^t3_[a-z0-9]+$`, `url` starting with `https://www.reddit.com/`, `created` an integer), `hb`, `err`. Return `None` and log at WARNING for anything else. Never raise.
2. **Adapter.** Read `last_ingest_message_id` from the settings. Fetch messages from the ingest channel **after** that ID, oldest first, 100 per request, up to 500 per cycle. If no cursor exists yet, start from the beginning of the channel. Ignore every message whose author ID is not `DISCORD_FEEDER_BOT_ID`. This needs the Message Content intent (enabled in Part 2, step B) and the matching intent flag in the bot's code.
3. **Evaluator.** For each parsed item, in order:
   - `post`: call `record_post(...)`. If it inserted a new row, mark it `silent` when `bf` is true and `BACKFILL_NOTIFY` is false, then hand it to the UI layer (brief 5) as a post to publish. If it did not insert (duplicate, tombstone, too old), do nothing.
   - `hb`: store `last_heartbeat_ts`; clear the "Feeder silent" flag if it was set.
   - `err`: log at WARNING and store the message (first 300 characters) as `last_error` with its time.
4. **Cursor.** After a cycle's items have been recorded, save the highest message ID seen in the cycle as the new cursor, **including** ignored and unparseable messages, so they are never re-read. If the process crashes before saving, the next run re-reads those messages; the unique post ID makes that harmless.
5. **First-run rule (startup).** In `startup.py`, after migrations and before the first poll: if the `posts` table has zero rows of any status, call `bump_epoch()` and (once brief 6 exists) sync the config channel. The Feeder then does one backfill per feed on its next tick (within about 5 minutes). If the database is not empty, do nothing. Posts discovered afterwards arrive through the normal path.
6. **Silence detection.** If no heartbeat has been recorded for more than 2 hours and the Feeder has been seen at least once, send the owner one message in `#new-posts` saying the feeder has been silent since a given time, and set a flag so it is not repeated. When a heartbeat arrives again, send one "recovered" message and clear the flag. The Feeder sends one heartbeat per hour.
7. **Test aid.** Add a development-only setting `DEV_ALLOW_OWNER_INGEST=false`. When true, messages authored by the owner (not just the Feeder) are accepted from `#ingest`, and a loud WARNING is logged at startup. This lets the developer paste `RTRACK1 {...}` lines by hand to test everything without the Feeder. Document it in `.env.example` as development only.

### Tests

- [ ] Parser: a valid post, heartbeat and error; wrong prefix; bad JSON; wrong `v`; missing field; a bad ID or URL; oversized strings. None may raise.
- [ ] Adapter with a fake channel: ignores non-Feeder authors; respects the cursor; pages through more than 100 messages; starts from the beginning when there is no cursor; stops at 500.
- [ ] Evaluator: new post is recorded; the same message processed twice records one post; a dismissed post's tombstone blocks it; a too-old post is skipped; `bf` true gives `silent` unless `BACKFILL_NOTIFY` is true.
- [ ] Crash simulation: process half a batch, "crash", restart; the final database equals the clean run.
- [ ] Startup: empty database bumps the epoch; a database with only a tombstone does not.
- [ ] Silence detection fires once, and the recovery message fires once.

**Acceptance criteria.** All tests pass. With `DEV_ALLOW_OWNER_INGEST=true`, pasting one valid line into `#ingest` produces exactly one new `posts` row within one poll interval; pasting it again produces none; restarting the app does not re-read it. Delete the `_template_stream` implementation once this brief is accepted.

**Out of scope.** Rendering Discord messages (brief 5), feed commands (brief 6).

## Brief 5: The Discord workflow (messages, buttons, channels)

**Goal.** One Discord message per post, in the right channel for its status, with working buttons that move the post through its lifecycle (section 6), surviving restarts.

**Prerequisites.** Briefs 1, 2 and 4 done. Owner IDs and channel IDs in `.env`.

**Where.** `implementations/reddit_leads/ui/` (suggested: `render.py`, `buttons.py`, `service.py`, `reconcile.py`).

### Steps

1. **Rendering** (`render.py`, pure functions). `render_post(post) -> (embed, buttons_spec)`.
   - Embed title is the post title linked to its URL. Description is the body snippet, at most 300 characters. Fields: subreddit, author, posted time (use Discord's relative timestamp format with the post's created time), score and comment count at detection time, and the names of the feeds that matched. Footer shows the Reddit post ID. Embed colour differs per status.
   - Respect Discord limits: title 256 characters, description 4096, field value 1024. Escape Discord markdown and mentions in all Reddit-provided text (use the library's escape helpers), because post text is untrusted.
   - Buttons per status: `new`: Open on Reddit (a link button), **Responded** (primary), **Dismiss** (danger). `active`: Open on Reddit, **Done** (success), **Dismiss**. `done`: only the Open on Reddit link button.
2. **Persistent buttons.** Button custom IDs are `rt:resp:<reddit_id>`, `rt:done:<reddit_id>`, `rt:dismiss:<reddit_id>`. Register dynamic items matched by a regular expression at startup (for discord.py, `add_dynamic_items` with `DynamicItem` subclasses) so buttons on old messages keep working after a restart without keeping view objects in memory. Link buttons have no custom ID and no callback.
3. **Owner only.** Every button callback and slash command first checks `interaction.user.id == DISCORD_OWNER_ID`; otherwise reply with a short ephemeral refusal and do nothing.
4. **Publishing a new post** (`service.publish_new(post)`): send to `DISCORD_NEW_CHANNEL_ID`. If the post is not silent and `NOTIFY_PING` is true, put a mention of the owner in the message text and allow only that user mention. If the post is silent, send it with Discord's suppress-notifications flag and no mention. Then store the channel and message IDs with `set_message_ref`. Send sequentially, never in parallel, so ordering is oldest first and rate limits are respected. Use `allowed_mentions` explicitly on every send.
5. **Responded:** (a) `mark_responded`; (b) send the new message to `#active`; (c) `set_message_ref` to it; (d) delete the old message, ignoring "not found". Do the steps in this order so a crash never loses the post.
6. **Done:** same pattern into `#archive`, ending with the link-only message.
7. **Dismiss:** `dismiss(id)` (which purges content and keeps the tombstone), then delete the Discord message the button was on. Dismissed posts leave nothing in Discord.
8. **Stale or repeated clicks.** If a transition returns `invalid_state`, reply with a short ephemeral "already handled" message. If the clicked message is not the message currently recorded for that post, delete the clicked (stale) message. Always respond to the interaction within 3 seconds: defer first, then do the work.
9. **Reconciliation** (`reconcile.py`), run at startup and after an import. For posts in `new` and `active`, list the bot's existing messages in `#new-posts` and `#active` once per channel (not one request per post) and compare. If a post has no message, or its message is in the wrong channel, republish it in the correct channel and delete the wrong one. For `done` posts, publish to `#archive` only when no message reference exists (do not scan the whole archive). Republishing a manually deleted message is intended: a lead must not silently disappear; Dismiss is the way to remove one. Reconciliation publishes oldest first and is silent (no pings).
10. Leave a clean hook for later versions: `service.publish_new` should take an optional `rating` object (unused in v1, default `None`) that the renderer will display when present.

### Tests

- [ ] `render_post`: for extreme inputs (very long title, 10,000-character body, markdown and `@everyone` in text, missing author) every length limit holds and nothing can ping.
- [ ] Button ID parsing accepts the three actions and rejects malformed IDs.
- [ ] With fake channels and a fake interaction: Responded, Done and Dismiss each produce the right database change, the right new message, and delete the old one, in the specified order.
- [ ] A non-owner click changes nothing. A click on a post already moved shows the "already handled" reply and removes the stale message.
- [ ] Failure injection: if sending the new message fails, the old message is **not** deleted and the status is not left inconsistent (either rolled back or repaired by reconciliation; document which).
- [ ] Reconciliation: missing, misplaced and healthy messages; a `done` post with a reference is left alone.

**Manual acceptance (with `DEV_ALLOW_OWNER_INGEST=true`).**

- [ ] Paste one `RTRACK1` post line into `#ingest`. Within one poll interval a message appears in `#new-posts` with a ping, and the Open on Reddit button opens the right link.
- [ ] Responded moves it to `#active` and removes it from `#new-posts`. Done moves it to `#archive`. In a second post, Dismiss deletes the message; pasting the same line again records nothing.
- [ ] Restart the container, then press buttons on messages created before the restart. They still work.
- [ ] Paste a line with `"bf": true`. The message arrives without a notification.

**Out of scope.** Slash commands (brief 6), the Feeder.

## Brief 6: Slash commands, config sync, export and import

**Goal.** The owner manages everything from Discord: feeds, the max post age, status, backups and restores. Every change reaches the Feeder through the `#config` channel.

**Prerequisites.** Briefs 1, 2, 4 and 5 done.

**Where.** `implementations/reddit_leads/commands/` and `implementations/reddit_leads/config_sync.py`.

### Rules for all commands

- Guild-only, registered to `DISCORD_GUILD_ID` (so they appear immediately), restricted to the owner (set the command's default permissions to administrator **and** check `interaction.user.id == DISCORD_OWNER_ID`).
- Replies are **ephemeral** (only the owner sees them), except where noted.
- Validation errors from `validate_feed_input` are shown to the owner in plain words. Never show a stack trace.
- Any command that changes configuration must finish by running the config sync (below). If the sync fails, say so in the reply instead of claiming success.

### Commands

| Command | Behaviour |
| --- | --- |
| `/feed add name query? subreddits? interval? max_age_days?` | Creates a feed. `subreddits` is comma separated (`forhire, r/slavelabour`). `interval` defaults to 15 (minimum 5). Replies with the feed ID and a reminder that its first results arrive within about 5 minutes. |
| `/feed list` | Lists every feed: ID, name, query, subreddits, interval, enabled or paused, max age. |
| `/feed edit id ...` | Changes any field. `id` has autocomplete over existing feeds. To clear `query` or `subreddits`, the owner types a single `-`. The result must still satisfy "at least one of query or subreddits". |
| `/feed toggle id` | Pauses or resumes a feed. A paused feed stays in `#config` with `"on": false`. |
| `/feed remove id` | Asks for confirmation with a button, then deletes the feed. Posts already recorded stay. |
| `/settings show` | Shows the global max post age and the notification behaviour. |
| `/settings max_age days` | Sets the global maximum post age (1 to 365). Applies to future posts; existing posts are not deleted. |
| `/status` | Counts of posts by status, number of feeds, time of the last heartbeat and how long ago, time of the last ingest message processed, the last error from the Feeder, the current epoch, database file size, and uptime. Warn visibly if no heartbeat for over 2 hours. |
| `/sync reset_backfill?` | Rebuilds the `#config` channel from the database. If `reset_backfill` is true, also bumps the epoch so the Feeder re-checks every feed. |
| `/export` | Replies with an attached JSON file named `reddit-tracker-export-YYYYMMDD-HHMM.json` made by `export_all()`. If the file exceeds Discord's upload limit, say so and write it to `/data/exports/` instead. |
| `/import file` | See below. |

### Config sync (`config_sync.py`)

`sync_config()` makes `#config` match the database. The channel itself is the source of truth for what exists, so a lost database column never causes duplicates.

1. Build the desired set: one global message and one message per feed, each exactly as specified in section 5.1, serialised with compact separators and no extra spaces.
2. Read the Tracker's own messages in `#config` and parse the feed ID (or the global marker) from each.
3. Create what is missing, **edit in place** what differs, and delete the Tracker's own messages that match nothing. Never touch other people's messages.
4. Keep the stored message IDs as hints only.
5. Run it at startup, after every config-changing command, after an import, and from `/sync`. Retry transient Discord errors a few times with backoff.

### Import flow (`/import file`)

1. Reject attachments over 5 MB or that are not valid JSON.
2. Run the validation from brief 2 **without applying it**. On failure, reply with the specific problem and change nothing.
3. Reply with a summary (number of feeds, posts by status) and two buttons: **Replace everything** (danger) and **Cancel**. The buttons expire after 60 seconds.
4. On confirm: first write an automatic safety backup of the current data to `/data/backups/pre-import-<timestamp>.json`. Then call `import_all()` (one transaction, bumps the epoch). Then delete the Tracker's own messages in `#new-posts`, `#active` and `#archive` (individually, with rate-limit handling, reporting progress in the ephemeral reply), run `reconcile()` from brief 5 to republish everything silently, and run `sync_config()`.
5. Tell the owner the result, including that large archives take time (about one message per second).

### Optional but recommended

A daily automatic export to `/data/backups/` keeping the last 7 files, so a lost chat history does not mean lost data.

### Tests

- [ ] Each command with fake interactions: success, validation error, non-owner refusal.
- [ ] `/feed edit` clearing a field with `-`, and refusing to clear the last remaining one.
- [ ] `sync_config`: creates, edits in place (same message ID), deletes removed feeds, ignores foreign messages, and is idempotent (a second run makes zero Discord calls that change anything).
- [ ] A message built for a feed with the maximum field sizes is at most 2000 characters.
- [ ] Import: dry-run failure changes nothing; confirm path writes the safety backup first; cancel and timeout do nothing.

### Acceptance criteria (manual)

- [ ] `/feed add` makes a correctly formatted message appear in `#config`; `/feed edit` changes that same message; `/feed remove` deletes it; restarting the container creates no duplicates.
- [ ] `/export`, then wipe the database file, then `/import` restores feeds, posts and statuses, and the Discord channels are rebuilt to match.
- [ ] A corrupted export file is refused with a clear message and nothing changes.
- [ ] Only the owner can use any command or button.
- [ ] `/status` matches reality (counts, last heartbeat).

**Out of scope.** Rating, LLM features, the Reddit inbox.

## Brief 7: Packaging, deployment, documentation and end-to-end test

**Goal.** The finished system runs unattended on an old machine or small server, survives restarts and outages, is documented for the owner, and has been tested end to end with the real Feeder.

**Prerequisites.** Briefs 1 to 6 done and the Feeder installed and approved (Part 2, step F).

### Steps

1. **One Dockerfile** at the repo root: slim Python base image (the version the skeleton uses), no compilers or browser in the final image, a non-root user, `PYTHONUNBUFFERED=1`, a `HEALTHCHECK` using the `/health` endpoint. Keep layers small and order them so dependency installation is cached.
2. **`docker-compose.yml`** with a single service: `restart: unless-stopped`, `env_file: .env`, a volume mapping `./data` to `/data` (database, `backups/`, `exports/`), a memory limit of about 256 MB, and log rotation (`json-file` driver, 10 MB, 3 files).
3. **SQLite settings:** WAL mode and a busy timeout. The database path must be under `/data`.
4. **Startup order** (enforce it in code and document it): validate environment variables, run migrations, apply the first-run rule (brief 4), connect to Discord, register persistent buttons, sync `#config`, reconcile messages, then start the polling loop.
5. **Startup self-check** with actionable errors. Confirm every configured channel exists and the Tracker has View Channel, Send Messages, Embed Links, Attach Files and Read Message History in each, and that the Feeder bot is a member of the server. A failure message must point to the relevant step of Part 2, for example "Tracker cannot see #config; see Part 2, step D".
6. **Graceful shutdown:** on SIGTERM finish the current cycle, save the cursor, and close the database.
7. **README.md** for the owner, covering: what it does, a diagram, Part 2 summarised with a pointer to this document, the command reference, backup and restore, how to read `/status`, a troubleshooting table (no posts arriving, buttons not responding, heartbeat missing, domain not approved), and how to move to another machine (copy `.env` and `/data`, or use `/export` and `/import`).
8. **Hosting notes** in the README: a VPS works the same way as the home machine. For Railway or any free tier, SQLite needs a persistent volume; confirm that the chosen plan provides one and does not put the container to sleep, since a sleeping Tracker only delays processing (the ingest channel keeps the backlog) but a missing volume loses the database. Mark these as things to verify when moving, not guarantees.
9. **CI (optional but cheap):** a GitHub Actions workflow that runs `pytest` for the Tracker and `vitest` plus the type check for the Feeder.
10. **End-to-end test** with the real Feeder. Run this checklist and paste the results into `docs/E2E_RESULTS.md`:
    - [ ] Fresh database: the Tracker starts, `#config` gets the global message, and the epoch is recorded.
    - [ ] `/feed add` for the phrase "looking for developer" with a 1-day max age: within about 10 minutes, up to 15 silent messages appear in `#new-posts`.
    - [ ] `/feed add` for a subreddit-only feed and a subreddit plus keyword feed: both produce results.
    - [ ] A genuinely new matching post arrives later and **pings**.
    - [ ] Responded, Done, Dismiss, and Open on Reddit all work. A dismissed post never returns.
    - [ ] Restart the container: no duplicates, old buttons still work.
    - [ ] Stop the Tracker for 30 minutes then start it: backlog is processed once, no duplicates.
    - [ ] Pause the Feeder (uninstall or remove its permission): the "silent" notice appears after 2 hours; restore it and the recovery notice appears.
    - [ ] `/export`, delete `/data`, restart, `/import`: everything is restored.
    - [ ] A 24-hour soak: idle memory stays under 150 MB, no growth trend, no error spam.

**Acceptance criteria.** Every box above is checked and recorded; the README lets someone who has never seen the project install it using only the README and Part 2; the final image size and memory are recorded against the "before" numbers from brief 1.

## Part 4: Risks, future hooks and open items

### Risks

1. **Devvit fetch-domain approval (blocking).** Without Reddit's approval of `discord.com` for this app, the Feeder cannot talk to Discord and the architecture does not work. Other Devvit apps already relay posts to Discord, which is encouraging, but approval for this app is not guaranteed. The spike in brief 3 settles it first. If it fails, the owner must choose between alternatives (for example a licensed data vendor, or Devvit's limited-access external endpoints). Do not build around a failure without that decision.
2. **Unverified Devvit limits.** The scheduler's minimum interval, the maximum run time per call, the exact post field names, and the Redis API details were not confirmed from primary documentation. The spike answers them.
3. **Search freshness.** Reddit's documentation says search availability and ranking of newly indexed content depend on Reddit's search service, so some posts may appear in results minutes after they are posted. The search window options (`day`, `week`, and so on) are coarse, which is why the age filter is applied again in code.
4. **Reddit policy changes.** Reddit has been changing access rules repeatedly. Devvit is the supported route, but its rules can change. Keep the Feeder small so it can be replaced.
5. **Policy limits on data use.** Reddit's Responsible Builder Policy forbids selling or licensing Reddit data and using it to train models without written approval. Personal triage is fine; re-read the policy before adding the LLM layer.
6. **Feed configuration lives in a Discord channel.** Your keywords are visible to Discord and to the Feeder token. Acceptable for a private single-user server; do not put secrets in feed names or queries.
7. **Data loss.** SQLite on one machine. Mitigated by `/export` and the optional daily backup. The ingest channel history can also help recover recent posts.

### Hooks to leave for later versions (do not build now)

- **LLM rating layer.** Insert one stage between "record post" and "publish": a `Rater` interface with `rate(post, criteria_text) -> Rating | None` that returns `None` in v1. Later migrations add nullable `rating` and `rating_reason` columns to `posts`, and the renderer already accepts an optional rating (brief 5, step 10). The second part, where the LLM generates search terms from the owner's description, writes ordinary feeds through the same repository and config sync, so no new Feeder contract is needed; add an `origin` column to `feeds` then. Sending post text to an LLM provider shares Reddit data with a third party, so check Reddit's policy first.
- **Reddit inbox integration.** The Devvit documentation lists some private user data an app cannot read. Whether an app can read the owner's private messages was **not confirmed**. Make that the first research task of that version. The database already stores `responded_at`, the post author and the post ID, which is what linking conversations to posts will need.

### Open items for the owner

1. **Backfill when adding a feed later.** As written, a new feed also backfills up to 15 recent posts silently. Keep this, or add a per-feed "skip backfill" option?
2. **Minimum interval of 5 minutes** is fine?
3. **Archive retention:** archived posts are kept forever. Add a limit?
4. **Subreddit creation** may be blocked for a new account (Part 2, step E). Do you have an account old enough?
5. **Spike outcome** decides whether to continue (brief 3, section 3.1).