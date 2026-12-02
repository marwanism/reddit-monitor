import os

SOURCE_KEY = "hacker_news"
START_URL = "https://news.ycombinator.com/"
NOTIFY_CHANNEL_ID = os.getenv("HACKER_NEWS_CHANNEL_ID", "").strip() or None

DEFAULT_MIN_SCORE = 100