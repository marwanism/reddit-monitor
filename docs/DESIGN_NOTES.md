# Terminology mapping

| Roadmap term | Repository implementation |
|---|---|
| Tracker | The Python process and `reddit_leads` implementation |
| Feed | `feeds` row and `reddit_leads.repository.RedditRepository` |
| Source / adapter / evaluator | Skeleton framework interfaces, mapped to Discord ingest for V1 |
| Feeder | `devvit-feeder/` TypeScript app |
| Poller | Skeleton polling engine; it invokes the ingest adapter |
| Config sync | `implementations/reddit_leads/config_sync.py` |

## Open questions

- The final Devvit SDK shape and Discord fetch-domain approval must be confirmed with the owner account.
- Reddit post field names and run limits are verified only after the owner completes the Brief 3 spike.
- This implementation uses epoch seconds consistently. Discord timestamps remain RFC/Discord formatted at render time.

## Size measurements

- Before: Not available in this workspace; no baseline image was built before implementation.
- After: Record `docker images` and `docker stats` results here after the owner supplies credentials and the container can be built.
