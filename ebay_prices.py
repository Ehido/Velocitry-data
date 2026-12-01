"""Price lookups against the official eBay Browse API.

Replaces the PCPartPicker scrape. PCPartPicker's terms forbid "any collection
and use of any product listings, descriptions, or prices" and any commercial
use without written consent, so that source was never usable here regardless
of the 403s it now returns.

eBay suits this dataset better than a retailer feed would: 123 of the 161
graphics cards are no longer sold new, and eBay is where that second-hand
market actually trades. The free Browse API allowance is 5,000 calls a day
against the ~370 lookups one full run needs.

Credentials are read from the environment and never stored in the repo:

    EBAY_APP_ID     App ID (Client ID) of a Production keyset
    EBAY_CERT_ID    Cert ID (Client Secret) of the same keyset

With either missing the module reports itself unavailable, and the caller
leaves every price untouched rather than publishing a guess.
"""

import base64
import logging
import os
import re
import statistics
import time

import requests

log = logging.getLogger(__name__)

OAUTH_URL = "https://api.ebay.com/identity/v1/oauth2/token"
BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
MARKETPLACE = "EBAY_GB"
SCOPE = "https://api.ebay.com/oauth/api_scope"

CONDITION_IDS = {
    "new": "1000",
    "used": "2000|2500|3000",
}

REJECT_TITLE = re.compile(
    r"\b(faulty|spares?|repair|not working|for parts|untested|no output|"
    r"box only|empty box|dead|broken|cracked|damaged|as is|read (the )?description|"
    r"replica|dummy|sticker|shroud only|backplate only|cooler only|water ?block|"
    r"bracket|riser|cable|adapter|bundle of|joblot|job lot|mining rig|"
    r"gaming pc|pc build|desktop pc|laptop|heatsink|heat sink|shroud|cover|"
    r"thermal pads?|fan replacement|boxes|box)\b",
    re.I,
)

MIN_LISTINGS = 4
SANE_MIN = 5.0
SANE_MAX = 10000.0
PAGE_LIMIT = 200

# A search for "RTX 5070" also returns "RTX 5070 Ti" listings, because the
# query's identity tokens are a subset of the title's. A variant word in the
# title that is not in the query means it is a different product.
VARIANT_WORDS = {"ti", "super", "xt", "xtx", "gre", "x3d", "d"}

# Below these a listing is an accessory (fan, backplate, bracket) whatever its
# title says - eBay's graphics-card category is full of them.
CATEGORY_MIN = {"gpus": 40.0, "cpus": 15.0, "rams": 10.0, "ssds": 10.0}

# Listings further than this from the median are treated as mis-listings
# (accessories, bundles, scalper prices) and dropped before pricing.
TRIM_LOW, TRIM_HIGH = 0.5, 1.8

# eBay leaf categories per dataset section. Without these, a search for
# "RTX 3070" also returns whole gaming PCs, laptops and empty boxes, and the
# PCs drag the median price up two to three times (seen 29 Nov 2026).
CATEGORY_IDS = {
    "gpus": "27386",   # Computer Graphics Cards
    "cpus": "164",     # CPUs/Processors
    "rams": "170083",  # Memory (RAM)
    "ssds": "175669",  # Solid State Drives
}

_token = {"value": None, "expires_at": 0.0}


def available() -> bool:
    """True when both credentials are present in the environment."""
    return bool(os.environ.get("EBAY_APP_ID") and os.environ.get("EBAY_CERT_ID"))


def get_token() -> str | None:
    """Return a cached application access token, fetching a new one when stale."""
    if not available():
        return None
    if _token["value"] and time.time() < _token["expires_at"]:
        return _token["value"]

    # .strip(): a secret pasted into GitHub's textarea easily picks up a
    # trailing newline or space, which eBay rejects as invalid_client (401).
    creds = f"{os.environ['EBAY_APP_ID'].strip()}:{os.environ['EBAY_CERT_ID'].strip()}"
    basic = base64.b64encode(creds.encode()).decode()
    try:
        r = requests.post(
            OAUTH_URL,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials", "scope": SCOPE},
            timeout=20,
        )
        if not r.ok:
            # eBay's error body says *why* (e.g. invalid_client); log it so a
            # bad keyset is diagnosable from the Action log alone.
            log.error(f"  eBay OAuth failed: {r.status_code} {r.text[:300]}")
            return None
        payload = r.json()
    except Exception as exc:
        log.error(f"  eBay OAuth failed: {exc}")
        return None

    _token["value"] = payload.get("access_token")
    _token["expires_at"] = time.time() + float(payload.get("expires_in", 7200)) - 120
    return _token["value"]


def listing_total(item: dict) -> float | None:
    """Delivered cost of a listing: item price plus the cheapest shipping offered.

    Postage is included because on a £45 graphics card it is not a rounding
    error, and the figure shown on the site is meant to be what the buyer pays.
    """
    try:
        price = float(item["price"]["value"])
    except (KeyError, TypeError, ValueError):
        return None
    if item.get("price", {}).get("currency") != "GBP":
        return None

    postage = 0.0
    options = item.get("shippingOptions") or []
    costs = []
    for opt in options:
        cost = opt.get("shippingCost") or {}
        if cost.get("currency") == "GBP":
            try:
                costs.append(float(cost["value"]))
            except (KeyError, TypeError, ValueError):
                continue
    if costs:
        postage = min(costs)
    return round(price + postage, 2)


def usable_listings(items: list, query: str, matcher, category: str | None = None) -> list:
    """Filter raw Browse results down to listings that plausibly are the product.

    Rejects parts/spares/accessory listings by title, anything outside a sane
    price band, and anything whose title fails the caller's name matcher.
    """
    out = []
    for item in items or []:
        title = item.get("title") or ""
        if not title or REJECT_TITLE.search(title):
            continue
        if not matcher(title, query):
            continue
        q_words = set(re.findall(r"[a-z0-9]+", query.lower()))
        t_words = set(re.findall(r"[a-z0-9]+", title.lower()))
        if (t_words & VARIANT_WORDS) - q_words:
            continue
        total = listing_total(item)
        floor = max(SANE_MIN, CATEGORY_MIN.get(category, 0.0))
        if total is None or not (floor < total < SANE_MAX):
            continue
        out.append((total, title))
    return out


def percentile(values: list, q: float) -> float:
    """Linear-interpolated percentile of a sorted list (q in 0..1)."""
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def choose_price(listings: list) -> dict | None:
    """Price a product from its matching listings.

    1. Drop outliers: anything under half or over 1.8x the median. The cheap
       tail is mis-titled accessories and scams; the expensive tail is bundles
       and scalper listings that never sell.
    2. Report the 25th percentile of what is left: the "cheaper end" price a
       buyer who shops around can actually get, rather than the median asking
       price, which on eBay sits well above what things sell for.
    """
    if len(listings) < MIN_LISTINGS:
        return None
    prices = sorted(p for p, _ in listings)
    med = statistics.median(prices)
    kept = [p for p in prices if TRIM_LOW * med <= p <= TRIM_HIGH * med]
    if len(kept) < MIN_LISTINGS:
        return None
    return {
        "price": round(percentile(kept, 0.25), 2),
        "low": round(kept[0], 2),
        "median": round(statistics.median(kept), 2),
        "n": len(kept),
    }


def lookup(query: str, condition: str, matcher, token: str | None = None,
           category: str | None = None) -> dict | None:
    """Return {price, low, median, n} in delivered GBP for one product, or None."""
    token = token or get_token()
    if not token:
        return None

    filters = [
        f"conditionIds:{{{CONDITION_IDS.get(condition, CONDITION_IDS['used'])}}}",
        "buyingOptions:{FIXED_PRICE}",
        "priceCurrency:GBP",
    ]
    try:
        r = requests.get(
            BROWSE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE,
                "Accept": "application/json",
            },
            params={
                "q": query,
                "limit": PAGE_LIMIT,
                "filter": ",".join(filters),
                **({"category_ids": CATEGORY_IDS[category]} if category in CATEGORY_IDS else {}),
            },
            timeout=25,
        )
        if r.status_code == 429:
            log.warning("    eBay rate limit hit - backing off")
            time.sleep(5)
            return None
        r.raise_for_status()
        items = r.json().get("itemSummaries") or []
    except Exception as exc:
        log.warning(f"    eBay lookup failed for {query!r}: {exc}")
        return None

    listings = usable_listings(items, query, matcher, category)
    result = choose_price(listings)
    if result is None:
        log.info(f"    {condition}: only {len(listings)} usable listing(s) for {query!r}")
        return None

    log.info(f"    {condition}: {result['n']} listings, p25 £{result['price']} "
             f"(median £{result['median']}, low £{result['low']})")
    return result
