#!/usr/bin/env python3
"""
generate_html.py  –  Build a shareable static HTML fantasy matchup report.

Two input modes:
  --timeline  (preferred)  Pre-built timeline JSON from build_timelines.py.
                           Contains exact per-play wallclock timestamps.
  --csv       (legacy)     Polling CSV from matchup_data.py (week_N_scores.csv).

Optional commentary:
  --commentary  Path to a YAML file with text, images, tweets, and GIFs per matchup.
  --init-commentary  Print a blank YAML template for the loaded week and exit.

No server required. Charts are rendered by Plotly.js (loaded from CDN).

Usage:
    # From reconstructed play-by-play data (new pipeline):
    python Scripts/generate_html.py --week 10 --timeline Data/2025/timelines/week_10.json

    # With commentary:
    python Scripts/generate_html.py --week 10 \\
        --timeline Data/2025/timelines/week_10.json \\
        --commentary Commentary/week_10.yaml \\
        --out Reports/week_10_matchups.html

    # Generate a blank commentary template:
    python Scripts/generate_html.py --week 10 --timeline ... --init-commentary > Commentary/week_10.yaml

    # From a polling CSV (legacy):
    python Scripts/generate_html.py --week 5
    python Scripts/generate_html.py --week 5 --csv Scripts/week_5_scores.csv
    python Scripts/generate_html.py --week 5 --out reports/week5.html
"""

import argparse
import base64
import json
import mimetypes
import re
import ssl
import sys
import urllib.request
from pathlib import Path

import pandas as pd


# ─────────────────────────────────────────────────────────────────────────────
# CSV loading
# ─────────────────────────────────────────────────────────────────────────────

def find_csv(week: int) -> Path:
    """Search common locations for the week scores CSV.

    Prefers Scripts/ (newer format with Date/Time/Vertical columns) over the
    repo root, which may contain older-format CSVs from prior scripts.
    """
    candidates = [
        Path(__file__).parent / f"week_{week}_scores.csv",  # Scripts/ dir
        Path("Scripts") / f"week_{week}_scores.csv",        # from repo root
        Path(f"week_{week}_scores.csv"),                    # cwd fallback
    ]
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        f"Could not find week_{week}_scores.csv.\n"
        f"Searched: {[str(c) for c in candidates]}\n"
        f"Use --csv to specify the path explicitly."
    )


def load_csv(csv_path: Path) -> pd.DataFrame:
    df = pd.read_csv(csv_path)
    # CSV format: Timestamp,Date,Time,Vertical,{Team} PTS,{Team} PROJ,{Team} WPCT,...
    if {"Date", "Time"}.issubset(df.columns):
        df["_dt"] = pd.to_datetime(
            df["Date"].astype(str) + " " + df["Time"].astype(str), errors="coerce"
        )
    elif "Timestamp" in df.columns:
        df["_dt"] = pd.to_datetime(df["Timestamp"], unit="s", errors="coerce")
    else:
        raise ValueError("CSV must have 'Date'+'Time' or 'Timestamp' columns.")
    df = df.dropna(subset=["_dt"]).reset_index(drop=True)
    return df


# ─────────────────────────────────────────────────────────────────────────────
# Matchup detection
# ─────────────────────────────────────────────────────────────────────────────

def extract_team_names(columns: list) -> list:
    names: set = set()
    for col in columns:
        m = re.match(r"^(.+)\s+(PTS|PROJ|WPCT)$", col)
        if m:
            names.add(m.group(1))
    return sorted(names)


def detect_matchups(df: pd.DataFrame) -> list:
    """
    Find head-to-head pairs by identifying teams whose win probabilities
    sum to approximately 1.0 on the same row (reciprocal matchup pairs).
    """
    team_names = extract_team_names(df.columns.tolist())
    cols = set(df.columns)
    pair_counts: dict = {}

    for idx in range(len(df)):
        row = df.iloc[idx]
        used: set = set()
        pairs: list = []

        for t1 in team_names:
            if t1 in used:
                continue
            c1 = f"{t1} WPCT"
            if c1 not in cols:
                continue
            try:
                w1 = float(row[c1])
            except (TypeError, ValueError):
                continue

            for t2 in team_names:
                if t2 == t1 or t2 in used:
                    continue
                c2 = f"{t2} WPCT"
                if c2 not in cols:
                    continue
                try:
                    w2 = float(row[c2])
                except (TypeError, ValueError):
                    continue
                if abs((w1 + w2) - 1.0) <= 0.02:
                    a, b = (t1, t2) if t1 < t2 else (t2, t1)
                    pairs.append((a, b))
                    used.add(t1)
                    used.add(t2)
                    break

        if len(pairs) != 6:
            continue
        for p in pairs:
            pair_counts[p] = pair_counts.get(p, 0) + 1

    if not pair_counts:
        return []

    seen: set = set()
    matchups: list = []
    for (a, b), _ in sorted(pair_counts.items(), key=lambda x: (-x[1], x[0])):
        if a in seen or b in seen:
            continue
        matchups.append({"team1": a, "team2": b})
        seen |= {a, b}
        if len(matchups) == 6:
            break
    return matchups


# ─────────────────────────────────────────────────────────────────────────────
# Data payload builder
# ─────────────────────────────────────────────────────────────────────────────

def safe_floats(series: pd.Series) -> list:
    out = []
    for v in series:
        try:
            out.append(round(float(v), 2))
        except (TypeError, ValueError):
            out.append(None)
    return out


def build_payload(df: pd.DataFrame, matchups: list, week: int) -> dict:
    times = df["_dt"].dt.strftime("%Y-%m-%dT%H:%M:%S").tolist()

    vertical_idx = None
    if "Vertical" in df.columns:
        for i, v in enumerate(df["Vertical"]):
            try:
                if float(v) == 1.0:
                    vertical_idx = i
                    break
            except (TypeError, ValueError):
                pass

    dt = df["_dt"].dropna()
    if len(dt) >= 2:
        lo = f"{dt.iloc[0].strftime('%b')} {dt.iloc[0].day}"
        hi = f"{dt.iloc[-1].strftime('%b')} {dt.iloc[-1].day}, {dt.iloc[-1].year}"
        date_range = f"{lo} \u2013 {hi}"
    else:
        date_range = f"Week {week}"

    matchup_list = []
    for m in matchups:
        t1, t2 = m["team1"], m["team2"]

        def col(team, field):
            key = f"{team} {field}"
            return safe_floats(df[key]) if key in df.columns else [None] * len(df)

        pts1  = col(t1, "PTS")
        pts2  = col(t2, "PTS")
        proj1 = col(t1, "PROJ")
        proj2 = col(t2, "PROJ")
        wpct1 = col(t1, "WPCT")

        final1 = next((v for v in reversed(pts1) if v is not None), 0.0)
        final2 = next((v for v in reversed(pts2) if v is not None), 0.0)
        winner = t1 if final1 >= final2 else t2

        matchup_list.append({
            "team1": t1,  "team2": t2,
            "winner": winner,
            "final1": final1, "final2": final2,
            "pts1": pts1,   "pts2": pts2,
            "proj1": proj1, "proj2": proj2,
            "wpct1": wpct1,
        })

    return {
        "week": week,
        "date_range": date_range,
        "times": times,
        "vertical_idx": vertical_idx,
        "matchups": matchup_list,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Commentary
# ─────────────────────────────────────────────────────────────────────────────

def render_commentary_html(text: str) -> str:
    """Convert Markdown-ish text to HTML.

    Double blank lines separate blocks. Blocks that start with '<' are treated
    as raw HTML and passed through unchanged. All other blocks are wrapped in
    <p> tags with single newlines converted to <br>.
    """
    if not text or not text.strip():
        return ""
    blocks = re.split(r"\n{2,}", text.strip())
    parts = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue
        if block.startswith("<"):
            parts.append(block)
        else:
            # Basic inline escaping for plain-text blocks only
            safe = block.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            safe = safe.replace("\n", "<br>")
            parts.append(f"<p>{safe}</p>")
    return "\n".join(parts)


# ── Regex constants for Markdown → HTML conversion ────────────────────────────
_TWEET_URL_RE = re.compile(
    r"^https?://(x|twitter)\.com/\S+/status/\d+\S*$", re.IGNORECASE
)
_IMG_BLOCK_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)$")
_HEADER_RE    = re.compile(r"^(#{1,6})\s+(.*)")


def _apply_inline_md(text: str) -> str:
    """Apply inline markdown: images, links, **bold**, *italic*."""
    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)",
                  r'<img src="\2" alt="\1" class="md-img">', text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)",
                  r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*",     r"<em>\1</em>",         text)
    return text


def render_md_as_html(text: str) -> tuple[str, bool]:
    """Parse a Markdown string into HTML, embedding tweet URLs as Twitter blockquotes.

    Bare tweet/X URLs on their own line (or within a paragraph) are converted
    to ``<blockquote class="twitter-tweet">`` elements which the Twitter
    widget.js script then renders as full embedded tweets.

    Returns ``(html: str, needs_twitter: bool)``.

    Supported syntax
    ----------------
    * Paragraphs separated by blank lines
    * ``# Heading`` through ``###### Heading``
    * ``![alt](src)``  — images (block or inline)
    * ``[text](url)``  — links
    * ``**bold**``, ``*italic*``
    * Raw HTML blocks (lines starting with ``<``) passed through unchanged
    * Bare tweet URL on its own line or as the only content of a paragraph →
      embedded tweet widget
    """
    if not text or not text.strip():
        return "", False

    needs_twitter = False
    raw_blocks = re.split(r"\n{2,}", text.strip())
    parts: list[str] = []

    for block in raw_blocks:
        block = block.strip()
        if not block:
            continue

        # ── Raw HTML passthrough ──────────────────────────────────────────
        if block.startswith("<"):
            if "twitter-tweet" in block:
                needs_twitter = True
            parts.append(block)
            continue

        lines = block.splitlines()

        # ── Heading ───────────────────────────────────────────────────────
        if _HEADER_RE.match(lines[0]):
            m = _HEADER_RE.match(lines[0])
            lvl  = min(len(m.group(1)), 6)
            head = _apply_inline_md(m.group(2).strip())
            parts.append(f"<h{lvl} class='md-h'>{head}</h{lvl}>")
            # Any remaining lines in the block become a new paragraph
            rest = "\n".join(lines[1:]).strip()
            if rest:
                raw_blocks.append(rest)
            continue

        # ── Standalone image block ────────────────────────────────────────
        if len(lines) == 1 and _IMG_BLOCK_RE.match(lines[0]):
            m = _IMG_BLOCK_RE.match(lines[0])
            parts.append(
                f'<img src="{m.group(2)}" alt="{m.group(1)}" class="md-img">'
            )
            continue

        # ── Scan lines for inline tweet URLs ─────────────────────────────
        # If any line in the block is a bare tweet URL, split them out so
        # tweets are surrounded by paragraphs rather than embedded in them.
        has_tweet_line = any(_TWEET_URL_RE.match(l.strip()) for l in lines)

        if has_tweet_line:
            buf: list[str] = []
            for line in lines:
                stripped = line.strip()
                if _TWEET_URL_RE.match(stripped):
                    if buf:
                        para = _apply_inline_md("<br>".join(buf))
                        parts.append(f"<p>{para}</p>")
                        buf = []
                    parts.append(
                        f'<blockquote class="twitter-tweet" data-theme="dark">'
                        f'<a href="{stripped}"></a></blockquote>'
                    )
                    needs_twitter = True
                else:
                    buf.append(line)
            if buf:
                para = _apply_inline_md("<br>".join(buf))
                parts.append(f"<p>{para}</p>")
            continue

        # ── Plain paragraph ───────────────────────────────────────────────
        inner = _apply_inline_md("\n".join(lines))
        inner = inner.replace("\n", "<br>")
        parts.append(f"<p>{inner}</p>")

    return "\n".join(parts), needs_twitter


def fetch_logo_as_data_uri(url: str) -> str:
    """Download a logo URL and return a base64 data URI, or '' on failure."""
    if not url:
        return ""
    try:
        import urllib.request, ssl
        ctx = ssl.create_default_context()
        try:
            with urllib.request.urlopen(url, context=ctx, timeout=8) as resp:
                data = resp.read()
                ct = resp.headers.get_content_type() or "image/jpeg"
        except Exception:
            # Fallback: skip SSL verification
            ctx2 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx2.check_hostname = False
            ctx2.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(url, context=ctx2, timeout=8) as resp:
                data = resp.read()
                ct = resp.headers.get_content_type() or "image/jpeg"
        return f"data:{ct};base64,{base64.b64encode(data).decode()}"
    except Exception as exc:
        print(f"  [warn] Could not fetch logo {url}: {exc}", file=sys.stderr)
        return url   # fall back to the original URL


def embed_local_images(html: str, base_dir: Path) -> str:
    """Replace local file paths in src="..." with base64 data URIs.

    URLs (http/https/data//) are left untouched. If a local file cannot be
    found the original src is left unchanged.
    """
    def replacer(m: re.Match) -> str:
        src = m.group(1)
        if src.startswith(("http://", "https://", "data:", "//")):
            return m.group(0)
        # Try relative to commentary file directory, then cwd
        for candidate in (base_dir / src, Path(src)):
            if candidate.exists():
                mime, _ = mimetypes.guess_type(str(candidate))
                mime = mime or "image/jpeg"
                data = base64.b64encode(candidate.read_bytes()).decode()
                return f'src="data:{mime};base64,{data}"'
        return m.group(0)

    return re.sub(r'src="([^"]*)"', replacer, html)


def load_commentary(path: Path) -> dict:
    """Parse a commentary YAML file.

    Returns a dict with:
      intro_html   – rendered HTML string for the week intro section
      matchup_map  – dict keyed by frozenset of lowercased team names → HTML string
    """
    try:
        import yaml
    except ImportError:
        print("ERROR: pyyaml is required for --commentary. Run: pip install pyyaml",
              file=sys.stderr)
        sys.exit(1)

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"intro_html": "", "matchup_map": {}}

    base_dir = path.parent

    intro_text = raw.get("intro", "") or ""
    intro_html = render_commentary_html(intro_text)
    intro_html = embed_local_images(intro_html, base_dir)

    matchup_map: dict = {}
    for entry in raw.get("matchups", []) or []:
        teams = entry.get("teams", []) or []
        if len(teams) < 2:
            continue
        text = entry.get("text", "") or ""
        html = render_commentary_html(text)
        html = embed_local_images(html, base_dir)
        key = frozenset(t.strip().lower() for t in teams)
        matchup_map[key] = html

    return {"intro_html": intro_html, "matchup_map": matchup_map}


def match_commentary(matchup: dict, matchup_map: dict) -> str:
    """Return the commentary HTML for a matchup, or '' if none."""
    key = frozenset([matchup["team1"].lower(), matchup["team2"].lower()])
    return matchup_map.get(key, "")


def build_commentary_template(payload: dict) -> str:
    """Return a blank YAML commentary template pre-populated with team names."""
    lines = [
        f"week: {payload['week']}",
        "",
        "# Week intro — appears above all matchup cards.",
        "# Write normal text, or paste HTML embed codes (tweets, images, gifs).",
        "intro: |",
        "  Week recap goes here...",
        "",
        "matchups:",
    ]
    for m in payload["matchups"]:
        t1, t2 = m["team1"], m["team2"]
        lines += [
            f'  - teams: ["{t1}", "{t2}"]',
            "    text: |",
            "      Write your commentary here...",
            "",
            "      # Paste tweet embed code directly:",
            '      # <blockquote class="twitter-tweet"><p>...</p>',
            '      #   <a href="https://twitter.com/.../status/ID"></a>',
            "      # </blockquote>",
            "",
            "      # Embed a GIF or image by URL:",
            '      # <img src="https://media.giphy.com/media/ID/giphy.gif">',
            "",
            "      # Embed a local image (base64-embedded into the HTML):",
            '      # <img src="Commentary/assets/photo.jpg" alt="caption">',
            "",
        ]
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# HTML template
# All literal { } in CSS/JS must be {{ }} so Python .format() passes them through.
# JavaScript template literal placeholders ${...} become ${{...}} here.
# Commentary and intro content travel inside DATA JSON to avoid .format() escaping.
# ─────────────────────────────────────────────────────────────────────────────

_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=1100" />
  <title>Pickle Fingers Week {week}</title>
  __PLOTLY_SCRIPT__
  <style>
    :root {{
      --bg:      #0f1419;
      --surface: #1a2332;
      --border:  #2d3a4f;
      --text:    #e6edf3;
      --muted:   #8b949e;
      --accent:  #58a6ff;
      --green:   #3fb950;
    }}
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
      padding: 2rem 1.5rem 3rem;
      min-height: 100vh;
    }}
    header {{
      max-width: 1100px;
      margin: 0 auto 2rem;
      padding-bottom: 1.25rem;
      border-bottom: 1px solid var(--border);
    }}
    header h1 {{
      font-size: 1.8rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }}
    header .subtitle {{
      color: var(--muted);
      font-size: 0.95rem;
      margin-top: 0.4rem;
    }}
    /* ── Week intro card ─────────────────────────────────────────────── */
    .week-intro {{
      max-width: 1100px;
      margin: 0 auto 2rem;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 1.25rem 1.5rem 1.4rem;
    }}
    .week-intro p {{
      color: var(--text);
      line-height: 1.75;
      font-size: 0.95rem;
      margin-bottom: 0.65rem;
    }}
    .week-intro p:last-child {{ margin-bottom: 0; }}
    .week-intro img {{
      max-width: 100%;
      border-radius: 8px;
      margin: 0.75rem auto;
      display: block;
    }}
    .commentary-body img {{
      max-width: 100%;
      border-radius: 8px;
      margin: 0.75rem auto;
      display: block;
    }}
    .week-intro blockquote.twitter-tweet {{ margin: 0.75rem 0; }}
    /* ── Legacy commentary section (YAML-based, kept for backward compat) ─ */
    .commentary-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
    }}
    .commentary-wrap h2 {{
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      margin-bottom: 0.85rem;
      color: var(--text);
    }}
    .commentary-body {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 1.25rem 1.5rem 1.4rem;
      max-width: 750px;
    }}
    .commentary-body p {{
      color: var(--text);
      line-height: 1.75;
      font-size: 0.95rem;
      margin-bottom: 0.65rem;
    }}
    .commentary-body p:last-child {{ margin-bottom: 0; }}
    .commentary-body strong {{ color: #fff; }}
    /* ── Markdown commentary section (new .md-based) ─────────────────── */
    .md-commentary {{
      max-width: 600px;
      margin: 0 auto 2.5rem;
      padding: 0 1rem;
    }}
    .md-commentary p {{
      color: var(--text);
      line-height: 1.75;
      font-size: 0.95rem;
      margin: 0 0 1rem;
    }}
    .md-commentary p:last-child {{ margin-bottom: 0; }}
    .md-commentary strong {{ color: #fff; }}
    .md-commentary em {{ color: #cdd9e5; }}
    .md-commentary h1.md-h, .md-commentary h2.md-h,
    .md-commentary h3.md-h, .md-commentary h4.md-h {{
      color: var(--text);
      font-weight: 700;
      margin: 1.5rem 0 0.5rem;
      letter-spacing: -0.01em;
    }}
    .md-commentary h1.md-h {{ font-size: 1.25rem; }}
    .md-commentary h2.md-h {{ font-size: 1.1rem; }}
    .md-commentary h3.md-h {{ font-size: 1rem; }}
    .md-commentary img.md-img {{
      max-width: 100%;
      border-radius: 10px;
      margin: 0.75rem auto;
      display: block;
    }}
    .md-commentary blockquote.twitter-tweet {{
      margin: 0.5rem 0 1rem !important;
    }}
    /* ── Legacy tweets section (tweets JSON, kept for backward compat) ── */
    .tweets-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
    }}
    .tweets-wrap h2 {{
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      margin-bottom: 1rem;
      color: var(--text);
    }}
    .tweets-grid {{
      display: flex;
      flex-direction: column;
      gap: 1.25rem;
      max-width: 550px;
    }}
    .tweet-item {{
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
    }}
    .tweet-comment {{
      font-size: 0.92rem;
      color: var(--text);
      line-height: 1.55;
      margin: 0;
    }}
    .tweet-item .twitter-tweet {{
      margin: 0 !important;
    }}
    /* ── Standings table ────────────────────────────────────────────── */
    .standings-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
      display: flex;
      flex-direction: column;
      align-items: center;
    }}
    .standings-wrap h2 {{
      align-self: flex-start;
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      margin-bottom: 0.85rem;
      color: var(--text);
    }}
    .standings-wrap .standings-table {{
      margin: 0 auto;
    }}
    .standings-table {{
      width: auto;
      table-layout: auto;
      border-collapse: collapse;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      font-size: 0.88rem;
    }}
    .standings-table col.col-rank {{ }}
    .standings-table col.col-team {{ }}
    .standings-table col.col-data {{ }}
    .standings-table thead tr {{
      background: #161b22;
    }}
    .standings-table th {{
      padding: 0.6rem 0.85rem;
      text-align: center;
      color: var(--muted);
      font-weight: 600;
      font-size: 0.78rem;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      white-space: nowrap;
      cursor: pointer;
      user-select: none;
    }}
    .standings-table th.col-team-hdr {{ text-align: left; }}
    .standings-table th:hover {{ color: var(--text); }}
    .standings-table th.sort-asc::after  {{ content: ' ▲'; font-size: 0.65rem; }}
    .standings-table th.sort-desc::after {{ content: ' ▼'; font-size: 0.65rem; }}
    .standings-table td {{
      padding: 0.55rem 0.85rem;
      border-top: 1px solid var(--border);
      vertical-align: middle;
      white-space: nowrap;
      text-align: center;
      color: var(--muted);
    }}
    .standings-table td:nth-child(2) {{ text-align: left; }}
    .standings-table tbody tr:hover {{ background: rgba(255,255,255,0.03); }}
    .standings-table .rank {{
      color: var(--muted);
      font-size: 0.8rem;
      width: 2rem;
      text-align: center;
      padding-right: 0.4rem;
    }}
    .standings-table .col-team {{
      display: flex;
      align-items: center;
      gap: 0.55rem;
    }}
    .standings-table .col-team img {{
      width: 28px; height: 28px;
      border-radius: 50%;
      object-fit: cover;
      flex-shrink: 0;
    }}
    .standings-table .team-name {{ font-weight: 500; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
    .standings-table .sort-active {{ font-weight: 700; color: #fff; }}
    /* ── History chart ───────────────────────────────────────────────── */
    .history-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
    }}
    /* ── Player Leaderboard ──────────────────────────────────────────────── */
    .leaderboard-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
    }}
    .leaderboard-wrap h2 {{
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--text);
      margin-bottom: 0.75rem;
    }}
    .lb-tabs {{
      display: flex;
      gap: 0.4rem;
      margin-bottom: 0.75rem;
      flex-wrap: wrap;
    }}
    .lb-tab {{
      background: var(--surface);
      border: 1px solid var(--border);
      color: #8b949e;
      border-radius: 6px;
      padding: 0.3rem 0.85rem;
      font-size: 0.85rem;
      cursor: pointer;
      transition: background 0.15s, color 0.15s;
    }}
    .lb-tab:hover {{ background: #2d3a4f; color: var(--text); }}
    .lb-tab.active {{
      background: #1f6feb;
      border-color: #1f6feb;
      color: #fff;
      font-weight: 600;
    }}
    .lb-chart-container {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 0.5rem;
      height: 300px;
      position: relative;
    }}
    #lb-chart {{ width: 100%; height: 100%; }}
    #lb-logos {{
      position: absolute;
      top: 0; left: 0;
      width: 100%; height: 100%;
      pointer-events: none;
      overflow: hidden;
    }}
    #lb-logos img {{
      position: absolute;
      width: 28px; height: 28px;
      border-radius: 50%;
      transform: translate(-50%, -50%);
      object-fit: cover;
      border: 2px solid #1a2332;
    }}
    .lb-controls {{
      display: flex;
      align-items: center;
      gap: 0.5rem;
      margin-top: 0.55rem;
      flex-wrap: wrap;
    }}
    .lb-play-btn {{
      background: #1f6feb;
      border: none;
      border-radius: 6px;
      color: #fff;
      font-size: 0.82rem;
      font-weight: 600;
      padding: 0.28rem 0.85rem;
      cursor: pointer;
      white-space: nowrap;
    }}
    .lb-play-btn:hover {{ background: #388bfd; }}
    .lb-week-btns {{
      display: flex;
      gap: 0.3rem;
      flex-wrap: wrap;
    }}
    .lb-wbtn {{
      background: var(--surface);
      border: 1px solid var(--border);
      color: #8b949e;
      border-radius: 5px;
      padding: 0.2rem 0.55rem;
      font-size: 0.78rem;
      cursor: pointer;
      transition: background 0.12s, color 0.12s;
    }}
    .lb-wbtn:hover {{ background: #2d3a4f; color: var(--text); }}
    .lb-wbtn.active {{
      background: #2d3a4f;
      border-color: #58a6ff;
      color: #58a6ff;
      font-weight: 600;
    }}
    .history-header {{
      display: flex;
      align-items: center;
      gap: 1rem;
      margin-bottom: 0.85rem;
    }}
    .history-header h2 {{
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--text);
      margin: 0;
    }}
    .history-play-btn {{
      background: rgba(88,166,255,0.12);
      border: 1px solid rgba(88,166,255,0.5);
      color: rgba(88,166,255,0.9);
      border-radius: 6px;
      padding: 3px 12px;
      font-size: 0.82rem;
      cursor: pointer;
      transition: background 0.15s, border-color 0.15s, color 0.15s;
    }}
    .history-play-btn:hover {{
      background: rgba(88,166,255,0.25);
      border-color: #58a6ff;
      color: #58a6ff;
    }}
    .history-chart-container {{
      position: relative;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow: hidden;
      height: 560px;
    }}
    #history-chart {{ width: 100%; height: 100%; }}
    /* Suppress Plotly's built-in hover label — replaced by a custom tooltip */
    #history-chart .hovertext {{ display: none !important; }}
    #history-logos {{ position: absolute; inset: 0; pointer-events: none; }}
    /* ── Bar chart race ─────────────────────────────────────────────── */
    #history-bar-race {{
      position: absolute; inset: 0;
      display: none;
    }}
    #history-br-chart {{ width: 100%; height: 100%; }}
    #history-br-logos {{
      position: absolute;
      top: 0; left: 0;
      width: 100%; height: 100%;
      pointer-events: none;
      overflow: hidden;
    }}
    #history-br-logos img {{
      position: absolute;
      width: 28px; height: 28px;
      border-radius: 50%;
      transform: translate(-50%, -50%);
      object-fit: cover;
      border: 2px solid #1a2332;
    }}
    /* Text stroke so white labels stay legible on light-colored bars */
    #history-br-chart text {{
      paint-order: stroke fill;
      stroke: rgba(0,0,0,0.6);
      stroke-width: 3px;
      stroke-linejoin: round;
    }}
    /* ─────────────────────────────────────────────────────────────── */
    #history-logos img {{
      position: absolute;
      width: 24px; height: 24px;
      border-radius: 50%;
      object-fit: cover;
      transform: translate(-50%, -50%);
      border: 2px solid var(--bg);
    }}
    /* ── Matchup grid — single column ───────────────────────────────── */
    .grid {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 1.5rem;
      max-width: 1100px;
      margin: 0 auto;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow: hidden;
    }}
    .card-header {{
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 0.5rem;
      padding: 1rem 1.25rem 0.85rem;
      border-bottom: 1px solid var(--border);
    }}
    .teams {{
      display: flex;
      align-items: center;
      gap: 0.45rem;
      font-size: 0.95rem;
      font-weight: 600;
      flex-wrap: wrap;
    }}
    .teams .sep    {{ color: var(--muted); font-weight: 400; font-size: 0.85rem; }}
    .teams .winner {{ color: var(--accent); }}
    .teams .loser  {{ color: var(--muted); }}
    .team-logo {{
      width: 26px; height: 26px; border-radius: 50%;
      object-fit: cover; flex-shrink: 0;
      background: var(--surface);
    }}
    .score-box     {{ font-size: 0.9rem; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    .score-box .sw {{ color: var(--green); font-weight: 600; }}
    .score-box .ss {{ color: var(--muted); margin: 0 0.2em; }}
    .score-box .sl {{ color: var(--muted); }}
    .chart-wrap    {{ height: 340px; padding: 6px 0 0; position: relative; }}
    .chart-div     {{ width: 100%; height: 100%; }}
    /* ── Play / Replay overlay ───────────────────────────────────────── */
    .chart-overlay {{
      position: absolute; inset: 0;
      display: flex; align-items: center; justify-content: center;
      z-index: 10; pointer-events: auto;
      background: transparent;
    }}
    .chart-overlay.hidden {{ display: none; }}
    .play-btn {{
      width: 68px; height: 68px; border-radius: 50%;
      background: rgba(88,166,255,0.12);
      border: 2px solid rgba(88,166,255,0.7);
      color: rgba(88,166,255,0.9);
      font-size: 1.6rem; line-height: 1;
      cursor: pointer; display: flex; align-items: center; justify-content: center;
      padding-left: 5px;       /* optical centre for ▶ glyph */
      transition: background 0.18s, transform 0.12s, border-color 0.18s, color 0.18s;
    }}
    .play-btn:hover {{
      background: rgba(88,166,255,0.25);
      border-color: #58a6ff; color: #58a6ff;
      transform: scale(1.1);
    }}
    .replay-btn {{
      position: absolute; top: 14px; right: 14px;
      background: rgba(15,20,25,0.82);
      border: 1px solid var(--border);
      color: var(--muted); font-size: 0.78rem;
      padding: 4px 11px; border-radius: 6px;
      cursor: pointer; display: none; z-index: 10;
      transition: color 0.15s, border-color 0.15s;
    }}
    .replay-btn:hover {{ color: var(--text); border-color: #58a6ff; }}
    /* ── Per-matchup commentary ──────────────────────────────────────── */
    .commentary {{
      padding: 1rem 1.25rem 1.4rem;
      border-top: 1px solid var(--border);
    }}
    .commentary p {{
      color: var(--text);
      line-height: 1.75;
      font-size: 0.93rem;
      margin-bottom: 0.75rem;
    }}
    .commentary p:last-child {{ margin-bottom: 0; }}
    .commentary img {{
      max-width: 100%;
      max-height: 400px;
      border-radius: 8px;
      margin: 0.6rem 0;
      display: block;
    }}
    .commentary blockquote.twitter-tweet {{ margin: 0.75rem 0; }}
    /* ── Responsive ──────────────────────────────────────────────────── */
    @media (max-width: 640px) {{
      .chart-wrap {{ height: 280px; }}
      body        {{ padding: 1rem 0.75rem 2rem; }}
      .play-btn   {{ width: 56px; height: 56px; font-size: 1.3rem; }}
    }}
    /* ── Draft Analysis ──────────────────────────────────────────────────── */
    .draft-analysis-wrap {{
      max-width: 1100px;
      margin: 0 auto 2.5rem;
    }}
    .da-section-head {{
      display: flex;
      align-items: center;
      gap: 1rem;
      margin-bottom: 0.85rem;
      flex-wrap: wrap;
    }}
    .da-section-head h2 {{
      font-size: 1.1rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--text);
      margin: 0;
    }}
    .da-subtitle {{
      font-size: 0.82rem;
      color: var(--muted);
      font-weight: 400;
      margin-left: 0.25rem;
    }}
    .da-toggle {{
      display: flex;
      gap: 0;
      border: 1px solid var(--border);
      border-radius: 6px;
      overflow: hidden;
      margin-left: auto;
    }}
    .da-tbtn {{
      background: transparent;
      color: var(--muted);
      border: none;
      padding: 0.28rem 0.75rem;
      font-size: 0.8rem;
      cursor: pointer;
      transition: background 0.15s, color 0.15s;
    }}
    .da-tbtn:first-child {{ border-right: 1px solid var(--border); }}
    .da-tbtn.active {{
      background: var(--accent);
      color: #0f1419;
      font-weight: 600;
    }}
    .da-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 1rem 1.5rem 1.25rem;
      margin-bottom: 1rem;
    }}
    .da-card-title {{
      font-size: 0.95rem;
      font-weight: 600;
      color: var(--text);
      margin-bottom: 0.75rem;
    }}
    .da-pos-tabs {{
      display: flex;
      gap: 0.4rem;
      flex-wrap: wrap;
      margin-bottom: 0.85rem;
    }}
    .da-pos-tab {{
      background: transparent;
      border: 1px solid var(--border);
      border-radius: 4px;
      color: var(--muted);
      padding: 0.2rem 0.6rem;
      font-size: 0.8rem;
      cursor: pointer;
      transition: background 0.12s, color 0.12s;
    }}
    .da-pos-tab.active, .da-pos-tab:hover {{
      background: var(--border);
      color: var(--text);
    }}
    .da-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.88rem;
    }}
    .da-table th {{
      text-align: left;
      color: var(--muted);
      font-weight: 500;
      padding: 0.35rem 0.6rem;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }}
    .da-table th.num, .da-table td.num {{ text-align: right; }}
    .da-table td {{
      padding: 0.35rem 0.6rem;
      color: var(--text);
      border-bottom: 1px solid rgba(45,58,79,0.5);
    }}
    .da-table tbody tr:last-child td {{ border-bottom: none; }}
    .da-table tbody tr:hover td {{ background: rgba(255,255,255,0.03); }}
    .fpoe-pos {{ color: var(--green); font-weight: 600; }}
    .fpoe-neg {{ color: #f85149; font-weight: 600; }}
    .da-grade-row {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      padding: 0.45rem 0;
      border-bottom: 1px solid rgba(45,58,79,0.5);
    }}
    .da-grade-row:last-child {{ border-bottom: none; }}
    .da-grade-rank {{
      font-size: 0.8rem;
      color: var(--muted);
      width: 1.5rem;
      flex-shrink: 0;
      text-align: center;
    }}
    .da-grade-name {{
      font-size: 0.9rem;
      font-weight: 500;
      color: var(--text);
      flex: 1;
    }}
    .da-grade-total {{
      font-size: 0.9rem;
      font-weight: 600;
      min-width: 4.5rem;
      text-align: right;
    }}
    .da-grade-picks {{
      font-size: 0.75rem;
      color: var(--muted);
      flex: 2;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}
    /* Proximity-based TD marker tooltip (fixed, pointer-events: none) */
    #td-tip {{
      position: fixed;
      display: none;
      background: rgba(13,17,23,0.97);
      border: 1px solid #2d3a4f;
      border-radius: 6px;
      color: #e6edf3;
      font-size: 0.8rem;
      line-height: 1.5;
      max-width: 520px;
      padding: 7px 11px;
      pointer-events: none;
      z-index: 9999;
      box-shadow: 0 4px 18px rgba(0,0,0,0.55);
    }}
  </style>
</head>
<body>
<!-- Floating tooltip for TD marker hover (proximity-based, outside Plotly unified hover) -->
<div id="td-tip"></div>
  <header>
    <h1>Pickle Fingers Week {week}</h1>
    <p class="subtitle">{date_range}</p>
  </header>
  <div class="md-commentary" id="md-commentary"></div>
  <div class="commentary-wrap" id="commentary-wrap"></div>
  <div class="tweets-wrap" id="tweets-wrap"></div>
  <div class="standings-wrap" id="standings-wrap"></div>
  <div class="history-wrap" id="history-wrap"></div>
  <div class="leaderboard-wrap" id="leaderboard-wrap"></div>
  <!-- Draft Analysis (hidden until data is loaded) -->
  <div id="draft-analysis-wrap" style="display:none;max-width:1100px;margin:0 auto 2.5rem;">
    <div class="da-section-head">
      <h2>Draft Analysis<span class="da-subtitle" id="da-subtitle"></span></h2>
      <div class="da-toggle">
        <button class="da-tbtn active" id="da-off-btn">Injuries Off</button>
        <button class="da-tbtn" id="da-on-btn">Injuries On</button>
      </div>
    </div>
    <!-- Scatter: FPOR vs Pick# -->
    <div class="da-card">
      <div class="da-card-title">Fantasy Points over Replacement (FPOR) by Draft Pick</div>
      <div id="da-scatter" style="height:420px;"></div>
    </div>
    <!-- Position Rankings -->
    <div class="da-card">
      <div class="da-card-title">Best Value Draft Picks</div>
      <div class="da-pos-tabs" id="da-pos-tabs"></div>
      <div id="da-rankings"></div>
    </div>
    <!-- Worst Value Draft Picks -->
    <div class="da-card">
      <div class="da-card-title">Worst Value Draft Picks</div>
      <div id="da-worst-rankings"></div>
    </div>
    <!-- Team Draft Grades -->
    <div class="da-card">
      <div class="da-card-title">Team Draft Grades (Sum of FPOE)</div>
      <div id="da-team-grades"></div>
    </div>
  </div>
  <div style="max-width:1100px;margin:0 auto 0.85rem;"><h2 style="font-size:1.1rem;font-weight:700;letter-spacing:-0.01em;color:var(--text);">Matchups</h2></div>
  <div class="grid" id="grid"></div>

  <script>
    const DATA = {data_json};


    // ── chart colours ──────────────────────────────────────────────────────
    const C_WIN  = '#3fb950';   // green  – winner
    const C_LOSE = '#f85149';   // red    – loser

    // ── Markdown commentary (new .md-based, renders at top of page) ──────────
    (function() {{
      const html = DATA.md_commentary_html || '';
      if (!html) return;
      const wrap = document.getElementById('md-commentary');
      wrap.innerHTML = html;
    }})();

    // ── Week intro block (legacy YAML commentary intro) ────────────────────
    if (DATA.intro_html) {{
      const introDiv = document.createElement('div');
      introDiv.className = 'week-intro';
      introDiv.innerHTML = DATA.intro_html;
      document.getElementById('grid').insertAdjacentElement('beforebegin', introDiv);
    }}

    // ── Commentary section ─────────────────────────────────────────────────
    (function() {{
      const html = DATA.week_commentary_html || '';
      if (!html) return;
      const wrap = document.getElementById('commentary-wrap');
      const h2 = document.createElement('h2');
      h2.textContent = 'Commentary';
      wrap.appendChild(h2);
      const body = document.createElement('div');
      body.className = 'commentary-body';
      body.innerHTML = html;
      wrap.appendChild(body);
    }})();

    // ── Tweets section ─────────────────────────────────────────────────────
    (function() {{
      const urls = DATA.tweet_urls || [];
      if (!urls.length) return;

      const wrap = document.getElementById('tweets-wrap');
      const h2 = document.createElement('h2');
      h2.textContent = 'Tweets';
      wrap.appendChild(h2);

      const grid = document.createElement('div');
      grid.className = 'tweets-grid';
      urls.forEach(entry => {{
        // Support both plain URL strings and {{url, comment}} objects
        const url     = (typeof entry === 'string') ? entry : entry.url;
        const comment = (typeof entry === 'string') ? '' : (entry.comment || '');

        const item = document.createElement('div');
        item.className = 'tweet-item';

        if (comment) {{
          const p = document.createElement('p');
          p.className = 'tweet-comment';
          p.textContent = comment;
          item.appendChild(p);
        }}

        const bq = document.createElement('blockquote');
        bq.className = 'twitter-tweet';
        bq.setAttribute('data-theme', 'dark');
        const a = document.createElement('a');
        a.href = url;
        bq.appendChild(a);
        item.appendChild(bq);
        grid.appendChild(item);
      }});
      wrap.appendChild(grid);
    }})();

    // ── Standings table ────────────────────────────────────────────────────
    (function() {{
      const rows = DATA.standings || [];
      if (!rows.length) return;

      // Sort state: null = default (record+PF), otherwise the clicked column key.
      // clickCount tracks how many times the active column has been clicked:
      //   1 → desc, 2 → asc, 3 → reset to default
      const DEFAULT_KEY = 'record';
      let sortKey  = DEFAULT_KEY;
      let clickCnt = 1;   // default view is already "first click" (desc) on record

      // Columns — rank is display-only (no sort); team sorts by name
      const cols = [
        {{ key: 'rank',   label: '#',                    sortable: false, numeric: true  }},
        {{ key: 'team',   label: 'Team Name',            sortable: true,  numeric: false }},
        {{ key: 'record', label: 'Record',               sortable: true,  numeric: true  }},
        {{ key: 'pf',     label: 'Points For',           sortable: true,  numeric: true  }},
        {{ key: 'pa',     label: 'Points Against',       sortable: true,  numeric: true  }},
        {{ key: 'pr',     label: 'Power Ranking',        sortable: true,  numeric: true  }},
        {{ key: 'etew',    label: 'ETEW',    sortable: true, numeric: true }},
        {{ key: 'bs',      label: 'Pickles', sortable: true, numeric: true }},
      ];

      // Returns sort value for a row given a key, higher = "better"
      function sortVal(row, key) {{
        if (key === 'record' || key === 'rank') return row.wins * 1e6 + row.pf;
        if (key === 'pf')   return row.pf;
        if (key === 'pa')   return row.pa;
        if (key === 'etew') return row.etew_wins * 1e6 + row.pf;
        if (key === 'pr')   return row.pr != null ? row.pr : -Infinity;
        if (key === 'team') return 0;   // handled separately via localeCompare
        return row[key] != null ? row[key] : -Infinity;
      }}

      // direction: 1 = desc (high→low first), -1 = asc (low→high first)
      function direction() {{ return clickCnt === 2 ? -1 : 1; }}

      function sortedRows() {{
        const copy = rows.map(r => ({{...r}}));
        copy.sort((a, b) => {{
          const dir = direction();
          if (sortKey === 'team') {{
            return dir * (a.team_name || '').localeCompare(b.team_name || '');
          }}
          const av = sortVal(a, sortKey), bv = sortVal(b, sortKey);
          // dir=-1 (desc): bv-av puts larger values first
          // dir=1  (asc):  av-bv puts smaller values first
          return dir * (bv - av);
        }});
        return copy;
      }}

      function renderTable() {{
        const sorted = sortedRows();
        const isDefault = (sortKey === DEFAULT_KEY && clickCnt === 1);
        const dir = direction();

        const wrap = document.getElementById('standings-wrap');
        wrap.innerHTML = '';

        const h2 = document.createElement('h2');
        h2.textContent = 'Standings';
        wrap.appendChild(h2);

        const tbl = document.createElement('table');
        tbl.className = 'standings-table';

        // Colgroup for widths
        const cg = document.createElement('colgroup');
        cols.forEach(col => {{
          const c = document.createElement('col');
          c.className = col.key === 'rank' ? 'col-rank' : col.key === 'team' ? 'col-team' : 'col-data';
          cg.appendChild(c);
        }});
        tbl.appendChild(cg);

        // Header
        const thead = tbl.createTHead();
        const hr = thead.insertRow();
        cols.forEach(col => {{
          const th = document.createElement('th');
          th.textContent = col.label;
          const isActive = col.sortable && sortKey === col.key;

          if (col.key === 'team') th.classList.add('col-team-hdr');

          if (isActive) {{
            th.style.color = '#fff';
            th.style.fontWeight = '700';
            th.classList.add(dir === 1 ? 'sort-desc' : 'sort-asc');
          }}

          if (col.sortable) {{
            th.style.cursor = 'pointer';
            th.addEventListener('click', () => {{
              if (sortKey === col.key) {{
                clickCnt++;
                if (clickCnt > 3) clickCnt = 1;
                if (clickCnt === 3) {{
                  // Reset to default
                  sortKey  = DEFAULT_KEY;
                  clickCnt = 1;
                }}
              }} else {{
                sortKey  = col.key;
                clickCnt = 1;
              }}
              renderTable();
              // Sync the history chart to the active column
              if (window._updateHistoryChart) window._updateHistoryChart(sortKey);
            }});
          }} else {{
            th.style.cursor = 'default';
          }}
          hr.appendChild(th);
        }});

        // Body
        const tbody = tbl.createTBody();
        sorted.forEach((row, rank) => {{
          const tr = tbody.insertRow();

          // Rank (always reflects current sort position)
          const tdRank = tr.insertCell();
          tdRank.className = 'rank';
          tdRank.textContent = rank + 1;

          // Team (logo + name)
          const tdTeam = tr.insertCell();
          const teamDiv = document.createElement('div');
          teamDiv.className = 'col-team';
          if (row.logo) {{
            const img = document.createElement('img');
            img.src = row.logo;
            img.alt = row.team_name;
            teamDiv.appendChild(img);
          }}
          const nameSpan = document.createElement('span');
          nameSpan.className = sortKey === 'team' ? 'team-name sort-active' : 'team-name';
          nameSpan.textContent = row.team_name;
          teamDiv.appendChild(nameSpan);
          tdTeam.appendChild(teamDiv);

          // Data cells: [key, formatted value]
          const etewVal = (row.etew_wins != null && row.etew_losses != null)
            ? row.etew_wins + '-' + row.etew_losses : '—';
          const dataCells = [
            ['record',  row.wins + '-' + row.losses],
            ['pf',      row.pf.toFixed(2)],
            ['pa',      row.pa.toFixed(2)],
            ['pr',      row.pr != null ? row.pr.toFixed(2) : '—'],
            ['etew',    etewVal],
            ['bs',      row.bs      != null ? row.bs      : '—'],
          ];
          dataCells.forEach(([key, val]) => {{
            const td = tr.insertCell();
            td.textContent = val;
            if (sortKey === key) {{
              // Active sort column: bold white
              td.style.color      = '#fff';
              td.style.fontWeight = '700';
            }} else if (val === '—') {{
              // Truly empty/unfilled column — dim it
              td.style.color = '#3a4454';
            }}
          }});
        }});

        wrap.appendChild(tbl);
      }}

      renderTable();
    }})();

    // ── Standings history chart ──────────────────────────────────────────────
    (function() {{
      const histData = DATA.standings_history;
      if (!histData || !Object.keys(histData).length) return;

      const weeks    = Object.keys(histData).map(Number).sort((a,b)=>a-b);
      const maxWeek  = weeks[weeks.length - 1];

      // Consistent team order from the first week's standings (already sorted)
      const teamNames = (histData[String(weeks[0])] || []).map(r => r.team_name);

      const PALETTE = [
        '#58a6ff','#f78166','#3fb950','#d2a8ff','#ffa657','#79c0ff',
        '#ff7b72','#56d364','#e3b341','#bc8cff','#ff9bce','#39d353',
      ];
      const customColors = DATA.team_colors || {{}};
      const teamColor = {{}};
      teamNames.forEach((n,i) => {{
        teamColor[n] = customColors[n] || PALETTE[i % PALETTE.length];
      }});

      // cumulative=true → add a virtual (week-1, 0) origin and start anim from 0
      const METRICS = {{
        'record': {{ title:'Standings Over Time',      extract:r=>r.rank,          yTitle:'Rank (1 = Best)', invert:true,  cumulative:false }},
        'pf':     {{ title:'Points For Over Time',     extract:r=>r.pf??0,         yTitle:'Points For',      invert:false, cumulative:true  }},
        'pa':     {{ title:'Points Against Over Time', extract:r=>r.pa??0,         yTitle:'Points Against',  invert:false, cumulative:true  }},
        'pr':     {{ title:'Power Ranking Over Time',  extract:r=>r.pr??0,         yTitle:'Power Ranking',   invert:false, cumulative:true  }},
        'etew':   {{ title:'Every Team Every Week Over Time',           extract:r=>r.etew_wins??0,  yTitle:'ETEW Wins',       invert:false, cumulative:true  }},
      }};
      // Columns with no dedicated metric fall back to standings (rank)
      const FALLBACK = new Set(['bs','team','rank']);

      let currentMetric = 'record';
      let animRAF_id    = null;
      let animTimer_id  = null;
      let animRunning   = false;
      let zoomed        = false;
      let barRaceMode   = false;

      // ── Build HTML ──────────────────────────────────────────────────────
      const wrap = document.getElementById('history-wrap');
      wrap.innerHTML = `
        <div class="history-header">
          <h2 id="history-title">Standings Over Time</h2>
          <button class="history-play-btn" id="history-play-btn">▶ Play</button>
          <button class="history-play-btn" id="history-zoom-btn">⤢ Zoom</button>
          <button class="history-play-btn" id="history-bar-btn">▦ Bar Race</button>
        </div>
        <div class="history-chart-container">
          <div id="history-chart"></div>
          <div id="history-logos"></div>
          <div id="history-bar-race"><div id="history-br-chart"></div><div id="history-br-logos"></div></div>
        </div>
        <div id="history-br-controls" style="display:none;margin-top:0.55rem">
          <div id="history-br-week-btns" class="lb-week-btns"></div>
        </div>`;

      const chartDiv      = document.getElementById('history-chart');
      const logosDiv      = document.getElementById('history-logos');
      const barRaceDiv    = document.getElementById('history-bar-race');
      const brChartDiv    = document.getElementById('history-br-chart');
      const brLogosDiv    = document.getElementById('history-br-logos');
      const brControlsDiv = document.getElementById('history-br-controls');
      const brWeekBtnsDiv = document.getElementById('history-br-week-btns');
      const playBtn       = document.getElementById('history-play-btn');
      const zoomBtn    = document.getElementById('history-zoom-btn');
      const barBtn     = document.getElementById('history-bar-btn');
      const titleEl    = document.getElementById('history-title');

      // ── Helpers ─────────────────────────────────────────────────────────
      function getVal(name, wk) {{
        // wk===null → virtual origin at y=0
        if (wk === null) return 0;
        const row = (histData[String(wk)] || []).find(r => r.team_name === name);
        return row != null ? METRICS[currentMetric].extract(row) : null;
      }}

      // Compute a tight y-range from a flat array of values, with 8% padding.
      // floorZero=true: pin the lower y bound to 0 (used in Full Scope mode,
      // where cumulative metrics are never negative).
      function computeYRange(flatVals, floorZero) {{
        const valid = flatVals.filter(v => v != null && isFinite(v));
        if (!valid.length) return null;
        const mn = Math.min(...valid), mx = Math.max(...valid);
        const pad = (mx - mn) * 0.08 || 1;
        const m = METRICS[currentMetric];
        const lo = (floorZero && !m.invert) ? 0 : mn - pad;
        return m.invert ? [mx + pad, lo] : [lo, mx + pad];
      }}

      // Right margin: just enough to show the 24px logos without clipping.
      // The hover tooltip uses a custom fixed-position div (see below) so it
      // floats freely outside the chart container and needs no reserved margin.
      const _rightMargin = 36;

      // yRange / xRange: explicit [lo, hi] when zoomed, or null for full-scale.
      function buildLayout(xMin, yRange, xRange) {{
        const m = METRICS[currentMetric];
        // Full Scope: cumulative metrics have a virtual origin at x=0, so pin the
        // left edge there.  Non-cumulative (standings) has no origin — pin to
        // weeks[0] exactly so Week 1 aligns flush with the y-axis.
        // Zoomed: always use the supplied xRange bounds.
        const xLo  = xRange ? xRange[0] : (m.cumulative ? 0 : weeks[0]);
        const xHi  = xRange ? xRange[1] : maxWeek + 0.7;
        const tickVals = weeks.filter(w => w >= Math.ceil(xLo) && w <= Math.ceil(xHi));
        const yAxisExtra = yRange
          ? {{ range: yRange, autorange: false }}
          : {{ autorange: m.invert ? 'reversed' : true,
               ...(currentMetric==='record' ? {{ dtick:1 }} : {{}}) }};
        return {{
          paper_bgcolor:'rgba(0,0,0,0)', plot_bgcolor:'rgba(0,0,0,0)',
          margin:{{ t:10, b:48, l:56, r:_rightMargin }},
          font:{{ color:'#8b949e', family:'Segoe UI,system-ui,sans-serif', size:11 }},
          showlegend: false,
          xaxis:{{ tickmode:'array', tickvals:tickVals, ticktext:tickVals.map(w=>'Week '+w),
                   gridcolor:'#2d3a4f', linecolor:'#2d3a4f',
                   range:[xLo, xHi] }},
          yaxis:{{ gridcolor:'#2d3a4f', linecolor:'#2d3a4f',
                   title:{{ text:m.yTitle, font:{{ size:11 }} }},
                   ...yAxisExtra }},
          hovermode:'closest',
          // Make Plotly's built-in hover label invisible; our custom tooltip
          // (positioned fixed outside the chart) replaces it.
          hoverlabel:{{ bgcolor:'rgba(0,0,0,0)', bordercolor:'rgba(0,0,0,0)',
                        font:{{ color:'rgba(0,0,0,0)' }} }},
        }};
      }}

      // When zoomed, center x-axis on currentX by mirroring the origin:
      // range = [originX, 2*currentX - originX]
      function centeredXRange(originX, currentX) {{
        const mirror = 2 * currentX - originX;
        return [originX, mirror];
      }}

      // Ordinal suffix: 1→"1st", 2→"2nd", 3→"3rd", 4→"4th" …
      function ordinal(n) {{
        const i = Math.round(n);
        const s = ['th','st','nd','rd'];
        const v = i % 100;
        return i + (s[(v-20)%10] || s[v] || s[0]);
      }}

      // Format a y-value for hover display given the current metric.
      // For 'record' (rank) show ordinal place.
      // For 'etew' show the W-L record pulled from histData (exact weeks only).
      // weekEl is the sequence element (integer week or null) — null during animation.
      function fmtY(y, teamName, weekEl) {{
        if (currentMetric === 'record') {{
          return ordinal(y);
        }}
        if (currentMetric === 'etew' && weekEl != null) {{
          const row = (histData[String(weekEl)]||[]).find(r=>r.team_name===teamName);
          if (row && row.etew_wins != null) {{
            return row.etew_wins + '-' + row.etew_losses;
          }}
        }}
        // Generic: show 2 decimal places
        return Number(y).toFixed(2);
      }}

      function makeTrace(name, xs, ys, weekEls) {{
        // weekEls[i] = the sequence element (int week or null) for xs[i]; used to
        // look up exact ETEW records. If omitted, fall back to null for all points.
        const wels = weekEls || xs.map(()=>null);
        const cd   = ys.map((y, i) => fmtY(y, name, wels[i]));
        return {{ x:xs, y:ys, mode:'lines+markers', name,
                  line:{{ color:teamColor[name], width:2 }},
                  marker:{{ color:teamColor[name], size:6 }},
                  customdata: cd,
                  hovertemplate:'<b>'+name+'</b><br>%{{customdata}}<extra></extra>' }};
      }}

      // Pre-create one <img> per team so animation only moves them (no DOM thrash)
      const logoEls = {{}};
      teamNames.forEach(name => {{
        const img = document.createElement('img');
        img.title = name;
        img.style.display = 'none';
        logosDiv.appendChild(img);
        logoEls[name] = img;
        // Seed logo src from first week that has it
        for (const w of weeks) {{
          const row = (histData[String(w)]||[]).find(r=>r.team_name===name);
          if (row && row.logo) {{ img.src = row.logo; break; }}
        }}
      }});

      // Move logos to data-coordinate endpoints. endpoints = {{name: {{x, y}}}}
      function positionLogos(endpoints) {{
        const fl = chartDiv._fullLayout;
        if (!fl) return;
        const xa = fl.xaxis, ya = fl.yaxis;
        const cRect = chartDiv.getBoundingClientRect();
        const pRect = logosDiv.parentElement.getBoundingClientRect();
        teamNames.forEach(name => {{
          const el = logoEls[name];
          if (!el) return;
          const ep = endpoints[name];
          if (!ep) {{ el.style.display = 'none'; return; }}
          try {{
            const px = xa.l2p(ep.x) + xa._offset + (cRect.left - pRect.left);
            const py = ya.l2p(ep.y) + ya._offset + (cRect.top  - pRect.top);
            el.style.left    = px + 'px';
            el.style.top     = py + 'px';
            el.style.display = '';
          }} catch(_) {{ el.style.display = 'none'; }}
        }});
      }}

      // ── Bar Race (Plotly, matching Player Leaderboard style) ────────────
      const BR_STEP_MS  = 2600;   // ms per week transition — same as Leaderboard
      const BR_PAUSE_MS = 400;    // ms hold between weeks
      const BR_BAR_W    = 0.60;   // bar height in rank units
      const BR_OFF_Y    = teamNames.length + 1.5;  // off-screen rank (below chart)
      const brLogoEls   = {{}};
      let   brAnimReq   = null;
      let   brPlayed    = false;

      function brEaseInOut(t) {{ return t < 0.5 ? 2*t*t : -1+(4-2*t)*t; }}

      // Format a value for display inside the bar
      function fmtBRVal(val) {{
        if (currentMetric === 'etew') return Math.round(val).toString();
        return parseFloat(val.toFixed(1)).toString();
      }}

      // Returns mapping of name → rank/pts for all teams at a given week (0 = virtual origin)
      function brStateAt(week) {{
        const m = METRICS[currentMetric];
        const teamVals = teamNames.map(name => ({{
          name,
          pts: (week === 0) ? 0 : (getVal(name, week) ?? 0),
        }}));
        teamVals.sort((a, b) => m.invert ? a.pts - b.pts : b.pts - a.pts);
        const s = {{}};
        teamVals.forEach((tv, i) => {{ s[tv.name] = {{ rank: i + 1, pts: tv.pts }}; }});
        return s;
      }}

      // Build/reuse logo <img> elements in brLogosDiv
      function ensureBRLogos() {{
        teamNames.forEach(name => {{
          if (brLogoEls[name]) return;
          const img = document.createElement('img');
          img.style.display = 'none';
          // Initials fallback
          const parts = name.trim().split(/[ \t]+/);
          const ini = parts.length >= 2
            ? (parts[0][0] || '') + (parts[parts.length-1][0] || '')
            : (parts[0] || '?').slice(0, 2);
          const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28"><circle cx="14" cy="14" r="14" fill="#2d3a4f"/><text x="14" y="19" text-anchor="middle" font-family="sans-serif" font-size="11" font-weight="bold" fill="#e6edf3">${{ini.toUpperCase()}}</text></svg>`;
          const fb = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
          // Find logo URL from histData
          let found = false;
          for (const w of weeks) {{
            const row = (histData[String(w)] || []).find(r => r.team_name === name);
            if (row && row.logo) {{ img.src = row.logo; img.onerror = () => {{ img.src = fb; }}; found = true; break; }}
          }}
          if (!found) img.src = fb;
          brLogosDiv.appendChild(img);
          brLogoEls[name] = img;
        }});
      }}

      // Position team logos at the right end of each bar
      function positionBRLogos(endpoints) {{
        const fl = brChartDiv._fullLayout;
        if (!fl) return;
        const xa = fl.xaxis, ya = fl.yaxis;
        const cR = brChartDiv.getBoundingClientRect();
        const pR = brLogosDiv.parentElement.getBoundingClientRect();
        Object.values(brLogoEls).forEach(el => {{ el.style.display = 'none'; }});
        Object.entries(endpoints).forEach(([name, {{x, y}}]) => {{
          const el = brLogoEls[name];
          if (!el) return;
          try {{
            const px = xa.l2p(x) + xa._offset + (cR.left - pR.left);
            const py = ya.l2p(y) + ya._offset + (cR.top  - pR.top);
            el.style.left = px + 'px';
            el.style.top  = py + 'px';
            el.style.backgroundColor = teamColor[name] || '#58a6ff';
            el.style.display = '';
          }} catch(_) {{}}
        }});
      }}

      // Build Plotly bar traces for a lerp-state {{name: {{rank, pts}}}}
      function brBuildTraces(lerpState) {{
        return Object.entries(lerpState).map(([name, {{rank, pts}}]) => {{
          const color = teamColor[name] || '#58a6ff';
          const valStr = pts >= 0.05 ? '  ' + fmtBRVal(pts) : '';
          return {{
            type: 'bar', orientation: 'h',
            y: [rank], x: [pts], width: [BR_BAR_W], base: [0],
            text: [name + valStr],
            textposition: 'inside', insidetextanchor: 'start',
            textfont: {{ color: '#fff', size: 11, family: 'Segoe UI,system-ui,sans-serif' }},
            marker: {{ color: color, opacity: 0.88, line: {{ color: '#0d1117', width: 1 }} }},
            hovertemplate: '<b>' + name + '</b><br>' + fmtBRVal(pts) + '<extra></extra>',
            showlegend: false,
            cliponaxis: true,
          }};
        }});
      }}

      // Plotly layout for the bar race
      function brLayout(xMax) {{
        return {{
          paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
          margin: {{ t: 6, b: 36, l: 8, r: 8 }},
          font: {{ color: '#8b949e', family: 'Segoe UI,system-ui,sans-serif', size: 11 }},
          showlegend: false, barmode: 'overlay',
          xaxis: {{
            gridcolor: '#2d3a4f', linecolor: '#2d3a4f',
            range: [0, Math.max(xMax * 1.12, 1)],
            tickformat: '.0f',
            title: {{ text: METRICS[currentMetric].yTitle, font: {{ size: 10 }} }},
          }},
          yaxis: {{
            type: 'linear',
            range: [teamNames.length + 0.7, 0.3],
            tickvals: [], showticklabels: false,
            gridcolor: 'rgba(0,0,0,0)', zeroline: false, fixedrange: true,
          }},
          hovermode: 'closest',
        }};
      }}

      // Static render of bar race up to a given week
      function renderBR(upToWk) {{
        if (brAnimReq) {{ cancelAnimationFrame(brAnimReq); brAnimReq = null; }}
        titleEl.textContent = METRICS[currentMetric].title;
        ensureBRLogos();
        const state  = brStateAt(upToWk);
        const xMax   = Math.max(...Object.values(state).map(s => s.pts), 1);
        const traces = brBuildTraces(state);
        Plotly.react(brChartDiv, traces, brLayout(xMax), {{ responsive: true, displayModeBar: false }})
          .then(() => {{
            const ep = {{}};
            Object.entries(state).forEach(([name, {{rank, pts}}]) => {{
              ep[name] = {{ x: pts, y: rank }};
            }});
            positionBRLogos(ep);
          }});
        playBtn.textContent = (brPlayed && upToWk >= maxWeek) ? '\u21ba Replay' : '\u25b6 Play';
        syncBRWeekBtn(upToWk);
      }}

      // Animated bar race from week 1 → maxWeek
      function startBRAnim() {{
        if (brAnimReq) {{ cancelAnimationFrame(brAnimReq); brAnimReq = null; }}
        titleEl.textContent = METRICS[currentMetric].title;
        ensureBRLogos();
        playBtn.textContent = '\u25fc Stop';

        // Pre-compute all week states
        const weekStates = {{}};
        const s1 = brStateAt(weeks[0]);
        // Virtual origin: same rank order as week 1, all pts=0
        const s0 = {{}};
        Object.entries(s1).forEach(([n, {{rank}}]) => {{ s0[n] = {{ rank, pts: 0 }}; }});
        weekStates[0] = s0;
        weeks.forEach(w => {{ weekStates[w] = brStateAt(w); }});

        // Build steps: [0→wk1, wk1→wk2, ..., wk(n-1)→wkN]
        function buildStep(fromWk, toWk) {{
          const from = weekStates[fromWk], to = weekStates[toWk];
          const names = new Set([...Object.keys(from), ...Object.keys(to)]);
          const ff = {{}}, tf = {{}};
          names.forEach(n => {{
            ff[n] = from[n] || {{ rank: BR_OFF_Y, pts: 0 }};
            tf[n] = to[n]   || {{ rank: BR_OFF_Y, pts: (getVal(n, toWk) ?? 0) }};
          }});
          return {{
            ff, tf,
            toWk,
            fromXMax: Math.max(...Object.values(from).map(s => s.pts), 1),
            toXMax:   Math.max(...Object.values(to).map(s => s.pts),   1),
          }};
        }}

        const steps = [
          buildStep(0, weeks[0]),
          ...weeks.slice(0, -1).map((w, i) => buildStep(w, weeks[i+1])),
        ];

        let stepIdx  = 0;
        let stepStart = null;
        let phase     = 'anim';
        let pauseUntil = 0;

        // Show origin frame
        Plotly.react(brChartDiv, brBuildTraces(s0), brLayout(steps[0].fromXMax),
                     {{ responsive: true, displayModeBar: false }})
          .then(() => {{
            positionBRLogos({{}});
            brAnimReq = requestAnimationFrame(frame);
          }});

        function frame(now) {{
          if (phase === 'pause') {{
            if (now < pauseUntil) {{ brAnimReq = requestAnimationFrame(frame); return; }}
            phase = 'anim'; stepStart = null;
          }}
          if (stepStart === null) stepStart = now;
          const rawT = Math.min((now - stepStart) / BR_STEP_MS, 1);
          const te   = brEaseInOut(rawT);

          const {{ff, tf, toWk, fromXMax, toXMax}} = steps[stepIdx];
          const xMax = fromXMax + rawT * (toXMax - fromXMax);

          const ls = {{}};
          Object.keys(ff).forEach(name => {{
            const f = ff[name], t2 = tf[name];
            const lRank = f.rank + te   * (t2.rank - f.rank);
            const lPts  = f.pts  + rawT * (t2.pts  - f.pts);
            if (lRank <= teamNames.length + 1.1) ls[name] = {{ rank: lRank, pts: lPts }};
          }});

          const snapLS = Object.assign({{}}, ls);
          Plotly.react(brChartDiv, brBuildTraces(ls), brLayout(xMax),
                       {{ responsive: true, displayModeBar: false }})
            .then(() => {{
              const ep = {{}};
              Object.entries(snapLS).forEach(([name, {{rank, pts}}]) => {{
                if (rank <= teamNames.length + 0.5) ep[name] = {{ x: pts, y: rank }};
              }});
              positionBRLogos(ep);
            }});

          if (rawT < 1) {{
            brAnimReq = requestAnimationFrame(frame);
          }} else {{
            stepIdx++;
            if (stepIdx < steps.length) {{
              // Completed a week step — highlight the finished week button
              syncBRWeekBtn(steps[stepIdx - 1].toWk);
              phase      = 'pause';
              pauseUntil = now + BR_PAUSE_MS;
              brAnimReq  = requestAnimationFrame(frame);
            }} else {{
              brAnimReq = null;
              brPlayed  = true;
              renderBR(maxWeek);
            }}
          }}
        }}
      }}

      // ── Week button helpers for bar race ───────────────────────────────
      function syncBRWeekBtn(wk) {{
        brWeekBtnsDiv.querySelectorAll('.lb-wbtn').forEach(b =>
          b.classList.toggle('active', Number(b.dataset.week) === wk));
      }}

      // Populate week buttons (once)
      weeks.forEach(wk => {{
        const btn = document.createElement('button');
        btn.className = 'lb-wbtn';
        btn.dataset.week = wk;
        btn.textContent = 'Wk ' + wk;
        btn.addEventListener('click', () => {{
          if (brAnimReq) {{ cancelAnimationFrame(brAnimReq); brAnimReq = null; }}
          renderBR(wk);
        }});
        brWeekBtnsDiv.appendChild(btn);
      }});

      // Compute endpoints from histData for a static week
      function endpointsForWeek(upToWeek) {{
        const m = METRICS[currentMetric];
        const ep = {{}};
        teamNames.forEach(name => {{
          let lx=null, ly=null;
          weeks.filter(w=>w<=upToWeek).forEach(w=>{{
            const row=(histData[String(w)]||[]).find(r=>r.team_name===name);
            if (row) {{ lx=w; ly=m.extract(row); }}
          }});
          if (lx!==null) ep[name]={{x:lx, y:ly}};
        }});
        return ep;
      }}

      // Static (non-animated) render of all weeks up to upToWeek
      function render(upToWeek) {{
        const m = METRICS[currentMetric];
        titleEl.textContent = m.title;
        const xMin = m.cumulative ? weeks[0]-1.2 : weeks[0]-0.5;
        const traces = teamNames.map(name => {{
          const xs=[], ys=[], wels=[];
          if (m.cumulative) {{ xs.push(weeks[0]-1); ys.push(0); wels.push(null); }}
          weeks.filter(w=>w<=upToWeek).forEach(w=>{{
            const v=getVal(name,w);
            if(v!=null){{xs.push(w);ys.push(v);wels.push(w);}}
          }});
          return makeTrace(name, xs, ys, wels);
        }}).filter(t=>t.x.length>0);
        // Compute axis ranges based on zoom state.
        let yRange = null, xRange = null;
        if (zoomed) {{
          // Zoom to Fit: y range based on each team's latest value only.
          const zoomY = [];
          teamNames.forEach(name => {{
            const latestWk = [...weeks].reverse().find(w => w <= upToWeek && getVal(name, w) != null);
            if (latestWk != null) zoomY.push(getVal(name, latestWk));
          }});
          yRange = computeYRange(zoomY);
          xRange = centeredXRange(xMin, upToWeek);
        }} else {{
          // Full Scope: pin y floor to 0 across all visible data (same policy as
          // during animation so the axis doesn't jump when the animation ends).
          const allY = m.cumulative ? [0] : [];
          teamNames.forEach(name => {{
            weeks.filter(w => w <= upToWeek).forEach(w => {{
              const v = getVal(name, w);
              if (v != null) allY.push(v);
            }});
          }});
          yRange = computeYRange(allY, /*floorZero=*/true);
        }}
        // Update bar race (always, so data is ready when toggled on).
        if (barRaceMode) renderBR(upToWeek);

        Plotly.react(chartDiv, traces, buildLayout(xMin, yRange, xRange), {{responsive:true,displayModeBar:false}})
          .then(() => {{
            positionLogos(endpointsForWeek(upToWeek));
            // Shift hover labels right by the logo radius so they never overlap the
            // team logo circles. Use a MutationObserver so the shift applies every
            // time Plotly repositions the label (not just on the initial hover event).
            // Per-element _ourTransform guard prevents infinite mutation loops.
            if (!render._hoverShiftDone) {{
              render._hoverShiftDone = true;
              new MutationObserver(function(muts) {{
                muts.forEach(function(m) {{
                  var g = m.target;
                  if (!g.classList || !g.classList.contains('hovertext')) return;
                  var t = g.getAttribute('transform') || '';
                  if (t === g._ourTransform) return; // we set this — skip
                  var mo = t.match(/translate\(\s*([+-]?[\d.]+)[,\s]+([+-]?[\d.]+)\s*\)/);
                  if (!mo) return;
                  g._ourTransform = 'translate(' + (parseFloat(mo[1]) + 12) + ',' + mo[2] + ')';
                  g.setAttribute('transform', g._ourTransform);
                }});
              }}).observe(chartDiv, {{ subtree: true, attributeFilter: ['transform'] }});

              // ── Custom floating tooltip (position:fixed, outside chart container) ──
              // Plotly's built-in label is invisible (set in buildLayout).
              // This tooltip renders freely without being clipped by overflow:hidden.
              const _tt = document.createElement('div');
              _tt.style.cssText = [
                'position:fixed', 'display:none', 'z-index:9999',
                'background:transparent',
                'border:1.5px solid transparent',
                'border-radius:7px', 'padding:6px 12px',
                'font:11px/1.6 \\'Segoe UI\\',system-ui,sans-serif',
                'color:#e6edf3', 'pointer-events:none', 'white-space:nowrap',
                'backdrop-filter:blur(4px)',
              ].join(';');
              document.body.appendChild(_tt);

              function _esc(s) {{
                return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
              }}

              // Bold the hovered trace + dim the rest.  Direct SVG style manipulation
              // avoids a Plotly re-render (which would reset hover state and thrash).
              function _applyHoverStyle(hoveredIdx) {{
                chartDiv.querySelectorAll('.scatterlayer .trace').forEach(function(g, i) {{
                  const isHov = (i === hoveredIdx);
                  g.style.opacity = isHov ? '1' : '0.3';
                  var line = g.querySelector('.js-line');
                  if (line) line.style.strokeWidth = isHov ? '3.5px' : '';
                }});
              }}
              function _clearHoverStyle() {{
                chartDiv.querySelectorAll('.scatterlayer .trace').forEach(function(g) {{
                  g.style.opacity = '';
                  var line = g.querySelector('.js-line');
                  if (line) line.style.strokeWidth = '';
                }});
              }}

              chartDiv.on('plotly_hover', function(data) {{
                if (animRunning) {{ _tt.style.display='none'; return; }}
                const pt    = data.points[0];
                const name  = pt.data.name;
                const cd    = pt.customdata;
                const color = teamColor[name] || '#58a6ff';
                // Tint tooltip with team color: colored border + lightly tinted bg.
                _tt.style.borderColor  = color;
                _tt.style.background   = color + '2a';  // ~16 % opacity fill
                _tt.style.boxShadow    = '0 2px 10px ' + color + '55';
                _tt.innerHTML = '<b style="color:' + color + '">' + _esc(name) +
                                '</b><br><span style="color:#c9d1d9">' + _esc(cd) + '</span>';
                _tt.style.display = 'block';
                // Position to the right of the cursor; flip left if near viewport edge.
                const ev = data.event;
                const vw = window.innerWidth;
                const ttW = _tt.offsetWidth;
                const x = (ev.clientX + 14 + ttW <= vw)
                           ? ev.clientX + 14
                           : ev.clientX - 14 - ttW;
                _tt.style.left = x + 'px';
                _tt.style.top  = (ev.clientY - _tt.offsetHeight / 2) + 'px';
                _applyHoverStyle(pt.curveNumber);
              }});
              chartDiv.on('plotly_unhover', function() {{
                _tt.style.display = 'none';
                if (!animRunning) _clearHoverStyle();
              }});
            }}
          }});
      }}

      // ── Animation ───────────────────────────────────────────────────────
      function stopAnim() {{
        if (animRAF_id)   {{ cancelAnimationFrame(animRAF_id); animRAF_id=null; }}
        if (animTimer_id) {{ clearTimeout(animTimer_id); animTimer_id=null; }}
        if (brAnimReq)    {{ cancelAnimationFrame(brAnimReq); brAnimReq=null; }}
        animRunning = false;
      }}

      function startAnim() {{
        stopAnim();
        animRunning = true;
        playBtn.textContent = '■ Stop';

        const m       = METRICS[currentMetric];
        const STEP_MS = 1500;   // ms per week-to-week transition
        const PAUSE   = 300;    // ms pause between steps

        // Animation sequence: for cumulative metrics prepend a null "origin week"
        const seq = m.cumulative ? [null, ...weeks] : [...weeks];
        // x-coordinate for a sequence element
        const seqX = el => (el===null ? weeks[0]-1 : el);

        let stepIdx = 1;  // animating from seq[stepIdx-1] → seq[stepIdx]

        // ── Initial frame: show only the starting point ─────────────────
        const xMin = m.cumulative ? weeks[0]-1.2 : weeks[0]-0.5;
        titleEl.textContent = m.title;
        const initTraces = teamNames.map(name => makeTrace(name,
          [seqX(seq[0])],
          [m.cumulative ? 0 : (getVal(name, seq[0]) ?? 0)],
          [seq[0]]));
        const initEndpoints = {{}};
        teamNames.forEach(name => {{
          initEndpoints[name] = {{
            x: seqX(seq[0]),
            y: m.cumulative ? 0 : (getVal(name, seq[0]) ?? 0),
          }};
        }});
        // Pre-compute the full-season y-range so the axis is already sized
        // for the final frame from the very first frame (full scope mode).
        const allFinalY = seq.flatMap(el =>
          teamNames.map(name => el===null ? 0 : (getVal(name,el)??0))
        );
        const fullYRange = computeYRange(allFinalY, /*floorZero=*/true);

        const initYRange = zoomed ? computeYRange(initTraces.flatMap(tr => tr.y))
                                  : fullYRange;
        Plotly.react(chartDiv, initTraces, buildLayout(xMin, initYRange),
                     {{responsive:true, displayModeBar:false}})
          .then(() => positionLogos(initEndpoints));

        // Tip y-values for all teams at a sequence element (null = virtual origin).
        function tipsAt(el) {{
          return teamNames.map(name => el===null ? 0 : (getVal(name,el)??0));
        }}

        function runStep() {{
          if (stepIdx >= seq.length || !animRunning) {{
            animRunning = false;
            playBtn.textContent = '↺ Replay';
            // Re-render with proper customdata now that animation is done
            // (the last frame used null weekEl for the tip, leaving decimals).
            render(maxWeek);
            return;
          }}

          const fromEl = seq[stepIdx-1];
          const toEl   = seq[stepIdx];
          const fromX  = seqX(fromEl);
          const toX    = seqX(toEl);
          const t0     = performance.now();

          // Pre-compute axis ranges at both boundaries so we can lerp between
          // them at a constant rate — avoids lurching when teams overtake each other.
          const fromYRange = zoomed ? computeYRange(tipsAt(fromEl)) : null;
          const toYRange   = zoomed ? computeYRange(tipsAt(toEl))   : null;
          const fromXR     = zoomed ? centeredXRange(xMin, fromX)   : null;
          const toXR       = zoomed ? centeredXRange(xMin, toX)     : null;

          function lerpRange(a, b, t) {{
            if (!a || !b) return a || b || null;
            return [a[0] + t*(b[0]-a[0]), a[1] + t*(b[1]-a[1])];
          }}

          function frame(now) {{
            if (!animRunning) return;
            const t = Math.min((now - t0) / STEP_MS, 1);

            // For each team: completed points + current interpolated tip
            const newX=[], newY=[], newCD=[];
            const liveEndpoints = {{}};
            teamNames.forEach(name => {{
              const xs=[], ys=[], wels=[];
              // All completed waypoints (seq[0]..seq[stepIdx-1])
              seq.slice(0, stepIdx).forEach(el => {{
                xs.push(seqX(el));
                ys.push(el===null ? 0 : (getVal(name,el)??0));
                wels.push(el);
              }});
              // Animating tip — at t=1 (landed) use the real destination weekEl
              // so hover labels are formatted correctly (e.g. ETEW shows "W-L").
              const fv      = fromEl===null ? 0 : (getVal(name,fromEl)??0);
              const tv      = toEl===null   ? 0 : (getVal(name,toEl)??fv);
              const tipX    = fromX + t*(toX-fromX);
              const tipY    = fv    + t*(tv-fv);
              const tipWel  = (t >= 1) ? toEl : null;
              xs.push(tipX); ys.push(tipY); wels.push(tipWel);
              newX.push(xs); newY.push(ys);
              // customdata: format each point with proper label
              newCD.push(ys.map((y, i) => fmtY(y, name, wels[i])));
              liveEndpoints[name] = {{ x:tipX, y:tipY }};
            }});

            if (zoomed) {{
              // Linearly interpolate the pre-computed boundary ranges.
              const yRange   = lerpRange(fromYRange, toYRange, t);
              const xr       = lerpRange(fromXR,     toXR,     t);
              const tickVals = weeks.filter(w => w >= Math.ceil(xr[0]) && w <= Math.ceil(xr[1]));
              Plotly.update(chartDiv,
                {{x: newX, y: newY, customdata: newCD}},
                {{
                  ...(yRange ? {{'yaxis.range': yRange, 'yaxis.autorange': false}} : {{}}),
                  'xaxis.range':    xr,
                  'xaxis.tickvals': tickVals,
                  'xaxis.ticktext': tickVals.map(w => 'Week ' + w),
                }}
              );
            }} else {{
              // Keep y-axis locked to the pre-computed full-season range so
              // it doesn't grow as more data is drawn in each frame.
              Plotly.update(chartDiv,
                {{x: newX, y: newY, customdata: newCD}},
                fullYRange ? {{'yaxis.range': fullYRange, 'yaxis.autorange': false}} : {{}}
              );
            }}
            positionLogos(liveEndpoints);

            if (t < 1) {{
              animRAF_id = requestAnimationFrame(frame);
            }} else {{
              stepIdx++;
              animTimer_id = setTimeout(runStep, PAUSE);
            }}
          }}

          animRAF_id = requestAnimationFrame(frame);
        }}

        animTimer_id = setTimeout(runStep, 150);
      }}

      // ── Controls ────────────────────────────────────────────────────────
      playBtn.addEventListener('click', () => {{
        if (barRaceMode) {{
          if (brAnimReq) {{
            cancelAnimationFrame(brAnimReq); brAnimReq = null;
            playBtn.textContent = '\u21ba Replay';
          }} else {{
            brPlayed = false;
            startBRAnim();
          }}
        }} else {{
          if (animRunning) {{
            stopAnim();
            playBtn.textContent = '\u25b6 Play';
          }} else {{
            startAnim();
          }}
        }}
      }});

      // Sync zoom button visibility/label to the current metric.
      function syncZoomBtn() {{
        if (currentMetric === 'record') {{
          zoomBtn.style.display = 'none';
          // Reset zoom state when hiding so switching back to a metric
          // doesn't start in a stale zoomed state.
          zoomed = false;
        }} else {{
          zoomBtn.style.display = '';
          zoomBtn.textContent = zoomed ? '↔ Full Scope' : 'Zoom to Fit';
        }}
      }}

      // Show/hide bar race panel and line chart depending on barRaceMode.
      function applyBarRaceMode() {{
        if (barRaceMode) {{
          chartDiv.style.display = 'none';
          logosDiv.style.display = 'none';
          barRaceDiv.style.display = 'block';
          brControlsDiv.style.display = '';
          barBtn.textContent = '\u25a6 Line Chart';
          if (!animRunning) playBtn.textContent = '\u25b6 Play';
        }} else {{
          // Cancel any in-progress bar race animation
          if (brAnimReq) {{ cancelAnimationFrame(brAnimReq); brAnimReq = null; }}
          chartDiv.style.display = '';
          logosDiv.style.display = '';
          barRaceDiv.style.display = 'none';
          brControlsDiv.style.display = 'none';
          barBtn.textContent = '\u25a6 Bar Race';
          if (!animRunning) playBtn.textContent = '\u25b6 Play';
        }}
      }}

      function syncBarBtn() {{
        if (currentMetric === 'record') {{
          barBtn.style.display = 'none';
          // If we were in bar race mode and switched to record, exit bar mode.
          if (barRaceMode) {{ barRaceMode = false; applyBarRaceMode(); }}
        }} else {{
          barBtn.style.display = '';
        }}
      }}
      syncZoomBtn();   // initialise on page load
      syncBarBtn();

      zoomBtn.addEventListener('click', () => {{
        zoomed = !zoomed;
        zoomBtn.textContent = zoomed ? '↔ Full Scope' : 'Zoom to Fit';
        if (!animRunning) render(maxWeek);
        // If animating, the next frame will pick up the new zoomed value automatically
      }});

      barBtn.addEventListener('click', () => {{
        barRaceMode = !barRaceMode;
        applyBarRaceMode();
        if (barRaceMode) {{
          // Show the final static state immediately when toggling on
          renderBR(maxWeek);
        }} else {{
          // Restore line chart to current state
          if (!animRunning) render(maxWeek);
        }}
      }});

      // Called by standings table column-header clicks
      window._updateHistoryChart = function(colKey) {{
        stopAnim();
        playBtn.textContent = '\u25b6 Play';
        // Pickles, team-name sort → show standings (rank)
        currentMetric = METRICS[colKey] ? colKey : 'record';
        // Reset bar race played state so switching categories always shows Play
        brPlayed = false;
        syncZoomBtn();
        syncBarBtn();
        applyBarRaceMode();
        if (barRaceMode) {{
          renderBR(maxWeek);
        }} else {{
          render(maxWeek);
        }}
      }};

      window.addEventListener('resize', () => positionLogos(endpointsForWeek(maxWeek)));

      applyBarRaceMode(); // ensure correct visibility on page load
      render(maxWeek);    // initial static render
    }})();

    // ── X-axis: sequential play indices (dead time compressed out) ─────────
    // Each element of DATA.times is an ISO timestamp for one play/event.
    // We plot on 0-based integer indices so there is no wasted horizontal
    // space between game windows (Thursday → Sunday gap, etc.).
    // Tick labels are placed wherever the gap between consecutive timestamps
    // exceeds GAP_MS, which marks the start of a new game window.

    // All times are displayed in US Eastern Time so day labels and hover
    // tooltips are consistent for every viewer regardless of their timezone.
    function toET(d) {{
      // Returns a plain Date whose .getHours()/.getDay() etc. reflect ET.
      // Leverages the Intl API (supported in all modern browsers).
      const etStr = d.toLocaleString('en-US', {{ timeZone: 'America/New_York' }});
      return new Date(etStr);
    }}

    function fmtTime(d) {{
      const et = toET(d);
      const DAYS = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
      let h = et.getHours(), mi = et.getMinutes();
      const ap = h >= 12 ? 'pm' : 'am';
      h = ((h + 11) % 12) + 1;
      return DAYS[et.getDay()] + ' ' + h +
             (mi ? ':' + String(mi).padStart(2, '0') : '') + ap;
    }}

    function buildXAxis(times) {{
      const DAY_NAMES = ['Sunday','Monday','Tuesday','Wednesday',
                         'Thursday','Friday','Saturday'];
      const xVals      = times.map((_, i) => i);
      const hoverText  = times.map(t => fmtTime(new Date(t)));  // "Thu 8:20pm" per minute

      // Identify ET day boundaries, with a special split for Sunday Night
      // (8:10 pm ET = the SNF kickoff window).
      const SUN_NIGHT_MINS = 20 * 60 + 10;   // 8:10 pm ET in minutes-since-midnight

      const dayBoundaries = [];
      const dayMidpoints  = [];
      const dayNames      = [];

      let dayStart   = 0;
      let currentDay = toET(new Date(times[0])).toDateString();

      for (let i = 1; i <= times.length; i++) {{
        const dayKey = i < times.length
          ? toET(new Date(times[i])).toDateString()
          : null;

        if (dayKey !== currentDay) {{
          const dayEnd = i - 1;
          const dayNum = toET(new Date(times[dayStart])).getDay();

          if (dayNum === 0) {{
            // Sunday: look for the first play at or after 8:10 pm ET to mark SNF.
            let snbIdx = -1;
            for (let j = dayStart; j <= dayEnd; j++) {{
              const et = toET(new Date(times[j]));
              if (et.getHours() * 60 + et.getMinutes() >= SUN_NIGHT_MINS) {{
                snbIdx = j;
                break;
              }}
            }}

            if (snbIdx > dayStart) {{
              // Sunday daytime section
              dayMidpoints.push((dayStart + snbIdx - 1) / 2);
              dayNames.push('Sunday');
              // Separator before Sunday Night
              dayBoundaries.push(snbIdx - 0.5);
              // Sunday Night section
              dayMidpoints.push((snbIdx + dayEnd) / 2);
              dayNames.push('Sunday Night');
            }} else {{
              // All plays are either before 8:10 pm (no SNF) or all after (pure SNF week).
              dayMidpoints.push((dayStart + dayEnd) / 2);
              dayNames.push(snbIdx === dayStart ? 'Sunday Night' : 'Sunday');
            }}
          }} else {{
            dayMidpoints.push((dayStart + dayEnd) / 2);
            dayNames.push(DAY_NAMES[dayNum]);
          }}

          if (i < times.length) {{
            dayBoundaries.push(i - 0.5);
          }}
          dayStart   = i;
          currentDay = dayKey;
        }}
      }}

      // Annotations draw the day name labels below the plot area.
      // xaxis.ticktext (all minutes) drives the unified-hover header instead.
      const dayAnnotations = dayMidpoints.map((x, k) => ({{
        x, y: -0.07,
        xref: 'x', yref: 'paper',
        text: dayNames[k],
        showarrow: false,
        font: {{ color: '#8b949e', size: 11 }},
        xanchor: 'center', yanchor: 'top',
      }}));

      return {{ xVals, hoverText, dayBoundaries, dayAnnotations }};
    }}

    // ── Per-matchup segment filtering ─────────────────────────────────────
    // Returns an array of indices into DATA.times covering only the day windows
    // (Thu / Sun / Sun Night / Mon) in which at least one of the two teams
    // scored. Segments where both score arrays are flat are dropped entirely,
    // compressing away windows that had no fantasy impact for this matchup.
    const _SUN_NIGHT_MINS = 20 * 60 + 10;   // 8:10 pm ET in minutes-since-midnight
    function activeIndicesFor(pts1, pts2) {{
      const times = DATA.times;
      if (!times || !times.length) return times.map((_, i) => i);

      const activeIdx = [];
      let dayStart   = 0;
      let currentDay = toET(new Date(times[0])).toDateString();

      for (let i = 1; i <= times.length; i++) {{
        const dayKey = i < times.length
          ? toET(new Date(times[i])).toDateString()
          : null;

        if (dayKey !== currentDay) {{
          const dayEnd = i - 1;
          const dayNum = toET(new Date(times[dayStart])).getDay();

          // Build sub-segments (Sunday is split at SNF boundary)
          const subSegs = [];
          if (dayNum === 0) {{
            let snbIdx = -1;
            for (let j = dayStart; j <= dayEnd; j++) {{
              const et = toET(new Date(times[j]));
              if (et.getHours() * 60 + et.getMinutes() >= _SUN_NIGHT_MINS) {{
                snbIdx = j; break;
              }}
            }}
            if (snbIdx > dayStart) {{
              subSegs.push([dayStart, snbIdx - 1]);
              subSegs.push([snbIdx,   dayEnd]);
            }} else {{
              subSegs.push([dayStart, dayEnd]);
            }}
          }} else {{
            subSegs.push([dayStart, dayEnd]);
          }}

          subSegs.forEach(([s, e]) => {{
            const v1 = [], v2 = [];
            for (let j = s; j <= e; j++) {{
              if (pts1[j] != null) v1.push(pts1[j]);
              if (pts2[j] != null) v2.push(pts2[j]);
            }}
            const anyScore = v => v.length > 1 && Math.max(...v) > Math.min(...v);
            if (anyScore(v1) || anyScore(v2)) {{
              for (let j = s; j <= e; j++) activeIdx.push(j);
            }}
          }});

          dayStart   = i;
          currentDay = dayKey;
        }}
      }}
      return activeIdx;
    }}

    // ── layout factory (per-chart Y range + per-chart axis labels) ─────
    function baseLayout(yMax, dayBoundaries, dayAnnotations) {{
      const shapes = dayBoundaries.map(x => ({{
        type: 'line',
        x0: x, x1: x,
        y0: 0, y1: 1, yref: 'paper',
        line: {{ color: '#2d3a4f', width: 1.5 }}
      }}));

      return {{
        paper_bgcolor: '#1a2332',
        plot_bgcolor:  '#0f1419',
        font: {{ color: '#e6edf3', family: "'Segoe UI', system-ui, sans-serif", size: 12 }},
        margin: {{ t: 10, r: 20, b: 56, l: 54, pad: 2 }},
        hovermode: 'x unified',
        shapes,
        // Day name labels are annotations rather than axis ticktext,
        // freeing ticktext to carry per-minute time strings for the hover header.
        annotations: dayAnnotations,
        xaxis: {{
          type: 'linear',
          gridcolor: '#2d3a4f', linecolor: '#2d3a4f',
          zeroline: false,        // suppress the default line drawn at x=0
          // tickvals/ticktext are set per-matchup by renderChart after this call.
          showticklabels: false,  // axis labels come from annotations
          showgrid: false,
        }},
        yaxis: {{
          gridcolor: '#2d3a4f', linecolor: '#2d3a4f',
          zerolinecolor: '#2d3a4f',
          tickfont: {{ color: '#8b949e', size: 11 }},
          title: {{ text: 'Points', font: {{ color: '#8b949e', size: 11 }}, standoff: 6 }},
          range: [0, yMax],
          fixedrange: false,
        }},
        legend: {{
          bgcolor: 'rgba(15,20,25,0.8)', bordercolor: '#2d3a4f', borderwidth: 1,
          font: {{ size: 10, color: '#8b949e' }},
          x: 0.01, xanchor: 'left', y: 0.99, yanchor: 'top',
        }},
      }};
    }}

    const plotConfig = {{
      responsive: true,
      displayModeBar: false,   // hide the zoom/pan/reset toolbar entirely
    }};

    // ── Player Leaderboard (bar-chart race) ──────────────────────────────────────
    (function() {{
      const LB        = DATA.player_leaderboard || {{}};
      const POSITIONS = ['QB','RB','WR','TE','K','DEF'];
      const TOP5      = 5;
      const WEEKS     = DATA.standings_history
        ? Object.keys(DATA.standings_history).map(Number).sort((a,b)=>a-b) : [];
      const lbWrap = document.getElementById('leaderboard-wrap');
      if (!lbWrap || !Object.keys(LB).length || !WEEKS.length) return;

      const STEP_MS  = 2600;   // ms per week step
      const PAUSE_MS = 400;    // ms to hold at each completed week
      const OFF_Y   = 6.5;    // off-screen rank (below chart)
      const BAR_W   = 0.60;   // bar height in rank units
      const PALETTE = ['#58a6ff','#f78166','#3fb950','#d2a8ff','#ffa657',
                        '#79c0ff','#ff7b72','#56d364','#bc8cff','#ffc680',
                        '#39d353','#ff9492'];

      let currentPos = POSITIONS[0];
      let lbAnimReq  = null;
      let lbShownWk  = WEEKS[WEEKS.length - 1];
      let colorMap   = {{}};
      let lbPlayed   = false;   // true once animation has run for currentPos

      // ── HTML shell ───────────────────────────────────────────────────────
      const h2 = document.createElement('h2');
      h2.textContent = 'Player Leaderboards';
      lbWrap.appendChild(h2);

      const tabBar = document.createElement('div');
      tabBar.className = 'lb-tabs';
      lbWrap.appendChild(tabBar);

      const chartWrap = document.createElement('div');
      chartWrap.className = 'lb-chart-container';
      chartWrap.innerHTML = '<div id="lb-chart"></div><div id="lb-logos"></div>';
      lbWrap.appendChild(chartWrap);

      const controlsRow = document.createElement('div');
      controlsRow.className = 'lb-controls';
      lbWrap.appendChild(controlsRow);

      const playBtn = document.createElement('button');
      playBtn.className = 'lb-play-btn';
      playBtn.textContent = '\u25b6 Play';
      controlsRow.appendChild(playBtn);

      const weekBtnsWrap = document.createElement('div');
      weekBtnsWrap.className = 'lb-week-btns';
      controlsRow.appendChild(weekBtnsWrap);

      const logosDiv = document.getElementById('lb-logos');
      const chartDiv = document.getElementById('lb-chart');
      const logoEls  = {{}};

      // ── Helpers ───────────────────────────────────────────────────────────
      function ord(n) {{
        const s=['th','st','nd','rd'], v=n%100;
        return n+(s[(v-20)%10]||s[v]||s[0]);
      }}
      function initialsURI(name) {{
        const parts = (name||'').replace(/ DEF$/,'').split(/\\s+/);
        const ini = parts.length >= 2
          ? (parts[0][0]||'')+(parts[parts.length-1][0]||'')
          : (parts[0]||'?').slice(0,2);
        const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28">
          <circle cx="14" cy="14" r="14" fill="#2d3a4f"/>
          <text x="14" y="19" text-anchor="middle" font-family="sans-serif"
                font-size="11" font-weight="bold" fill="#e6edf3">${{ini.toUpperCase()}}</text></svg>`;
        return 'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg);
      }}
      function cumulAt(player, wk) {{
        let tot = 0;
        for (const w of WEEKS) {{
          if (w > wk) break;
          tot += (player.weeks[String(w)] || 0);
        }}
        return Math.round(tot * 100) / 100;
      }}
      function top5At(players, wk) {{
        return [...players]
          .map(p => ({{...p, _c: cumulAt(p, wk)}}))
          .sort((a,b) => b._c - a._c)
          .slice(0, TOP5);
      }}
      function easeInOut(t) {{
        return t < 0.5 ? 2*t*t : -1+(4-2*t)*t;
      }}
      // NFL team primary colors — chosen for readability on a dark background.
      // Very dark primaries (Raiders black, Bears navy, Browns brown, etc.)
      // use the team's accent/secondary color instead.
      const NFL_TEAM_COLORS = {{
        ARI: '#97233F', ATL: '#A71930', BAL: '#241773', BUF: '#00338D',
        CAR: '#0085CA', CHI: '#C83803', CIN: '#FB4F14', CLE: '#FF3C00',
        DAL: '#003594', DEN: '#FB4F14', DET: '#0076B6', GB:  '#203731',
        HOU: '#03202F', IND: '#002C5F', JAX: '#006778', KC:  '#E31837',
        LAC: '#0080C6', LAR: '#003594', LV:  '#A5ACAF', MIA: '#008E97',
        MIN: '#4F2683', NE:  '#002244', NO:  '#9F8958', NYG: '#0B2265',
        NYJ: '#125740', PHI: '#004C54', PIT: '#FFB612', SEA: '#69BE28',
        SF:  '#AA0000', TB:  '#D50A0A', TEN: '#4B92DB', WAS: '#5A1414',
      }};
      function rebuildColorMap() {{
        colorMap = {{}};
        (LB[currentPos] || []).forEach((p, i) => {{
          colorMap[p.name] = NFL_TEAM_COLORS[p.nfl_team] || PALETTE[i % PALETTE.length];
        }});
      }}

      // ── Logo management ───────────────────────────────────────────────────
      function ensureLogos(players) {{
        Object.keys(logoEls).forEach(n => {{
          if (!players.find(p => p.name === n)) {{ logoEls[n].remove(); delete logoEls[n]; }}
        }});
        players.forEach(p => {{
          if (logoEls[p.name]) return;
          const img = document.createElement('img');
          img.style.display = 'none';
          const fb = initialsURI(p.name);
          if (p.photo_url) {{ img.src = p.photo_url; img.onerror = ()=>{{ img.src=fb; }}; }}
          else img.src = fb;
          logosDiv.appendChild(img);
          logoEls[p.name] = img;
        }});
      }}
      function positionLogosLB(endpoints) {{
        const fl = chartDiv._fullLayout;
        if (!fl) return;
        const xa = fl.xaxis, ya = fl.yaxis;
        const cR = chartDiv.getBoundingClientRect();
        const pR = logosDiv.parentElement.getBoundingClientRect();
        Object.values(logoEls).forEach(el => {{ el.style.display = 'none'; }});
        Object.entries(endpoints).forEach(([name, {{x,y}}]) => {{
          const el = logoEls[name];
          if (!el) return;
          try {{
            const px = xa.l2p(x) + xa._offset + (cR.left - pR.left);
            const py = ya.l2p(y) + ya._offset + (cR.top  - pR.top);
            el.style.left = px + 'px';
            el.style.top  = py + 'px';
            // Fill circle background with the bar's own color
            el.style.backgroundColor = colorMap[name] || PALETTE[0];
            el.style.display = '';
          }} catch(_) {{}}
        }});
      }}

      // ── State: {{name: {{rank,pts}}}} for top-5 at wk ─────────────────────
      function stateAt(players, wk) {{
        const s = {{}};
        top5At(players, wk).forEach((p,i) => {{
          s[p.name] = {{rank:i+1, pts:cumulAt(p,wk)}};
        }});
        return s;
      }}

      // ── Format a point total: trim trailing zeros but keep up to 2 decimals ─
      // 93.46→"93.46"  45.50→"45.5"  45.00→"45"
      function fmtPts(v) {{ return parseFloat(v.toFixed(2)).toString(); }}

      // ── Build Plotly bar traces from {{name:{{rank,pts}}}} ─────────────────
      function buildBarTraces(lerpState) {{
        return Object.entries(lerpState).map(([name, {{rank,pts}}]) => {{
          const color = colorMap[name] || PALETTE[0];
          const ptsStr = pts >= 0.5 ? '  '+fmtPts(pts) : '';
          return {{
            type:'bar', orientation:'h',
            y:[rank], x:[pts], width:[BAR_W], base:[0],
            text:[name+ptsStr],
            textposition:'inside', insidetextanchor:'start',
            textfont:{{color:'#fff',size:11,family:'Segoe UI,system-ui,sans-serif'}},
            marker:{{color:color, opacity:0.88, line:{{color:'#0d1117',width:1}}}},
            hovertemplate:'<b>'+name+'</b><br>'+
              (rank<=TOP5+0.5 ? currentPos+Math.round(rank)+' \u00b7 ' : '')+
              fmtPts(pts)+' pts<extra></extra>',
            showlegend:false,
            cliponaxis:true,
          }};
        }});
      }}

      // ── Bar chart layout ───────────────────────────────────────────────────
      function barLayout(xMax) {{
        return {{
          paper_bgcolor:'rgba(0,0,0,0)', plot_bgcolor:'rgba(0,0,0,0)',
          margin:{{t:6,b:36,l:8,r:8}},
          font:{{color:'#8b949e',family:'Segoe UI,system-ui,sans-serif',size:11}},
          showlegend:false, barmode:'overlay',
          xaxis:{{
            gridcolor:'#2d3a4f', linecolor:'#2d3a4f',
            range:[0, xMax*1.15],
            tickformat:'.0f',
            title:{{text:'Cumulative Fantasy Points',font:{{size:10}}}},
          }},
          yaxis:{{
            type:'linear', range:[TOP5+0.7, 0.3],
            tickvals:[], showticklabels:false,
            gridcolor:'rgba(0,0,0,0)', zeroline:false, fixedrange:true,
          }},
          hovermode:'closest',
        }};
      }}

      // ── Week-button sync ──────────────────────────────────────────────────
      function syncWkBtns(wk) {{
        document.querySelectorAll('.lb-wbtn').forEach(b =>
          b.classList.toggle('active', Number(b.dataset.week)===wk));
      }}

      // ── Static render ─────────────────────────────────────────────────────
      function renderLB(upToWk) {{
        if (lbAnimReq) {{ cancelAnimationFrame(lbAnimReq); lbAnimReq = null; }}
        lbShownWk = upToWk;
        const players = LB[currentPos] || [];
        if (!players.length) {{ Plotly.purge(chartDiv); return; }}

        rebuildColorMap();
        ensureLogos(players);

        const state  = stateAt(players, upToWk);
        const maxPts = Math.max(...Object.values(state).map(s => s.pts), 1);
        const traces = buildBarTraces(state);

        Plotly.react(chartDiv, traces, barLayout(maxPts), {{responsive:true,displayModeBar:false}})
          .then(() => {{
            const ep = {{}};
            Object.entries(state).forEach(([name, {{rank,pts}}]) => {{
              ep[name] = {{x:pts, y:rank}};
            }});
            positionLogosLB(ep);
            // Shift hover labels right by the player photo radius (14 px = half of 28 px).
            if (!renderLB._hoverShiftDone) {{
              renderLB._hoverShiftDone = true;
              new MutationObserver(function(muts) {{
                muts.forEach(function(m) {{
                  var g = m.target;
                  if (!g.classList || !g.classList.contains('hovertext')) return;
                  var t = g.getAttribute('transform') || '';
                  if (t === g._ourTransform) return; // we set this — skip
                  var mo = t.match(/translate\(\s*([+-]?[\d.]+)[,\s]+([+-]?[\d.]+)\s*\)/);
                  if (!mo) return;
                  g._ourTransform = 'translate(' + (parseFloat(mo[1]) + 14) + ',' + mo[2] + ')';
                  g.setAttribute('transform', g._ourTransform);
                }});
              }}).observe(chartDiv, {{ subtree: true, attributeFilter: ['transform'] }});
            }}
          }});

        playBtn.textContent = (lbPlayed && upToWk >= WEEKS[WEEKS.length-1])
          ? '\u21ba Replay' : '\u25b6 Play';
        syncWkBtns(upToWk);
      }}

      // ── Animation ─────────────────────────────────────────────────────────
      function startLBAnim() {{
        if (lbAnimReq) {{ cancelAnimationFrame(lbAnimReq); lbAnimReq = null; }}
        const players = LB[currentPos] || [];
        if (!players.length) return;

        rebuildColorMap();
        ensureLogos(players);
        playBtn.textContent = '\u25fc Stop';

        const latestWk = WEEKS[WEEKS.length-1];

        const playerMap = {{}};
        players.forEach(p => {{ playerMap[p.name] = p; }});

        const weekStates = {{}};
        WEEKS.forEach(wk => {{ weekStates[wk] = stateAt(players, wk); }});

        function buildStep(fromWk, toWk) {{
          const from = weekStates[fromWk], to = weekStates[toWk];
          const names = new Set([...Object.keys(from), ...Object.keys(to)]);
          const ff={{}}, tf={{}};
          names.forEach(n => {{
            const p = playerMap[n];
            ff[n] = from[n] || {{rank:OFF_Y, pts: p ? cumulAt(p,fromWk) : 0}};
            tf[n] = to[n]   || {{rank:OFF_Y, pts: p ? cumulAt(p,toWk)   : 0}};
          }});
          return {{
            ff, tf,
            fromXMax: Math.max(...Object.values(from).map(s=>s.pts), 1),
            toXMax:   Math.max(...Object.values(to).map(s=>s.pts),   1),
          }};
        }}

        // Step 0: bars start at their correct Week-1 rank positions with 0 pts,
        // then grow in-place to their Week-1 totals (no vertical movement).
        const steps = [];
        const s1 = weekStates[WEEKS[0]];
        const s0from = {{}};
        Object.entries(s1).forEach(([n, {{rank}}]) => {{ s0from[n] = {{rank, pts:0}}; }});
        steps.push({{
          ff: s0from, tf: s1,
          fromXMax: Math.max(...Object.values(s1).map(s=>s.pts), 1),  // fixed at week-1 final
          toXMax:   Math.max(...Object.values(s1).map(s=>s.pts), 1),
        }});
        for (let i = 0; i < WEEKS.length-1; i++) {{
          steps.push(buildStep(WEEKS[i], WEEKS[i+1]));
        }}

        let stepIdx  = 0;
        let stepStart = null;
        let phase     = 'anim';   // start animating immediately (no initial pause)
        let pauseUntil = 0;

        // Show the initial state: bars in correct rank positions, pts = 0
        Plotly.react(chartDiv, buildBarTraces(s0from), barLayout(steps[0].fromXMax),
                     {{responsive:true,displayModeBar:false}})
          .then(() => {{
            positionLogosLB({{}});   // no pts yet, hide logos
            syncWkBtns(WEEKS[0]);
            lbAnimReq = requestAnimationFrame(frame);
          }});

        function frame(now) {{
          // ── Pause phase: hold current state until pauseUntil ───────────
          if (phase === 'pause') {{
            if (now < pauseUntil) {{
              lbAnimReq = requestAnimationFrame(frame);
              return;
            }}
            phase = 'anim';
            stepStart = null;
          }}

          // ── Anim phase ─────────────────────────────────────────────────
          if (stepStart === null) stepStart = now;
          const rawT = Math.min((now - stepStart) / STEP_MS, 1);
          const te   = easeInOut(rawT);

          const {{ff, tf, fromXMax, toXMax}} = steps[stepIdx];
          const xMax = fromXMax + rawT * (toXMax - fromXMax);

          const ls = {{}};
          Object.keys(ff).forEach(name => {{
            const f = ff[name], t2 = tf[name];
            const lRank = f.rank + te   * (t2.rank - f.rank);
            const lPts  = f.pts  + rawT * (t2.pts  - f.pts);
            if (lRank <= TOP5 + 1.1) ls[name] = {{rank:lRank, pts:lPts}};
          }});

          const snapLS = Object.assign({{}}, ls);
          const traces = buildBarTraces(ls);

          Plotly.react(chartDiv, traces, barLayout(xMax), {{responsive:true,displayModeBar:false}})
            .then(() => {{
              const ep = {{}};
              Object.entries(snapLS).forEach(([name,{{rank,pts}}]) => {{
                if (rank <= TOP5+0.5) ep[name] = {{x:pts, y:rank}};
              }});
              positionLogosLB(ep);
            }});

          if (rawT < 1) {{
            lbAnimReq = requestAnimationFrame(frame);
          }} else {{
            // Step done — pause at this week's completed result, then advance
            stepIdx++;
            if (stepIdx < steps.length) {{
              // steps[i] completes at WEEKS[i]; after increment stepIdx-1 = completed step
              syncWkBtns(WEEKS[stepIdx - 1]);
              phase      = 'pause';
              pauseUntil = now + PAUSE_MS;
              lbAnimReq  = requestAnimationFrame(frame);
            }} else {{
              lbAnimReq = null;
              lbPlayed  = true;
              renderLB(latestWk);
            }}
          }}
        }}
      }}

      // ── Position tabs ─────────────────────────────────────────────────────
      POSITIONS.forEach(pos => {{
        const btn = document.createElement('button');
        btn.className = 'lb-tab'+(pos===currentPos?' active':'');
        btn.textContent = pos;
        btn.addEventListener('click', () => {{
          document.querySelectorAll('.lb-tab').forEach(b=>b.classList.remove('active'));
          btn.classList.add('active');
          currentPos = pos;
          lbPlayed   = false;
          renderLB(WEEKS[WEEKS.length-1]);
        }});
        tabBar.appendChild(btn);
      }});

      playBtn.addEventListener('click', () => {{
        if (lbAnimReq) {{
          cancelAnimationFrame(lbAnimReq); lbAnimReq = null;
          playBtn.textContent = '\u21ba Replay';
        }} else {{
          startLBAnim();
        }}
      }});

      WEEKS.forEach(wk => {{
        const btn = document.createElement('button');
        btn.className = 'lb-wbtn';
        btn.dataset.week = wk;
        btn.textContent = 'Wk '+wk;
        btn.addEventListener('click', () => renderLB(wk));
        weekBtnsWrap.appendChild(btn);
      }});

      window.addEventListener('resize', () => {{
        if (lbAnimReq) return;
        const players = LB[currentPos] || [];
        if (!players.length) return;
        const state = stateAt(players, lbShownWk);
        const ep = {{}};
        Object.entries(state).forEach(([name,{{rank,pts}}]) => {{ ep[name]={{x:pts,y:rank}}; }});
        positionLogosLB(ep);
      }});

      rebuildColorMap();
      renderLB(WEEKS[WEEKS.length-1]);
    }})();

    // ── build one card DOM element ─────────────────────────────────────────
    function buildCard(m, idx) {{
      const isT1Win  = m.winner === m.team1;
      const winTeam  = isT1Win ? m.team1  : m.team2;
      const loseTeam = isT1Win ? m.team2  : m.team1;
      const winPts   = isT1Win ? m.final1 : m.final2;
      const losePts  = isT1Win ? m.final2 : m.final1;
      const winLogo  = isT1Win ? (m.logo1 || '') : (m.logo2 || '');
      const loseLogo = isT1Win ? (m.logo2 || '') : (m.logo1 || '');

      function logoImg(url, alt) {{
        if (!url) return '';
        return '<img class="team-logo" src="' + url + '" alt="' + esc(alt) + '">';
      }}

      const card = document.createElement('article');
      card.className = 'card';
      card.innerHTML =
        '<div class="card-header">' +
          '<div class="teams">' +
            logoImg(winLogo, winTeam) +
            '<span class="team winner">' + esc(winTeam)  + '</span>' +
            '<span class="sep">vs</span>' +
            logoImg(loseLogo, loseTeam) +
            '<span class="team loser">'  + esc(loseTeam) + '</span>' +
          '</div>' +
          '<div class="score-box">' +
            '<span class="sw">' + winPts.toFixed(2)  + '</span>' +
            '<span class="ss">&ndash;</span>' +
            '<span class="sl">' + losePts.toFixed(2) + '</span>' +
          '</div>' +
        '</div>' +
        '<div class="chart-wrap">' +
          '<div class="chart-div" id="c' + idx + '"></div>' +
          '<div class="chart-overlay" id="overlay-' + idx + '">' +
            '<button class="play-btn" onclick="startAnim(' + idx + ')">&#9654;</button>' +
          '</div>' +
          '<button class="replay-btn" id="replay-' + idx + '" onclick="startAnim(' + idx + ')">&#8635; Replay</button>' +
        '</div>';

      // Inject commentary below the chart if present
      const commentaryHtml = DATA.commentary && DATA.commentary[idx];
      if (commentaryHtml) {{
        const cDiv = document.createElement('div');
        cDiv.className = 'commentary';
        cDiv.innerHTML = commentaryHtml;
        card.appendChild(cDiv);
      }}

      return card;
    }}

    // ── render one Plotly chart ────────────────────────────────────────────
    // Charts are initially blank (empty traces) so the Play button triggers
    // the animation.  Axes are locked to their final ranges from the start so
    // the grid / day labels / separator lines are all visible immediately.
    function renderChart(m, idx) {{
      const isT1Win  = m.winner === m.team1;
      const winName  = isT1Win ? m.team1  : m.team2;
      const loseName = isT1Win ? m.team2  : m.team1;
      const rawWinTDs  = isT1Win ? (m.td_markers1 || []) : (m.td_markers2 || []);
      const rawLoseTDs = isT1Win ? (m.td_markers2 || []) : (m.td_markers1 || []);

      // Filter to day windows where at least one team scored
      const activeIdx     = activeIndicesFor(m.pts1, m.pts2);
      const filteredTimes = activeIdx.map(i => DATA.times[i]);
      const filteredPts1  = activeIdx.map(i => m.pts1[i]);
      const filteredPts2  = activeIdx.map(i => m.pts2[i]);

      // Build per-matchup x-axis from the filtered times
      const {{ xVals: mXVals, hoverText: mHoverText,
               dayBoundaries: mDayBound, dayAnnotations: mDayAnn }} =
        buildXAxis(filteredTimes);

      // Remap TD marker xi values from global time indices → new sequential indices
      const idxToNew = new Map(activeIdx.map((origI, newI) => [origI, newI]));
      function remapTDs(tds) {{
        return tds.map(td => {{
          const newXi = idxToNew.get(td.xi);
          if (newXi == null) return null;
          return Object.assign({{}}, td, {{ xi: newXi }});
        }}).filter(Boolean);
      }}
      const winTDs  = remapTDs(rawWinTDs);
      const loseTDs = remapTDs(rawLoseTDs);

      const winY  = isT1Win ? filteredPts1 : filteredPts2;
      const loseY = isT1Win ? filteredPts2 : filteredPts1;

      const trajMax = Math.max(
        ...filteredPts1.filter(v => v !== null),
        ...filteredPts2.filter(v => v !== null),
        0
      );
      const yMax = Math.max(Math.max(m.final1, m.final2), trajMax) + 20;

      // Winner trace first → appears on top in the unified hover box.
      const traces = [
        {{ x: [], y: [],
           name: winName, mode: 'lines', yaxis: 'y',
           line: {{ color: C_WIN, width: 2.5 }},
           hovertemplate: '%{{y:.2f}}<extra>' + esc(winName) + '</extra>' }},
        {{ x: [], y: [],
           name: loseName, mode: 'lines', yaxis: 'y',
           line: {{ color: C_LOSE, width: 2.5 }},
           hovertemplate: '%{{y:.2f}}<extra>' + esc(loseName) + '</extra>' }},
        // TD marker dots — winner colour, revealed during animation.
        // hoverinfo:'skip' keeps them out of the unified hover box;
        // a native mousemove listener handles proximity-based tooltips.
        {{ x: [], y: [], text: [], mode: 'markers', showlegend: false,
           hoverinfo: 'skip',
           marker: {{ color: C_WIN, size: 10, symbol: 'circle',
                      line: {{ color: '#0d1117', width: 1.5 }} }} }},
        // TD marker dots — loser colour
        {{ x: [], y: [], text: [], mode: 'markers', showlegend: false,
           hoverinfo: 'skip',
           marker: {{ color: C_LOSE, size: 10, symbol: 'circle',
                      line: {{ color: '#0d1117', width: 1.5 }} }} }},
      ];

      // Lock x-axis to the full (filtered) data range so the grid doesn't
      // collapse when traces are empty, and autorange is suppressed during animation.
      const layout = baseLayout(yMax, mDayBound, mDayAnn);
      layout.xaxis.tickvals    = mXVals;
      layout.xaxis.ticktext    = mHoverText;
      layout.xaxis.range       = [0, mXVals.length - 1];
      layout.xaxis.autorange   = false;
      layout.yaxis.autorange   = false;

      Plotly.newPlot('c' + idx, traces, layout, plotConfig);

      // Store per-chart metadata (including filtered data) for the animation loop.
      chartMeta[idx] = {{ yMax, winName, loseName, winTDs, loseTDs,
                          xVals: mXVals, winY, loseY }};

      // Attach proximity-based hover for TD marker dots.
      setupTdHover(idx);
    }}

    function esc(s) {{
      const d = document.createElement('div');
      d.textContent = s;
      return d.innerHTML;
    }}

    // Wrap a string at word boundaries, inserting <br> every ~maxLen chars.
    function wrapAt(str, maxLen) {{
      if (!str || str.length <= maxLen) return str;
      const words = str.split(' ');
      const lines = [];
      let line = '';
      for (const word of words) {{
        const candidate = line ? line + ' ' + word : word;
        if (candidate.length > maxLen && line) {{
          lines.push(line);
          line = word;
        }} else {{
          line = candidate;
        }}
      }}
      if (line) lines.push(line);
      return lines.join('<br>');
    }}

    // Format a TD marker's hover text: bold player name + wrapped play description.
    function tdText(td) {{
      const p = esc(td.player || '');
      // Strip jersey-number prefixes like "16-J.Goff" → "J.Goff".
      const raw = (td.desc || '').replace(/\\d+-(?=[A-Z])/g, '');
      const d = wrapAt(esc(raw), 120);

      // Header line: ET time + game + quarter/clock
      let header = '';
      const timePart  = td.et_time  || '';
      const gamePart  = td.game     || '';
      const qtrPart   = td.qtr      || '';
      const clockPart = td.game_clock || '';
      if (timePart)  header += timePart;
      if (gamePart)  header += (header ? ' · ' : '') + gamePart;
      const clockStr = [qtrPart, clockPart].filter(Boolean).join(' ');
      if (clockStr)  header += (header ? ' · ' : '') + clockStr;

      let html = '';
      if (header) html += '<span style="color:#8b949e;font-size:0.75rem">' + esc(header) + '</span><br>';
      html += '<b>' + p + '</b>';
      if (d)      html += '<br>' + d;
      return html;
    }}

    // Attach a native mousemove listener that shows #td-tip only when the
    // cursor is within RADIUS pixels of a visible TD marker dot.  This
    // replaces Plotly's unified-hover for markers (which fires for the entire
    // x-column) with a tight proximity check.
    const _tdTip = document.getElementById('td-tip');
    const TD_RADIUS = 15;   // pixels — how close the cursor must be

    function setupTdHover(idx) {{
      const div = document.getElementById('c' + idx);

      div.addEventListener('mousemove', function(e) {{
        const layout = div._fullLayout;
        if (!layout) {{ _tdTip.style.display = 'none'; return; }}

        const xa   = layout.xaxis;
        const ya   = layout.yaxis;
        const rect = div.getBoundingClientRect();
        const mx   = e.clientX - rect.left;
        const my   = e.clientY - rect.top;

        // Convert a data-space point to pixel coords within the div.
        // l2p() returns px relative to the axis plot-area origin;
        // _offset adds the margin between the div edge and the plot area.
        function toPx(xi, y) {{
          return [xa.l2p(xi) + xa._offset,
                  ya.l2p(y)  + ya._offset];
        }}

        const meta = chartMeta[idx];
        if (!meta) {{ _tdTip.style.display = 'none'; return; }}

        const allTDs = [...(meta.winTDs || []), ...(meta.loseTDs || [])];
        let closest = null, minD = TD_RADIUS;

        for (const td of allTDs) {{
          try {{
            const [px, py] = toPx(td.xi, td.y);
            const d = Math.hypot(mx - px, my - py);
            if (d < minD) {{ minD = d; closest = td; }}
          }} catch (_) {{}}
        }}

        if (closest) {{
          _tdTip.innerHTML = tdText(closest);
          _tdTip.style.display = 'block';
          // Anchor to the bottom-right of the Plotly plot area (inside the
          // chart-wrap div), so the tip never obscures the X-axis labels below.
          // div is the chart-div; its parent is chart-wrap.
          const plotRect = (div.parentElement || div).getBoundingClientRect();
          const tipW = 340;
          const tipH = _tdTip.offsetHeight;
          // Use the Plotly y-axis bottom margin to find the true plot area bottom
          const ya = div._fullLayout && div._fullLayout.yaxis;
          const plotBottom = ya
            ? plotRect.top + ya._offset + ya._length
            : plotRect.bottom - 30;   // fallback: leave 30px for x-axis labels
          _tdTip.style.maxWidth = tipW + 'px';
          _tdTip.style.left = (plotRect.right - tipW - 12) + 'px';
          _tdTip.style.top  = (plotBottom     - tipH - 8)  + 'px';
        }} else {{
          _tdTip.style.display = 'none';
        }}
      }});

      div.addEventListener('mouseleave', function() {{
        _tdTip.style.display = 'none';
      }});
    }}

    // ── Animation state ────────────────────────────────────────────────────
    // chartMeta[idx]  – {{ yMax, winName, loseName }} set by renderChart
    // animState[idx]  – {{ rafId }} for cancellation on replay
    const chartMeta  = {{}};
    const animState  = {{}};
    const ANIM_DURATION = 10000;  // ms for a full left-to-right reveal

    function startAnim(idx) {{
      // Pull filtered data stored by renderChart — xVals, winY, loseY are all
      // already sliced to the active day windows for this matchup.
      const {{ winTDs, loseTDs, xVals: mXVals, winY, loseY }} = chartMeta[idx];

      // Cancel any running animation for this chart
      if (animState[idx] && animState[idx].rafId) {{
        cancelAnimationFrame(animState[idx].rafId);
      }}
      animState[idx] = {{ rafId: null }};

      // Hide overlay + replay button, reset all four traces to empty
      document.getElementById('overlay-' + idx).classList.add('hidden');
      document.getElementById('replay-' + idx).style.display = 'none';
      Plotly.restyle('c' + idx, {{ x: [[], []], y: [[], []] }}, [0, 1]);
      Plotly.restyle('c' + idx, {{ x: [[], []], y: [[], []], text: [[], []] }}, [2, 3]);

      const N     = mXVals.length;
      const state = animState[idx];
      const start = performance.now();

      function frame(now) {{
        const t = Math.min((now - start) / ANIM_DURATION, 1);
        const n = Math.max(1, Math.ceil(t * N));   // linear — constant speed

        // Update line traces
        Plotly.restyle('c' + idx, {{
          x: [mXVals.slice(0, n), mXVals.slice(0, n)],
          y: [winY.slice(0, n),   loseY.slice(0, n)],
        }}, [0, 1]);

        // Update TD marker traces: show only markers whose minute index < n
        const visWin  = winTDs.filter(td => td.xi < n);
        const visLose = loseTDs.filter(td => td.xi < n);
        Plotly.restyle('c' + idx, {{
          x:    [visWin.map(td => td.xi),   visLose.map(td => td.xi)],
          y:    [visWin.map(td => td.y),    visLose.map(td => td.y)],
          text: [visWin.map(tdText),         visLose.map(tdText)],
        }}, [2, 3]);

        if (t < 1) {{
          state.rafId = requestAnimationFrame(frame);
        }} else {{
          // Final frame: ensure complete data for all traces
          Plotly.restyle('c' + idx, {{
            x: [mXVals, mXVals],
            y: [winY,   loseY],
          }}, [0, 1]);
          Plotly.restyle('c' + idx, {{
            x:    [winTDs.map(td => td.xi),  loseTDs.map(td => td.xi)],
            y:    [winTDs.map(td => td.y),   loseTDs.map(td => td.y)],
            text: [winTDs.map(tdText),        loseTDs.map(tdText)],
          }}, [2, 3]);
          document.getElementById('replay-' + idx).style.display = 'block';
        }}
      }}

      state.rafId = requestAnimationFrame(frame);
    }}

    // ── main render loop ───────────────────────────────────────────────────
    const grid = document.getElementById('grid');
    DATA.matchups.forEach((m, i) => {{
      grid.appendChild(buildCard(m, i));
      renderChart(m, i);
    }});

    // ── Draft Analysis ─────────────────────────────────────────────────────
    (function() {{
      const da = DATA.draft_analysis;
      if (!da || !da.picks || da.picks.length === 0) return;

      const wrap = document.getElementById('draft-analysis-wrap');
      wrap.style.display = 'block';

      document.getElementById('da-subtitle').textContent =
        ' — through Week ' + da.through_week;

      const POS_COLORS = {{
        QB: '#58a6ff', RB: '#3fb950', WR: '#d2a8ff',
        TE: '#ffa657', K:  '#ff7b72', DEF:'#8b949e',
      }};
      const POSITIONS = ['QB','RB','WR','TE','K','DEF'];
      let currentMode = 'injuries_off';
      let currentPos  = 'ALL';

      // Fantasy team logos: team_id → base64 data-URI (pre-embedded in draft_analysis)
      const teamLogoMap = da.team_logos || {{}};

      // ── Injuries toggle ─────────────────────────────────────────────────
      const offBtn = document.getElementById('da-off-btn');
      const onBtn  = document.getElementById('da-on-btn');
      offBtn.addEventListener('click', function() {{
        if (currentMode === 'injuries_off') return;
        currentMode = 'injuries_off';
        offBtn.classList.add('active');
        onBtn.classList.remove('active');
        renderAll();
      }});
      onBtn.addEventListener('click', function() {{
        if (currentMode === 'injuries_on') return;
        currentMode = 'injuries_on';
        onBtn.classList.add('active');
        offBtn.classList.remove('active');
        renderAll();
      }});

      // ── Helpers ─────────────────────────────────────────────────────────
      function esc(s) {{
        const d = document.createElement('div');
        d.textContent = s;
        return d.innerHTML;
      }}
      function fmtFpoe(v) {{
        if (v == null) return '—';
        return (v >= 0 ? '+' : '') + v.toFixed(2);
      }}
      // Format points: trim trailing zeros (93.46→"93.46", 45.5→"45.5", 45→"45")
      function fmtN(v) {{ return parseFloat(v.toFixed(2)).toString(); }}
      // Display name: drop first name, keep last + suffix ("Kenneth Walker III"→"Walker III")
      function shortName(full) {{
        const parts = (full || '').trim().split(/\s+/);
        return parts.length > 1 ? parts.slice(1).join(' ') : full;
      }}

      // ── Scatter plot ────────────────────────────────────────────────────
      function renderScatter() {{
        const traceMap = {{}};
        POSITIONS.forEach(p => {{
          traceMap[p] = {{
            x: [], y: [], text: [], customdata: [],
            mode: 'markers',
            name: p,
            marker: {{ color: POS_COLORS[p] || '#8b949e', size: 8, opacity: 0.85 }},
            hovertemplate:
              '<b>%{{text}}</b><br>' +
              'Pick %{{x}} · %{{customdata[0]}}<br>' +
              'FPOR: %{{y:.2f}}<extra></extra>',
            showlegend: true,
          }};
        }});

        // Outlier annotation picks (|fpoe| > 1 std dev)
        const std = da.trendline_std && da.trendline_std[currentMode];
        const annotations = [];

        da.picks.forEach(function(pick) {{
          const md  = pick[currentMode];
          if (!md) return;
          const pos = pick.position || 'UNK';
          const tr  = traceMap[pos];
          if (!tr) return;
          tr.x.push(pick.pick);
          tr.y.push(md.fpor);
          tr.text.push(pick.player_name);
          tr.customdata.push([pick.team_name, md.fppg, md.fpoe]);

          // Label outliers
          if (std != null && md.fpoe != null && Math.abs(md.fpoe) > std) {{
            annotations.push({{
              x: pick.pick,
              y: md.fpor,
              text: shortName(pick.player_name),  // "Walker III", "Etienne Jr.", etc.
              showarrow: false,
              font: {{ size: 9, color: md.fpoe > 0 ? '#3fb950' : '#f85149' }},
              xanchor: 'left',
              xshift: 6,
              yanchor: 'middle',
            }});
          }}
        }});

        const traces = POSITIONS
          .filter(p => traceMap[p].x.length > 0)
          .map(p => traceMap[p]);

        // Exponential trendline
        const params = da.trendline && da.trendline[currentMode];
        if (params) {{
          const maxPick = Math.max(...da.picks.map(p => p.pick));
          const txVals  = Array.from({{length: maxPick}}, (_, i) => i + 1);
          const tyVals  = txVals.map(x => params.a * Math.exp(-params.b * x) + params.c);
          traces.push({{
            x: txVals, y: tyVals,
            mode: 'lines',
            name: 'Trend',
            line: {{ color: '#ffa657', width: 2, dash: 'dot' }},
            hoverinfo: 'skip',
            showlegend: true,
          }});
          // ±1 std dev band
          if (std != null) {{
            traces.push({{
              x: [...txVals, ...txVals.slice().reverse()],
              y: [...tyVals.map(v => v + std), ...tyVals.map(v => v - std).reverse()],
              fill: 'toself',
              fillcolor: 'rgba(255,166,87,0.08)',
              line: {{ width: 0 }},
              hoverinfo: 'skip',
              showlegend: false,
              name: '±1 SD',
            }});
          }}
        }}

        const layout = {{
          paper_bgcolor: 'rgba(0,0,0,0)',
          plot_bgcolor:  'rgba(0,0,0,0)',
          margin: {{ t: 10, b: 48, l: 54, r: 16 }},
          font:   {{ color: '#8b949e', family: 'Segoe UI,system-ui,sans-serif', size: 11 }},
          showlegend: true,
          legend: {{ orientation: 'h', x: 0, y: 1.04, font: {{ size: 10 }} }},
          xaxis: {{
            title: {{ text: 'Draft Pick', font: {{ size: 11 }} }},
            gridcolor: '#2d3a4f', linecolor: '#2d3a4f',
          }},
          yaxis: {{
            title: {{ text: 'FPOR', font: {{ size: 11 }} }},
            gridcolor: '#2d3a4f', linecolor: '#2d3a4f',
            zeroline: true, zerolinecolor: '#3a4a60', zerolinewidth: 1,
          }},
          hovermode: 'closest',
          annotations: annotations,
        }};

        Plotly.react(
          document.getElementById('da-scatter'),
          traces, layout,
          {{ responsive: true, displayModeBar: false }}
        );
      }}

      // ── Position rankings table ─────────────────────────────────────────
      function buildPosTabs() {{
        const tabDiv = document.getElementById('da-pos-tabs');
        tabDiv.innerHTML = '';
        // "All" tab first
        const allBtn = document.createElement('button');
        allBtn.className = 'da-pos-tab' + (currentPos === 'ALL' ? ' active' : '');
        allBtn.textContent = 'All';
        allBtn.addEventListener('click', function() {{
          currentPos = 'ALL';
          document.querySelectorAll('.da-pos-tab').forEach(b => b.classList.remove('active'));
          allBtn.classList.add('active');
          renderRankings();
          renderWorstRankings();
        }});
        tabDiv.appendChild(allBtn);
        // Per-position tabs
        POSITIONS.forEach(function(pos) {{
          const hasPicks = da.picks.some(p => p.position === pos);
          if (!hasPicks) return;
          const btn = document.createElement('button');
          btn.className = 'da-pos-tab' + (pos === currentPos ? ' active' : '');
          btn.textContent = pos;
          btn.style.borderColor = POS_COLORS[pos] || '';
          btn.addEventListener('click', function() {{
            currentPos = pos;
            document.querySelectorAll('.da-pos-tab').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            renderRankings();
            renderWorstRankings();
          }});
          tabDiv.appendChild(btn);
        }});
      }}

      function renderRankings() {{
        const container = document.getElementById('da-rankings');
        const filtered = currentPos === 'ALL'
          ? da.picks
          : da.picks.filter(p => p.position === currentPos);

        const pospicks = filtered
          .map(p => ({{ ...p, _fpoe: (p[currentMode] || {{}}).fpoe }}))
          .filter(p => p._fpoe != null)
          .sort((a, b) => b._fpoe - a._fpoe)
          .slice(0, currentPos === 'ALL' ? 15 : 10);

        if (pospicks.length === 0) {{
          container.innerHTML = '<p style="color:var(--muted);font-size:0.85rem">No data yet.</p>';
          return;
        }}

        const showPos = currentPos === 'ALL';
        // table-layout:auto + nowrap on fixed cols → browser sizes each column
        // to its content; Player and Team columns get proportional remainder.
        // Player and Drafted By: width:1% + nowrap → browser pins them to content
        // width, no extra space added. #/Pos/FPOE/Pick have no explicit width, so
        // they share the remaining table width equally.
        const nPad = 'padding:0.35rem 1.1rem;';  // wider padding for narrow cols
        let html = '<table class="da-table" style="table-layout:auto;width:100%"><thead><tr>' +
          '<th style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">#</th>' +
          '<th style="white-space:nowrap">Player</th>' +
          (showPos ? '<th style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">Pos</th>' : '') +
          '<th class="num" style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">FPOE</th>' +
          '<th class="num" style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">Pick</th>' +
          '<th style="white-space:nowrap">Drafted By</th>' +
          '</tr></thead><tbody>';

        pospicks.forEach(function(p, i) {{
          const md   = p[currentMode] || {{}};
          const fpoe = md.fpoe;
          const cls  = fpoe >= 0 ? 'fpoe-pos' : 'fpoe-neg';
          const posColor = POS_COLORS[p.position] || '#8b949e';
          const posTag = showPos
            ? '<td style="white-space:nowrap;text-align:center;' + nPad + '"><span style="background:' + posColor + '22;color:' + posColor +
              ';border:1px solid ' + posColor + '55;border-radius:4px;' +
              'padding:0.1rem 0.4rem;font-size:0.72rem;font-weight:600">' +
              esc(p.position) + '</span></td>'
            : '';

          // Player photo: real headshot or NFL-team initials badge for DEF
          const NFL_COLORS = {{
            ARI:'#97233F',ATL:'#A71930',BAL:'#241773',BUF:'#00338D',CAR:'#0085CA',
            CHI:'#C83803',CIN:'#FB4F14',CLE:'#FF3C00',DAL:'#003594',DEN:'#FB4F14',
            DET:'#0076B6',GB:'#203731',HOU:'#03202F',IND:'#002C5F',JAX:'#006778',
            KC:'#E31837',LAC:'#0080C6',LAR:'#003594',LV:'#A5ACAF',MIA:'#008E97',
            MIN:'#4F2683',NE:'#002244',NO:'#9F8958',NYG:'#0B2265',NYJ:'#125740',
            PHI:'#004C54',PIT:'#FFB612',SEA:'#69BE28',SF:'#AA0000',TB:'#D50A0A',
            TEN:'#4B92DB',WAS:'#5A1414',WSH:'#5A1414',
          }};
          let photo;
          if (p.photo_url) {{
            photo = '<img src="' + p.photo_url + '" loading="lazy"' +
              ' style="width:28px;height:28px;border-radius:50%;object-fit:cover;' +
              'flex-shrink:0;vertical-align:middle;margin-right:0.5rem;background:#2d3a4f">';
          }} else {{
            // DEF or missing — show coloured NFL-team initials circle
            const bgCol = NFL_COLORS[p.nfl_team] || '#2d3a4f';
            const ini   = (p.nfl_team || '??').slice(0, 3);
            photo = '<span style="display:inline-flex;align-items:center;justify-content:center;' +
              'width:28px;height:28px;border-radius:50%;background:' + bgCol + ';' +
              'flex-shrink:0;vertical-align:middle;margin-right:0.5rem;' +
              'font-size:7px;font-weight:700;color:#fff;letter-spacing:-0.5px">' +
              ini + '</span>';
          }}

          // Team logo + name (circular, matching leaderboard style)
          const teamLogo = teamLogoMap[String(p.team_id)]
            ? '<img src="' + teamLogoMap[String(p.team_id)] + '" style="width:22px;height:22px;' +
              'border-radius:50%;object-fit:cover;vertical-align:middle;margin-right:0.4rem;flex-shrink:0">'
            : '';

          // Pick badge
          const pickBadge = '<span style="font-weight:600;color:var(--text)">Rd&thinsp;' +
            p.round + '</span><span style="color:var(--muted)"> · #' + p.pick + '</span>';

          html += '<tr>' +
            '<td style="color:var(--muted);font-size:0.8rem;white-space:nowrap;text-align:center;' + nPad + '">' + (i + 1) + '</td>' +
            '<td style="white-space:nowrap">' +
              photo +
              '<span style="vertical-align:middle">' + esc(p.player_name) + '</span></td>' +
            posTag +
            '<td class="num ' + cls + '" style="white-space:nowrap;text-align:center;' + nPad + '">' + fmtFpoe(fpoe) + '</td>' +
            '<td class="num" style="white-space:nowrap;text-align:center;' + nPad + '">' + pickBadge + '</td>' +
            '<td style="white-space:nowrap">' + teamLogo +
              '<span style="vertical-align:middle;font-size:0.85rem">' +
              esc(p.team_name) + '</span></td>' +
            '</tr>';
        }});

        html += '</tbody></table>';
        container.innerHTML = html;
      }}

      // ── Worst Value Draft Picks ────────────────────────────────────────
      // Same layout as Best Value but sorted ascending (lowest FPOE first),
      // with tighter row limits: 10 for All, 5 per position.
      function renderWorstRankings() {{
        const container = document.getElementById('da-worst-rankings');
        const filtered = currentPos === 'ALL'
          ? da.picks
          : da.picks.filter(p => p.position === currentPos);

        const pospicks = filtered
          .map(p => ({{ ...p, _fpoe: (p[currentMode] || {{}}).fpoe }}))
          .filter(p => p._fpoe != null)
          .sort((a, b) => a._fpoe - b._fpoe)   // ascending — worst first
          .slice(0, currentPos === 'ALL' ? 10 : 5);

        if (pospicks.length === 0) {{
          container.innerHTML = '<p style="color:var(--muted);font-size:0.85rem">No data yet.</p>';
          return;
        }}

        const showPos = currentPos === 'ALL';
        const nPad = 'padding:0.35rem 1.1rem;';
        let html = '<table class="da-table" style="table-layout:auto;width:100%"><thead><tr>' +
          '<th style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">#</th>' +
          '<th style="white-space:nowrap">Player</th>' +
          (showPos ? '<th style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">Pos</th>' : '') +
          '<th class="num" style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">FPOE</th>' +
          '<th class="num" style="white-space:nowrap;text-align:center;width:1%;' + nPad + '">Pick</th>' +
          '<th style="white-space:nowrap">Drafted By</th>' +
          '</tr></thead><tbody>';

        pospicks.forEach(function(p, i) {{
          const md   = p[currentMode] || {{}};
          const fpoe = md.fpoe;
          const cls  = fpoe >= 0 ? 'fpoe-pos' : 'fpoe-neg';
          const posColor = POS_COLORS[p.position] || '#8b949e';
          const posTag = showPos
            ? '<td style="white-space:nowrap;text-align:center;' + nPad + '"><span style="background:' + posColor + '22;color:' + posColor +
              ';border:1px solid ' + posColor + '55;border-radius:4px;' +
              'padding:0.1rem 0.4rem;font-size:0.72rem;font-weight:600">' +
              esc(p.position) + '</span></td>'
            : '';

          const NFL_COLORS = {{
            ARI:'#97233F',ATL:'#A71930',BAL:'#241773',BUF:'#00338D',CAR:'#0085CA',
            CHI:'#C83803',CIN:'#FB4F14',CLE:'#FF3C00',DAL:'#003594',DEN:'#FB4F14',
            DET:'#0076B6',GB:'#203731',HOU:'#03202F',IND:'#002C5F',JAX:'#006778',
            KC:'#E31837',LAC:'#0080C6',LAR:'#003594',LV:'#A5ACAF',MIA:'#008E97',
            MIN:'#4F2683',NE:'#002244',NO:'#9F8958',NYG:'#0B2265',NYJ:'#125740',
            PHI:'#004C54',PIT:'#FFB612',SEA:'#69BE28',SF:'#AA0000',TB:'#D50A0A',
            TEN:'#4B92DB',WAS:'#5A1414',WSH:'#5A1414',
          }};
          let photo;
          if (p.photo_url) {{
            photo = '<img src="' + p.photo_url + '" loading="lazy"' +
              ' style="width:28px;height:28px;border-radius:50%;object-fit:cover;' +
              'flex-shrink:0;vertical-align:middle;margin-right:0.5rem;background:#2d3a4f">';
          }} else {{
            const bgCol = NFL_COLORS[p.nfl_team] || '#2d3a4f';
            const ini   = (p.nfl_team || '??').slice(0, 3);
            photo = '<span style="display:inline-flex;align-items:center;justify-content:center;' +
              'width:28px;height:28px;border-radius:50%;background:' + bgCol + ';' +
              'flex-shrink:0;vertical-align:middle;margin-right:0.5rem;' +
              'font-size:7px;font-weight:700;color:#fff;letter-spacing:-0.5px">' +
              ini + '</span>';
          }}

          const teamLogo = teamLogoMap[String(p.team_id)]
            ? '<img src="' + teamLogoMap[String(p.team_id)] + '" style="width:22px;height:22px;' +
              'border-radius:50%;object-fit:cover;vertical-align:middle;margin-right:0.4rem;flex-shrink:0">'
            : '';

          const pickBadge = '<span style="font-weight:600;color:var(--text)">Rd&thinsp;' +
            p.round + '</span><span style="color:var(--muted)"> · #' + p.pick + '</span>';

          html += '<tr>' +
            '<td style="color:var(--muted);font-size:0.8rem;white-space:nowrap;text-align:center;' + nPad + '">' + (i + 1) + '</td>' +
            '<td style="white-space:nowrap">' +
              photo +
              '<span style="vertical-align:middle">' + esc(p.player_name) + '</span></td>' +
            posTag +
            '<td class="num ' + cls + '" style="white-space:nowrap;text-align:center;' + nPad + '">' + fmtFpoe(fpoe) + '</td>' +
            '<td class="num" style="white-space:nowrap;text-align:center;' + nPad + '">' + pickBadge + '</td>' +
            '<td style="white-space:nowrap">' + teamLogo +
              '<span style="vertical-align:middle;font-size:0.85rem">' +
              esc(p.team_name) + '</span></td>' +
            '</tr>';
        }});

        html += '</tbody></table>';
        container.innerHTML = html;
      }}

      // ── Team draft grades ───────────────────────────────────────────────
      function renderTeamGrades() {{
        const teamTotals = {{}};
        da.picks.forEach(function(p) {{
          const md   = p[currentMode] || {{}};
          const fpoe = md.fpoe;
          if (fpoe == null) return;
          const tid = p.team_id;
          if (!teamTotals[tid]) {{
            teamTotals[tid] = {{
              name: p.team_name,
              total: 0,
              picks: [],
            }};
          }}
          teamTotals[tid].total += fpoe;
          teamTotals[tid].picks.push({{
            player: p.player_name,
            pos:    p.position,
            pick:   p.pick,
            fpoe:   fpoe,
          }});
        }});

        const sorted = Object.values(teamTotals).sort((a, b) => b.total - a.total);
        const container = document.getElementById('da-team-grades');
        let html = '';

        sorted.forEach(function(team, i) {{
          const totalCls = team.total >= 0 ? 'fpoe-pos' : 'fpoe-neg';
          // Build compact pick list: top 5 by abs(fpoe) with sign
          const topPicks = team.picks
            .slice().sort((a, b) => Math.abs(b.fpoe) - Math.abs(a.fpoe))
            .slice(0, 5)
            .map(pk => {{
              const cls = pk.fpoe >= 0 ? 'color:#3fb950' : 'color:#f85149';
              return '<span style="' + cls + '">' + esc(shortName(pk.player)) +
                     ' (' + fmtFpoe(pk.fpoe) + ')</span>';
            }})
            .join('  ');

          html += '<div class="da-grade-row">' +
            '<div class="da-grade-rank">' + (i + 1) + '</div>' +
            '<div class="da-grade-name">' + esc(team.name) + '</div>' +
            '<div class="da-grade-total ' + totalCls + '">' + fmtFpoe(team.total) + '</div>' +
            '<div class="da-grade-picks">' + topPicks + '</div>' +
            '</div>';
        }});

        container.innerHTML = html;
      }}

      // ── Render all ──────────────────────────────────────────────────────
      function renderAll() {{
        renderScatter();
        buildPosTabs();
        renderRankings();
        renderWorstRankings();
        renderTeamGrades();
      }}

      renderAll();
    }})();

    // ── Twitter widget script (loaded only when needed) ────────────────────
    if (DATA.needs_twitter) {{
      const s = document.createElement('script');
      s.async = true;
      s.src = 'https://platform.twitter.com/widgets.js';
      document.body.appendChild(s);
    }}
  </script>
<!-- __SEEDING_SECTION__ -->
</body>
</html>
"""


_PLOTLY_CDN = "https://cdn.plot.ly/plotly-2.35.0.min.js"
_PLOTLY_CACHE = Path(__file__).parent / "vendor" / "plotly-2.35.0.min.js"


def _plotly_script_tag(inline: bool = False) -> str:
    """Return the Plotly.js <script> element.

    Default (inline=False): a lightweight CDN <script src="..."> tag (~1 KB).
    The file is 140 KB and opens instantly on any device with internet — the
    right choice for sharing via text or email.

    With inline=True (--offline flag): Plotly.js is embedded directly in the
    HTML (~4.5 MB).  Use this only when recipients genuinely have no internet.
    Note that large inline scripts can crash mobile browsers.
    """
    if not inline:
        return f'<script src="{_PLOTLY_CDN}" charset="utf-8"></script>'

    # ── Offline / inlined mode ────────────────────────────────────────────────
    if not _PLOTLY_CACHE.exists():
        _PLOTLY_CACHE.parent.mkdir(parents=True, exist_ok=True)
        print(f"Downloading Plotly.js → {_PLOTLY_CACHE} …", end=" ", flush=True)
        try:
            # macOS Python ships without system CA certs; try verified SSL
            # first then fall back to unverified — the CDN URL is known-safe.
            downloaded = False
            for verify in (True, False):
                try:
                    if verify:
                        ctx = ssl.create_default_context()
                    else:
                        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                    with urllib.request.urlopen(_PLOTLY_CDN, context=ctx) as r:
                        _PLOTLY_CACHE.write_bytes(r.read())
                    downloaded = True
                    break
                except Exception:
                    if not verify:
                        raise
            if downloaded:
                print(f"done ({_PLOTLY_CACHE.stat().st_size // 1024} KB)")
        except Exception as exc:
            print(f"FAILED ({exc})\n  Falling back to CDN tag.")
            if _PLOTLY_CACHE.exists():
                _PLOTLY_CACHE.unlink()
            return f'<script src="{_PLOTLY_CDN}" charset="utf-8"></script>'

    js = _PLOTLY_CACHE.read_text(encoding="utf-8")
    return f"<script>{js}</script>"


def render_html(payload: dict, commentary: dict | None = None,
                inline_plotly: bool = False) -> str:
    # Merge commentary into payload so it travels inside DATA JSON,
    # which avoids any .format() escaping issues with curly braces.
    intro_html = ""
    commentary_list: list[str] = [""] * len(payload["matchups"])

    if commentary:
        intro_html = commentary.get("intro_html", "") or ""
        matchup_map = commentary.get("matchup_map", {})
        commentary_list = [
            match_commentary(m, matchup_map) for m in payload["matchups"]
        ]

    payload["intro_html"] = intro_html
    payload["commentary"] = commentary_list

    # ── Load Markdown commentary (.md file — new unified format) ─────────────
    # File: Data/{season}/commentary/week_{N:02d}.md
    # Supports: prose text, # headings, **bold**, *italic*, ![alt](src) images,
    # and bare tweet/X URLs on their own line → embedded tweet widgets.
    season = payload.get("season") or ""
    md_path = (Path(f"Data/{season}/commentary/week_{payload['week']:02d}.md")
               if season else None)
    md_commentary_html = ""
    md_needs_twitter   = False
    if md_path and md_path.exists():
        md_text = md_path.read_text(encoding="utf-8").strip()
        if md_text:
            md_commentary_html, md_needs_twitter = render_md_as_html(md_text)
            # Embed any local image paths as base64 data URIs
            md_commentary_html = embed_local_images(md_commentary_html, md_path.parent)
    payload["md_commentary_html"] = md_commentary_html

    # ── Load draft analysis JSON ──────────────────────────────────────────────
    draft_analysis_path = (
        Path(f"Data/{season}/draft_analysis.json") if season else None
    )
    if draft_analysis_path and draft_analysis_path.exists():
        try:
            payload["draft_analysis"] = json.loads(
                draft_analysis_path.read_text(encoding="utf-8")
            )
        except Exception:
            payload["draft_analysis"] = None
    else:
        payload["draft_analysis"] = None

    # ── Load week commentary markdown (legacy separate-box style) ─────────────
    commentary_md_path = Path(f"Data/{season}/commentary/week_{payload['week']:02d}_boxed.md") if season else None
    week_commentary_html = ""
    if commentary_md_path and commentary_md_path.exists():
        box_text = commentary_md_path.read_text(encoding="utf-8").strip()
        if box_text:
            week_commentary_html, _ = render_md_as_html(box_text)
            week_commentary_html = embed_local_images(week_commentary_html, commentary_md_path.parent)
    payload["week_commentary_html"] = week_commentary_html

    # ── Load tweet URLs (legacy tweets JSON — still supported) ───────────────
    tweets_path = (Path(f"Data/{season}/tweets/week_{payload['week']:02d}.json")
                   if season else None)
    tweet_urls: list = []
    if tweets_path and tweets_path.exists():
        try:
            tweet_urls = json.load(tweets_path.open())
        except Exception:
            pass
    payload["tweet_urls"] = tweet_urls

    all_text = intro_html + "".join(commentary_list) + md_commentary_html + week_commentary_html
    payload["needs_twitter"] = (
        md_needs_twitter
        or "twitter-tweet" in all_text
        or bool(tweet_urls)
    )

    # Sort matchups highest winning score → lowest for display order.
    payload["matchups"].sort(
        key=lambda m: max(m.get("final1", 0) or 0, m.get("final2", 0) or 0),
        reverse=True,
    )

    # Embed team logo URLs as base64 data URIs so they display from any context
    # (local file, email attachment, mobile) without CORS issues.
    _logo_cache: dict = {}
    def _embed_logo(url: str) -> str:
        if not url:
            return ""
        if url not in _logo_cache:
            print(f"  Fetching logo …", file=sys.stderr)
            _logo_cache[url] = fetch_logo_as_data_uri(url)
        return _logo_cache[url]

    for m in payload["matchups"]:
        m["logo1"] = _embed_logo(m.get("logo1", ""))
        m["logo2"] = _embed_logo(m.get("logo2", ""))
    for row in payload.get("standings", []):
        row["logo"] = _embed_logo(row.get("logo", ""))

    # ── Build team_id → logo map for draft analysis from already-embedded
    #    standings logos (no extra network calls, guaranteed available) ─────────
    if payload.get("draft_analysis"):
        payload["draft_analysis"]["team_logos"] = {
            row["team_id"]: row.get("logo", "")
            for row in payload.get("standings", [])
            if row.get("team_id") and row.get("logo")
        }

    data_json = json.dumps(payload, separators=(",", ":"))
    html = _HTML.format(
        week=payload["week"],
        date_range=payload["date_range"],
        data_json=data_json,
    )
    # Inject Plotly.js after .format() so its many { } chars don't interfere.
    html = html.replace("__PLOTLY_SCRIPT__", _plotly_script_tag(inline_plotly), 1)
    # Inject seeding scenarios section (Week 13 only, computed after .format())
    html = html.replace("<!-- __SEEDING_SECTION__ -->",
                        _build_seeding_html(payload.get("week", 0)), 1)
    return html


# ─────────────────────────────────────────────────────────────────────────────
# Week 14 Seeding Scenarios — generated section (appears on Week 13 page only)
# ─────────────────────────────────────────────────────────────────────────────

def _build_seeding_html(week: int) -> str:
    """Return the full HTML block for the Week 14 seeding scenarios section.
    Returns empty string for any week other than 13."""
    if week != 13:
        return ""

    import itertools as _it

    # ── Static data ───────────────────────────────────────────────────────────
    _BASE = {
        "The Mania":                   {"wins": 8, "losses": 5, "pf": 1742.58},
        "NoRtHwEsTeRn WaLk SiGn":     {"wins": 8, "losses": 5, "pf": 1633.58},
        "Release the Rothstein Files": {"wins": 8, "losses": 5, "pf": 1521.06},
        "Gettin Blitzed":              {"wins": 7, "losses": 6, "pf": 1544.54},
        "Carrie's Quads":              {"wins": 7, "losses": 6, "pf": 1518.22},
        "Fourth Down Syndrome":        {"wins": 7, "losses": 6, "pf": 1498.42},
        "Island of Misfit Boys":       {"wins": 7, "losses": 6, "pf": 1409.70},
        "Sandbaggers":                 {"wins": 6, "losses": 7, "pf": 1563.08},
        "Tyrunt The Ball":             {"wins": 6, "losses": 7, "pf": 1455.66},
        "Bla$tin A$$":                 {"wins": 6, "losses": 7, "pf": 1437.42},
        "Mean Bean Disappointments":   {"wins": 4, "losses": 9, "pf": 1458.10},
        "Jake the Dog":                {"wins": 4, "losses": 9, "pf": 1296.56},
    }
    _ORDER = [
        "The Mania", "NoRtHwEsTeRn WaLk SiGn", "Release the Rothstein Files",
        "Gettin Blitzed", "Carrie's Quads", "Fourth Down Syndrome",
        "Island of Misfit Boys", "Sandbaggers", "Tyrunt The Ball",
        "Bla$tin A$$", "Mean Bean Disappointments", "Jake the Dog",
    ]
    # (team_a, team_b) — outcome 0=A wins, 1=B wins
    _MATCHUPS = [
        ("The Mania",                   "NoRtHwEsTeRn WaLk SiGn"),
        ("Release the Rothstein Files", "Fourth Down Syndrome"),
        ("Gettin Blitzed",              "Tyrunt The Ball"),
        ("Carrie's Quads",              "Sandbaggers"),
        ("Island of Misfit Boys",       "Jake the Dog"),
        ("Bla$tin A$$",                 "Mean Bean Disappointments"),
    ]
    _PF = 100          # tiebreaker gap threshold
    _TOP = 6           # playoff seeds

    # ── Computation helpers ───────────────────────────────────────────────────
    def _apply(oc):
        """oc: {(a,b): 0_or_1}. Returns sorted list of (name,wins,losses,pf)."""
        rec = {n: dict(d) for n, d in _BASE.items()}
        for (a, b), v in oc.items():
            w, l = (a, b) if v == 0 else (b, a)
            rec[w]["wins"] += 1; rec[l]["losses"] += 1
        return sorted(rec.items(), key=lambda x: (-x[1]["wins"], -x[1]["pf"]))

    def _h2h_winner(a, b, oc):
        m = next((m for m in _MATCHUPS if set(m) == {a, b}), None)
        if m is None:
            return None
        v = oc.get(m, oc.get((m[1], m[0])))
        if v is None:
            return None
        return m[0] if v == 0 else m[1]

    def _seed_range(name, standings, oc):
        """Return (min_seed, max_seed) with PF uncertainty and h2h correction."""
        t_wins = next(d["wins"] for n, d in standings if n == name)
        my_pf  = _BASE[name]["pf"]
        grp    = [(n, d) for n, d in standings if d["wins"] == t_wins]
        if len(grp) == 1:
            seed = next(i + 1 for i, (n, _) in enumerate(standings) if n == name)
            return seed, seed
        locked_above = locked_below = 0
        for n, d in grp:
            if n == name:
                continue
            o_pf = _BASE[n]["pf"]
            winner = _h2h_winner(name, n, oc)
            if winner is not None:
                # They played each other and ended at the same record
                if winner == name:
                    if my_pf >= o_pf:
                        locked_below += 1
                    elif o_pf - my_pf >= _PF:
                        locked_above += 1
                else:
                    if o_pf >= my_pf:
                        locked_above += 1
                    elif my_pf - o_pf >= _PF:
                        locked_below += 1
            else:
                diff = o_pf - my_pf
                if diff >= _PF:
                    locked_above += 1
                elif diff <= -_PF:
                    locked_below += 1
        better = sum(1 for _, d in standings if d["wins"] > t_wins)
        return better + 1 + locked_above, better + len(grp) - locked_below

    def _enum_scenarios(name, wins_game):
        """Enumerate all 2^5 combos of other games.  Return dict (smin,smax)->[(mask,oc)]."""
        my_m   = next(m for m in _MATCHUPS if name in m)
        others = [m for m in _MATCHUPS if name not in m]
        n      = len(others)
        groups = {}
        # oc value: 0 = team-A wins, 1 = team-B wins
        # If name is team-A: wins_game → 0, loss → 1
        # If name is team-B: wins_game → 1, loss → 0
        my_result_win  = 0 if my_m[0] == name else 1
        my_result_loss = 1 if my_m[0] == name else 0
        for mask in range(1 << n):
            oc = {my_m: my_result_win if wins_game else my_result_loss}
            for i, m in enumerate(others):
                oc[m] = (mask >> i) & 1
            st = _apply(oc)
            key = _seed_range(name, st, oc)
            groups.setdefault(key, []).append((mask, oc, others))
        return groups

    def _fmt_seed(s):
        return ["1st","2nd","3rd","4th","5th","6th","7th","8th","9th","10th","11th","12th"][s-1]

    def _conditions(name, groups_entry):
        """Given list of (mask, oc, others), return compact condition HTML."""
        combos, others = [(m, o) for m, o, _ in groups_entry], groups_entry[0][2]
        n = len(others)
        total = 1 << n

        # Guaranteed?
        if len(combos) == total:
            return "<em>No other conditions — guaranteed.</em>"

        # Find required variables (fixed value across all combos in this group)
        required = {}
        for i, m in enumerate(others):
            vals = [(mask >> i) & 1 for mask, _ in combos]
            if all(v == vals[0] for v in vals):
                required[m] = vals[0]

        # For teams projected to go 6-8 or worse, the Bla$tin/MBD game is relevant
        # (it affects 7-7 count above them).  For 7-7+ teams it truly has no impact.
        _no_impact_teams = {"Bla$tin A$$", "Mean Bean Disappointments"}
        _my_m_local = next(m for m in _MATCHUPS if name in m)
        _sample_oc   = groups_entry[0][1]
        _wins_game   = _sample_oc[_my_m_local] == (0 if _my_m_local[0] == name else 1)
        _proj_wins   = _BASE[name]["wins"] + (1 if _wins_game else 0)
        # Only suppress Blastin/MBD noise for teams going 7-7 or better
        _no_impact = _no_impact_teams if _proj_wins >= 7 else set()

        required = {m: v for m, v in required.items()
                    if not all(t in _no_impact for t in m)}

        # Build condition lines joined with AND
        req_lines = []
        for m, v in required.items():
            winner = m[0] if v == 0 else m[1]
            req_lines.append(f"<strong>{winner}</strong> wins their game")

        free = [m for m in others if m not in required
                and not all(t in _no_impact for t in m)]

        lines = list(req_lines)

        # For free variables with no required conditions:
        # check for "any one of" patterns.
        # Key: only flag a variable as "any_match" if it is RELEVANT,
        # i.e. NOT both values of the variable satisfy "covers all other-free combos"
        # (if both sides cover it, the variable is irrelevant to this seed range).
        if free and not required:
            any_match = []
            for i, m in enumerate(others):
                if m not in free:
                    continue
                other_free_idxs = [j for j, m2 in enumerate(others)
                                   if m2 in free and m2 != m]
                expected = 1 << len(other_free_idxs)
                sub0 = [(mask, oc) for mask, oc in combos
                        if ((mask >> i) & 1) == 0]
                sub1 = [(mask, oc) for mask, oc in combos
                        if ((mask >> i) & 1) == 1]
                covers_0 = len(sub0) == expected
                covers_1 = len(sub1) == expected
                if covers_0 and covers_1:
                    # Variable is irrelevant (both values cover all remaining free combos)
                    continue
                if covers_0:
                    any_match.append(f"<strong>{m[0]}</strong> wins")
                elif covers_1:
                    any_match.append(f"<strong>{m[1]}</strong> wins")
            if any_match:
                if len(any_match) == 1:
                    lines.append(any_match[0])
                else:
                    lines.append("Any one of: " + "; ".join(any_match))

        if not lines:
            # Try OR-split: find a variable i that divides the group into two
            # sub-groups each with at least one required condition BEYOND i itself.
            def _sub_req_excl(sub_combos, all_others, excl_i):
                """Required vars in sub_combos, skipping the split-variable bit excl_i."""
                req = {}
                for j, m2 in enumerate(all_others):
                    if j == excl_i:
                        continue
                    if all(t in _no_impact for t in m2):
                        continue
                    vals = [(mask >> j) & 1 for mask, _ in sub_combos]
                    if vals and len(set(vals)) == 1:
                        req[m2] = vals[0]
                return req

            split_done = False
            # Sort: (informativeness DESC, index ASC)
            # Include ALL variables in informativeness ranking (no _no_impact filter)
            # so that games like Blastin/MBD correctly rank highest for lower teams.
            # The _no_impact filter only applies to what gets DISPLAYED in conditions.
            n_total = 1 << n
            ranked_free = []
            for i, m in enumerate(others):
                n_v0 = sum(1 for mask, _ in combos if ((mask >> i) & 1) == 0)
                p0 = n_v0 / (n_total / 2)
                p1 = (len(combos) - n_v0) / (n_total / 2)
                ranked_free.append((abs(p0 - p1), -i, i, m))  # -i so lower index sorts first
            ranked_free.sort(reverse=True)

            for _, _neg_i, i, m in ranked_free:
                sub0 = [(mask, oc) for mask, oc in combos if ((mask >> i) & 1) == 0]
                sub1 = [(mask, oc) for mask, oc in combos if ((mask >> i) & 1) == 1]
                if not sub0 or not sub1:
                    continue
                req0 = _sub_req_excl(sub0, others, i)
                req1 = _sub_req_excl(sub1, others, i)
                # Both sub-groups need additional conditions (beyond just the split var)
                if req0 and req1:
                    sw0 = m[0]  # team A wins when bit=0
                    sw1 = m[1]  # team B wins when bit=1
                    def _fmt_path(sw, rd):
                        parts = [f"<strong>{sw}</strong> wins"]
                        for m2, v in rd.items():
                            parts.append(f"<strong>{m2[0] if v==0 else m2[1]}</strong> wins")
                        return " AND ".join(parts)
                    c0 = _fmt_path(sw0, req0)
                    c1 = _fmt_path(sw1, req1)
                    lines.append(
                        f'<span class="ss-cl">{c0}</span>'
                        f'<span class="ss-or"> ·or· </span>'
                        f'<span class="ss-cl">{c1}</span>'
                    )
                    split_done = True
                    break

            if not split_done:
                # Last resort: list 2 most informative games (skip pure _no_impact ones
                # unless they are actually the only relevant games)
                top2 = []
                for _, _, _, m_cand in ranked_free:
                    if not all(t in _no_impact for t in m_cand):
                        top2.append(m_cand)
                    if len(top2) == 2:
                        break
                if not top2:
                    top2 = [m for _, _, _, m in ranked_free[:2]]
                gnames = " & ".join(
                    f"{m[0].split()[0]} vs {m[1].split()[0]}" for m in top2
                ) if top2 else "other results"
                lines.append(f"<em>Varies by {gnames} outcomes</em>")

        # Join with AND separator rendered at start of each subsequent line
        if not lines:
            return "<em>Multiple conditions apply.</em>"
        parts = [f'<span class="ss-cl">{lines[0]}</span>']
        for l in lines[1:]:
            parts.append(
                f'<span class="ss-and"> AND </span>'
                f'<span class="ss-cl">{l}</span>'
            )
        return "<br>".join(parts)

    def _pf_note(name, wins_game):
        """Return a short HTML note about which same-record PF battles are live."""
        my_m   = next(m for m in _MATCHUPS if name in m)
        opp    = my_m[1] if my_m[0] == name else my_m[0]
        new_w  = _BASE[name]["wins"] + (1 if wins_game else 0)
        my_pf  = _BASE[name]["pf"]

        # Collect all teams that COULD be at the same record
        same_rec_candidates = []
        for n2, d2 in _BASE.items():
            if n2 == name:
                continue
            m2 = next((m for m in _MATCHUPS if n2 in m), None)
            if m2 is None:
                continue
            # Check if n2 can end with new_w wins
            w2 = d2["wins"]
            can_reach = (w2 + 1 == new_w) or (w2 == new_w)
            if can_reach:
                gap = abs(d2["pf"] - my_pf)
                direction = "leads" if d2["pf"] > my_pf else "trails"
                same_rec_candidates.append((n2, d2["pf"], gap, direction))

        # Filter to those with gap < _PF (live tiebreakers)
        live = [(n2, pf2, gap, direction)
                for n2, pf2, gap, direction in same_rec_candidates
                if gap < _PF]

        if not live:
            return ""

        parts = []
        for n2, pf2, gap, direction in sorted(live, key=lambda x: x[2]):
            sym = "▲" if direction == "leads" else "▼"
            parts.append(
                f'<span class="ss-pf-item">'
                f'<span class="ss-pf-name">{n2}</span> '
                f'<span class="ss-pf-gap">{sym} {gap:.2f} PF</span>'
                f'</span>'
            )
        return (
            '<div class="ss-pf-row">'
            '<span class="ss-pf-label">PF tiebreakers in play:</span> '
            + " ".join(parts) + "</div>"
        )

    # ── Render one team card ──────────────────────────────────────────────────
    def _render_team(name, rank):
        d       = _BASE[name]
        my_m    = next(m for m in _MATCHUPS if name in m)
        opp     = my_m[1] if my_m[0] == name else my_m[0]
        opp_rec = f"{_BASE[opp]['wins']}-{_BASE[opp]['losses']}"

        def _panel(wins_game):
            new_w = d["wins"] + (1 if wins_game else 0)
            new_l = d["losses"] + (0 if wins_game else 1)
            rec_s = f"{new_w}-{new_l}"
            head_cls = "ss-head-win" if wins_game else "ss-head-loss"
            head_lbl = f"WIN &rarr; {rec_s}" if wins_game else f"LOSS &rarr; {rec_s}"

            groups  = _enum_scenarios(name, wins_game)
            sorted_groups = sorted(groups.items())

            # If too many distinct seed groups (complex scenario), collapse to range summary
            _COMPLEX_THRESHOLD = 6
            if len(sorted_groups) > _COMPLEX_THRESHOLD:
                g_min = sorted_groups[0][0][0]
                g_max = sorted_groups[-1][0][1]
                # Find conditions for best and worst case
                best_entries = sorted_groups[0][1]
                worst_entries = sorted_groups[-1][1]
                best_cond = _conditions(name, best_entries)
                worst_cond = _conditions(name, worst_entries)
                # Classification for overall range badge
                in_p  = g_max <= _TOP
                cross = g_min <= _TOP < g_max
                elim  = g_min > _TOP
                badge_cls = ("ss-b-in" if in_p else
                             "ss-b-cross" if cross else "ss-b-out")
                lbl = (f"{_fmt_seed(g_min)}–{_fmt_seed(g_max)}" if g_min != g_max
                       else _fmt_seed(g_min))
                rows_html = [
                    f'<div class="ss-row">'
                    f'<span class="ss-badge {badge_cls}">{lbl} range</span>'
                    f'<div class="ss-desc ss-range-summary">'
                    f'<span class="ss-cl ss-range-line">'
                    f'<strong>Best:</strong> {_fmt_seed(g_min)} if '
                    + re.sub(r'<[^>]+>', '', best_cond).strip().replace("No other conditions — guaranteed.", "all results favorable")
                    + f'</span>'
                    f'<span class="ss-cl ss-range-line">'
                    f'<strong>Worst:</strong> {_fmt_seed(g_max)} if '
                    + re.sub(r'<[^>]+>', '', worst_cond).strip().replace("No other conditions — guaranteed.", "all results unfavorable")
                    + f'</span>'
                    f'</div></div>'
                ]
            else:
                rows_html = []
                for (smin, smax), entries in sorted_groups:
                    in_p  = smax <= _TOP
                    cross = smin <= _TOP < smax
                    elim  = smin > _TOP
                    badge_cls = ("ss-b-in" if in_p else
                                 "ss-b-cross" if cross else "ss-b-out")
                    lbl = _fmt_seed(smin) if smin == smax else f"{_fmt_seed(smin)}–{_fmt_seed(smax)}"
                    cond = _conditions(name, entries)
                    rows_html.append(
                        f'<div class="ss-row">'
                        f'<span class="ss-badge {badge_cls}">{lbl}</span>'
                        f'<div class="ss-desc">{cond}</div>'
                        f'</div>'
                    )

            pf_html = _pf_note(name, wins_game)
            return (
                f'<div class="ss-panel">'
                f'<div class="ss-panel-head {head_cls}">{head_lbl}</div>'
                + "".join(rows_html)
                + pf_html
                + "</div>"
            )

        pf_str = f"{d['pf']:,.2f}"
        return (
            f'<div class="ss-card" id="ss-{name.lower().replace(" ","-").replace("\'","")}"> '
            f'<div class="ss-card-head">'
            f'<span class="ss-rank">#{rank}</span>'
            f'<span class="ss-name">{name}</span>'
            f'<span class="ss-meta">{d["wins"]}-{d["losses"]} &middot; {pf_str} PF</span>'
            f'<span class="ss-opp">Week 14 vs {opp} ({opp_rec})</span>'
            f'</div>'
            f'<div class="ss-panels">'
            + _panel(True) + _panel(False) +
            f'</div></div>'
        )

    # ── CSS ───────────────────────────────────────────────────────────────────
    css = """
<style>
.ss-wrap{max-width:1100px;margin:3.5rem auto 0;padding-top:2rem;
         border-top:1px solid var(--border)}
.ss-wrap h2{font-size:1.5rem;font-weight:800;margin-bottom:.4rem}
.ss-wrap .ss-subtitle{color:var(--muted);font-size:.875rem;margin-bottom:1.75rem;
                       line-height:1.6}
.ss-card{background:var(--surface);border:1px solid var(--border);
         border-radius:10px;overflow:hidden;margin-bottom:1.25rem}
.ss-card-head{display:flex;align-items:center;gap:1rem;flex-wrap:wrap;
              padding:.7rem 1rem;background:rgba(255,255,255,.03);
              border-bottom:1px solid var(--border);font-size:.8rem}
.ss-rank{font-weight:800;color:var(--muted);min-width:1.4rem}
.ss-name{font-weight:700;font-size:.95rem;color:var(--text);flex:1 1 auto}
.ss-meta{color:var(--muted)}
.ss-opp{color:var(--accent);margin-left:auto}
.ss-panels{display:grid;grid-template-columns:1fr 1fr}
.ss-panel{padding:.75rem 1rem}
.ss-panel:first-child{border-right:1px solid var(--border)}
.ss-panel-head{font-weight:700;font-size:.82rem;padding:.3rem .6rem;
               border-radius:5px;margin-bottom:.6rem;display:inline-block}
.ss-head-win{background:rgba(63,185,80,.13);color:#3fb950}
.ss-head-loss{background:rgba(248,81,73,.12);color:#f85149}
.ss-row{display:flex;align-items:flex-start;gap:.6rem;
        padding:.35rem 0;border-top:1px solid rgba(255,255,255,.045)}
.ss-row:first-of-type{border-top:none}
.ss-badge{flex-shrink:0;font-weight:700;font-size:.72rem;padding:2px 7px;
          border-radius:4px;margin-top:1px;white-space:nowrap}
.ss-b-in  {background:rgba(63,185,80,.14);color:#3fb950;
           border:1px solid rgba(63,185,80,.3)}
.ss-b-out {background:rgba(248,81,73,.1);color:#f85149;
           border:1px solid rgba(248,81,73,.2)}
.ss-b-cross{background:rgba(255,167,56,.12);color:#ffa738;
            border:1px solid rgba(255,167,56,.3)}
.ss-desc{font-size:.78rem;line-height:1.55;color:var(--text)}
.ss-cl{display:block}
.ss-pf-row{margin-top:.5rem;font-size:.72rem;color:var(--muted);
           display:flex;flex-wrap:wrap;gap:.35rem;align-items:center}
.ss-pf-label{font-weight:600}
.ss-pf-item{background:rgba(255,255,255,.05);border-radius:3px;
            padding:1px 5px;white-space:nowrap}
.ss-pf-name{color:var(--text)}
.ss-pf-gap{color:#ffa738;font-weight:600}
.ss-and{color:var(--muted);font-size:.7rem;font-style:italic}
.ss-or{color:var(--muted);font-size:.7rem;font-style:italic;padding:0 .2rem}
.ss-range-line{margin-bottom:.15rem}
.ss-range-summary .ss-range-line strong{color:var(--accent)}
</style>"""

    # ── Assemble ──────────────────────────────────────────────────────────────
    cards = "".join(_render_team(n, i + 1) for i, n in enumerate(_ORDER))
    return (
        css
        + '<div class="ss-wrap">'
        + '<h2>Week 14 Playoff Seeding Scenarios</h2>'
        + '<p class="ss-subtitle">'
        + "Each team\u2019s possible playoff seeds heading into the final regular-season week. "
        + "Seed ranges account for all combinations of other game outcomes "
        + "and PF tiebreaker uncertainty (gaps under 100 PF are considered reversible). "
        + "Orange badges span the playoff cutoff line (seed 6/7). "
        + "Nobody is locked in to a win regardless of record or points."
        + "</p>"
        + cards
        + "</div>"
    )


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def load_timeline_json(path: Path) -> dict:
    """Load a pre-built timeline JSON produced by build_timelines.py."""
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a shareable static HTML fantasy matchup report.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--week", type=int, required=True,
                        help="NFL week number (e.g. 10)")
    parser.add_argument("--timeline", type=str, default=None,
                        help="Path to a timeline JSON from build_timelines.py (preferred)")
    parser.add_argument("--csv",  type=str, default=None,
                        help="Path to a polling CSV (week_N_scores.csv) — legacy mode")
    parser.add_argument("--out",  type=str, default=None,
                        help="Output HTML file path (default: week_N_matchups.html)")
    parser.add_argument("--commentary", type=str, default=None,
                        help="Path to a YAML commentary file (optional)")
    parser.add_argument("--init-commentary", action="store_true",
                        help="Print a blank YAML commentary template and exit")
    parser.add_argument("--offline", action="store_true",
                        help="Inline Plotly.js into the HTML for viewing without "
                             "internet (makes file ~4.5 MB; may not open on mobile)")
    args = parser.parse_args()

    repo_root = Path(__file__).parent.parent
    if args.out:
        out_path = Path(args.out)
    else:
        # Default: write directly to docs/ (GitHub Pages target) if it exists,
        # otherwise fall back to the repo root.
        docs_dir = repo_root / "docs"
        out_path = (docs_dir if docs_dir.is_dir() else repo_root) / f"week_{args.week}_matchups.html"

    # ── New pipeline: timeline JSON ───────────────────────────────────────────
    if args.timeline:
        tl_path = Path(args.timeline)
        if not tl_path.exists():
            print(f"ERROR: timeline file not found: {tl_path}", file=sys.stderr)
            sys.exit(1)
        print(f"Loading  : {tl_path}  (timeline JSON)")
        payload = load_timeline_json(tl_path)
        # Inject season derived from timeline path (e.g. Data/2026/timelines/...)
        import re as _re
        _m = _re.search(r'Data[/\\](\d{4})[/\\]', str(tl_path.resolve()))
        if _m:
            payload["season"] = int(_m.group(1))
        print(f"           Week {payload['week']}  |  "
              f"{len(payload['matchups'])} matchups  |  "
              f"{len(payload['times'])} time points")

    # ── Legacy pipeline: polling CSV ──────────────────────────────────────────
    else:
        csv_path = Path(args.csv) if args.csv else find_csv(args.week)
        print(f"Loading  : {csv_path}  (polling CSV)")
        df = load_csv(csv_path)
        print(f"           {len(df)} rows  |  {len(df.columns)} columns")

        print("Matchups :", end=" ")
        matchups = detect_matchups(df)
        if not matchups:
            if len(df) == 0:
                print("\nERROR: The CSV has headers but no data rows.\n"
                      "The polling loop was never run for this week.",
                      file=sys.stderr)
            else:
                print("\nERROR: Could not detect any matchups from this CSV.\n"
                      "Check that win-probability columns ('{Team} WPCT') are present "
                      "and that at least a few rows have fractional win probabilities.",
                      file=sys.stderr)
            sys.exit(1)

        for m in matchups:
            print(f"\n           {m['team1']}  vs  {m['team2']}", end="")
        print()
        payload = build_payload(df, matchups, args.week)

    # ── Init-commentary: print template and exit ──────────────────────────────
    if args.init_commentary:
        print(build_commentary_template(payload))
        return

    # ── Load optional commentary ──────────────────────────────────────────────
    commentary = None
    if args.commentary:
        cpath = Path(args.commentary)
        if not cpath.exists():
            print(f"ERROR: commentary file not found: {cpath}", file=sys.stderr)
            sys.exit(1)
        print(f"Commentary: {cpath}")
        commentary = load_commentary(cpath)
        n_matched = sum(
            1 for m in payload["matchups"]
            if match_commentary(m, commentary["matchup_map"])
        )
        has_intro = bool(commentary.get("intro_html"))
        print(f"           {n_matched}/{len(payload['matchups'])} matchups have commentary"
              + ("  |  intro present" if has_intro else ""))

    html = render_html(payload, commentary, inline_plotly=args.offline)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")

    size_kb = out_path.stat().st_size // 1024
    print(f"\nSaved    : {out_path}  ({size_kb} KB)")
    if args.offline:
        print("Mode     : offline — Plotly.js inlined (no internet needed, but large file)")
    else:
        print("Mode     : CDN — send to anyone; opens on any device with internet")

    # ── GitHub Pages share URL ─────────────────────────────────────────────────
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir() and out_path.parent.resolve() == docs_dir.resolve():
        gh_user = "jasonsrothstein"
        gh_repo = "fantasy-football"
        url = f"https://{gh_user}.github.io/{gh_repo}/{out_path.name}"
        print(f"Share URL: {url}")
        print(f"           (push to GitHub + enable Pages to activate)")


if __name__ == "__main__":
    main()
