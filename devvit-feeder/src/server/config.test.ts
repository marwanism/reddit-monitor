import { describe, expect, it } from "vitest";
import { parseConfigMessages } from "./config.js";
import { buildPostMessage } from "./format.js";
import { searchWindow } from "./reddit.js";

describe("feeder config", () => {
  it("parses valid config and skips bad feeds", () => {
    const parsed = parseConfigMessages([
      { content: 'RTCFG1 {"t":"global","epoch":3,"max_age_days":7}' },
      { content: 'RTCFG1 {"t":"feed","id":"f_ab12","name":"Dev","q":"developer","subs":[],"every":15,"on":true}' },
      { content: 'RTCFG1 {"t":"feed","id":"bad","name":"Bad","q":"","subs":[],"every":2,"on":true}' },
    ]);
    expect(parsed?.epoch).toBe(3);
    expect(parsed?.feeds).toHaveLength(1);
  });
  it("returns null without a global message", () => {
    expect(parseConfigMessages([{ content: "hello" }])).toBeNull();
  });
});

describe("message format", () => {
  it("stays under the ingest limit and remains valid JSON", () => {
    const text = buildPostMessage({
      id: "t3_abc",
      title: "T".repeat(1000),
      body: "@everyone ".repeat(1000),
      permalink: "/r/test/comments/abc/",
      author: "@bad",
    }, "f_ab12", true);
    expect(text.length).toBeLessThanOrEqual(1900);
    expect(JSON.parse(text.slice("RTRACK1 ".length)).t).toBe("post");
  });
});

it("maps search windows", () => {
  expect(searchWindow(1)).toBe("day");
  expect(searchWindow(7)).toBe("week");
  expect(searchWindow(31)).toBe("month");
  expect(searchWindow(365)).toBe("year");
});
