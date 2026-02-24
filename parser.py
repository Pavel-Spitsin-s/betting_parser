import argparse
import asyncio
import csv
import html
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

import requests
from playwright.async_api import async_playwright


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)

DECRYPT_JS = """
async (payload) => {
  try {
    const outer = atob(payload);
    const parts = outer.split(':');
    if (parts.length !== 2) return null;

    const cipherB64 = parts[0];
    const ivHex = parts[1];
    const ivParts = ivHex.match(/.{1,2}/g);
    if (!ivParts) return null;

    const pass = "J*8sQ!p$7aD_fR2yW@gHn*3bVp#sAdLd_k";
    const salt = "5b9a8f2c3e6d1a4b7c8e9d0f1a2b3c4d";

    const enc = new TextEncoder();
    const baseKey = await crypto.subtle.importKey(
      "raw",
      enc.encode(pass),
      { name: "PBKDF2" },
      false,
      ["deriveKey"]
    );
    const key = await crypto.subtle.deriveKey(
      { name: "PBKDF2", salt: enc.encode(salt), iterations: 1000, hash: "SHA-256" },
      baseKey,
      { name: "AES-CBC", length: 256 },
      false,
      ["decrypt"]
    );

    const iv = new Uint8Array(ivParts.map((x) => parseInt(x, 16)));
    const cipherBytes = Uint8Array.from(atob(cipherB64), (c) => c.charCodeAt(0));
    const plainBuffer = await crypto.subtle.decrypt({ name: "AES-CBC", iv }, key, cipherBytes);
    return new TextDecoder().decode(plainBuffer);
  } catch (err) {
    return null;
  }
}
"""

FOOTBALL_RESULTS_SITEMAP_URL = "https://www.oddsportal.com/sitemap/football/results.xml"
HOCKEY_RESULTS_SITEMAP_URL = "https://www.oddsportal.com/sitemap/hockey/results.xml"
FOOTBALL_MAJOR_TOURNAMENT_SITEMAP_URL = "https://www.oddsportal.com/sitemap/tournament.xml"
NON_MAJOR_TOURNAMENT_RE = re.compile(
    r"(women|girls|reserve|reserves|amateur|regional|state-league|state-cup|youth|"
    r"u[0-9]{1,2}|u-[0-9]{1,2}|friendlies?|league-one|league-two|"
    r"national-league-north|national-league-south|regionalliga|npl-|serie-b|serie-c|serie-d|"
    r"segunda|2-liga|3-liga|4-liga|division-2|division-3|division-4|primera-b|primera-c)",
    re.IGNORECASE,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse OddsPortal results page into CSV."
    )
    parser.add_argument(
        "--url",
        default="https://www.oddsportal.com/football/africa/africa-cup-of-nations-2025/results/",
        help="Results page URL.",
    )
    parser.add_argument(
        "--output",
        default="oddsportal_results.csv",
        help="Output CSV path.",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Run browser in headed mode.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=60000,
        help="Page load timeout in milliseconds.",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=50,
        help="Safety limit for pagination scan.",
    )
    parser.add_argument(
        "--all-years",
        action="store_true",
        help="Parse all season years from tabs and merge into one CSV.",
    )
    parser.add_argument(
        "--all-football",
        action="store_true",
        help="Parse multiple football tournaments discovered from football sitemap.",
    )
    parser.add_argument(
        "--all-hockey",
        action="store_true",
        help="Parse multiple hockey tournaments discovered from hockey sitemap.",
    )
    parser.add_argument(
        "--football-sitemap-url",
        default=FOOTBALL_RESULTS_SITEMAP_URL,
        help="Football results sitemap URL used in --all-football mode.",
    )
    parser.add_argument(
        "--hockey-sitemap-url",
        default=HOCKEY_RESULTS_SITEMAP_URL,
        help="Hockey results sitemap URL used in --all-hockey mode.",
    )
    parser.add_argument(
        "--countries",
        default="",
        help="Comma-separated country slugs for --all-football (e.g. england,spain,brazil).",
    )
    parser.add_argument(
        "--major-per-country",
        type=int,
        default=10,
        help="In --all-football mode keep at most this many tournaments per country. 0 means no limit.",
    )
    parser.add_argument(
        "--max-tournaments",
        type=int,
        default=0,
        help="In --all-football mode stop after this many tournaments. 0 means no limit.",
    )
    parser.add_argument(
        "--include-nonmajor",
        action="store_true",
        help="In --all-football mode include youth/women/reserve/regional tournaments too.",
    )
    parser.add_argument(
        "--include-slug-regex",
        default="",
        help="In --all-football mode keep tournaments whose slug matches this regex.",
    )
    parser.add_argument(
        "--exclude-slug-regex",
        default="",
        help="In --all-football mode skip tournaments whose slug matches this regex.",
    )
    return parser.parse_args()


def safe_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_score_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    match = re.search(r"\d+", text)
    if not match:
        return None
    return int(match.group(0))


def extract_page_config(page_url: str) -> dict[str, Any]:
    session = requests.Session()
    session.trust_env = False
    response = session.get(page_url, headers={"User-Agent": USER_AGENT}, timeout=30)
    response.raise_for_status()
    content = response.text

    match = re.search(r'<tournament-component\s+:sport-data="([^"]+)"', content)
    if not match:
        raise RuntimeError("Cannot find tournament-component config in HTML.")

    decoded = html.unescape(match.group(1))
    sport_data = json.loads(decoded)
    tournament_id = safe_int(sport_data.get("tournamentId"))
    encoded_tournament_id = sport_data.get("encodedTurnamentId")
    season_urls: list[dict[str, str]] = []
    tabs_seasons = sport_data.get("tabsSeasons")
    if isinstance(tabs_seasons, dict):
        for value in tabs_seasons.values():
            if not isinstance(value, dict):
                continue
            season_url = value.get("url")
            if not season_url:
                continue
            year = value.get("name")
            season_urls.append(
                {
                    "year": str(year) if year is not None else "",
                    "url": normalize_results_url(urljoin(page_url, str(season_url))),
                }
            )

    # Dedupe by URL while preserving order from site tabs.
    unique: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in season_urls:
        if item["url"] in seen_urls:
            continue
        seen_urls.add(item["url"])
        unique.append(item)

    return {
        "tournament_id": tournament_id,
        "encoded_tournament_id": encoded_tournament_id,
        "season_urls": unique,
    }


def infer_season_from_url(page_url: str) -> str:
    match = re.search(r"-(\d{4})/results/?", page_url)
    if match:
        return match.group(1)
    return ""


def parse_competition_meta_from_url(page_url: str) -> tuple[str, str, str]:
    parts = [part for part in urlparse(page_url).path.split("/") if part]
    # Typical OddsPortal results URL shape:
    # /<sport>/<country-or-region>/<tournament>/results/
    if len(parts) >= 4 and parts[3] == "results":
        return parts[0], parts[1], parts[2]
    if len(parts) >= 3:
        return parts[0], parts[1], parts[2]
    return "", "", ""


def parse_tournament_meta_from_url(page_url: str) -> tuple[str, str]:
    _, country_slug, tournament_slug = parse_competition_meta_from_url(page_url)
    return country_slug, tournament_slug


def parse_countries_filter(raw: str) -> set[str]:
    values = [item.strip().lower() for item in raw.split(",")]
    return {value for value in values if value}


def fetch_sitemap_urls(sitemap_url: str) -> list[str]:
    session = requests.Session()
    session.trust_env = False
    response = session.get(sitemap_url, headers={"User-Agent": USER_AGENT}, timeout=40)
    response.raise_for_status()

    root = ET.fromstring(response.text)
    urls: list[str] = []
    for node in root.iter():
        if node.tag.endswith("loc") and node.text:
            urls.append(node.text.strip())
    return urls


def is_major_tournament_slug(slug: str) -> bool:
    return NON_MAJOR_TOURNAMENT_RE.search(slug) is None


def discover_football_results_urls(args: argparse.Namespace) -> list[str]:
    if args.include_nonmajor:
        sitemap_urls = fetch_sitemap_urls(args.football_sitemap_url)
        source_label = args.football_sitemap_url
    else:
        raw_major_urls = fetch_sitemap_urls(FOOTBALL_MAJOR_TOURNAMENT_SITEMAP_URL)
        sitemap_urls = []
        for raw_url in raw_major_urls:
            if "/football/" not in raw_url:
                continue
            base = raw_url.rstrip("/")
            sitemap_urls.append(f"{base}/results/")
        source_label = FOOTBALL_MAJOR_TOURNAMENT_SITEMAP_URL

    # Dedupe while preserving order.
    unique_sitemap_urls: list[str] = []
    seen_urls: set[str] = set()
    for item in sitemap_urls:
        normalized = normalize_results_url(item)
        if normalized in seen_urls:
            continue
        seen_urls.add(normalized)
        unique_sitemap_urls.append(normalized)

    countries_filter = parse_countries_filter(args.countries)
    include_nonmajor = args.include_nonmajor
    include_slug_re = (
        re.compile(args.include_slug_regex, re.IGNORECASE)
        if args.include_slug_regex.strip()
        else None
    )
    exclude_slug_re = (
        re.compile(args.exclude_slug_regex, re.IGNORECASE)
        if args.exclude_slug_regex.strip()
        else None
    )

    grouped: dict[str, list[str]] = {}
    country_order: list[str] = []
    filtered_out_nonmajor = 0
    filtered_out_by_include = 0
    filtered_out_by_exclude = 0

    for url in unique_sitemap_urls:
        country_slug, tournament_slug = parse_tournament_meta_from_url(url)
        if not country_slug or not tournament_slug:
            continue
        if countries_filter and country_slug not in countries_filter:
            continue
        if include_slug_re is not None and include_slug_re.search(tournament_slug) is None:
            filtered_out_by_include += 1
            continue
        if exclude_slug_re is not None and exclude_slug_re.search(tournament_slug) is not None:
            filtered_out_by_exclude += 1
            continue
        if not include_nonmajor and not is_major_tournament_slug(tournament_slug):
            filtered_out_nonmajor += 1
            continue
        if country_slug not in grouped:
            grouped[country_slug] = []
            country_order.append(country_slug)
        grouped[country_slug].append(url)

    selected: list[str] = []
    per_country_limit = args.major_per_country
    for country_slug in country_order:
        country_urls = grouped[country_slug]
        if per_country_limit > 0:
            country_urls = country_urls[:per_country_limit]
        selected.extend(country_urls)

    if args.max_tournaments > 0:
        selected = selected[: args.max_tournaments]

    print(f"Sitemap source: {source_label}")
    print(f"Football sitemap URLs: {len(unique_sitemap_urls)}")
    print(f"Countries selected: {len(grouped)}")
    if not include_nonmajor:
        print(f"Filtered out non-major tournaments: {filtered_out_nonmajor}")
    if include_slug_re is not None:
        print(f"Filtered out by include regex: {filtered_out_by_include}")
    if exclude_slug_re is not None:
        print(f"Filtered out by exclude regex: {filtered_out_by_exclude}")
    print(f"Tournaments selected: {len(selected)}")

    return selected


def discover_hockey_results_urls(args: argparse.Namespace) -> list[str]:
    sitemap_urls = fetch_sitemap_urls(args.hockey_sitemap_url)
    source_label = args.hockey_sitemap_url

    unique_sitemap_urls: list[str] = []
    seen_urls: set[str] = set()
    for item in sitemap_urls:
        normalized = normalize_results_url(item)
        if normalized in seen_urls:
            continue
        seen_urls.add(normalized)
        unique_sitemap_urls.append(normalized)

    countries_filter = parse_countries_filter(args.countries)
    include_slug_re = (
        re.compile(args.include_slug_regex, re.IGNORECASE)
        if args.include_slug_regex.strip()
        else None
    )
    exclude_slug_re = (
        re.compile(args.exclude_slug_regex, re.IGNORECASE)
        if args.exclude_slug_regex.strip()
        else None
    )

    grouped: dict[str, list[str]] = {}
    country_order: list[str] = []
    filtered_out_by_include = 0
    filtered_out_by_exclude = 0

    for url in unique_sitemap_urls:
        sport_slug, country_slug, tournament_slug = parse_competition_meta_from_url(url)
        if sport_slug != "hockey" or not country_slug or not tournament_slug:
            continue
        if countries_filter and country_slug not in countries_filter:
            continue
        if include_slug_re is not None and include_slug_re.search(tournament_slug) is None:
            filtered_out_by_include += 1
            continue
        if exclude_slug_re is not None and exclude_slug_re.search(tournament_slug) is not None:
            filtered_out_by_exclude += 1
            continue

        if country_slug not in grouped:
            grouped[country_slug] = []
            country_order.append(country_slug)
        grouped[country_slug].append(url)

    selected: list[str] = []
    per_country_limit = args.major_per_country
    for country_slug in country_order:
        country_urls = grouped[country_slug]
        if per_country_limit > 0:
            country_urls = country_urls[:per_country_limit]
        selected.extend(country_urls)

    if args.max_tournaments > 0:
        selected = selected[: args.max_tournaments]

    print(f"Sitemap source: {source_label}")
    print(f"Hockey sitemap URLs: {len(unique_sitemap_urls)}")
    print(f"Countries selected: {len(grouped)}")
    if include_slug_re is not None:
        print(f"Filtered out by include regex: {filtered_out_by_include}")
    if exclude_slug_re is not None:
        print(f"Filtered out by exclude regex: {filtered_out_by_exclude}")
    print(f"Tournaments selected: {len(selected)}")

    return selected


def extract_rows(node: Any) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            rows = value.get("rows")
            if isinstance(rows, list):
                candidates = [
                    row
                    for row in rows
                    if isinstance(row, dict)
                    and "home-name" in row
                    and "away-name" in row
                ]
                if candidates:
                    collected.extend(candidates)
            for sub in value.values():
                walk(sub)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(node)
    return collected


def extract_odds_1_2(row: dict[str, Any]) -> tuple[float | None, float | None]:
    odds = row.get("odds")
    if not isinstance(odds, list) or not odds:
        return None, None

    cols = [part.strip() for part in str(row.get("cols", "")).split("|") if part.strip()]

    def avg(item: Any) -> float | None:
        if not isinstance(item, dict):
            return None
        value = item.get("avgOdds")
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    if cols:
        idx_1 = cols.index("1") if "1" in cols else None
        idx_2 = cols.index("2") if "2" in cols else None
        odd_1 = avg(odds[idx_1]) if idx_1 is not None and idx_1 < len(odds) else None
        odd_2 = avg(odds[idx_2]) if idx_2 is not None and idx_2 < len(odds) else None
        if odd_1 is not None or odd_2 is not None:
            return odd_1, odd_2

    flat = [avg(item) for item in odds]
    flat = [value for value in flat if value is not None]
    if len(flat) >= 2:
        return flat[0], flat[-1]
    if len(flat) == 1:
        return flat[0], None
    return None, None


def parse_winner(row: dict[str, Any]) -> str | None:
    home_name = row.get("home-name")
    away_name = row.get("away-name")

    # Prefer explicit winner flags when available.
    if row.get("home-winner") is True:
        return str(home_name)
    if row.get("away-winner") is True:
        return str(away_name)

    home_score = parse_score_int(row.get("homeResult"))
    away_score = parse_score_int(row.get("awayResult"))
    if home_score is None or away_score is None:
        result = str(row.get("result", ""))
        match = re.search(r"(\d+)\s*:\s*(\d+)", result)
        if match:
            home_score = int(match.group(1))
            away_score = int(match.group(2))

    if home_score is None or away_score is None:
        return None
    if home_score > away_score:
        return str(home_name)
    if away_score > home_score:
        return str(away_name)
    return "draw"


def parse_date(row: dict[str, Any]) -> str:
    timestamp = safe_int(row.get("date-start-timestamp"))
    if timestamp is not None:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return html.unescape(str(row.get("date-start-base", ""))).replace("\xa0", " ").strip()


def row_matches_target(
    row: dict[str, Any], target_tournament_id: int | None, target_slug: str
) -> bool:
    row_tournament_id = safe_int(row.get("tournament-id"))
    if row_tournament_id is None:
        row_tournament_id = safe_int(row.get("tournament_id"))

    row_url = str(row.get("url", ""))

    if target_tournament_id is not None and row_tournament_id == target_tournament_id:
        return True
    if target_slug and target_slug in row_url:
        return True
    if target_tournament_id is None and not target_slug:
        return True
    return False


def extract_code_from_row(row: dict[str, Any]) -> str | None:
    code = row.get("encodeEventId")
    if isinstance(code, str) and code:
        return code

    row_url = str(row.get("url", ""))
    match = re.search(r"-([A-Za-z0-9]{8})/$", row_url)
    if match:
        return match.group(1)
    return None


def collect_visible_rows_from_html(
    page_html: str,
    target_slug: str,
    all_rows_by_id: dict[int, dict[str, Any]],
    all_rows_by_code: dict[str, dict[str, Any]],
    selected_rows_by_id: dict[int, dict[str, Any]],
) -> int:
    before = len(selected_rows_by_id)

    visible_ids: set[int] = set()
    # Don't rely on tournament slug here:
    # OddsPortal can render event links with a slightly different URL shape across pages.
    visible_codes = set(re.findall(r"-([A-Za-z0-9]{8})/", page_html))

    for code in visible_codes:
        row = all_rows_by_code.get(code)
        if not row:
            continue
        row_id = safe_int(row.get("id"))
        if row_id is not None:
            visible_ids.add(row_id)

    # Fallback: match full row URL in rendered HTML.
    if not visible_ids:
        for row_id, row in all_rows_by_id.items():
            row_url = str(row.get("url", ""))
            if row_url and row_url in page_html:
                visible_ids.add(row_id)

    for row_id in visible_ids:
        selected_rows_by_id[row_id] = all_rows_by_id[row_id]

    return len(selected_rows_by_id) - before


async def dismiss_cookie_banner(page: Any) -> None:
    selectors = [
        "button:has-text('Accept all')",
        "button:has-text('Allow all')",
        "button:has-text('I Accept')",
        "button:has-text('Accept')",
    ]
    for selector in selectors:
        locator = page.locator(selector)
        if await locator.count() > 0 and await locator.first.is_visible():
            try:
                await locator.first.click(timeout=1000)
                return
            except Exception:
                continue


async def click_show_more(page: Any, max_clicks: int = 30) -> None:
    selectors = [
        "button:has-text('Show more')",
        "button:has-text('Load more')",
        "a:has-text('Show more')",
        "a:has-text('Load more')",
    ]
    for _ in range(max_clicks):
        clicked = False
        for selector in selectors:
            locator = page.locator(selector)
            if await locator.count() > 0 and await locator.first.is_visible():
                try:
                    await locator.first.click()
                    await page.wait_for_timeout(1200)
                    clicked = True
                    break
                except Exception:
                    continue
        if not clicked:
            break


async def open_page_number(page: Any, base_url: str, page_number: int, timeout_ms: int) -> None:
    if page_number <= 1:
        await page.goto(build_page_url(base_url, 1), wait_until="networkidle", timeout=timeout_ms)
        return

    target_hash = f"#/page/{page_number}/"
    selectors = [
        f"a[href$='{target_hash}']",
        f"a[href*='{target_hash}']",
        f"[data-page='{page_number}']",
        f"[data-pagenumber='{page_number}']",
    ]

    clicked = False
    for selector in selectors:
        locator = page.locator(selector)
        if await locator.count() > 0 and await locator.first.is_visible():
            try:
                await locator.first.click(timeout=1500)
                clicked = True
                break
            except Exception:
                continue

    if not clicked:
        # Fallback for hash-router pagination without explicit anchor elements.
        await page.evaluate(
            """(targetHash) => {
                if (window.location.hash !== targetHash) {
                    window.location.hash = targetHash;
                }
                window.dispatchEvent(new HashChangeEvent("hashchange"));
            }""",
            target_hash,
        )

    try:
        await page.wait_for_function(
            "(targetHash) => window.location.hash === targetHash",
            target_hash,
            timeout=5000,
        )
    except Exception:
        pass

    await page.wait_for_timeout(1200)


def normalize_results_url(url: str) -> str:
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    if parsed.query:
        base += f"?{parsed.query}"
    return base


def build_page_url(base_url: str, page_number: int) -> str:
    if page_number <= 1:
        return base_url
    return f"{base_url}#/page/{page_number}/"


async def detect_max_page(page: Any) -> int:
    html_content = await page.content()
    numbers = [int(x) for x in re.findall(r"#/page/(\d+)/", html_content)]
    return max(numbers) if numbers else 1


async def run_parser(
    args: argparse.Namespace, page_url: str | None = None, season_label: str | None = None
) -> list[dict[str, Any]]:
    page_url = page_url or args.url
    config = extract_page_config(page_url)
    target_tournament_id = config.get("tournament_id")
    encoded_tournament_id = config.get("encoded_tournament_id")
    base_url = normalize_results_url(page_url)

    season = season_label or infer_season_from_url(page_url)
    log_prefix = f"[{season}] " if season else ""
    sport_slug, country_slug, tournament_slug = parse_competition_meta_from_url(page_url)

    path_parts = [part for part in urlparse(page_url).path.split("/") if part]
    target_slug = path_parts[2] if len(path_parts) >= 3 else ""

    rows_by_id: dict[int, dict[str, Any]] = {}
    all_rows_by_id: dict[int, dict[str, Any]] = {}
    all_rows_by_code: dict[str, dict[str, Any]] = {}
    pending_tasks: set[asyncio.Task[Any]] = set()
    api_pages_hint = 1
    api_total_hint: int | None = None
    api_page_size_hint = 1

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not args.headful)
        context = await browser.new_context(user_agent=USER_AGENT)
        page = await context.new_page()

        async def process_response(response: Any, eval_page: Any) -> None:
            nonlocal api_pages_hint
            nonlocal api_total_hint
            nonlocal api_page_size_hint
            url = response.url
            if "/ajax-" not in url and "/api/" not in url:
                return
            if encoded_tournament_id and encoded_tournament_id not in url and "archive" not in url:
                return

            try:
                text = (await response.text()).strip()
            except Exception:
                return

            if not text or text.startswith("URL:"):
                return

            raw_payloads: list[str] = [text]
            if re.fullmatch(r"[A-Za-z0-9+/=_-]+", text) and len(text) > 80:
                decrypted = await eval_page.evaluate(DECRYPT_JS, text)
                if decrypted:
                    raw_payloads.append(decrypted)

            for raw in raw_payloads:
                raw = raw.strip()
                if not raw.startswith("{"):
                    continue
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                # Many OddsPortal payloads have shape: {"d": {"total": X, "rows": [...]}}.
                # This gives a reliable page count hint even when DOM pagination is not fully visible.
                d = data.get("d") if isinstance(data, dict) else None
                rows_in_payload = extract_rows(data)
                matching_rows = [
                    row
                    for row in rows_in_payload
                    if row_matches_target(row, target_tournament_id, target_slug)
                ]

                if isinstance(d, dict):
                    total = safe_int(d.get("total"))
                    if total and matching_rows:
                        if api_total_hint is None or total > api_total_hint:
                            api_total_hint = total
                            print(f"{log_prefix}Found matches (API total hint): {api_total_hint}")

                        if len(matching_rows) > api_page_size_hint:
                            api_page_size_hint = len(matching_rows)
                        inferred_pages = (total + api_page_size_hint - 1) // api_page_size_hint
                        if inferred_pages > api_pages_hint:
                            api_pages_hint = inferred_pages
                            print(f"{log_prefix}Found pages (API hint): {api_pages_hint}")

                for row in matching_rows:
                    row_id = safe_int(row.get("id"))
                    if row_id is None:
                        continue
                    all_rows_by_id[row_id] = row
                    code = extract_code_from_row(row)
                    if code:
                        all_rows_by_code[code] = row

        def bind_response_handler(eval_page: Any):
            def on_response(response: Any) -> None:
                task = asyncio.create_task(process_response(response, eval_page))
                pending_tasks.add(task)
                task.add_done_callback(lambda t: pending_tasks.discard(t))

            return on_response

        on_response = bind_response_handler(page)
        page.on("response", on_response)

        await open_page_number(page, base_url, 1, args.timeout_ms)
        await dismiss_cookie_banner(page)
        await page.wait_for_timeout(1500)
        if pending_tasks:
            await asyncio.gather(*list(pending_tasks), return_exceptions=True)

        max_page_hint = await detect_max_page(page)
        max_page = max(max_page_hint, api_pages_hint)
        print(f"{log_prefix}Found pages (DOM hint): {max_page_hint}")
        print(f"{log_prefix}Found pages (effective): {max_page}")

        max_page = max(1, min(max_page, args.max_pages))
        page_num = 1
        while page_num <= max_page:
            if page_num == 1:
                active_page = page
            else:
                active_page = await context.new_page()
                active_on_response = bind_response_handler(active_page)
                active_page.on("response", active_on_response)
                await active_page.goto(
                    build_page_url(base_url, page_num),
                    wait_until="networkidle",
                    timeout=args.timeout_ms,
                )
                await active_page.wait_for_timeout(1800)

            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            page_html = await active_page.content()
            new_rows = collect_visible_rows_from_html(
                page_html, target_slug, all_rows_by_id, all_rows_by_code, rows_by_id
            )
            print(f"{log_prefix}Buffered matches from API: {len(all_rows_by_id)}")
            current_hash = await active_page.evaluate("() => window.location.hash")
            print(f"{log_prefix}Current hash: {current_hash}")
            print(f"{log_prefix}Scanned page {page_num}, new matches: {new_rows}")

            if page_num > 1:
                await active_page.close()

            page_num += 1

        await context.close()
        await browser.close()

    source_rows = all_rows_by_id if all_rows_by_id else rows_by_id
    print(f"{log_prefix}Total buffered tournament matches: {len(source_rows)}")

    parsed: list[dict[str, Any]] = []
    missing_winner = 0
    for row in source_rows.values():
        winner = parse_winner(row)
        if winner is None:
            missing_winner += 1
            winner = "unknown"

        odd_1, odd_2 = extract_odds_1_2(row)
        parsed.append(
            {
                "sport": sport_slug,
                "country": country_slug,
                "tournament": tournament_slug,
                "tournament_url": base_url,
                "season": season,
                "date": parse_date(row),
                "team_1": str(row.get("home-name", "")),
                "team_2": str(row.get("away-name", "")),
                "odd_team_1_win": odd_1,
                "odd_team_2_win": odd_2,
                "winner": winner,
            }
        )

    parsed.sort(key=lambda item: item["date"])
    print(f"{log_prefix}Rows without winner info: {missing_winner}")
    return parsed


def write_csv(path: str, rows: list[dict[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "sport",
                "country",
                "tournament",
                "tournament_url",
                "season",
                "date",
                "team_1",
                "team_2",
                "odd_team_1_win",
                "odd_team_2_win",
                "winner",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)


async def async_main() -> None:
    args = parse_args()
    if args.all_hockey:
        targets = discover_hockey_results_urls(args)
        if not targets:
            raise RuntimeError("No tournaments discovered for --all-hockey.")
        if len(targets) > 50:
            print(
                "Large parsing job detected. This can take many hours depending on "
                "timeouts/pages/network speed."
            )

        all_rows: list[dict[str, Any]] = []
        failed = 0
        for idx, tournament_url in enumerate(targets, start=1):
            country_slug, tournament_slug = parse_tournament_meta_from_url(tournament_url)
            print(
                f"=== Tournament {idx}/{len(targets)}: "
                f"{country_slug}/{tournament_slug} ({tournament_url})"
            )
            try:
                if args.all_years:
                    cfg = extract_page_config(tournament_url)
                    season_targets = cfg.get("season_urls") or [
                        {
                            "year": infer_season_from_url(tournament_url),
                            "url": normalize_results_url(tournament_url),
                        }
                    ]
                    for season_target in season_targets:
                        season_year = season_target.get("year", "")
                        season_url = season_target.get("url", tournament_url)
                        season_rows = await run_parser(
                            args, page_url=season_url, season_label=season_year
                        )
                        all_rows.extend(season_rows)
                else:
                    tournament_rows = await run_parser(args, page_url=tournament_url)
                    all_rows.extend(tournament_rows)
            except Exception as exc:
                failed += 1
                print(f"[WARN] Failed tournament {tournament_url}: {exc}")

        all_rows.sort(
            key=lambda item: (
                item.get("sport", ""),
                item.get("country", ""),
                item.get("tournament", ""),
                item.get("season", ""),
                item.get("date", ""),
            )
        )
        write_csv(args.output, all_rows)
        print(
            f"Saved {len(all_rows)} matches from {len(targets) - failed} tournaments "
            f"(failed: {failed}) to {args.output}"
        )
    elif args.all_football:
        targets = discover_football_results_urls(args)
        if not targets:
            raise RuntimeError("No tournaments discovered for --all-football.")
        if len(targets) > 50:
            print(
                "Large parsing job detected. This can take many hours depending on "
                "timeouts/pages/network speed."
            )

        all_rows: list[dict[str, Any]] = []
        failed = 0
        for idx, tournament_url in enumerate(targets, start=1):
            country_slug, tournament_slug = parse_tournament_meta_from_url(tournament_url)
            print(
                f"=== Tournament {idx}/{len(targets)}: "
                f"{country_slug}/{tournament_slug} ({tournament_url})"
            )
            try:
                if args.all_years:
                    cfg = extract_page_config(tournament_url)
                    season_targets = cfg.get("season_urls") or [
                        {
                            "year": infer_season_from_url(tournament_url),
                            "url": normalize_results_url(tournament_url),
                        }
                    ]
                    for season_target in season_targets:
                        season_year = season_target.get("year", "")
                        season_url = season_target.get("url", tournament_url)
                        season_rows = await run_parser(
                            args, page_url=season_url, season_label=season_year
                        )
                        all_rows.extend(season_rows)
                else:
                    tournament_rows = await run_parser(args, page_url=tournament_url)
                    all_rows.extend(tournament_rows)
            except Exception as exc:
                failed += 1
                print(f"[WARN] Failed tournament {tournament_url}: {exc}")

        all_rows.sort(
            key=lambda item: (
                item.get("sport", ""),
                item.get("country", ""),
                item.get("tournament", ""),
                item.get("season", ""),
                item.get("date", ""),
            )
        )
        write_csv(args.output, all_rows)
        print(
            f"Saved {len(all_rows)} matches from {len(targets) - failed} tournaments "
            f"(failed: {failed}) to {args.output}"
        )
    elif args.all_years:
        cfg = extract_page_config(args.url)
        targets = cfg.get("season_urls") or []
        if not targets:
            targets = [{"year": infer_season_from_url(args.url), "url": normalize_results_url(args.url)}]

        all_rows: list[dict[str, Any]] = []
        print(f"Parsing seasons: {', '.join(t['year'] or '?' for t in targets)}")
        for target in targets:
            year = target.get("year", "")
            url = target.get("url", args.url)
            print(f"=== Season {year or '?'}: {url}")
            season_rows = await run_parser(args, page_url=url, season_label=year)
            all_rows.extend(season_rows)

        all_rows.sort(key=lambda item: (item.get("season", ""), item.get("date", "")))
        write_csv(args.output, all_rows)
        print(f"Saved {len(all_rows)} matches across {len(targets)} seasons to {args.output}")
    else:
        rows = await run_parser(args)
        write_csv(args.output, rows)
        print(f"Saved {len(rows)} matches to {args.output}")


if __name__ == "__main__":
    asyncio.run(async_main())
