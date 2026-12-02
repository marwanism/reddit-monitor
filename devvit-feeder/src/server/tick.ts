import { FeedConfig, FeederConfig, parseConfigMessages } from "./config.js";
import { buildPostMessage, RedditPost } from "./format.js";
import { fetchFeedPosts, RedditClient } from "./reddit.js";
import { StateStore } from "./state.js";

export interface TickDependencies {
  discord: {
    readConfigMessages(): Promise<Array<{ id: string; content: string }>>;
    sendIngest(text: string): Promise<boolean>;
  };
  reddit: RedditClient;
  state: StateStore;
  now: () => number;
}

function createdSeconds(post: RedditPost): number {
  if (typeof post.createdUtc === "number") return post.createdUtc;
  if (typeof post.createdAt === "number") return post.createdAt;
  if (typeof post.createdAt === "string") return Math.floor(Date.parse(post.createdAt) / 1000);
  if (post.createdAt instanceof Date) return Math.floor(post.createdAt.getTime() / 1000);
  return 0;
}

export async function runTick(deps: TickDependencies): Promise<void> {
  const now = deps.now();
  if (!await deps.state.acquire("lock", 240)) return;
  try {
    const messages = await deps.discord.readConfigMessages();
    const config = parseConfigMessages(messages);
    if (!config) return;
    const storedEpoch = await deps.state.get("epoch");
    if (storedEpoch !== String(config.epoch)) {
      const seenKeys = await deps.state.keys("seen:*");
      const runKeys = await deps.state.keys("lastrun:*");
      await deps.state.delete([...seenKeys, ...runKeys]);
      await deps.state.set("epoch", String(config.epoch));
    }

    const due: FeedConfig[] = [];
    for (const feed of config.feeds) {
      if (!feed.on) continue;
      const last = await deps.state.get(`lastrun:${feed.id}`);
      if (!last || now - Number(last) >= feed.every * 60 - 30) due.push(feed);
    }
    due.sort((a, b) => {
      const pa = Number(deps.state ? 0 : 0);
      return pa;
    });
    const started = Date.now();
    let postsSent = 0;
    let feedsRun = 0;
    for (const feed of due.slice(0, 5)) {
      if (postsSent >= 25 || Date.now() - started > 20_000) break;
      const age = feed.age ?? config.maxAgeDays;
      const last = await deps.state.get(`lastrun:${feed.id}`);
      const backfill = !last;
      try {
        let eligible = await fetchFeedPosts(deps.reddit, feed, age);
        const seen = await deps.state.zRange(`seen:${feed.id}`);
        const seenIds = new Set(seen.map((item) => item.id));
        const batchIds = new Set<string>();
        eligible = eligible.filter((post) => {
          const created = createdSeconds(post);
          const id = String(post.id);
          if (now - created > age * 86400 || seenIds.has(id) || batchIds.has(id)) return false;
          batchIds.add(id);
          return true;
        }).sort((a, b) => createdSeconds(a) - createdSeconds(b));
        const toSend = backfill ? eligible.slice(-15) : eligible;
        if (backfill) {
          for (const post of eligible) {
            await deps.state.zAdd(`seen:${feed.id}`, String(post.id), createdSeconds(post));
          }
        }
        for (const post of toSend) {
          if (postsSent >= 25) break;
          const sent = await deps.discord.sendIngest(buildPostMessage(post, feed.id, backfill));
          if (sent) {
            await deps.state.zAdd(`seen:${feed.id}`, String(post.id), createdSeconds(post));
            postsSent++;
          }
        }
        feedsRun++;
        await deps.state.set(`lastrun:${feed.id}`, String(now));
        await deps.state.zRemRangeByScore(`seen:${feed.id}`, now - (age + 1) * 86400);
      } catch {
        const errSent = await deps.state.get(`errsent:${feed.id}`);
        if (!errSent) {
          await deps.discord.sendIngest(`RTRACK1 ${JSON.stringify({ v: 1, t: "err", ts: now, feed: feed.id, msg: "feed failed" })}`);
          await deps.state.set(`errsent:${feed.id}`, "1");
        }
      }
    }
    await deps.state.increment("counters", "feeds_run", feedsRun);
    await deps.state.increment("counters", "posts_sent", postsSent);
    const lastHeartbeat = Number(await deps.state.get("lasthb") || 0);
    if (now - lastHeartbeat >= 55 * 60) {
      const hb = {
        v: 1,
        t: "hb",
        ts: now,
        feeds_run: await deps.state.getCounter("counters", "feeds_run"),
        posts_sent: await deps.state.getCounter("counters", "posts_sent"),
      };
      if (await deps.discord.sendIngest(`RTRACK1 ${JSON.stringify(hb)}`)) {
        await deps.state.set("lasthb", String(now));
        await deps.state.resetCounter("counters");
      }
    }
  } finally {
    await deps.state.release("lock");
  }
}
