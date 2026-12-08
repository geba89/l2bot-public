"""A Lineage II Interlude proxy bot.

The bot sits between the game client and the server, decrypts both the login
and game protocols, maintains a picture of the world from the packets it sees,
and injects its own packets to act.
"""

__version__ = "0.1.0"
