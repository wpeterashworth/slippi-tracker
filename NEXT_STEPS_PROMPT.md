# Handoff prompt

Run `python ingest.py` first so there's real data to look at. Then paste the block
below into Claude Code in VS Code.

---

## Prompt to paste

I'm building a Slippi replay stats tracker in Python. The ingest half is done —
`ingest.py` parses `.slp` files with `peppi-py` and writes one row per game to a
SQLite database (`slippi.db`), flattened to my perspective. I play Falco.

**Existing files:** `config.py` (my connect code, replay dir, DB path),
`melee_ids.py` (character/stage lookup tables), `ingest.py` (the parser).

**The `games` table schema** — read `ingest.py` for the authoritative version, but
the columns that matter for analysis are:

- `mode` — `ranked` / `unranked` / `direct` / `offline`
- `match_id`, `game_number`, `tiebreaker` — games in the same set share a `match_id`
- `started_at` (ISO 8601 string), `duration_seconds`
- `stage`, `stage_id`
- `my_char`, `opp_char`, `opp_code`, `opp_display_name`
- `result` — `'win'` / `'loss'` / `'unknown'`
- `end_method` — `GAME` / `TIME` / `NO_CONTEST` / `UNRESOLVED`
- `lras_by_me` — 1 if I quit out, 0 if they did, NULL otherwise

**Build me `dashboard.py`, a Streamlit app.** Requirements:

1. **Load once, cache it.** `@st.cache_data` on a function that reads the whole
   `games` table into a pandas DataFrame. Parse `started_at` to datetime.

2. **Sidebar filters** — mode (multiselect, default `ranked`), date range,
   opponent character (multiselect), stage (multiselect), and a
   "legal stages only" toggle using `LEGAL_STAGES` from `melee_ids.py`.

3. **Junk filtering, on by default but toggleable.** Exclude games under 30
   seconds and games where `result = 'unknown'`. Handwarmers and connection
   failures will wreck the numbers otherwise. Show the excluded count so I know
   what's being dropped.

4. **Top-line metrics row** — total games, win rate, record (W-L), and total
   play time in hours.

5. **Win rate by opponent character** — horizontal bar chart, sorted by game
   count descending. Show the game count on each bar and grey out or annotate
   any matchup with fewer than 10 games, since those percentages are noise. Add
   Wilson score confidence intervals as error bars.

6. **Win rate by stage** — same treatment.

7. **Matchup × stage heatmap** — win rate by (opponent character, stage), with
   cells below a minimum sample size left blank rather than shown as 0% or 100%.

8. **Performance over time** — rolling win rate (window size adjustable via
   slider, default 25 games) plotted against game index, not calendar date, so
   the line isn't distorted by gaps between sessions.

9. **Session analysis** — group games into sessions by clustering `started_at`
   with gaps over 2 hours as a boundary. For each session show game count,
   win rate, and duration. Then chart win rate by position within the session
   (game 1, game 2, ...) to see whether I warm up or tilt off.

10. **Set-level view** — group by `match_id` to get Bo3/Bo5 set results rather
    than individual games. Show set win rate alongside game win rate.

**Style notes:** use Plotly for charts, not `st.bar_chart`. Keep the SQL in
functions rather than inline strings scattered through the UI. Don't add
authentication or persistence. Wrap the "no data yet" case so the app doesn't
crash on an empty DB.

After the dashboard works, add `watch.py`: a `watchdog` observer on `REPLAY_DIR`
that calls `ingest_file()` on new `.slp` files. Debounce it — Dolphin writes the
file incrementally, so wait until the size has been stable for ~2 seconds before
parsing, and handle the partial-file exception gracefully.

---

## Analysis ideas worth adding once the basics work

- **Costume tracking.** `opp_costume` plus `opp_char` tells you which Fox colour
  beats you. Mostly a joke, occasionally a real tell about a specific player.
- **Rematch records.** Group by `opp_code` to find your recurring opponents and
  your head-to-head against each.
- **Time-of-day performance.** Extract hour from `started_at`. Most people have
  a window where they're measurably worse, and are wrong about which one it is.
- **Tilt detection.** Does win rate drop after a loss? After two losses? Compare
  the conditional win rate to your baseline.
- **Stage striking value.** Combine matchup and stage win rates to figure out
  which stages you should actually be striking against each character, rather
  than which ones you *think* you're good on.

## If you want frame-level stats later

`ingest.py` uses `skip_frames=True`, which is why it's fast. If you later want
things like L-cancel rate, wavedash count, or damage per opening, re-parse with
`skip_frames=False` and write to a separate table — the frame data is large
enough that you don't want it in the same ingest pass.
