# Reddit Lead Tracker

Reddit Lead Tracker watches configured Reddit searches and subreddit feeds through a Devvit app, records matched posts in SQLite, and sends one triage message per lead to a private Discord server.

## Runtime

```text
Owner -> Discord slash commands/buttons
       -> Python Tracker (one combined process, SQLite)
       -> #config / #ingest
       -> Devvit Feeder -> Reddit
```

Only `SERVICE_ROLE=combined` and `DATABASE_BACKEND=sqlite` are supported.

## Discord channels

- `#new-posts`: new leads
- `#active`: responded leads
- `#archive`: completed leads
- `#ingest`: machine posts and heartbeats from the Feeder
- `#config`: machine-readable feed configuration

## Setup

Follow all credential and account steps in `reddit-monitor_roadmap.md`, especially Discord bot permissions and Devvit settings.

1. Create the Discord server, bots, private channels, and IDs.
2. Copy `.env.example` to `.env`.
3. Fill in the Tracker variables and never commit `.env`.
4. Start the Tracker:

```bash
docker compose up --build
```

The Devvit app setup is under `devvit-feeder/README.md`. It requires Node.js 22, Reddit account setup, and Discord fetch-domain approval.

## Commands

- `/feed add`, `/feed list`, `/feed edit`, `/feed toggle`, `/feed remove`
- `/settings show`, `/settings max_age`
- `/status`
- `/sync`, `/export`, `/import`
- `/reset`

The owner-only commands are registered to `DISCORD_GUILD_ID`.

## Backup and restore

Use `/export` to download JSON. Safety backups are written under `/data/backups`. For a machine move, copy `.env` and `/data`, or export from the old machine and import into the new one.

## Troubleshooting

| Problem | Check |
|---|---|
| No posts arrive | Confirm the first-run epoch, `/feed add`, the Feeder tick, and `/status` heartbeat |
| Heartbeat missing | Confirm the Feeder bot is in `#ingest` and `#config`, and the Discord domain is approved |
| Buttons do not respond | Confirm `DISCORD_OWNER_ID` and persistent commands after restart |
| Config missing | Run `/sync` and confirm the Tracker bot can read/write `#config` |
| Domain denied | Stop and review `devvit-feeder/README.md`; do not add scraping or browser automation |

## Hosting

SQLite requires persistent storage. Home machines and VPS hosts should mount `./data:/data`. For Railway or another hosted plan, verify a persistent volume and disable container sleep. The ingest channel remains a durable queue, but `/data` loss loses the database and local Discord message references.
