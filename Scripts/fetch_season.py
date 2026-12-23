#!/usr/bin/env python3
"""
fetch_season.py  –  Download and cache all raw data needed to reconstruct
                    points-over-time for a full fantasy season.

This script is intentionally a pure downloader — it stores everything as JSON
so that the reconstruction step (build_timelines.py) can be re-run without
hitting any API again.

What it fetches
---------------
  Yahoo (browser session cookies):
    • NFL game key for the season
    • League scoring settings
    • Weekly matchup schedule (who plays who)
    • Every team's roster for every week (starters vs bench)

  ESPN (no auth):
    • Game IDs for every NFL week
    • Full play-by-play (with wallclock timestamps) for every game

Usage
-----
    python Scripts/fetch_season.py --season 2025 --league 656728
    python Scripts/fetch_season.py --season 2025 --league 656728 --weeks 10 11 12
    python Scripts/fetch_season.py --season 2025 --league 656728 --skip-existing

Auth
----
    Reads Scripts/auth/yahoo_cookies.txt (or override with --cookies).
    When cookies expire (~24 h), log into football.fantasysports.yahoo.com,
    open DevTools → Network → any request → Request Headers → Cookie,
    and replace the file contents with the fresh value.
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

# Make lib importable when run from repo root or Scripts/
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from lib import yahoo_cookies as yahoo, espn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# How long to pause between Yahoo API calls to avoid rate-limiting
YAHOO_SLEEP = 0.4   # seconds
ESPN_SLEEP  = 0.25  # seconds


# ─── Path helpers ─────────────────────────────────────────────────────────────

def data_root(season: int) -> Path:
    return _HERE.parent / "Data" / str(season)

def settings_path(season: int) -> Path:
    return data_root(season) / "settings.json"

def matchups_path(season: int) -> Path:
    return data_root(season) / "matchups.json"

def roster_path(season: int, week: int, team_id: str) -> Path:
    return data_root(season) / "rosters" / f"week_{week:02d}" / f"team_{int(team_id):02d}.json"

def pbp_path(season: int, week: int, game_id: str) -> Path:
    return data_root(season) / "pbp" / f"week_{week:02d}" / f"{game_id}.json"

def schedule_path(season: int) -> Path:
    return data_root(season) / "schedule.json"


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


# ─── Fetch helpers ────────────────────────────────────────────────────────────

def fetch_settings(oauth, game_key: str, league_id: str,
                   season: int, skip: bool) -> dict:
    p = settings_path(season)
    if skip and p.exists():
        log.info("Settings: cached (%s)", p)
        return _load(p)

    log.info("Fetching scoring settings …")
    rules = yahoo.get_scoring_settings(oauth, game_key, league_id)
    previous = _load(p) if p.exists() else {}
    meta  = {
        "season":    season,
        "game_key":  game_key,
        "league_id": league_id,
        "rules":     rules,
    }
    if "playoff_start_week" in previous:
        meta["playoff_start_week"] = previous["playoff_start_week"]
    _save(p, meta)
    log.info("Saved settings → %s", p)
    return meta


def fetch_matchups(oauth, game_key: str, league_id: str,
                   season: int, weeks: list, skip: bool) -> dict:
    p = matchups_path(season)
    # Load any already-cached weeks so we can merge rather than overwrite.
    all_matchups = _load(p) if p.exists() else {}

    weeks_to_fetch = [w for w in weeks if not (skip and str(w) in all_matchups)]

    if not weeks_to_fetch:
        log.info("Matchups: all weeks cached (%s)", p)
        return all_matchups

    log.info("Fetching matchup schedule for %d weeks …", len(weeks_to_fetch))
    for week in weeks_to_fetch:
        matchups = yahoo.get_weekly_matchups(oauth, game_key, league_id, week)
        all_matchups[str(week)] = matchups
        log.info("  Week %2d: %d matchups", week, len(matchups))
        time.sleep(YAHOO_SLEEP)

    _save(p, all_matchups)
    log.info("Saved matchups → %s", p)
    return all_matchups


def byes_path(season: int) -> Path:
    return data_root(season) / "byes.json"


def fetch_byes(oauth, game_key: str, league_id: str, season: int,
               weeks: list, num_teams: int, all_matchups: dict, skip: bool) -> dict:
    """Record the score of every team absent from a week's scoreboard
    (playoff byes / eliminated teams) in byes.json as
    { week: [{team_id, team_name, score}, ...] }.  Weeks with no byes are omitted.
    """
    p = byes_path(season)
    all_byes = _load(p) if p.exists() else {}

    for week in weeks:
        if skip and str(week) in all_byes:
            continue
        playing = set()
        for m in all_matchups.get(str(week), []):
            playing |= {str(m["team1_id"]), str(m["team2_id"])}
        if not playing:
            continue
        idle = [str(t) for t in range(1, num_teams + 1) if str(t) not in playing]
        if not idle:
            continue
        entries = []
        for tid in idle:
            try:
                entries.append(yahoo.get_team_week_points(oauth, game_key, league_id, tid, week))
            except Exception as exc:
                log.warning("  Bye score wk%02d t%s FAILED: %s", week, tid, exc)
                entries.append({"team_id": tid, "team_name": "", "score": None})
            time.sleep(YAHOO_SLEEP)
        all_byes[str(week)] = entries
        log.info("  Week %2d byes: %s", week,
                 ", ".join(f"{e['team_name'] or e['team_id']} ({e['score']})" for e in entries))

    if all_byes:
        _save(p, all_byes)
        log.info("Saved byes → %s", p)
    return all_byes


def fetch_rosters(oauth, game_key: str, league_id: str,
                  season: int, weeks: list, num_teams: int, skip: bool) -> None:
    total = len(weeks) * num_teams
    done  = 0
    for week in weeks:
        for team_id in range(1, num_teams + 1):
            p = roster_path(season, week, str(team_id))
            if skip and p.exists():
                done += 1
                continue
            try:
                roster = yahoo.get_roster(oauth, game_key, league_id,
                                          str(team_id), week)
                _save(p, roster)
                log.info("  Roster wk%02d t%02d %-22s  [%d/%d]",
                         week, team_id, roster["team_name"], done + 1, total)
            except Exception as exc:
                log.warning("  FAILED wk%02d t%02d: %s", week, team_id, exc)
            done += 1
            time.sleep(YAHOO_SLEEP)


def fetch_schedule_and_pbp(season: int, weeks: list, skip: bool) -> dict:
    """Fetch ESPN game IDs for each week, then play-by-play for each game."""
    sched_p = schedule_path(season)

    # Load or build the schedule (game_id lists per week)
    if skip and sched_p.exists():
        schedule = _load(sched_p)
        log.info("Schedule: cached (%s)", sched_p)
    else:
        log.info("Fetching ESPN schedule …")
        schedule = {}
        for week in weeks:
            games = espn.get_week_games(season, week)
            schedule[str(week)] = games
            log.info("  Week %2d: %d games", week, len(games))
            time.sleep(ESPN_SLEEP)
        _save(sched_p, schedule)
        log.info("Saved schedule → %s", sched_p)

    # Fetch play-by-play for each game
    for week in weeks:
        games = schedule.get(str(week), [])
        for g in games:
            gid = g["game_id"]
            p   = pbp_path(season, week, gid)
            if skip and p.exists():
                continue
            try:
                plays = espn.get_game_plays(gid)
                _save(p, plays)
                log.info("  PbP wk%02d game %-12s  %s vs %s  (%d plays)",
                         week, gid, g["away"], g["home"], len(plays))
            except Exception as exc:
                log.warning("  FAILED pbp wk%02d game %s: %s", week, gid, exc)
            time.sleep(ESPN_SLEEP)

    return schedule


def draft_path(season: int) -> Path:
    return data_root(season) / "draft.json"


def fetch_draft(oauth, game_key: str, league_id: str, season: int, skip: bool) -> list:
    """Fetch and cache the league's full draft order."""
    p = draft_path(season)
    if skip and p.exists():
        log.info("Draft results: cached (%s) — %d picks", p, len(_load(p)))
        return _load(p)

    log.info("Fetching draft results …")
    picks = yahoo.get_draft_results(oauth, game_key, league_id)
    _save(p, picks)
    log.info("Saved %d draft picks → %s", len(picks), p)
    return picks


def draft_stats_path(season: int) -> Path:
    return data_root(season) / "draft_player_stats.json"


def fetch_draft_player_stats(
    oauth, game_key: str, league_id: str,
    season: int, current_week: int, skip: bool,
) -> dict:
    """
    For every drafted player, fetch their fantasy points from Yahoo's
    /players/stats endpoint for each week 1..current_week, regardless of
    roster status.  Merges with any previously cached data so incremental
    runs only fetch new weeks.

    Saves Data/{season}/draft_player_stats.json as:
        { yahoo_id: { "1": pts, "2": pts, ... } }
    """
    p = draft_stats_path(season)
    cached: dict = _load(p) if p.exists() else {}

    dp = draft_path(season)
    if not dp.exists():
        log.warning("draft_player_stats: draft.json not found — run --fetch-draft first")
        return cached

    draft_picks = _load(dp)
    player_ids  = [str(pick["player_id"]) for pick in draft_picks if pick.get("player_id")]

    # Determine which weeks still need fetching.
    fetched_weeks: set = set()
    if cached:
        # A week is fully cached if every drafted player has an entry for it.
        for wk in range(1, current_week + 1):
            wk_str = str(wk)
            if all(wk_str in cached.get(pid, {}) for pid in player_ids):
                fetched_weeks.add(wk)

    weeks_needed = [w for w in range(1, current_week + 1) if w not in fetched_weeks]
    if skip and not weeks_needed:
        log.info("draft_player_stats: all weeks cached (%s)", p)
        return cached

    if not weeks_needed:
        weeks_needed = list(range(1, current_week + 1))

    log.info(
        "Fetching draft player stats for %d players × weeks %s …",
        len(player_ids), weeks_needed,
    )
    for week in weeks_needed:
        pts_map = yahoo.get_player_weekly_pts(
            oauth, game_key, league_id, player_ids, week
        )
        for pid, pts in pts_map.items():
            cached.setdefault(pid, {})[str(week)] = pts
        log.info("  Week %d: got pts for %d / %d players", week, len(pts_map), len(player_ids))

    _save(p, cached)
    log.info("Saved draft player stats → %s  (%d players)", p, len(cached))
    return cached


def all_players_path(season: int) -> Path:
    return data_root(season) / "yahoo_all_players.json"


def fetch_all_players(oauth, game_key: str, league_id: str,
                      season: int, skip: bool) -> dict:
    """Fetch all Yahoo players (rostered + FA) across fantasy-relevant positions."""
    p = all_players_path(season)
    if skip and p.exists():
        log.info("All players: cached (%s) — %d players", p, len(_load(p)))
        return _load(p)

    log.info("Fetching all Yahoo players (QB/RB/WR/TE/K/DEF) — may take ~15s …")
    players = yahoo.get_all_players(
        oauth, game_key, league_id,
        positions=["QB", "RB", "WR", "TE", "K", "DEF"],
    )
    _save(p, players)
    log.info("Saved %d players → %s", len(players), p)
    return players


# ─── Entry point ──────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Fetch and cache all raw data for a fantasy season.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--season",  type=int, required=True,
                    help="NFL season year (e.g. 2025)")
    ap.add_argument("--league",  type=str, required=True,
                    help="Yahoo league ID (e.g. 656728)")
    ap.add_argument("--teams",   type=int, default=12,
                    help="Number of teams in the league (default: 12)")
    ap.add_argument("--start-week", type=int, default=1,
                    help="First week to fetch (default: 1)")
    ap.add_argument("--end-week",   type=int, default=17,
                    help="Last week to fetch (default: 17)")
    ap.add_argument("--weeks", type=int, nargs="+", default=None,
                    help="Fetch only specific weeks (overrides --start/end-week)")
    ap.add_argument("--skip-existing", action="store_true",
                    help="Skip files that are already cached (safe to re-run)")
    ap.add_argument("--cookies", type=str,
                    default=str(_HERE / "auth" / "yahoo_cookies.txt"),
                    help="Path to yahoo_cookies.txt (browser session cookies)")
    ap.add_argument("--fetch-players", action="store_true",
                    help="Fetch all Yahoo players (rostered + free agents) and "
                         "save to Data/{season}/yahoo_all_players.json")
    ap.add_argument("--fetch-draft", action="store_true",
                    help="Fetch league draft results and save to "
                         "Data/{season}/draft.json")
    ap.add_argument("--fetch-draft-stats", action="store_true",
                    help="Fetch per-week fantasy points for all drafted players "
                         "(regardless of roster status) and save to "
                         "Data/{season}/draft_player_stats.json")
    ap.add_argument("--no-yahoo", action="store_true",
                    help="Skip Yahoo fetching (only fetch ESPN data)")
    ap.add_argument("--no-espn",  action="store_true",
                    help="Skip ESPN fetching (only fetch Yahoo data)")
    ap.add_argument("--refresh-scores", action="store_true",
                    help="Re-fetch ESPN schedule to update home_score/away_score "
                         "(does NOT re-fetch play-by-play)")
    args = ap.parse_args()

    weeks = args.weeks or list(range(args.start_week, args.end_week + 1))
    skip  = args.skip_existing

    log.info("=" * 60)
    log.info("Season %d  |  League %s  |  Weeks %s",
             args.season, args.league, weeks)
    log.info("=" * 60)

    # ── Yahoo data ────────────────────────────────────────────────────────────
    game_key = None
    if not args.no_yahoo:
        log.info("Authenticating with Yahoo (cookie session) …")
        oauth = yahoo.login(args.cookies, league_id=args.league)
        log.info("Authenticated.")

        game_key = yahoo.get_nfl_game_key(oauth, args.season)
        log.info("NFL game key for %d: %s", args.season, game_key)

        fetch_settings(oauth, game_key, args.league, args.season, skip)
        all_matchups = fetch_matchups(oauth, game_key, args.league, args.season, weeks, skip)
        fetch_byes(oauth, game_key, args.league, args.season, weeks,
                   args.teams, all_matchups, skip)

        # Fetch team logo URLs (once per season, not per-week)
        logos_p = Path(f"Data/{args.season}/team_logos.json")
        if not (skip and logos_p.exists()):
            log.info("Fetching team logos …")
            logos = yahoo.get_team_logos(oauth, game_key, args.league)
            _save(logos_p, logos)
            log.info("Saved team logos → %s  (%d teams)", logos_p, len(logos))
        else:
            log.info("Team logos: cached (%s)", logos_p)

        log.info("Fetching rosters  (%d weeks × %d teams = %d calls) …",
                 len(weeks), args.teams, len(weeks) * args.teams)
        fetch_rosters(oauth, game_key, args.league, args.season,
                      weeks, args.teams, skip)

        if args.fetch_players:
            fetch_all_players(oauth, game_key, args.league, args.season, skip)

        if args.fetch_draft:
            fetch_draft(oauth, game_key, args.league, args.season, skip)

        if args.fetch_draft_stats:
            # current_week = highest week in the requested range
            fetch_draft_player_stats(
                oauth, game_key, args.league, args.season, max(weeks), skip
            )

        log.info("Yahoo fetch complete.")

    # ── ESPN data ─────────────────────────────────────────────────────────────
    if args.refresh_scores and not args.no_espn:
        log.info("Re-fetching ESPN schedule (scores only) …")
        sched_p = schedule_path(args.season)
        old_sched = _load(sched_p) if sched_p.exists() else {}
        for week in weeks:
            games = espn.get_week_games(args.season, week)
            old_sched[str(week)] = games
            log.info("  Week %2d: %d games refreshed", week, len(games))
            time.sleep(ESPN_SLEEP)
        _save(sched_p, old_sched)
        log.info("Saved updated schedule → %s", sched_p)
    elif not args.no_espn:
        log.info("Fetching ESPN play-by-play …")
        fetch_schedule_and_pbp(args.season, weeks, skip)
        log.info("ESPN fetch complete.")

    log.info("=" * 60)
    log.info("All done. Data stored in:  %s", data_root(args.season))
    log.info("Next step:  python Scripts/build_timelines.py --season %d", args.season)


if __name__ == "__main__":
    main()
