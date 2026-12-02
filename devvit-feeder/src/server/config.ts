export interface FeedConfig {
  id: string;
  name: string;
  q: string;
  subs: string[];
  every: number;
  on: boolean;
  age?: number;
}

export interface FeederConfig {
  epoch: number;
  maxAgeDays: number;
  feeds: FeedConfig[];
}

interface DiscordMessage { id?: string; content: string }

export function parseConfigMessages(messages: DiscordMessage[]): FeederConfig | null {
  let global: { epoch: number; max_age_days: number } | null = null;
  const feeds: FeedConfig[] = [];
  for (const message of messages) {
    if (!message.content.startsWith("RTCFG1 ")) continue;
    try {
      const value = JSON.parse(message.content.slice("RTCFG1 ".length));
      if (value.t === "global" && Number.isInteger(value.epoch) && Number.isInteger(value.max_age_days)) {
        global = { epoch: value.epoch, max_age_days: value.max_age_days };
      } else if (value.t === "feed") {
        const q = typeof value.q === "string" ? value.q : "";
        const subs = Array.isArray(value.subs) ? value.subs.filter((s: unknown) => typeof s === "string") : [];
        const validId = /^f_[a-z0-9]{4}$/.test(value.id);
        const validName = typeof value.name === "string" && value.name.length >= 1 && value.name.length <= 60;
        const validInterval = Number.isInteger(value.every) && value.every >= 5;
        if (!validId || !validName || (!q && subs.length === 0) || !validInterval) continue;
        feeds.push({
          id: value.id,
          name: value.name,
          q,
          subs,
          every: value.every,
          on: value.on !== false,
          ...(Number.isInteger(value.age) ? { age: value.age } : {}),
        });
      }
    } catch {
      // A malformed machine message is ignored.
    }
  }
  return global ? { epoch: global.epoch, maxAgeDays: global.max_age_days, feeds } : null;
}
