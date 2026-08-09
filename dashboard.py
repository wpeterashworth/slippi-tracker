"""
Slippi stats dashboard.

Reads the `games` table written by ingest.py and renders it as a Streamlit app:
matchup and stage win rates, a matchup x stage heatmap, rolling performance,
session and set-level views, plus a few "know thyself" extras (rematches,
time-of-day, tilt).

Run:
    streamlit run dashboard.py

Everything is flattened to *your* perspective already (see ingest.py), so the
analysis is just group-bys on `opp_char`, `stage`, `result`, etc. Win rate is
always computed over decided games only -- 'unknown' results never count as a
loss.
"""

import math
import sqlite3

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

try:
    import config
except ModuleNotFoundError:
    # Cloud deploy (e.g. Streamlit Community Cloud): config.py is gitignored and
    # absent. Fall back to sane defaults, overridable via Streamlit secrets, so
    # the app still runs against the committed slippi.db.
    import os as _os
    import types as _types

    def _secret(key, default):
        try:
            return st.secrets[key]
        except Exception:
            return default

    config = _types.SimpleNamespace(
        DB_PATH=_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "slippi.db"),
        DISPLAY_TIMEZONE=_secret("DISPLAY_TIMEZONE", "America/Los_Angeles"),
        MY_CONNECT_CODE=_secret("MY_CONNECT_CODE", ""),
    )

from melee_ids import LEGAL_STAGES

# --------------------------------------------------------------------------- #
# Palette (validated dataviz default: diverging blue<->red around a 50% pivot,
# blue as the single-series hue, gray for "not enough data").
# --------------------------------------------------------------------------- #
C_BLUE = "#2a78d6"       # win-heavy / single series
C_RED = "#e34948"        # loss-heavy
C_MID = "#f0efec"        # neutral midpoint (~50%)
C_GREY = "#b8b6ae"       # low-sample, "ignore this number"
C_INK = "#0b0b0b"
C_MUTED = "#898781"
C_GRID = "#e1e0d9"

# Diverging colorscale for win rate, pinned so 0.5 is the neutral midpoint.
WINRATE_SCALE = [[0.0, C_RED], [0.5, C_MID], [1.0, C_BLUE]]

st.set_page_config(page_title="Slippi Stats", page_icon="🐦", layout="wide")


# --------------------------------------------------------------------------- #
# Data access -- all SQL lives here, not inline in the UI.
# --------------------------------------------------------------------------- #
def _hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))


def winrate_color(rate, decided_enough=True):
    """Interpolate red->neutral->blue across [0,1]; grey when under-sampled."""
    if not decided_enough or rate is None or (isinstance(rate, float) and math.isnan(rate)):
        return C_GREY
    if rate <= 0.5:
        t = rate / 0.5
        a, b = _hex_to_rgb(C_RED), _hex_to_rgb(C_MID)
    else:
        t = (rate - 0.5) / 0.5
        a, b = _hex_to_rgb(C_MID), _hex_to_rgb(C_BLUE)
    rgb = tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))
    return f"rgb{rgb}"


@st.cache_data(show_spinner=False)
def load_games(db_path=config.DB_PATH):
    """Read the whole games table once. Cached until the file/args change."""
    conn = sqlite3.connect(db_path)
    try:
        df = pd.read_sql_query("SELECT * FROM games", conn)
    finally:
        conn.close()

    # started_at is an ISO-8601 string with a trailing Z (UTC). Parse to UTC,
    # convert to the local display zone so hours/dates read on your own clock,
    # then drop the tz so downstream date math / slider comparisons stay naive.
    df["started_at"] = (
        pd.to_datetime(df["started_at"], utc=True, errors="coerce")
        .dt.tz_convert(config.DISPLAY_TIMEZONE)
        .dt.tz_localize(None)
    )
    return df


# --------------------------------------------------------------------------- #
# Stats helpers
# --------------------------------------------------------------------------- #
def wilson_interval(wins, n, z=1.96):
    """Wilson score CI for a binomial proportion. Returns (lo, hi) in [0,1]."""
    if n == 0:
        return (0.0, 0.0)
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def winrate_by(df, col, min_n):
    """
    Aggregate decided games by `col` -> one row per group with wins, games,
    win_rate, Wilson lo/hi, and an `enough` flag (games >= min_n).
    """
    decided = df[df["result"].isin(["win", "loss"])]
    if decided.empty:
        return pd.DataFrame(
            columns=["group", "games", "wins", "win_rate", "lo", "hi", "enough"]
        )

    g = decided.groupby(col, dropna=False)
    out = g["result"].agg(
        games="count", wins=lambda s: (s == "win").sum()
    ).reset_index()
    out = out.rename(columns={col: "group"})
    out["win_rate"] = out["wins"] / out["games"]
    lohi = out.apply(lambda r: wilson_interval(r["wins"], r["games"]), axis=1)
    out["lo"] = [x[0] for x in lohi]
    out["hi"] = [x[1] for x in lohi]
    out["enough"] = out["games"] >= min_n
    return out.sort_values("games", ascending=False).reset_index(drop=True)


def assign_sessions(df, gap_hours=2.0):
    """
    Cluster games into sessions: a gap between consecutive start times larger
    than `gap_hours` starts a new session. Returns a copy with a `session`
    integer and `game_in_session` (1-indexed) column, ordered by time.
    """
    d = df.dropna(subset=["started_at"]).sort_values("started_at").copy()
    if d.empty:
        d["session"] = pd.Series(dtype=int)
        d["game_in_session"] = pd.Series(dtype=int)
        return d
    gap = d["started_at"].diff() > pd.Timedelta(hours=gap_hours)
    d["session"] = gap.cumsum().astype(int)
    d["game_in_session"] = d.groupby("session").cumcount() + 1
    return d


def fmt_duration(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s"


def style_fig(fig, height=None):
    fig.update_layout(
        template="plotly_white",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=C_INK, size=13),
        margin=dict(l=10, r=10, t=30, b=10),
        hoverlabel=dict(font_size=13),
        showlegend=False,
    )
    fig.update_xaxes(gridcolor=C_GRID, zerolinecolor=C_GRID)
    fig.update_yaxes(gridcolor=C_GRID, zerolinecolor=C_GRID)
    if height:
        fig.update_layout(height=height)
    return fig


# --------------------------------------------------------------------------- #
# Reusable chart: horizontal win-rate bars with count + Wilson error bars.
# --------------------------------------------------------------------------- #
def winrate_bar_chart(agg, label):
    """agg is the output of winrate_by(); draws a sorted horizontal bar chart."""
    # Plot least->most games top-to-bottom so the biggest sample sits on top.
    agg = agg.sort_values("games", ascending=True).reset_index(drop=True)

    colors = [
        winrate_color(r.win_rate, r.enough) for r in agg.itertuples()
    ]
    err_plus = (agg["hi"] - agg["win_rate"]).clip(lower=0)
    err_minus = (agg["win_rate"] - agg["lo"]).clip(lower=0)

    text = [
        f"{r.win_rate:.0%}  (n={r.games}){'' if r.enough else '  ⚠'}"
        for r in agg.itertuples()
    ]

    fig = go.Figure(
        go.Bar(
            x=agg["win_rate"],
            y=agg["group"].astype(str),
            orientation="h",
            marker_color=colors,
            marker_line_width=0,
            error_x=dict(
                type="data",
                symmetric=False,
                array=err_plus,
                arrayminus=err_minus,
                color=C_MUTED,
                thickness=1.2,
                width=3,
            ),
            text=text,
            textposition="outside",
            cliponaxis=False,
            customdata=np.stack(
                [agg["games"], agg["wins"], agg["lo"], agg["hi"]], axis=-1
            ),
            hovertemplate=(
                f"<b>%{{y}}</b><br>{label}<br>"
                "win rate: %{x:.1%}<br>"
                "record: %{customdata[1]} / %{customdata[0]}<br>"
                "95%% CI: %{customdata[2]:.0%} – %{customdata[3]:.0%}"
                "<extra></extra>"
            ),
        )
    )
    fig.add_vline(x=0.5, line_dash="dot", line_color=C_MUTED, line_width=1)
    fig.update_xaxes(range=[0, 1.18], tickformat=".0%", title=None)
    fig.update_yaxes(title=None)
    return style_fig(fig, height=max(220, 34 * len(agg) + 60))


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
def main():
    st.title("🐦 Slippi Stats")
    st.caption(f"Falco · `{config.MY_CONNECT_CODE}` · reading `{config.DB_PATH}`")

    try:
        raw = load_games()
    except Exception as exc:  # missing DB, no table yet, etc.
        st.error(f"Couldn't read the database: {exc}")
        st.info("Run `python ingest.py` first to populate `slippi.db`.")
        st.stop()

    if raw.empty:
        st.warning("No games in the database yet. Run `python ingest.py`.")
        st.stop()

    # ---------------- Sidebar filters ---------------- #
    st.sidebar.header("Filters")

    modes = sorted(raw["mode"].dropna().unique().tolist())
    default_modes = ["ranked"] if "ranked" in modes else modes
    sel_modes = st.sidebar.multiselect("Mode", modes, default=default_modes)

    dates = raw["started_at"].dropna()
    if not dates.empty:
        dmin, dmax = dates.min().date(), dates.max().date()
        date_range = st.sidebar.date_input(
            "Date range", value=(dmin, dmax), min_value=dmin, max_value=dmax
        )
    else:
        date_range = None

    opp_chars = sorted(raw["opp_char"].dropna().unique().tolist())
    sel_opp = st.sidebar.multiselect("Opponent character", opp_chars, default=[])

    legal_only = st.sidebar.toggle("Legal stages only", value=False)
    stage_pool = raw
    if legal_only:
        stage_pool = raw[raw["stage_id"].isin(LEGAL_STAGES)]
    stages = sorted(stage_pool["stage"].dropna().unique().tolist())
    sel_stages = st.sidebar.multiselect("Stage", stages, default=[])

    st.sidebar.divider()
    st.sidebar.subheader("Junk filtering")
    drop_junk = st.sidebar.toggle(
        "Exclude short + unresolved games", value=True,
        help="Drops games under 30s (handwarmers) and 'unknown' results "
             "(crashes, files copied mid-write).",
    )
    min_seconds = st.sidebar.slider("Min game length (s)", 0, 120, 30, 5)

    st.sidebar.divider()
    min_n = st.sidebar.slider(
        "Min sample size", 1, 50, 10,
        help="Groups below this are greyed out / left blank as noise.",
    )

    # ---------------- Apply filters ---------------- #
    df = raw.copy()
    if sel_modes:
        df = df[df["mode"].isin(sel_modes)]
    if date_range and isinstance(date_range, (list, tuple)) and len(date_range) == 2:
        start, end = date_range
        df = df[
            (df["started_at"].dt.date >= start)
            & (df["started_at"].dt.date <= end)
        ]
    if sel_opp:
        df = df[df["opp_char"].isin(sel_opp)]
    if legal_only:
        df = df[df["stage_id"].isin(LEGAL_STAGES)]
    if sel_stages:
        df = df[df["stage"].isin(sel_stages)]

    # Junk filter, applied last so the excluded count reflects everything above.
    before = len(df)
    if drop_junk:
        keep = (df["duration_seconds"].fillna(0) >= min_seconds) & (
            df["result"] != "unknown"
        )
        excluded = int((~keep).sum())
        df = df[keep]
    else:
        excluded = 0

    if df.empty:
        st.warning("No games match these filters. Loosen them in the sidebar.")
        st.stop()

    if drop_junk and excluded:
        st.caption(
            f"⚠️ Excluded **{excluded}** junk games "
            f"(under {min_seconds}s or unresolved) of {before} in the current filter."
        )

    decided = df[df["result"].isin(["win", "loss"])]

    # ---------------- Top-line metrics ---------------- #
    total = len(df)
    wins = int((decided["result"] == "win").sum())
    losses = int((decided["result"] == "loss").sum())
    n_decided = wins + losses
    win_rate = wins / n_decided if n_decided else float("nan")
    play_hours = df["duration_seconds"].fillna(0).sum() / 3600

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Games", f"{total:,}")
    m2.metric("Win rate", f"{win_rate:.1%}" if n_decided else "—")
    m3.metric("Record (W–L)", f"{wins}–{losses}")
    m4.metric("Play time", f"{play_hours:.1f} h")

    st.divider()

    # ---------------- Win rate by matchup / stage ---------------- #
    c_left, c_right = st.columns(2)
    with c_left:
        st.subheader("Win rate by opponent character")
        agg_char = winrate_by(df, "opp_char", min_n)
        if agg_char.empty:
            st.info("No decided games to chart.")
        else:
            st.plotly_chart(
                winrate_bar_chart(agg_char, "vs character"),
                width="stretch",
            )
            st.caption(f"⚠ = fewer than {min_n} games; treat the % as noise.")

    with c_right:
        st.subheader("Win rate by stage")
        agg_stage = winrate_by(df, "stage", min_n)
        if agg_stage.empty:
            st.info("No decided games to chart.")
        else:
            st.plotly_chart(
                winrate_bar_chart(agg_stage, "on stage"),
                width="stretch",
            )

    st.divider()

    # ---------------- Matchup x stage heatmap ---------------- #
    st.subheader("Matchup × stage win rate")
    st.caption(
        f"Blank cells have fewer than {min_n} decided games. "
        "Blue = winning, red = losing, relative to 50%."
    )
    heatmap_matchup_stage(decided, min_n)

    st.divider()

    # ---------------- Performance over time ---------------- #
    st.subheader("Rolling win rate")
    window = st.slider("Rolling window (games)", 5, 100, 25, 5)
    rolling_winrate_chart(decided, window)

    st.divider()

    # ---------------- Session analysis ---------------- #
    st.subheader("Sessions")
    session_analysis(df)

    st.divider()

    # ---------------- Set-level view ---------------- #
    st.subheader("Sets (Bo3/Bo5)")
    set_level_view(df, win_rate)

    st.divider()

    # ---------------- Extras ---------------- #
    st.subheader("Know thyself")
    t1, t2, t3, t4 = st.tabs(
        ["Rematches", "Time of day", "Tilt", "Costumes"]
    )
    with t1:
        rematch_records(df, min_n)
    with t2:
        time_of_day(decided)
    with t3:
        tilt_detection(df, win_rate)
    with t4:
        costume_tell(df, min_n)


# --------------------------------------------------------------------------- #
# Heatmap
# --------------------------------------------------------------------------- #
def heatmap_matchup_stage(decided, min_n):
    if decided.empty:
        st.info("No decided games to chart.")
        return

    g = decided.groupby(["opp_char", "stage"])["result"]
    stat = g.agg(games="count", wins=lambda s: (s == "win").sum()).reset_index()
    stat["win_rate"] = stat["wins"] / stat["games"]
    stat.loc[stat["games"] < min_n, "win_rate"] = np.nan

    # Order rows by total games (most-played matchups on top), cols by games too.
    row_order = (
        decided["opp_char"].value_counts().index.tolist()
    )
    col_order = (
        decided["stage"].value_counts().index.tolist()
    )

    rate = stat.pivot(index="opp_char", columns="stage", values="win_rate")
    games = stat.pivot(index="opp_char", columns="stage", values="games")
    rate = rate.reindex(index=row_order, columns=col_order)
    games = games.reindex(index=row_order, columns=col_order)

    text = np.where(
        rate.notna().values,
        np.vectorize(lambda x: "" if pd.isna(x) else f"{x:.0%}")(rate.values),
        "",
    )
    customdata = np.where(games.notna().values, games.values, np.nan)

    fig = go.Figure(
        go.Heatmap(
            z=rate.values,
            x=[str(c) for c in rate.columns],
            y=[str(i) for i in rate.index],
            zmin=0,
            zmax=1,
            colorscale=WINRATE_SCALE,
            zmid=0.5,
            xgap=2,
            ygap=2,
            text=text,
            texttemplate="%{text}",
            textfont=dict(size=11, color=C_INK),
            customdata=customdata,
            hovertemplate=(
                "<b>%{y}</b> on <b>%{x}</b><br>"
                "win rate: %{z:.0%}<br>games: %{customdata:.0f}"
                "<extra></extra>"
            ),
            colorbar=dict(title="win %", tickformat=".0%", thickness=12),
            hoverongaps=False,
        )
    )
    fig.update_xaxes(side="top", tickangle=-30)
    h = max(280, 30 * len(rate.index) + 120)
    st.plotly_chart(style_fig(fig, height=h), width="stretch")


# --------------------------------------------------------------------------- #
# Rolling win rate (by game index, not calendar date)
# --------------------------------------------------------------------------- #
def rolling_winrate_chart(decided, window):
    d = decided.dropna(subset=["started_at"]).sort_values("started_at").copy()
    if len(d) < window:
        st.info(f"Need at least {window} decided games; have {len(d)}.")
        return

    d = d.reset_index(drop=True)
    d["idx"] = d.index + 1
    d["is_win"] = (d["result"] == "win").astype(int)
    d["roll"] = d["is_win"].rolling(window).mean()
    d["cum"] = d["is_win"].expanding().mean()

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=d["idx"], y=d["cum"], mode="lines",
            line=dict(color=C_GREY, width=1.5, dash="dot"),
            name="cumulative",
            hovertemplate="game %{x}<br>career: %{y:.1%}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=d["idx"], y=d["roll"], mode="lines",
            line=dict(color=C_BLUE, width=2),
            name=f"rolling {window}",
            hovertemplate="game %{x}<br>rolling: %{y:.1%}<extra></extra>",
        )
    )
    fig.add_hline(y=0.5, line_dash="dot", line_color=C_MUTED, line_width=1)
    fig.update_yaxes(range=[0, 1], tickformat=".0%", title="win rate")
    fig.update_xaxes(title="game # (chronological)")
    fig = style_fig(fig, height=380)
    fig.update_layout(
        showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.0, x=0),
    )
    st.plotly_chart(fig, width="stretch")


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
def session_analysis(df):
    d = assign_sessions(df)
    if d.empty or d["session"].nunique() == 0:
        st.info("No timestamped games to build sessions from.")
        return

    dec = d[d["result"].isin(["win", "loss"])]
    rows = []
    for _sid, grp in d.groupby("session"):
        gdec = grp[grp["result"].isin(["win", "loss"])]
        w = int((gdec["result"] == "win").sum())
        n = len(gdec)
        span = grp["started_at"].max() - grp["started_at"].min()
        rows.append(
            {
                "Session": grp["started_at"].min().strftime("%Y-%m-%d %H:%M"),
                "Games": len(grp),
                "W–L": f"{w}–{n - w}",
                "Win rate": (100 * w / n) if n else float("nan"),
                "Duration": fmt_duration(span.total_seconds()),
            }
        )
    table = pd.DataFrame(rows).sort_values("Session", ascending=False)

    st.caption(f"{len(table)} sessions (a gap over 2h starts a new one).")
    st.dataframe(
        table,
        width="stretch",
        hide_index=True,
        column_config={
            "Win rate": st.column_config.NumberColumn("Win rate", format="%.0f%%"),
        },
    )

    # Win rate by position within a session -- warmup vs tilt.
    if not dec.empty:
        pos = dec.groupby("game_in_session")["result"].agg(
            games="count", wins=lambda s: (s == "win").sum()
        )
        pos["win_rate"] = pos["wins"] / pos["games"]
        pos = pos[pos["games"] >= 5]  # positions reached only a few times = noise
        if not pos.empty:
            colors = [winrate_color(r) for r in pos["win_rate"]]
            fig = go.Figure(
                go.Bar(
                    x=pos.index.astype(str),
                    y=pos["win_rate"],
                    marker_color=colors,
                    text=[f"{r:.0%}<br>n={n}" for r, n in zip(pos["win_rate"], pos["games"])],
                    textposition="outside",
                    cliponaxis=False,
                    hovertemplate="game %{x} of session<br>win rate: %{y:.1%}<extra></extra>",
                )
            )
            fig.add_hline(y=0.5, line_dash="dot", line_color=C_MUTED, line_width=1)
            fig.update_yaxes(range=[0, 1.1], tickformat=".0%", title="win rate")
            fig.update_xaxes(title="game # within session")
            st.markdown("**Win rate by position within a session**")
            st.plotly_chart(style_fig(fig, height=340), width="stretch")


# --------------------------------------------------------------------------- #
# Set-level view
# --------------------------------------------------------------------------- #
def set_level_view(df, game_win_rate):
    # Only netplay sets have a shared match_id; offline games don't.
    sets = df[df["match_id"].notna() & (df["match_id"] != "")]
    dec = sets[sets["result"].isin(["win", "loss"])]
    if dec.empty:
        st.info("No games with a match_id to group into sets.")
        return

    grp = dec.groupby("match_id")["result"]
    agg = grp.agg(
        games="count", wins=lambda s: (s == "win").sum()
    ).reset_index()
    agg["losses"] = agg["games"] - agg["wins"]
    # A set is only meaningful once both players have shown up; keep all but
    # decide the winner by who took more games (ties -> undecided, dropped).
    agg["set_result"] = np.select(
        [agg["wins"] > agg["losses"], agg["wins"] < agg["losses"]],
        ["win", "loss"],
        default="tie",
    )
    decided_sets = agg[agg["set_result"].isin(["win", "loss"])]
    set_wins = int((decided_sets["set_result"] == "win").sum())
    n_sets = len(decided_sets)
    set_rate = set_wins / n_sets if n_sets else float("nan")

    c1, c2, c3 = st.columns(3)
    c1.metric("Sets", f"{n_sets:,}")
    c2.metric(
        "Set win rate", f"{set_rate:.1%}" if n_sets else "—"
    )
    c3.metric("Game win rate", f"{game_win_rate:.1%}" if not math.isnan(game_win_rate) else "—")

    dist = agg["set_result"].value_counts()
    st.caption(
        f"Set record {set_wins}–{n_sets - set_wins}"
        + (f" · {int(dist.get('tie', 0))} tied/incomplete sets excluded"
           if dist.get("tie", 0) else "")
    )


# --------------------------------------------------------------------------- #
# Extras
# --------------------------------------------------------------------------- #
def rematch_records(df, min_n):
    dec = df[df["result"].isin(["win", "loss"])]
    dec = dec[dec["opp_code"].notna() & (dec["opp_code"] != "")]
    if dec.empty:
        st.info("No coded opponents to group.")
        return
    g = dec.groupby("opp_code")
    out = g["result"].agg(
        games="count", wins=lambda s: (s == "win").sum()
    ).reset_index()
    # Attach the most common display name / char per opponent for readability.
    out["name"] = g["opp_display_name"].agg(
        lambda s: s.dropna().mode().iat[0] if not s.dropna().empty else ""
    ).values
    out["mains"] = g["opp_char"].agg(
        lambda s: ", ".join(s.value_counts().index[:2])
    ).values
    out["losses"] = out["games"] - out["wins"]
    out["win_rate"] = 100 * out["wins"] / out["games"]
    out = out[out["games"] >= max(2, min_n // 2)]
    out = out.sort_values("games", ascending=False).head(40)
    if out.empty:
        st.info("No recurring opponents yet.")
        return
    disp = out.assign(
        Record=lambda x: x["wins"].astype(str) + "–" + x["losses"].astype(str)
    )[["opp_code", "name", "mains", "games", "Record", "win_rate"]].rename(
        columns={"opp_code": "Code", "name": "Name", "mains": "Plays",
                 "games": "Games"}
    )
    st.dataframe(
        disp, width="stretch", hide_index=True,
        column_config={
            "win_rate": st.column_config.NumberColumn("Win rate", format="%.0f%%"),
        },
    )


def time_of_day(decided):
    d = decided.dropna(subset=["started_at"]).copy()
    if d.empty:
        st.info("No timestamped decided games.")
        return
    st.caption(
        f"Hour of day in {config.DISPLAY_TIMEZONE} (set in config.py). "
        "Bars greyed under 10 games."
    )
    d["hour"] = d["started_at"].dt.hour
    d["is_win"] = (d["result"] == "win").astype(int)
    g = d.groupby("hour")["is_win"].agg(games="count", wins="sum")
    g = g.reindex(range(24), fill_value=0)
    g["win_rate"] = np.where(g["games"] > 0, g["wins"] / g["games"], np.nan)
    colors = [
        winrate_color(r, n >= 10) for r, n in zip(g["win_rate"], g["games"])
    ]
    fig = go.Figure(
        go.Bar(
            x=g.index,
            y=g["win_rate"],
            marker_color=colors,
            customdata=g["games"],
            hovertemplate="%{x}:00<br>win rate: %{y:.1%}<br>games: %{customdata}<extra></extra>",
        )
    )
    fig.add_hline(y=0.5, line_dash="dot", line_color=C_MUTED, line_width=1)
    fig.update_yaxes(range=[0, 1], tickformat=".0%", title="win rate")
    fig.update_xaxes(title="hour of day", dtick=2)
    st.plotly_chart(style_fig(fig, height=340), width="stretch")


def tilt_detection(df, baseline):
    """Win rate conditioned on the outcome of the previous games (chronological)."""
    d = df[df["result"].isin(["win", "loss"])]
    d = d.dropna(subset=["started_at"]).sort_values("started_at")
    if len(d) < 10:
        st.info("Not enough decided games to measure tilt.")
        return
    res = d["result"].tolist()
    prev1 = {"after_win": [], "after_loss": []}
    after_two_losses = []
    for i in range(1, len(res)):
        cur = 1 if res[i] == "win" else 0
        if res[i - 1] == "win":
            prev1["after_win"].append(cur)
        else:
            prev1["after_loss"].append(cur)
        if i >= 2 and res[i - 1] == "loss" and res[i - 2] == "loss":
            after_two_losses.append(cur)

    def rate(xs):
        return (sum(xs) / len(xs), len(xs)) if xs else (float("nan"), 0)

    aw, awn = rate(prev1["after_win"])
    al, aln = rate(prev1["after_loss"])
    a2, a2n = rate(after_two_losses)

    cats = ["Baseline", "After a win", "After a loss", "After 2 losses"]
    vals = [baseline, aw, al, a2]
    ns = [len(d), awn, aln, a2n]
    colors = [C_GREY, winrate_color(aw), winrate_color(al), winrate_color(a2)]
    fig = go.Figure(
        go.Bar(
            x=cats, y=vals, marker_color=colors,
            text=[f"{v:.0%}<br>n={n}" if not math.isnan(v) else "—"
                  for v, n in zip(vals, ns)],
            textposition="outside", cliponaxis=False,
            hovertemplate="%{x}<br>win rate: %{y:.1%}<extra></extra>",
        )
    )
    fig.add_hline(y=baseline, line_dash="dot", line_color=C_MUTED, line_width=1)
    fig.update_yaxes(range=[0, 1.1], tickformat=".0%", title="win rate")
    st.plotly_chart(style_fig(fig, height=340), width="stretch")
    if not math.isnan(al) and not math.isnan(aw):
        delta = al - aw
        msg = (f"After a loss you win **{al:.0%}** vs **{aw:.0%}** after a win "
               f"({delta:+.0%}).")
        if delta < -0.05:
            st.warning(msg + " Looks like losses carry over — take a break.")
        else:
            st.success(msg + " No obvious tilt.")


def costume_tell(df, min_n):
    dec = df[df["result"].isin(["win", "loss"])].copy()
    if dec.empty or "opp_costume" not in dec.columns:
        st.info("No costume data.")
        return
    dec["matchup"] = dec["opp_char"].astype(str) + " · c" + dec["opp_costume"].astype("Int64").astype(str)
    g = dec.groupby(["opp_char", "opp_costume"])["result"]
    out = g.agg(games="count", wins=lambda s: (s == "win").sum()).reset_index()
    out["win_rate"] = out["wins"] / out["games"]
    out = out[out["games"] >= min_n].sort_values("win_rate")
    if out.empty:
        st.info(f"No character+costume combo with at least {min_n} games yet.")
        return
    st.caption("Which specific colour gives you trouble. Mostly a joke — occasionally a real tell.")
    out["label"] = out["opp_char"] + " · costume " + out["opp_costume"].astype(str)
    colors = [winrate_color(r) for r in out["win_rate"]]
    fig = go.Figure(
        go.Bar(
            x=out["win_rate"], y=out["label"], orientation="h",
            marker_color=colors,
            text=[f"{r:.0%} (n={n})" for r, n in zip(out["win_rate"], out["games"])],
            textposition="outside", cliponaxis=False,
            hovertemplate="%{y}<br>win rate: %{x:.1%}<extra></extra>",
        )
    )
    fig.add_vline(x=0.5, line_dash="dot", line_color=C_MUTED, line_width=1)
    fig.update_xaxes(range=[0, 1.18], tickformat=".0%", title="win rate")
    st.plotly_chart(style_fig(fig, height=max(240, 30 * len(out) + 60)),
                    width="stretch")


if __name__ == "__main__":
    main()
