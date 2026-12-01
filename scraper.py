"""
Velocitry Price Scraper
-----------------------
Runs daily via GitHub Actions.
Fetches the lowest current UK price for each product from PCPartPicker UK,
then updates benchmarks.json with the new prices.

STATUS 2026-07-25: THE PRICE SOURCE IS OFFLINE.
PCPartPicker no longer returns results to plain HTTP clients - search pages come
back with zero results, and category pages render prices client-side via XHR.
Verified by hand: every daily run for the fortnight to 2026-07-24 changed only
the file's date stamp, not a single price, while the website advertised
"updated daily". The run now records prices_verified / price_source_ok honestly
and refuses to claim freshness it does not have.

Replacing the source (in rough order of preference):
  1. eBay Browse API - free, ideal for the used-market prices most of this
     dataset needs, and an affiliate programme exists.
  2. Amazon Product Advertising API - needs Associates approval (which needs
     qualifying sales first), but pairs with the affiliate plan.
  3. Retailer affiliate feeds via Awin (Scan, Overclockers, Ebuyer) - product
     feeds with prices, licensed rather than scraped.
  4. Headless browser against PCPartPicker - works technically, but it is
     deliberate anti-bot evasion and their ToS forbids it. Not recommended.

How it works:
1. Load benchmarks.json
2. For each product, search PCPartPicker UK using the 'pcpartpicker_search' field
3. Parse the first price result from the search page
4. If a valid price is found, update price_gbp and recalculate price_perf_ratio
5. Update the _meta.last_updated timestamp
6. Save the updated benchmarks.json back to disk
"""

import json
import sys
import time
import re
import logging
from datetime import datetime, timezone

import requests

import ebay_prices
from bs4 import BeautifulSoup

# ── Setup logging so we can see what's happening in GitHub Actions logs ──────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s"
)
log = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────
BENCHMARKS_FILE = "benchmarks.json"

# Pretend to be a regular browser — PCPartPicker blocks plain Python requests
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Wait between requests so we don't hammer PCPartPicker
REQUEST_DELAY_SECONDS = 0.3

# If a price moves by more than this percentage, flag it in the logs as unusual
SANITY_CHECK_PCT = 40


# ── Helper: fetch a URL safely ───────────────────────────────────────────────
def fetch(url: str) -> str | None:
    """Fetch a URL and return the HTML text, or None on failure."""
    try:
        response = requests.get(url, headers=HEADERS, timeout=15)
        response.raise_for_status()
        return response.text
    except requests.RequestException as e:
        log.warning(f"  Request failed for {url}: {e}")
        return None


# ── Product matching ─────────────────────────────────────────────────────────
# A search page lists many products. Taking the cheapest price anywhere on the
# page silently returns the price of a DIFFERENT product - that is how a 64GB
# DDR4 kit ended up listed at the price of a 16GB one. Every candidate price
# must therefore be tied to a result whose title actually matches the query.

# Tokens that carry identity: capacities, speeds, model numbers (anything with a
# digit), plus a few distinguishing words. Marketing words are ignored.
_NOISE = {
    "gb", "tb", "mhz", "cl", "ddr", "ddr3", "ddr4", "ddr5", "kit", "memory", "ram",
    "ssd", "nvme", "m", "pcie", "gen", "desktop", "graphics", "card", "gpu", "cpu",
    "processor", "series", "edition", "gaming", "amd", "intel", "nvidia", "geforce",
    "radeon", "core", "ryzen",
}


def identity_tokens(text: str) -> set:
    """Tokens that identify a specific product (model numbers, capacities, speeds)."""
    raw = re.findall(r"[a-z0-9]+", text.lower())
    tokens = set()
    for t in raw:
        if t in _NOISE:
            continue
        if any(ch.isdigit() for ch in t):
            tokens.add(t)
    # Capacity/speed written as "32 GB" or "6000 MHz" collapses to just the number,
    # which is already captured above.
    return tokens


def result_matches(title: str, query: str) -> bool:
    """True if a search-result title plausibly IS the product we searched for.

    Requires every identity token in the query (model numbers, capacity, speed)
    to appear in the title. Conservative by design: a missed match costs one
    stale price, a false match publishes a wrong one.
    """
    q = identity_tokens(query)
    if not q:
        return True                      # nothing distinctive to check against
    t = identity_tokens(title)
    return q.issubset(t)


def extract_price(html: str, query: str = "") -> float | None:
    """
    Parse PCPartPicker search results and return the lowest price in GBP for a
    result that MATCHES `query`. Returns None if nothing matches - callers keep
    the previous price rather than publishing a wrong one.
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = []          # (price, title) for results whose title matches

    # Each search result is a block containing a title link and a price.
    result_selectors = [
        "li.search-result",
        "li.search-result--block",
        "div.search-result",
        "tr.tr__product",
    ]
    blocks = []
    for sel in result_selectors:
        blocks = soup.select(sel)
        if blocks:
            break

    for block in blocks:
        title_el = block.select_one(
            "p.search-result__title, a.search-result__link, div.search-result__title, "
            "td.td__name, a[href*='/product/']"
        )
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title:
            continue
        block_text = block.get_text(" ", strip=True)
        for m in re.finditer(r"£([\d,]+\.?\d*)", block_text):
            try:
                price = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if not (5 < price < 10000):
                continue
            if query and not result_matches(title, query):
                continue
            candidates.append((price, title))

    if candidates:
        price, title = min(candidates, key=lambda c: c[0])
        log.info(f"    matched: {title[:70]} -> £{price}")
        return price

    if blocks:
        # We could read the page but nothing matched the query - report it rather
        # than falling back to an unrelated price.
        log.warning("    no result on the page matched the product name")
        return None

    # Markup changed (no recognisable result blocks). Do not guess a price from
    # loose text: that is precisely the failure mode this function exists to stop.
    log.warning("    could not parse search results (markup may have changed)")
    return None


MIN_GROUP_FOR_BANDS = 8

RATIO_SPEC = {
    "gpus": ("avg_fps_1080p", 100),
    "cpus": ("avg_fps", 100),
    "rams": ("performance_score", 10),
    "ssds": ("performance_score", 100),
}


def value_ratio(category: str, product: dict):
    """Value metric for one product, matching the column label on velocitry.app.

    GPU and CPU columns are labelled "FPS per £100" and must therefore be
    computed from frames per second, not from performance_score. RAM is
    labelled "Score per £10". Computing every category from performance_score
    made the GPU and CPU columns show a figure roughly 2.1x smaller than the
    FPS-per-£100 they claimed to be.
    """
    key, scale = RATIO_SPEC.get(category, ("performance_score", 100))
    numerator = product.get(key)
    price = product.get("price_gbp")
    if not numerator or not price:
        return None
    return round(numerator / price * scale, 1)


# ── Percentile labelling ─────────────────────────────────────────────────────
def relabel_all(data: dict) -> None:
    """Assign pp_label per category by percentile of price/performance ratio.

    Top 25% = Excellent, next 40% = Good, rest = Fair. Percentiles self-calibrate
    as prices move, unlike fixed cut-offs. Parts that are not sold separately
    (laptop and integrated silicon) keep a label of "n/a" and are excluded from
    the percentile bands, since a value rating for something nobody can buy on
    its own is meaningless and skews the thresholds for parts that can.

    Bands are computed within an availability group rather than across the whole
    category. Ten-year-old used cards have enormous frames-per-pound and were
    setting the bar for everything, so the best card you could actually buy new
    read "Fair". "Excellent" now means excellent for the market you are shopping
    in. Groups smaller than MIN_GROUP_FOR_BANDS fall back to the category bands,
    because a percentile over four items is noise.
    """
    for category, products in data.items():
        if category.startswith("_") or not isinstance(products, list):
            continue
        scored = []
        for p in products:
            ratio = value_ratio(category, p)
            if ratio is None:
                continue
            p["price_perf_ratio"] = ratio
            if p.get("availability") != "not_sold_separately":
                scored.append(p)

        groups = {}
        for p in scored:
            groups.setdefault(p.get("availability", "used_only"), []).append(p)
        ratios = sorted((p["price_perf_ratio"] for p in scored), reverse=True)
        if not ratios:
            continue

        def bands(values):
            ordered = sorted(values, reverse=True)
            return (ordered[max(0, int(len(ordered) * 0.25) - 1)],
                    ordered[max(0, int(len(ordered) * 0.65) - 1)])

        overall = bands(ratios)
        per_group = {
            avail: bands([p["price_perf_ratio"] for p in items])
            for avail, items in groups.items()
            if len(items) >= MIN_GROUP_FOR_BANDS
        }

        for p in products:
            r = p.get("price_perf_ratio")
            if r is None or p.get("availability") == "not_sold_separately":
                p["pp_label"] = "n/a"
                continue
            top, mid = per_group.get(p.get("availability", "used_only"), overall)
            p["pp_label"] = "Excellent" if r >= top else "Good" if r >= mid else "Fair"

        for avail, (top, mid) in sorted(per_group.items()):
            log.info(f"  Relabelled {category} [{avail}]: Excellent >= {top}, Good >= {mid}")
        if not per_group:
            log.info(f"  Relabelled {category}: Excellent >= {overall[0]}, Good >= {overall[1]}")


# ── Main update function ─────────────────────────────────────────────────────
def write_report(rows: list) -> None:
    """CSV of new vs used per part, for checking the numbers by eye."""
    import csv
    with open("price_report.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["category", "name", "new_p25", "new_n", "used_p25", "used_n",
                    "used_vs_new_pct", "new_median", "used_median", "old_price"])
        for cat, name, new, used, old in rows:
            pct = round(used["price"] / new["price"] * 100) if new and used else ""
            w.writerow([cat, name,
                        new["price"] if new else "", new["n"] if new else 0,
                        used["price"] if used else "", used["n"] if used else 0,
                        pct,
                        new["median"] if new else "", used["median"] if used else "",
                        old or ""])
    log.info("Wrote price_report.csv (%d rows)", len(rows))


def update_prices() -> bool:
    # Load current benchmarks.json
    log.info(f"Loading {BENCHMARKS_FILE}")
    with open(BENCHMARKS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    token = ebay_prices.get_token()
    if not token:
        log.error(
            "No eBay credentials. Set EBAY_APP_ID and EBAY_CERT_ID (repository "
            "secrets in CI) or no price can be verified."
        )

    updated_count  = 0
    failed_count   = 0
    unchanged_count = 0
    skipped_legacy = 0
    report_rows    = []

    # Loop through every category (gpus, cpus, rams)
    for category_name, products in data.items():

        # Skip the _meta block — it's not a list of products
        if category_name.startswith("_"):
            continue

        log.info(f"\n── Category: {category_name.upper()} ({len(products)} products) ──")

        for product in products:
            name         = product.get("name", "Unknown")
            search_query = product.get("ebay_search") or product.get("pcpartpicker_search", name)
            old_price    = product.get("price_gbp")
            availability = product.get("availability", "used_only")

            # Laptop and integrated silicon is not sold as a part. eBay does list
            # pulled chips, but a price for one is not a price a buyer could act
            # on, so these keep their estimate and their "n/a" value label.
            if availability == "not_sold_separately":
                log.info(f"  – Skipping (not sold separately): {name}")
                skipped_legacy += 1
                continue

            # Every part is priced on BOTH markets, so the site can show what it
            # costs new against what it goes for used. Discontinued parts will
            # usually find no new listings, which is fine: that side stays empty.
            log.info(f"  Checking: {name}")
            quotes = {}
            for cond in ("new", "used"):
                quotes[cond] = ebay_prices.lookup(search_query, cond, result_matches, token,
                                                  category=category_name)
                time.sleep(REQUEST_DELAY_SECONDS)

            # A "new" price far below the used one is accessories that slipped
            # through; far above it is scalper stock. Neither is a real new price.
            if quotes["new"] and quotes["used"]:
                ratio = quotes["new"]["price"] / quotes["used"]["price"]
                if not 0.8 <= ratio <= 2.5:
                    log.info(f"    new price rejected (new/used = {ratio:.2f})")
                    quotes["new"] = None

            for cond in ("new", "used"):
                q = quotes[cond]
                product[f"price_{cond}_gbp"] = q["price"] if q else None
                product[f"price_{cond}_listings"] = q["n"] if q else 0
            report_rows.append((category_name, name, quotes["new"], quotes["used"], old_price))

            # The headline price is the USED price for now. eBay "new" listings
            # for current parts are mostly scalper stock (an RTX 5090 at ~£7k in
            # the 1 Dec 2026 test run), so new prices are stored for comparison
            # but not shown until a retailer feed (Awin) supplies real ones.
            primary = quotes["used"]
            if primary is None:
                failed_count += 1
                continue
            new_price = primary["price"]
            product["price_source"] = "ebay_new" if primary is quotes["new"] else "ebay_used"

            # Sanity check — flag if price changed by more than SANITY_CHECK_PCT%
            if old_price:
                change_pct = abs(new_price - old_price) / old_price * 100
                if change_pct > SANITY_CHECK_PCT:
                    log.warning(
                        f"  ⚠ Large price change for {name}: "
                        f"£{old_price} → £{new_price} ({change_pct:.1f}%)"
                    )

            product["price_is_estimate"] = False

            # Update only if price changed
            if new_price != old_price:
                product["price_gbp"] = new_price

                # Recalculate price/performance ratio. Labels are NOT set here -
                # they are assigned by percentile across the whole category once
                # all prices are in (see relabel_all below). Fixed cut-offs made
                # ~97% of parts "Excellent" once cheap used hardware was added.
                ratio = value_ratio(category_name, product)
                if ratio is not None:
                    product["price_perf_ratio"] = ratio

                log.info(f"  ✓ Updated: £{old_price} → £{new_price}")
                updated_count += 1
            else:
                log.info(f"  – No change: £{new_price}")
                unchanged_count += 1


    write_report(report_rows)

    # Re-assign price/performance labels by percentile within each category, so
    # the labels stay meaningful as prices move.
    relabel_all(data)

    # Honesty about freshness. The old behaviour stamped today's date on the file
    # even when every single lookup failed, so the site advertised "updated
    # today" over prices that had not moved in weeks. Only record a verification
    # date when prices were actually confirmed against the source.
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    meta = data["_meta"]
    verified_anything = bool(updated_count or unchanged_count)
    # NOTE: deliberately NOT writing a per-run timestamp into the committed file.
    # Doing so changed the file every day even when zero prices were fetched, so
    # the Action committed and republished daily forever, and the site looked
    # freshly updated when nothing had happened. Run time belongs in the log.
    if verified_anything:
        meta["prices_verified"] = today
        meta["price_source_ok"] = True
    else:
        meta["price_source_ok"] = False
        log.error(
            "PRICE SOURCE FAILED: %d lookups, none returned a usable price. "
            "Prices in this file are NOT current - leaving prices_verified at %s.",
            failed_count, meta.get("prices_verified", "never"),
        )
    # 'last_updated' is what the website shows; it must mean "prices verified",
    # not "a script ran".
    meta["last_updated"] = meta.get("prices_verified", meta.get("last_updated"))

    # Save back to disk only when something was actually verified. If the price
    # source is down, leaving the file byte-identical means the daily Action
    # produces no commit and no deploy - silence is the correct signal.
    if verified_anything:
        log.info(f"\nSaving {BENCHMARKS_FILE}")
        with open(BENCHMARKS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    else:
        log.error(
            "\nNOT saving %s - no price was verified this run, so there is nothing "
            "to publish. The file is unchanged and the Action should produce no commit.",
            BENCHMARKS_FILE,
        )

    log.info(
        f"\nDone! Updated: {updated_count}  |  "
        f"Unchanged: {unchanged_count}  |  "
        f"Failed: {failed_count}  |  "
        f"Skipped (legacy): {skipped_legacy}"
    )
    return verified_anything


# ── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    # Exit non-zero when nothing could be verified. Returning 0 on total source
    # failure is what let the price feed sit dead for 74 days behind a green tick.
    #
    # "Not configured yet" is a different state from "broken", and they must not
    # look the same. With no credentials at all the run is a no-op by design, so
    # it exits 0; a daily red tick for a setup step nobody has done yet is how
    # people learn to ignore red ticks. Once credentials exist, any run that
    # verifies nothing is a genuine failure and fails loudly.
    verified = update_prices()
    if not verified and ebay_prices.available():
        sys.exit(1)
    sys.exit(0)
