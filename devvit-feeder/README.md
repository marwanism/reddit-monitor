# Lead Feeder

A server-only Devvit app that reads private Discord feed configuration and sends matched public Reddit posts to the private ingest channel.

## Spike results

The external owner-dependent spike is not complete in this workspace. Status:

- Discord domain approval: pending owner upload and Reddit developer-review confirmation.
- Scheduler interval: pending 30-minute observation in a private subreddit.
- Scheduler run time: pending a deployed slow-handler test.
- Reddit SDK post fields: implementation uses `id`, `title`, `body`, `author.name`, `subredditName`, `permalink`, `createdAt`, `score`, and `commentCount`; the SDK/production spike must confirm exact names and permalink format.

Do not enable production ingest until the domain is approved and these four questions are answered with evidence.

## Fetch Domains

`discord.com`: used to read this app's feed configuration from, and to send matched Reddit posts to, the owner's private Discord server. Only the channel IDs and bot token configured by the owner are used.

## Owner setup

```bash
npx devvit login
npx devvit upload
npx devvit install <private-subreddit>
npx devvit settings set discordFeederToken
npx devvit settings set discordIngestChannelId
npx devvit settings set discordConfigChannelId
```
