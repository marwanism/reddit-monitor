"""Discovery modules: the Discord UI for creating and managing watches.

Two reference implementations ship with the framework:

  - WatchlistDiscovery: /search, /watch, /show_watchlist. For sources
    where the user picks specific items from a catalog.
  - StreamDiscovery: /create, /list, /delete. For sources where the
    user defines a query and the framework notifies on new matches.

Both implement BaseDiscovery. An implementation chooses which to
register (or neither, if it manages watches some other way).

Both take the same three pieces of implementation-specific wiring:

  - channel_resolver: called when a watch is being created, returns
    the Discord channel id where notifications for that watch should
    land. The default stores the channel the command was invoked in.

  - config_modal_factory (watchlist only): called when the user clicks
    Watch, returns a discord.ui.Modal that collects watch_config.
    Optional; if None, watches are created with empty config.

  - command_group (optional): if set, commands are registered under a
    Discord command group of this name. Useful when multiple discovery
    modules coexist on the same bot.
"""

from .stream import StreamDiscovery
from .watchlist import WatchlistDiscovery

__all__ = ["StreamDiscovery", "WatchlistDiscovery"]