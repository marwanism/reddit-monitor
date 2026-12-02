import { FeedConfig } from "./config.js";

export type RedditWindow = "day" | "week" | "month" | "year";

export function searchWindow(maxAgeDays: number): RedditWindow {
  if (maxAgeDays <= 1) return "day";
  if (maxAgeDays <= 7) return "week";
  if (maxAgeDays <= 31) return "month";
  return "year";
}

export interface RedditClient {
  searchPosts(options: Record<string, unknown>): Promise<any[]>;
  getNewPosts(options: Record<string, unknown>): Promise<any[]>;
}

export async function fetchFeedPosts(reddit: RedditClient, feed: FeedConfig, maxAgeDays: number): Promise<any[]> {
  const timeframe = searchWindow(maxAgeDays);
  const results: any[] = [];
  if (feed.q && feed.subs.length === 0) {
    results.push(...await reddit.searchPosts({ query: feed.q, sort: "new", timeframe, limit: 50 }));
  } else if (feed.q) {
    for (const sub of feed.subs) {
      results.push(...await reddit.searchPosts({ query: feed.q, sort: "new", timeframe, limit: 25, subredditName: sub }));
    }
  } else {
    for (const sub of feed.subs) {
      results.push(...await reddit.getNewPosts({ subredditName: sub, limit: 25 }));
    }
  }
  return results;
}
