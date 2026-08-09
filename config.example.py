"""Local settings. Copy this file to config.py, edit the two values, then run
ingest.py. config.py is gitignored so your personal details stay off GitHub."""

import os

# Your Slippi connect code, e.g. "ABCD#123". This is how the script finds *you*
# in each replay -- ports shuffle between games, connect codes don't.
MY_CONNECT_CODE = "ABCD#123"

# Where Slippi saves replays. On Windows this is usually Documents/Slippi.
REPLAY_DIR = r"C:\Users\you\Documents\Slippi"

# Replays store start times in UTC. The dashboard converts them to this zone so
# dates, sessions, and time-of-day read in your local clock. Use an IANA name
# (not a fixed offset) so daylight saving is handled automatically.
DISPLAY_TIMEZONE = "America/Los_Angeles"

# SQLite file, created next to the scripts.
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "slippi.db")
