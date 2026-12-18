#!/usr/bin/env python3
"""
Programmatic-SEO tender site generator.

Fetches fresh contract notices from the official TED API
(https://api.ted.europa.eu/v3/notices/search) — same query logic as the
eu-tenders-monitor Apify actor — and rebuilds the whole static site:

  index.html + 50 pages  (5 countries x 10 sectors)
  sitemap.xml, robots.txt, 404.html, data.json (raw snapshot cache)

Usage:
  python3 regenerate.py [--site-url https://you.github.io/tender-seo-site]
  SITE_URL=https://example.com python3 regenerate.py

Stdlib only, no dependencies. Run it daily (cron / GitHub Actions) to
refresh the tender snapshots. If the TED API is unreachable and a previous
data.json exists, the cached snapshot is reused so the site still builds.
"""
import argparse
import html
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TED_API = "https://api.ted.europa.eu/v3/notices/search"
TELEGRAM_BOT = "https://t.me/eu_tender_alerts_bot"
APIFY_ACTOR = "https://apify.com/omniscient_cricket_pnd/eu-tenders-monitor"
DEFAULT_SITE_URL = "https://YOUR-USERNAME.github.io/tender-seo-site"

COUNTRIES = [
    # slug, display name, TED buyer-country code, preferred title language, currency note
    ("slovakia", "Slovakia", "SVK", "slk"),
    ("czechia", "Czechia", "CZE", "ces"),
    ("austria", "Austria", "AUT", "deu"),
    ("poland", "Poland", "POL", "pol"),
    ("germany", "Germany", "DEU", "deu"),
]

# slug, label, CPV divisions (TED matches children hierarchically), blurb
SECTORS = [
    ("it", "IT", ["72000000", "48000000"],
     "software, IT services, systems integration, cloud, cybersecurity and digitalisation projects bought by ministries, municipalities, hospitals and state-owned companies"),
    ("construction", "Construction", ["45000000"],
     "building and civil-engineering works — roads, bridges, schools, hospitals, housing, renovations and infrastructure construction"),
    ("healthcare", "Healthcare", ["33000000", "85000000"],
     "medical equipment, pharmaceuticals, laboratory supplies and health and social-care services for hospitals and public health institutions"),
    ("transport", "Transport", ["60000000", "34000000"],
     "public transport services, vehicles, rolling stock, logistics and transport equipment bought by cities, regions and state carriers"),
    ("energy", "Energy", ["09000000", "65000000"],
     "electricity, gas, fuels and utility distribution contracts, plus energy supply for public buildings and state institutions"),
    ("education", "Education", ["80000000"],
     "education and training services — courses, e-learning, school and university services, and vocational training programmes"),
    ("consulting", "Consulting", ["79000000"],
     "consulting and business services — management and IT consulting, legal and accounting services, audits, recruitment and market research"),
    ("supplies", "Supplies", ["15000000", "18000000", "22000000", "30000000", "39000000"],
     "goods and supplies — food, clothing and uniforms, printed materials, office and computing equipment, and furniture"),
    ("services", "Services", ["50000000", "55000000", "98000000"],
     "operational services — repair and maintenance, catering and hospitality, and other community, social and personal services"),
    ("environment", "Environment", ["90000000", "77000000"],
     "environmental services — waste collection and recycling, sewage and sanitation, landscaping, forestry and agricultural services"),
]

FIELDS = ["publication-number", "notice-title", "buyer-name", "buyer-country",
          "classification-cpv", "publication-date",
          "deadline-receipt-tender-date-lot", "estimated-value-lot",
          "estimated-value-cur-lot"]

WINDOWS = [30, 60, 120, 240]  # days back; widen until enough open tenders
TARGET_OPEN = 8               # stop widening once this many open tenders found
MAX_SHOWN = 10


def pick(value, lang="eng"):
    """Resolve a multilingual / list TED field to a single string (actor logic)."""
    if isinstance(value, list):
        return pick(value[0], lang) if value else None
    if isinstance(value, dict):
        val = value.get("eng") or value.get(lang) or next(iter(value.values()), None)
        if isinstance(val, list):
            return " ".join(str(v) for v in val)
        return val
    return value


def fetch(country_code, cpv_codes, days, lang, limit=100):
    since = (date.today() - timedelta(days=days)).strftime("%Y%m%d")
    query = (f"buyer-country IN ({country_code}) AND notice-type IN (cn-standard) "
             f"AND publication-date>={since} AND classification-cpv IN ({' '.join(cpv_codes)}) "
             f"SORT BY publication-date DESC")
    body = json.dumps({"query": query, "limit": limit, "fields": FIELDS}).encode()
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(TED_API, data=body,
                                         headers={"content-type": "application/json"})
            with urllib.request.urlopen(req, timeout=40) as resp:
                data = json.load(resp)
            break
        except Exception as err:  # noqa: BLE001 - retry any transient failure
            last_err = err
            time.sleep(2 * (attempt + 1))
    else:
        raise RuntimeError(f"TED API failed for {country_code}/{cpv_codes}: {last_err}")

    rows = []
    for n in data.get("notices") or []:
        pub = pick(n.get("publication-number"), lang)
        if not pub:
            continue
        deadlines = [str(d)[:10] for d in (n.get("deadline-receipt-tender-date-lot") or []) if d]
        future = sorted(d for d in deadlines if d >= date.today().isoformat())
        rows.append({
            "publicationNumber": pub,
            "title": pick(n.get("notice-title"), lang) or "Untitled notice",
            "buyer": pick(n.get("buyer-name"), lang) or "",
            "published": str(pick(n.get("publication-date"), lang) or "")[:10],
            "deadline": future[0] if future else (sorted(deadlines)[0] if deadlines else None),
            "open": bool(future) or not deadlines,
            "estimatedValue": pick(n.get("estimated-value-lot"), lang),
            "currency": pick(n.get("estimated-value-cur-lot"), lang),
            "url": f"https://ted.europa.eu/en/notice/{pub}",
        })
    return data.get("totalNoticeCount"), rows


def snapshot(country_code, cpv_codes, lang):
    """Freshest window that yields enough open tenders; returns (total, window, rows)."""
    total, rows, window = None, [], WINDOWS[-1]
    for window in WINDOWS:
        total, rows = fetch(country_code, cpv_codes, window, lang)
        if sum(1 for r in rows if r["open"]) >= TARGET_OPEN:
            break
        time.sleep(0.3)
    open_rows = [r for r in rows if r["open"]]
    shown = open_rows[:MAX_SHOWN]
    if len(shown) < 5:  # last resort: pad with most recent closed, clearly dated
        shown += [r for r in rows if not r["open"]][: 5 - len(shown)]
    return total, window, shown


def fmt_value(row):
    val, cur = row.get("estimatedValue"), row.get("currency") or ""
    if val in (None, "", "0", "0.00"):
        return "—"
    try:
        return f"{float(val):,.0f} {cur}".strip()
    except (TypeError, ValueError):
        return f"{val} {cur}".strip()


def esc(s):
    return html.escape(str(s or ""), quote=True)


CSS = """
:root{--ink:#14213d;--muted:#5b6b82;--accent:#0b5fff;--bg:#f7f9fc;--card:#fff;--line:#e2e8f2}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg);line-height:1.55}
header{background:var(--ink);color:#fff;padding:14px 20px}header a{color:#fff;text-decoration:none;font-weight:700}
main{max-width:960px;margin:0 auto;padding:24px 20px 48px}h1{font-size:1.9rem;line-height:1.2;margin:.4em 0}
h2{margin-top:1.6em}.muted{color:var(--muted)}.small{font-size:.88rem}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:10px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line);font-size:.95rem}
th{background:#eef3fb}tr:last-child td{border-bottom:none}
.cta{background:linear-gradient(135deg,#0b5fff,#003a9e);color:#fff;border-radius:14px;padding:22px;margin:28px 0}
.cta h2{margin-top:0;color:#fff}.cta a.btn{display:inline-block;background:#fff;color:#003a9e;font-weight:700;
padding:10px 18px;border-radius:8px;text-decoration:none;margin:6px 8px 0 0}
.cta a.btn.alt{background:transparent;color:#fff;border:2px solid #fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.card a{font-weight:600;color:var(--accent);text-decoration:none}
nav.links a{color:var(--accent)}footer{border-top:1px solid var(--line);padding:20px;text-align:center;color:var(--muted);font-size:.88rem}
.badge{display:inline-block;background:#e6f4ea;color:#137333;border-radius:20px;padding:1px 9px;font-size:.8rem;font-weight:600}
.badge.closed{background:#f1f3f4;color:#5f6368}
@media(max-width:640px){th:nth-child(3),td:nth-child(3){display:none}}
"""


def page_shell(title, description, canonical, body, json_ld=None):
    ld = f'<script type="application/ld+json">{json.dumps(json_ld)}</script>' if json_ld else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(canonical)}">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:type" content="website">
<meta property="og:url" content="{esc(canonical)}">
<style>{CSS}</style>
{ld}
</head>
<body>
<header><a href="index.html">EU Tender Alerts</a> <span class="small">— public procurement tenders in Central Europe, updated daily from TED</span></header>
{body}
<footer>Data: official TED (Tenders Electronic Daily) API, Publications Office of the EU. Always verify details in the official notice before bidding.<br>
<a href="{TELEGRAM_BOT}">Telegram alerts</a> · <a href="{APIFY_ACTOR}">Apify actor</a> · <a href="index.html">All countries &amp; sectors</a></footer>
</body>
</html>
"""


def cta_block(sector_label, country_name):
    return f"""
<section class="cta">
<h2>Never miss a {esc(sector_label)} tender in {esc(country_name)} again</h2>
<p>This page is a daily snapshot. Get every new {esc(sector_label)} tender in {esc(country_name)} pushed to you the day it is published — free on Telegram, or as structured data for your own pipeline via Apify.</p>
<a class="btn" href="{TELEGRAM_BOT}">Get free alerts on Telegram</a>
<a class="btn alt" href="{APIFY_ACTOR}">EU Tenders Monitor on Apify</a>
</section>"""


def tender_rows_html(rows):
    out = []
    for r in rows:
        badge = '<span class="badge">Open</span>' if r["open"] else '<span class="badge closed">Closed</span>'
        out.append(
            f'<tr><td><a href="{esc(r["url"])}" rel="noopener">{esc(r["title"])}</a>'
            f'<div class="muted small">{esc(r["buyer"])} · TED {esc(r["publicationNumber"])}</div></td>'
            f'<td>{esc(r["deadline"] or "—")} {badge}</td>'
            f'<td>{esc(fmt_value(r))}</td>'
            f'<td>{esc(r["published"])}</td></tr>')
    return "\n".join(out)


def build_sector_page(site_url, country, sector, snap, today_str, month_str):
    c_slug, c_name, _code, _lang = country
    s_slug, s_label, cpvs, blurb = sector
    total, window, rows = snap["total"], snap["window"], snap["rows"]
    fname = f"{s_slug}-tenders-{c_slug}.html"
    open_count = sum(1 for r in rows if r["open"])
    nearest = min((r["deadline"] for r in rows if r["open"] and r["deadline"]), default=None)
    title = f"{s_label} Tenders in {c_name} — Latest Public Procurement Notices ({month_str})"
    desc = (f"{open_count} open {s_label} tenders in {c_name} right now, fresh from TED. "
            f"Buyers, deadlines and estimated values"
            + (f"; nearest deadline {nearest}." if nearest else ".")
            + " Free daily alerts on Telegram.")
    other_sectors = "\n".join(
        f'<li><a href="{o[0]}-tenders-{c_slug}.html">{esc(o[1])} tenders in {esc(c_name)}</a></li>'
        for o in SECTORS if o[0] != s_slug)
    other_countries = "\n".join(
        f'<li><a href="{s_slug}-tenders-{o[0]}.html">{esc(s_label)} tenders in {esc(o[1])}</a></li>'
        for o in COUNTRIES if o[0] != c_slug)
    json_ld = {
        "@context": "https://schema.org", "@type": "ItemList",
        "name": title, "numberOfItems": len(rows),
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": r["title"], "url": r["url"]}
            for i, r in enumerate(rows)],
    }
    body = f"""
<main>
<nav class="links small"><a href="index.html">Home</a> › {esc(c_name)} › {esc(s_label)} tenders</nav>
<h1>{esc(s_label)} tenders in {esc(c_name)}</h1>
<p>Public buyers in {esc(c_name)} regularly publish {esc(s_label)} procurement notices on TED
(Tenders Electronic Daily), the EU's official tender database — covering {esc(blurb)}.
This page tracks CPV {esc(", ".join(cpvs))} contract notices from {esc(c_name)} buyers and is
refreshed daily, so you can spot relevant opportunities without searching TED by hand every morning.</p>
<p class="muted">Snapshot updated <strong>{today_str}</strong> · {esc(total if total is not None else len(rows))}
{esc(s_label)} notices published in {esc(c_name)} in the last {window} days ·
showing the {len(rows)} most recent ({open_count} still open{", nearest deadline " + esc(nearest) if nearest else ""}).</p>

<h2>Latest {esc(s_label)} tenders in {esc(c_name)}</h2>
<table>
<thead><tr><th>Tender / buyer</th><th>Deadline</th><th>Est. value*</th><th>Published</th></tr></thead>
<tbody>
{tender_rows_html(rows)}
</tbody>
</table>
<p class="muted small">* Estimated value of the first lot as published on TED; buyers do not always publish a value.
Click a title for the full official notice with documents, lots and submission rules.</p>

{cta_block(s_label, c_name)}

<h2>How to bid on {esc(s_label)} tenders in {esc(c_name)}</h2>
<p>Open the official TED notice from the table above, download the procurement documents, and check the
eligibility criteria, lot structure and submission deadline. Most {esc(c_name)} notices above the EU threshold
accept electronic submissions and bidders from any EU/EEA country. Because deadlines are strict and notices are
published daily, the suppliers who win are usually the ones who see a tender on day one — that is exactly what
the <a href="{TELEGRAM_BOT}">free Telegram alerts</a> and the
<a href="{APIFY_ACTOR}">EU Tenders Monitor actor</a> automate.</p>

<h2>More tender categories</h2>
<nav class="links"><h3>Other sectors in {esc(c_name)}</h3><ul>{other_sectors}</ul>
<h3>{esc(s_label)} tenders in other countries</h3><ul>{other_countries}</ul></nav>
</main>"""
    return fname, page_shell(title, desc, f"{site_url}/{fname}", body, json_ld)


def build_index(site_url, snaps, today_str, month_str):
    cards = []
    total_open = 0
    for country in COUNTRIES:
        c_slug, c_name = country[0], country[1]
        items = []
        for sector in SECTORS:
            snap = snaps[(c_slug, sector[0])]
            open_count = sum(1 for r in snap["rows"] if r["open"])
            total_open += open_count
            items.append(
                f'<div class="card"><a href="{sector[0]}-tenders-{c_slug}.html">'
                f'{esc(sector[1])} tenders in {esc(c_name)}</a>'
                f'<div class="muted small">{open_count} open in latest snapshot</div></div>')
        cards.append(f"<h2>{esc(c_name)}</h2><div class=\"grid\">{''.join(items)}</div>")
    title = f"EU Public Procurement Tenders — Slovakia, Czechia, Austria, Poland, Germany ({month_str})"
    desc = (f"Fresh TED tender snapshots for 10 sectors across 5 Central European countries, updated daily. "
            f"{total_open} open tenders tracked right now. Free Telegram alerts.")
    body = f"""
<main>
<h1>Public procurement tenders in Central Europe</h1>
<p>Every large public contract in the EU is published on TED (Tenders Electronic Daily). We track the newest
contract notices for <strong>Slovakia, Czechia, Austria, Poland and Germany</strong> across 10 sectors and refresh
these pages daily — buyers, deadlines, estimated values and direct links to the official notices, no manual
TED searching. Snapshot updated <strong>{today_str}</strong>; {total_open} open tenders in the current snapshot.</p>
{cta_block("public procurement", "Central Europe")}
{''.join(cards)}
<h2>How it works</h2>
<p>Each page above is generated from the official TED API, filtered by buyer country and CPV sector codes.
For alerts instead of browsing, subscribe to <a href="{TELEGRAM_BOT}">@eu_tender_alerts_bot</a> on Telegram,
or pull the same data into your CRM, spreadsheet or AI agent with the
<a href="{APIFY_ACTOR}">EU Tenders Monitor actor on Apify</a> (pay per tender row, no subscription).</p>
</main>"""
    return page_shell(title, desc, f"{site_url}/", body)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site-url", default=os.environ.get("SITE_URL", DEFAULT_SITE_URL),
                    help="Public base URL (for canonical links + sitemap)")
    ap.add_argument("--offline", action="store_true",
                    help="Rebuild from cached data.json without calling TED")
    args = ap.parse_args()
    site_url = args.site_url.rstrip("/")
    today = date.today()
    today_str, month_str = today.isoformat(), today.strftime("%b %Y")
    cache_path = ROOT / "data.json"
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except json.JSONDecodeError:
            cache = {}

    snaps, failures = {}, []
    for country in COUNTRIES:
        for sector in SECTORS:
            key = f"{country[0]}|{sector[0]}"
            if args.offline and key in cache:
                snaps[(country[0], sector[0])] = cache[key]
                continue
            try:
                total, window, rows = snapshot(country[2], sector[2], country[3])
                snap = {"total": total, "window": window, "rows": rows, "fetched": today_str}
            except Exception as err:  # noqa: BLE001
                failures.append(f"{key}: {err}")
                if key not in cache:
                    continue
                snap = cache[key]
                print(f"WARN {key}: TED fetch failed, reusing cache ({err})", file=sys.stderr)
            snaps[(country[0], sector[0])] = snap
            cache[key] = snap
            print(f"{sector[0]}-tenders-{country[0]}: {len(snap['rows'])} shown "
                  f"({sum(1 for r in snap['rows'] if r['open'])} open), "
                  f"total {snap['total']} in {snap['window']}d")
            time.sleep(0.3)

    missing = [(c[0], s[0]) for c in COUNTRIES for s in SECTORS if (c[0], s[0]) not in snaps]
    if missing:
        print(f"ERROR: no data (and no cache) for {missing}", file=sys.stderr)
        return 1

    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    urls = [f"{site_url}/"]
    for country in COUNTRIES:
        for sector in SECTORS:
            fname, page = build_sector_page(site_url, country, sector,
                                            snaps[(country[0], sector[0])], today_str, month_str)
            (ROOT / fname).write_text(page)
            urls.append(f"{site_url}/{fname}")
    (ROOT / "index.html").write_text(build_index(site_url, snaps, today_str, month_str))
    (ROOT / "404.html").write_text(page_shell(
        "Page not found — EU Tender Alerts", "This tender page does not exist.",
        f"{site_url}/404.html",
        '<main><h1>Page not found</h1><p><a href="index.html">Browse all tender categories</a></p></main>'))
    sitemap = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    sitemap += [f"<url><loc>{esc(u)}</loc><lastmod>{today_str}</lastmod>"
                f"<changefreq>daily</changefreq></url>" for u in urls]
    sitemap.append("</urlset>")
    (ROOT / "sitemap.xml").write_text("\n".join(sitemap) + "\n")
    (ROOT / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {site_url}/sitemap.xml\n")
    (ROOT / ".nojekyll").write_text("")
    print(f"\nBuilt index + {len(urls) - 1} sector pages, sitemap.xml ({len(urls)} URLs), robots.txt")
    if failures:
        print(f"Fetch failures (cache reused): {failures}", file=sys.stderr)
    if site_url == DEFAULT_SITE_URL:
        print("NOTE: SITE_URL not set — canonical/sitemap use the placeholder. "
              "Re-run with --site-url https://<user>.github.io/<repo> before deploying.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
