export interface RedditPost {
  id: string;
  title: string;
  body?: string;
  author?: { name?: string } | string;
  subredditName?: string;
  subreddit?: string;
  permalink?: string;
  createdAt?: Date | string | number;
  createdUtc?: number;
  score?: number;
  commentCount?: number;
  comments?: number;
  url?: string;
}

function epochSeconds(post: RedditPost): number {
  if (typeof post.createdUtc === "number") return post.createdUtc;
  if (typeof post.createdAt === "number") return post.createdAt;
  if (typeof post.createdAt === "string") return Math.floor(Date.parse(post.createdAt) / 1000);
  if (post.createdAt instanceof Date) return Math.floor(post.createdAt.getTime() / 1000);
  return 0;
}

export function buildPostMessage(post: RedditPost, feedId: string, backfill: boolean): string {
  let title = String(post.title || "").slice(0, 250);
  let body = String(post.body || "").replace(/\s+/g, " ").trim();
  const permalink = post.permalink || post.url || "";
  const absolute = permalink.startsWith("http") ? permalink : `https://www.reddit.com${permalink}`;
  const author = typeof post.author === "string" ? post.author : post.author?.name || "unknown";
  const subreddit = post.subredditName || post.subreddit || "unknown";
  const object = {
    v: 1,
    t: "post",
    feed: feedId,
    id: post.id.startsWith("t3_") ? post.id : `t3_${post.id}`,
    sr: subreddit.replace(/^r\//, ""),
    title,
    author,
    url: absolute,
    created: epochSeconds(post),
    score: Number(post.score || 0),
    comments: Number(post.commentCount ?? post.comments ?? 0),
    body,
    bf: backfill,
  };
  let text = `RTRACK1 ${JSON.stringify(object)}`;
  if (text.length <= 1900) return text;
  const excess = text.length - 1900;
  if (body.length > excess) body = body.slice(0, Math.max(0, body.length - excess));
  else body = "";
  object.body = body;
  text = `RTRACK1 ${JSON.stringify(object)}`;
  if (text.length <= 1900) return text;
  title = title.slice(0, Math.max(0, 250 - (text.length - 1900)));
  object.title = title;
  return `RTRACK1 ${JSON.stringify(object)}`.slice(0, 1900);
}
