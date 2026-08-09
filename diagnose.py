"""
Diagnostic: dump what's actually inside a few replays so we can see why
extract_row isn't matching. Run: python diagnose.py
"""

import os
import glob
from peppi_py import read_slippi

import config

print(f"Config says your code is: {config.MY_CONNECT_CODE!r}")
print(f"Scanning: {config.REPLAY_DIR}\n")

paths = sorted(
    glob.glob(os.path.join(config.REPLAY_DIR, "**", "*.slp"), recursive=True)
)
if not paths:
    raise SystemExit("No .slp files found at that path.")

print(f"Found {len(paths)} replays. Inspecting the 5 most recent:\n")

code_tally = {}

for path in paths[-5:]:
    print("=" * 70)
    print(os.path.basename(path))
    try:
        game = read_slippi(path, skip_frames=True)
    except Exception as exc:
        print(f"  parse failed: {type(exc).__name__}: {exc}")
        continue

    start = game.start
    print(f"  slippi version : {'.'.join(str(n) for n in start.slippi.version)}")
    print(f"  is_teams       : {start.is_teams}")
    print(f"  match          : {start.match}")
    print(f"  player count   : {len(start.players)}")
    for p in start.players:
        print(f"    port={int(p.port)} char={p.character} type={p.type.name}")
        if p.netplay is None:
            print("      netplay: None  <-- no online data in this replay")
        else:
            print(f"      netplay.code = {p.netplay.code!r}")
            print(f"      netplay.name = {p.netplay.name!r}")
            print(f"      netplay.suid = {p.netplay.suid!r}")
            code_tally[p.netplay.code] = code_tally.get(p.netplay.code, 0) + 1
    print(f"  end            : {game.end}")

# Which codes show up most across a wider sample? Yours should be near the top,
# since you're in every one of your own replays.
print("\n" + "=" * 70)
print("Most common connect codes across last 300 replays:")
tally = {}
for path in paths[-300:]:
    try:
        g = read_slippi(path, skip_frames=True)
    except Exception:
        continue
    for p in g.start.players:
        if p.netplay is not None and p.netplay.code:
            tally[p.netplay.code] = tally.get(p.netplay.code, 0) + 1

for code, n in sorted(tally.items(), key=lambda kv: -kv[1])[:10]:
    marker = "  <-- matches your config" if code.upper() == config.MY_CONNECT_CODE.upper() else ""
    print(f"  {code!r:<20} {n:>4} appearances{marker}")

if not tally:
    print("  (none found - these replays have no netplay data at all)")
