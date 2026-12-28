#!/usr/bin/env python3
"""Generate dark & light Apple Titanium 'Recent Shipping' SVG cards from GitHub API."""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "https://api.github.com"
USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
FONT_STACK = "-apple-system, BlinkMacSystemFont, 'SF Pro Display', 'SF Pro Text', 'Segoe UI', Helvetica, Arial, sans-serif"


def api_get(url: str, token: str | None = None) -> dict | list | None:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        print(f"WARN: HTTP {e.code} for {url}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"WARN: failed {url}: {e}", file=sys.stderr)
        return None


def parse_iso(ts: str | None) -> dt.datetime:
    if not ts:
        return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return dt.datetime.fromisoformat(ts)


def short_date(ts: dt.datetime) -> str:
    return f"{ts.strftime('%b')} {ts.day}"


def truncate(text: str, max_len: int) -> str:
    text = " ".join(text.split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _parse_search_pr(pr: dict) -> dict | None:
    html_url = pr.get("html_url") or ""
    repo_url = pr.get("repository_url", "")
    parts = repo_url.rstrip("/").split("/")
    repo = "/".join(parts[-2:]) if len(parts) >= 2 else ""
    number = pr.get("number")
    if not repo or not number:
        return None
    closed_at = parse_iso(pr.get("closed_at") or pr.get("updated_at"))
    return {
        "kind": "pr",
        "badge": "PR Merged",
        "repo": repo,
        "number": int(number),
        "ref": f"#{number}",
        "title": (pr.get("title") or "").strip(),
        "dt": closed_at,
        "url": html_url,
    }


def fetch_merged_prs(
    user: str,
    token: str | None,
    limit: int = 100,
    lookback_days: int = 14,
    hydrate_top: int = 12,
) -> list[dict]:
    # Query 1: recent merges bounded by merged:>= to stay immune to bulk updated_at sweeps on older PRs
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    queries = [
        f"{API_BASE}/search/issues?q={urllib.parse.quote(f'author:{user} type:pr is:merged is:public merged:>={since}')}&sort=created&order=desc&per_page={limit}",
        f"{API_BASE}/search/issues?q={urllib.parse.quote(f'author:{user} type:pr is:merged is:public')}&sort=updated&order=desc&per_page={limit}",
    ]

    by_key: dict[str, dict] = {}
    for url in queries:
        data = api_get(url, token)
        if not isinstance(data, dict):
            continue
        for raw in data.get("items", []):
            item = _parse_search_pr(raw)
            if not item:
                continue
            key = item["url"] or f"{item['repo']}#{item['number']}"
            prev = by_key.get(key)
            if prev is None or item["dt"] > prev["dt"]:
                by_key[key] = item

    # Pre-rank candidates by closed_at desc, then resolve true merged_at for the top slice
    candidates = sorted(by_key.values(), key=lambda x: x["dt"], reverse=True)
    hydrated: list[dict] = []
    for item in candidates[:hydrate_top]:
        pr_detail = api_get(f"{API_BASE}/repos/{item['repo']}/pulls/{item['number']}", token)
        if isinstance(pr_detail, dict):
            if pr_detail.get("merged") is False:
                continue
            merged_at = pr_detail.get("merged_at")
            if merged_at:
                item["dt"] = parse_iso(merged_at)
        hydrated.append(item)

    hydrated.sort(key=lambda x: x["dt"], reverse=True)
    return hydrated


def fetch_releases(user: str, token: str | None) -> list[dict]:
    url = f"{API_BASE}/users/{user}/repos?type=owner&sort=updated&per_page=30"
    repos = api_get(url, token)
    if not isinstance(repos, list):
        return []
    releases = []
    for repo in repos:
        if repo.get("fork") or repo.get("private"):
            continue
        full_name = repo.get("full_name", "")
        if not full_name:
            continue
        rel = api_get(f"{API_BASE}/repos/{full_name}/releases/latest", token)
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = (rel.get("tag_name") or "").strip()
        raw_name = (rel.get("name") or "").strip()
        # Clean redundant tag prefix from title if present
        title = raw_name if raw_name and raw_name != tag else "Latest release"
        if tag and title.lower().startswith(tag.lower()):
            stripped = title[len(tag) :].lstrip(" :-—–")
            if stripped:
                title = stripped
        published = parse_iso(rel.get("published_at") or rel.get("created_at"))
        releases.append(
            {
                "kind": "release",
                "badge": "Release",
                "repo": full_name,
                "ref": tag,
                "title": title,
                "dt": published,
                "url": rel.get("html_url", ""),
            }
        )
    releases.sort(key=lambda x: x["dt"], reverse=True)
    return releases


def select_top_items(prs: list[dict], releases: list[dict], total: int = 4) -> list[dict]:
    combined = sorted(prs + releases, key=lambda x: x["dt"], reverse=True)
    selected = combined[:total]
    # Ensure at least 1 recent release is included if available
    if releases and not any(it["kind"] == "release" for it in selected):
        newest_rel = releases[0]
        selected = sorted(selected[: total - 1] + [newest_rel], key=lambda x: x["dt"], reverse=True)
    return selected


def render_svg(items: list[dict], user: str, updated_str: str, theme: str, updated_time_str: str = "") -> str:
    dark = theme == "dark"
    p = "rs_d" if dark else "rs_l"

    if dark:
        base_fill = "#141418"
        shadow_color = "#000000"
        shadow_opacity = "0.55"
        shadow_dy = "8"
        shadow_sd = "9"
        fr_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.17"/>'
            '<stop offset="0.52" stop-color="#ffffff" stop-opacity="0.06"/>'
            '<stop offset="1" stop-color="#e4e4e7" stop-opacity="0.09"/>'
        )
        sn_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.18"/>'
            '<stop offset="0.48" stop-color="#ffffff" stop-opacity="0"/>'
        )
        rm_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.54"/>'
            '<stop offset="0.45" stop-color="#d4d4d8" stop-opacity="0.28"/>'
            '<stop offset="1" stop-color="#ffffff" stop-opacity="0.16"/>'
        )
        hl_op = "0.38"
        orb_markup = (
            f'<ellipse cx="260" cy="40" rx="165" ry="90" fill="#52525b" opacity="0.46" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="420" cy="200" rx="185" ry="88" fill="#71717a" opacity="0.34" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="705" cy="52" rx="155" ry="82" fill="#3b82f6" opacity="0.20" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="640" cy="195" rx="135" ry="70" fill="#27272a" opacity="0.46" filter="url(#{p}_ob)"/>'
        )
        pb_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.14"/>'
            '<stop offset="1" stop-color="#ffffff" stop-opacity="0.05"/>'
        )
        pr_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.30"/>'
            '<stop offset="1" stop-color="#d4d4d8" stop-opacity="0.16"/>'
        )
        title_col = "#fafafa"
        pill_text_col = "#a1a1aa"
        divider_col = "#ffffff"
        divider_op = "0.10"
        row_bg = "#ffffff"
        row_bg_op = "0.045"
        row_stroke = "#ffffff"
        row_stroke_op = "0.07"
        repo_col = "#f4f4f5"
        ref_col = "#93c5fd"
        desc_col = "#a1a1aa"
        date_col = "#71717a"
        footer_col = "#71717a"
        pulse_col = "#60a5fa"
        pr_bg = "#60a5fa"
        pr_bg_op = "0.14"
        pr_stroke = "#60a5fa"
        pr_stroke_op = "0.38"
        pr_fg = "#60a5fa"
        rel_bg = "#10b981"
        rel_bg_op = "0.18"
        rel_stroke = "#34d399"
        rel_stroke_op = "0.38"
        rel_fg = "#6ee7b7"
    else:
        base_fill = "#f6f7f9"
        shadow_color = "#334155"
        shadow_opacity = "0.14"
        shadow_dy = "6"
        shadow_sd = "7"
        fr_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.78"/>'
            '<stop offset="0.52" stop-color="#fafbfc" stop-opacity="0.60"/>'
            '<stop offset="1" stop-color="#f1f4f8" stop-opacity="0.70"/>'
        )
        sn_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.45"/>'
            '<stop offset="0.48" stop-color="#ffffff" stop-opacity="0"/>'
        )
        rm_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.98"/>'
            '<stop offset="0.45" stop-color="#cbd5e1" stop-opacity="0.64"/>'
            '<stop offset="1" stop-color="#e2e8f0" stop-opacity="0.56"/>'
        )
        hl_op = "0.92"
        orb_markup = (
            f'<ellipse cx="260" cy="40" rx="165" ry="90" fill="#94a3b8" opacity="0.28" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="420" cy="200" rx="185" ry="88" fill="#cbd5e1" opacity="0.32" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="705" cy="52" rx="155" ry="82" fill="#93c5fd" opacity="0.22" filter="url(#{p}_ob)"/>'
            f'<ellipse cx="640" cy="195" rx="135" ry="70" fill="#a1a1aa" opacity="0.22" filter="url(#{p}_ob)"/>'
        )
        pb_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.88"/>'
            '<stop offset="1" stop-color="#eef1f5" stop-opacity="0.72"/>'
        )
        pr_stops = (
            '<stop offset="0" stop-color="#ffffff" stop-opacity="0.96"/>'
            '<stop offset="1" stop-color="#cbd5e1" stop-opacity="0.60"/>'
        )
        title_col = "#111827"
        pill_text_col = "#4b5563"
        divider_col = "#cbd5e1"
        divider_op = "0.55"
        row_bg = "#ffffff"
        row_bg_op = "0.58"
        row_stroke = "#cbd5e1"
        row_stroke_op = "0.50"
        repo_col = "#0f172a"
        ref_col = "#2563eb"
        desc_col = "#475569"
        date_col = "#64748b"
        footer_col = "#64748b"
        pulse_col = "#2563eb"
        pr_bg = "#2563eb"
        pr_bg_op = "0.08"
        pr_stroke = "#2563eb"
        pr_stroke_op = "0.28"
        pr_fg = "#2563eb"
        rel_bg = "#d1fae5"
        rel_bg_op = "0.85"
        rel_stroke = "#6ee7b7"
        rel_stroke_op = "0.75"
        rel_fg = "#047857"

    rows_svg = []
    start_y = 66
    row_h = 31
    row_gap = 6
    for idx, item in enumerate(items[:4]):
        y = start_y + idx * (row_h + row_gap)
        is_rel = item["kind"] == "release"
        b_bg, b_bg_op, b_st, b_st_op, b_fg = (
            (rel_bg, rel_bg_op, rel_stroke, rel_stroke_op, rel_fg)
            if is_rel
            else (pr_bg, pr_bg_op, pr_stroke, pr_stroke_op, pr_fg)
        )
        badge_label = html.escape(item["badge"])
        repo_label = item["repo"]
        ref_label = item["ref"]
        # Reserve space budget carefully so line stays well inside x=760
        prefix_len = len(repo_label) + (len(ref_label) + 1 if ref_label else 0) + 3
        max_title = max(18, 92 - prefix_len)
        title_label = html.escape(truncate(item["title"], max_title))
        repo_esc = html.escape(repo_label)
        ref_esc = html.escape(ref_label)
        date_esc = html.escape(short_date(item["dt"]))

        ref_tspan = f' <tspan fill="{ref_col}" font-weight="600">{ref_esc}</tspan>' if ref_esc else ""
        rows_svg.append(
            f'''  <g>
    <rect x="28" y="{y}" width="824" height="{row_h}" rx="9" fill="{row_bg}" fill-opacity="{row_bg_op}" stroke="{row_stroke}" stroke-opacity="{row_stroke_op}" stroke-width="1"/>
    <rect x="38" y="{y + 6}" width="72" height="19" rx="9.5" fill="{b_bg}" fill-opacity="{b_bg_op}" stroke="{b_st}" stroke-opacity="{b_st_op}" stroke-width="1"/>
    <text x="74" y="{y + 19}" text-anchor="middle" font-family="{FONT_STACK}" font-size="10.2" font-weight="600" fill="{b_fg}">{badge_label}</text>
    <text x="122" y="{y + 19.5}" font-family="{FONT_STACK}" font-size="12.5" fill="{desc_col}"><tspan fill="{repo_col}" font-weight="600">{repo_esc}</tspan>{ref_tspan}  ·  {title_label}</text>
    <text x="838" y="{y + 19.5}" text-anchor="end" font-family="{FONT_STACK}" font-size="11.5" font-weight="500" fill="{date_col}">{date_esc}</text>
  </g>'''
        )

    if not rows_svg:
        rows_svg.append(
            f'  <text x="440" y="138" text-anchor="middle" font-family="{FONT_STACK}" font-size="13" fill="{desc_col}">No recent public activity found.</text>'
        )

    if not updated_time_str:
        updated_time_str = dt.datetime.now(dt.timezone.utc).strftime("%H:%M")
    rows_block = "\n".join(rows_svg)

    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 248" width="880" height="248" role="img" aria-label="Recent Shipping — Latest merged PRs and releases by {html.escape(user)}">
  <defs>
    <filter id="{p}_sh" x="-12%" y="-16%" width="124%" height="140%">
      <feDropShadow dx="0" dy="{shadow_dy}" stdDeviation="{shadow_sd}" flood-color="{shadow_color}" flood-opacity="{shadow_opacity}"/>
    </filter>
    <filter id="{p}_ob" x="-40%" y="-40%" width="180%" height="180%">
      <feGaussianBlur stdDeviation="32"/>
    </filter>
    <clipPath id="{p}_cl">
      <rect x="8" y="6" width="864" height="230" rx="20"/>
    </clipPath>
    <linearGradient id="{p}_fr" x1="0" y1="6" x2="0" y2="236" gradientUnits="userSpaceOnUse">
      {fr_stops}
    </linearGradient>
    <linearGradient id="{p}_sn" x1="8" y1="6" x2="483.2" y2="236" gradientUnits="userSpaceOnUse">
      {sn_stops}
    </linearGradient>
    <linearGradient id="{p}_rm" x1="0" y1="6" x2="0" y2="236" gradientUnits="userSpaceOnUse">
      {rm_stops}
    </linearGradient>
    <linearGradient id="{p}_hl" x1="28" y1="0" x2="852" y2="0" gradientUnits="userSpaceOnUse">
      <stop offset="0" stop-color="{'#60a5fa' if dark else '#2563eb'}" stop-opacity="0"/>
      <stop offset="0.18" stop-color="#93c5fd" stop-opacity="{'0.46' if dark else '0.82'}"/>
      <stop offset="0.82" stop-color="#93c5fd" stop-opacity="{'0.46' if dark else '0.82'}"/>
      <stop offset="1" stop-color="{'#60a5fa' if dark else '#2563eb'}" stop-opacity="0"/>
    </linearGradient>
    <linearGradient id="{p}_pb" x1="0" y1="0" x2="0" y2="1">
      {pb_stops}
    </linearGradient>
    <linearGradient id="{p}_pr" x1="0" y1="0" x2="0" y2="1">
      {pr_stops}
    </linearGradient>
  </defs>
  <g filter="url(#{p}_sh)">
    <rect x="8" y="6" width="864" height="230" rx="20" fill="{base_fill}"/>
  </g>
  <g clip-path="url(#{p}_cl)">
    <rect x="8" y="6" width="864" height="230" fill="{base_fill}"/>
    {orb_markup}
    <rect x="8" y="6" width="864" height="230" fill="url(#{p}_fr)"/>
    <rect x="8" y="6" width="864" height="230" fill="url(#{p}_sn)"/>
  </g>
  <rect x="8.5" y="6.5" width="863" height="229" rx="19.5" fill="none" stroke="url(#{p}_rm)" stroke-width="1"/>
  <line x1="28" y1="7.2" x2="852" y2="7.2" stroke="url(#{p}_hl)" stroke-width="1" stroke-linecap="round"/>

  <g>
    <circle cx="36" cy="36" r="4" fill="{pulse_col}">
      <animate attributeName="opacity" values="1;0.35;1" dur="2.6s" repeatCount="indefinite"/>
    </circle>
    <circle cx="36" cy="36" r="7.5" fill="none" stroke="{pulse_col}" stroke-width="1.2" opacity="0.4">
      <animate attributeName="r" values="4.5;9;4.5" dur="2.6s" repeatCount="indefinite"/>
      <animate attributeName="opacity" values="0.55;0;0.55" dur="2.6s" repeatCount="indefinite"/>
    </circle>
    <text x="51" y="41.5" font-family="{FONT_STACK}" font-size="16" font-weight="700" fill="{title_col}">Recent Shipping</text>
    <g transform="translate(184, 25)">
      <rect x="0.5" y="0.5" width="134" height="21" rx="10.5" fill="url(#{p}_pb)" stroke="url(#{p}_pr)" stroke-width="1"/>
      <text x="67" y="14.5" text-anchor="middle" font-family="{FONT_STACK}" font-size="10.5" font-weight="600" fill="{pill_text_col}">Auto-synced every 6h</text>
    </g>
    <text x="850" y="40" text-anchor="end" font-family="{FONT_STACK}" font-size="11.5" font-weight="500" fill="{footer_col}">Merges &amp; releases</text>
  </g>

  <line x1="28" y1="55" x2="852" y2="55" stroke="{divider_col}" stroke-opacity="{divider_op}" stroke-width="1"/>

{rows_block}

  <text x="30" y="225" font-family="{FONT_STACK}" font-size="10.8" font-weight="500" fill="{footer_col}">Updated {html.escape(updated_str)} UTC  ·  github.com/{html.escape(user)}</text>
  <g>
    <circle cx="783" cy="221.3" r="4.8" fill="none" stroke="{footer_col}" stroke-width="1.15"/>
    <path d="M783 218.5v2.8l2 1.2" fill="none" stroke="{footer_col}" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round"/>
    <text x="850" y="225" text-anchor="end" font-family="{FONT_STACK}" font-size="10.8" font-weight="500" fill="{footer_col}">{html.escape(updated_time_str)} UTC</text>
  </g>
</svg>
'''


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Recent Shipping SVG cards.")
    parser.add_argument("--user", default="xiaoyuCR7", help="GitHub username")
    parser.add_argument("--out-dir", default="dist", help="Output directory")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or None
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    prs = fetch_merged_prs(args.user, token)
    releases = fetch_releases(args.user, token)
    selected = select_top_items(prs, releases, total=4)
    now_utc = dt.datetime.now(dt.timezone.utc)
    updated_str = now_utc.strftime("%Y-%m-%d")
    updated_time_str = now_utc.strftime("%H:%M")

    dark_svg = render_svg(selected, args.user, updated_str, "dark", updated_time_str)
    light_svg = render_svg(selected, args.user, updated_str, "light", updated_time_str)

    (out_dir / "recent-shipping.svg").write_text(dark_svg, encoding="utf-8")
    (out_dir / "recent-shipping-light.svg").write_text(light_svg, encoding="utf-8")

    print(f"Generated {len(selected)} items in {out_dir}:")
    for it in selected:
        print(f"  [{it['badge']}] {it['repo']} {it['ref']} — {it['title']} ({short_date(it['dt'])})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
