import os

SOURCE_KEY = "hacker_news_stream"
START_URL = "https://news.ycombinator.com/newest"
NOTIFY_CHANNEL_ID = os.getenv("HACKER_NEWS_STREAM_CHANNEL_ID", "").strip() or None

# Default keyword set for /create. The user can pass a comma-separated
# list on the command line to override.
DEFAULT_KEYWORDS = ["python", "monitoring"]

# How many new-story ids to keep in the internal_state cursor. The
# adapter trims the list to this size so a long-running process does
# not accumulate unbounded state.
MAX_SEEN_IDS = 500