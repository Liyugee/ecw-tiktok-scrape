#!/usr/bin/env python3
"""Scrape public TikTok Shop search result cards with Playwright (sync API).

The scraper only reads publicly rendered search pages. When a page cannot be
read or yields no products, it emits an empty ``items`` array plus ``warnings``;
it never fabricates product data.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote_plus, urljoin

try:
    from playwright.sync_api import sync_playwright
except ImportError as exc:  # pragma: no cover - dependency guard
    raise SystemExit(
        "Missing dependency: playwright. Run `pip install -r scripts/tiktok_scrape_requirements.txt` "
        "and `python -m playwright install chromium`."
    ) from exc


SOURCE = "tiktok-public"
DEFAULT_KEYWORDS = "yoga mat,storage box,ceramic cup"
DEFAULT_MARKET = "TH"
DEFAULT_MAX_ITEMS = 60

# --- Configurable selectors -------------------------------------------------
# TikTok Shop frequently changes its DOM. Each group lists several fallbacks;
# the first selector that resolves to at least one visible element wins.
PRODUCT_CARD_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-card"]',
    '[data-testid="product-item"]',
    '[data-testid="search-product-card"]',
    '[data-e2e="search-product-card"]',
    '[class*="product-card"]',
    '[class*="ProductCard"]',
    '[class*="product-item"]',
    'div[role="listitem"]',
    'a[href*="/product/"]',
)

TITLE_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-title"]',
    '[data-testid="product-name"]',
    '[data-e2e="product-title"]',
    '[class*="product-title"]',
    '[class*="productTitle"]',
    '[class*="title"]',
    'h2',
    'h3',
    'img[alt]',
)

PRICE_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-price"]',
    '[data-testid="price"]',
    '[data-e2e="product-price"]',
    '[class*="product-price"]',
    '[class*="price"]',
    '[class*="Price"]',
)

SALES_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-sales"]',
    '[data-testid="sales"]',
    '[class*="sales"]',
    '[class*="sold"]',
    '[class*="Sold"]',
)

RATING_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-rating"]',
    '[data-testid="rating"]',
    '[class*="rating"]',
    '[class*="Rating"]',
)

SHOP_SELECTORS: tuple[str, ...] = (
    '[data-testid="shop-name"]',
    '[data-testid="seller-name"]',
    '[class*="shop-name"]',
    '[class*="shopName"]',
    '[class*="seller"]',
)

IMAGE_SELECTORS: tuple[str, ...] = (
    '[data-testid="product-image"] img',
    '[data-testid="product-image"]',
    '[class*="product-image"] img',
    '[class*="productImage"] img',
    'img[src*="byteimg"]',
    'img[src*="tiktok"]',
    'img',
)

LINK_SELECTORS: tuple[str, ...] = (
    'a[href*="/product/"]',
    'a[href*="/item/"]',
    'a[href^="http"]',
    'a[href]',
)

SCROLL_SCRIPT = """
() => {
  const before = document.body ? document.body.scrollHeight : 0;
  window.scrollTo(0, document.body ? document.body.scrollHeight : 0);
  const nodes = Array.from(document.querySelectorAll('*')).filter((el) => {
    const s = getComputedStyle(el);
    return /(auto|scroll)/.test(s.overflowY) && el.scrollHeight > el.clientHeight + 20;
  });
  nodes.forEach((el) => { el.scrollTop = el.scrollHeight; });
  return before;
}
"""

CURRENCY_HINTS: tuple[tuple[str, str], ...] = (
    ("THB", "THB"),
    ("฿", "THB"),
    ("S$", "SGD"),
    ("SGD", "SGD"),
    ("RM", "MYR"),
    ("MYR", "MYR"),
    ("Rp", "IDR"),
    ("IDR", "IDR"),
    ("₱", "PHP"),
    ("PHP", "PHP"),
    ("$", "USD"),
    ("USD", "USD"),
)
MARKET_CURRENCY = {"TH": "THB"}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_keywords(raw: str) -> list[str]:
    seen: set[str] = set()
    keywords: list[str] = []
    for part in (raw or "").split(","):
        word = part.strip()
        if word and word.lower() not in seen:
            seen.add(word.lower())
            keywords.append(word)
    return keywords


def first_text(scope: Any, selectors: Iterable[str]) -> str:
    for selector in selectors:
        try:
            nodes = scope.query_selector_all(selector)
        except Exception:
            continue
        for node in nodes:
            try:
                if not node.is_visible():
                    continue
            except Exception:
                pass
            text = (node.text_content() or "").strip()
            if text:
                return re.sub(r"\s+", " ", text)
    return ""


def first_attribute(scope: Any, selectors: Iterable[str], attribute: str) -> str:
    for selector in selectors:
        try:
            nodes = scope.query_selector_all(selector)
        except Exception:
            continue
        for node in nodes:
            value = node.get_attribute(attribute) or ""
            value = value.strip()
            if value:
                return value
    return ""


def find_card(page: Any, selectors: Iterable[str]) -> list[Any]:
    for selector in selectors:
        try:
            nodes = page.query_selector_all(selector)
        except Exception:
            continue
        if nodes:
            return nodes
    return []


def extract_number(text: str) -> Optional[float]:
    if not text:
        return None
    match = re.search(r"-?\d[\d,]*(?:\.\d+)?", text.replace("\u00a0", " "))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def detect_currency(texts: Iterable[str], market: str) -> str:
    for text in texts:
        for token, code in CURRENCY_HINTS:
            if token in text:
                return code
    return MARKET_CURRENCY.get(market.upper(), "USD")


def absolute_url(href: str, base_url: str) -> Optional[str]:
    if not href:
        return None
    url = urljoin(base_url, href)
    return url if url.startswith(("http://", "https://")) else None


def parse_card(card: Any, keyword: str, market: str, base_url: str) -> Optional[dict[str, Any]]:
    title = first_text(card, TITLE_SELECTORS)
    if not title:
        title = first_attribute(card, IMAGE_SELECTORS, "alt")
    price_text = first_text(card, PRICE_SELECTORS)
    sales_text = first_text(card, SALES_SELECTORS)
    rating_text = first_text(card, RATING_SELECTORS)
    shop = first_text(card, SHOP_SELECTORS) or None
    image_url = (
        first_attribute(card, IMAGE_SELECTORS, "src")
        or first_attribute(card, IMAGE_SELECTORS, "data-src")
        or None
    )
    href = first_attribute(card, LINK_SELECTORS, "href")
    url = absolute_url(href, base_url)

    if not title and not price_text and not url:
        return None

    price = extract_number(price_text)
    currency = detect_currency([price_text, title], market)
    sales = extract_number(sales_text)
    rating = extract_number(rating_text)

    return {
        "title": title or "Untitled product",
        "price": price,
        "currency": currency,
        "sales": sales,
        "rating": rating,
        "shop": shop,
        "imageUrl": image_url,
        "url": url,
        "keyword": keyword,
        "scrapedAt": now_iso(),
        "source": SOURCE,
    }


def scrape_keyword(browser: Any, keyword: str, market: str, max_items: int, warnings: list[str]) -> list[dict[str, Any]]:
    search_url = f"https://shop.tiktok.com/search?q={quote_plus(keyword)}"
    context = browser.new_context(
        locale="en-US",
        user_agent=(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1440, "height": 900},
    )
    page = context.new_page()
    items: list[dict[str, Any]] = []
    try:
        try:
            response = page.goto(search_url, wait_until="domcontentloaded", timeout=45_000)
            if response is not None and response.status >= 400:
                warnings.append(f"keyword '{keyword}': search page returned HTTP {response.status}")
        except Exception as exc:
            warnings.append(f"keyword '{keyword}': navigation failed ({type(exc).__name__}: {exc})")
            return items

        try:
            page.wait_for_timeout(2_500)
            page.mouse.wheel(0, 1_200)
            page.wait_for_timeout(800)
        except Exception as exc:
            warnings.append(f"keyword '{keyword}': initial render wait failed ({type(exc).__name__})")

        seen_urls: set[str] = set()
        stagnant_rounds = 0
        for _ in range(12):
            cards = find_card(page, PRODUCT_CARD_SELECTORS)
            for card in cards:
                parsed = parse_card(card, keyword, market, search_url)
                if not parsed:
                    continue
                dedupe_key = parsed.get("url") or f"{parsed['title']}|{parsed['price']}"
                if dedupe_key in seen_urls:
                    continue
                seen_urls.add(dedupe_key)
                items.append(parsed)
                if len(items) >= max_items:
                    break
            if len(items) >= max_items:
                break
            try:
                before = page.evaluate(SCROLL_SCRIPT)
                page.wait_for_timeout(1_200)
                after = page.evaluate("() => document.body ? document.body.scrollHeight : 0")
            except Exception as exc:
                warnings.append(f"keyword '{keyword}': scroll failed ({type(exc).__name__})")
                break
            if after <= before:
                stagnant_rounds += 1
            else:
                stagnant_rounds = 0
            if stagnant_rounds >= 3:
                break

        if not items:
            warnings.append(
                f"keyword '{keyword}': no product cards extracted from rendered DOM; selectors may have changed or the page is blocked"
            )
    finally:
        context.close()
    return items


def scrape(keywords: list[str], market: str, max_items: int) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    items: list[dict[str, Any]] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            for keyword in keywords:
                remaining = max_items - len(items)
                if remaining <= 0:
                    break
                try:
                    items.extend(scrape_keyword(browser, keyword, market, remaining, warnings))
                except Exception as exc:
                    warnings.append(
                        f"keyword '{keyword}': unexpected scrape error ({type(exc).__name__}: {exc})"
                    )
        finally:
            browser.close()
    return items[:max_items], warnings


def write_output(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape public TikTok Shop search results to structured JSON.")
    parser.add_argument("--keywords", default=DEFAULT_KEYWORDS, help="Comma-separated keywords.")
    parser.add_argument("--market", default=DEFAULT_MARKET, help="Market code, e.g. TH.")
    parser.add_argument("--max-items", type=int, default=DEFAULT_MAX_ITEMS, help="Maximum number of products.")
    parser.add_argument("--out", required=True, help="Output JSON file path.")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    keywords = parse_keywords(args.keywords)
    if not keywords:
        keywords = parse_keywords(DEFAULT_KEYWORDS)
    max_items = max(1, args.max_items)

    scraped_at = now_iso()
    items, warnings = scrape(keywords, args.market.upper(), max_items)
    payload: dict[str, Any] = {
        "items": items,
        "scrapedAt": scraped_at,
        "keywords": keywords,
    }
    if warnings:
        payload["warnings"] = warnings

    write_output(Path(args.out), payload)
    print(f"Wrote {len(items)} item(s) to {args.out} ({len(warnings)} warning(s)).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
