from monitor_notify.core.interfaces.adapter import BaseAdapter


class RedditIngestAdapter(BaseAdapter):
    source_key = "reddit_ingest"

    def fetch(self, watch):
        return []
