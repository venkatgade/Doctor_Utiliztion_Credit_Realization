#!/usr/bin/env python3
"""Live EDNS UI/API scraper using Playwright.

Features:
- logs into the live application through the rendered UI
- captures live `/api/v1/` JSON responses from the browser session
- explicitly fetches key API endpoints after login for complete coverage
- scrapes rendered label/value pairs from the visible UI
- exports raw JSON responses plus one combined CSV

Usage:
  python3 scripts/live_playwright_scraper.py     --app-url http://192.168.1.111/icthealth/#/     --api-base-url http://192.168.1.111:8444/api/v1     --username "$LIVE_APP_USERNAME"     --password "$LIVE_APP_PASSWORD"

Credentials may also be provided through:
  LIVE_APP_USERNAME
  LIVE_APP_PASSWORD
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from playwright.sync_api import BrowserContext, Page, Playwright, TimeoutError, sync_playwright


JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
NUMERIC_TEXT_RE = re.compile(
    r"(?i)(?:^|[\s])(?:₹|\$|€|£)?-?\d[\d,]*(?:\.\d+)?(?:%|cr|l|m|k|days?|accounts?|slots?)?$"
)
API_VALUE_KEYS = {
    "value",
    "count",
    "accounts",
    "billed",
    "approved",
    "paid",
    "outstanding",
    "tat",
    "denial",
    "denialPct",
    "realisedPct",
    "shortPay",
    "score",
    "tx",
    "high",
    "medium",
    "nProc",
    "processCount",
    "breachPct",
    "slaMetPct",
    "valM",
    "avgCyc",
    "avgTgt",
    "attainment",
    "goal",
    "demand",
    "cap",
    "util",
    "rev",
    "revM",
    "revCr",
    "ns",
    "sessions",
    "doctors",
    "chargeSla",
    "dso",
    "sess",
    "att",
    "nsRate",
    "pay",
    "contr",
    "out",
    "roomUtil",
    "otUtil",
    "startAdherence",
    "margin",
    "totalOutstandingCr",
    "conv",
    "v",
}
CONTEXT_KEYS = ("tag", "key", "label", "name", "title", "metric", "id", "uid", "code", "full", "n")
UI_TAB_LABELS = [
    "Executive summary",
    "Specialty intelligence",
    "Doctor scorecard",
    "Appointment & slot",
    "Room & procedure",
    "Consultancy fee & payout",
    "Executive credit",
    "Payer scorecard",
    "AR ageing",
    "Claim funnel",
    "Denial & short-pay",
    "Collection workbench",
    "Reports",
]
NAV_PRIORITY_LABELS = [
    "M1",
    "M2",
    "Module 1",
    "Module 2",
    "Control Centre",
    "Process Explorer",
    "Ask EDNS",
]
INTERACTIVE_SELECTORS = [
    '[role="tab"]',
    '[role="button"]',
    'button',
    'a',
    '[data-page]',
    '[data-t]',
    '.tab',
    '.tabs .tab',
    '.nav-item',
    '.nav-link',
]
CORE_ENDPOINTS = [
    "/bootstrap",
    "/me",
    "/command-bar/stats",
    "/control-centre/summary",
    "/control-centre/groups",
    "/control-centre/journey",
    "/objectives/kpis",
    "/module1/meta",
    "/module1/executive-summary",
    "/module1/specialties",
    "/module1/doctors",
    "/module1/heatmap",
    "/module1/slots",
    "/module1/rooms",
    "/module1/payout",
    "/module1/rca",
    "/module2/meta",
    "/module2/executive",
    "/module2/kpis",
    "/module2/payers",
    "/module2/ageing",
    "/module2/funnel",
    "/module2/denials",
    "/module2/collection",
    "/process-explorer/groups",
    "/process-explorer/processes",
    "/reports?module=m1",
    "/reports?module=m2",
    "/quality/summary",
]


@dataclass
class ApiRecord:
    full_url: str
    api_path: str
    status: int
    body: Any
    source: str
    captured_at: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape live EDNS UI numbers and API payloads using Playwright.")
    parser.add_argument("--app-url", default="http://192.168.1.111/icthealth/#/", help="Frontend application URL.")
    parser.add_argument("--api-base-url", default="http://192.168.1.111:8444/api/v1", help="Backend API base URL.")
    parser.add_argument("--username", default=os.getenv("LIVE_APP_USERNAME"), help="Live app username.")
    parser.add_argument("--password", default=os.getenv("LIVE_APP_PASSWORD"), help="Live app password.")
    parser.add_argument(
        "--output-dir",
        default="verification_exports/live_playwright_scrape",
        help="Output directory, relative to doctor-performance root unless absolute.",
    )
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True, help="Run browser headless.")
    parser.add_argument("--timeout-ms", type=int, default=30000, help="Default Playwright timeout in milliseconds.")
    parser.add_argument("--slow-mo-ms", type=int, default=0, help="Optional slow motion delay for debugging.")
    parser.add_argument("--max-ui-rows-per-view", type=int, default=200, help="Maximum rendered UI rows per captured view.")
    parser.add_argument("--screenshot", action="store_true", help="Capture screenshots for each visited view.")
    args = parser.parse_args()
    if not args.username or not args.password:
        parser.error("username/password are required. Pass them as flags or set LIVE_APP_USERNAME / LIVE_APP_PASSWORD.")
    return args


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_output_dir(raw_output_dir: str) -> Path:
    output_dir = Path(raw_output_dir)
    if not output_dir.is_absolute():
        output_dir = Path(__file__).resolve().parent.parent / output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "raw_api").mkdir(exist_ok=True)
    (output_dir / "ui_snapshots").mkdir(exist_ok=True)
    return output_dir


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", value).strip("._")
    return cleaned or "item"


def stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def looks_numeric_like(value: Any) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate or len(candidate) > 120:
        return False
    return bool(NUMERIC_TEXT_RE.search(candidate) or re.search(r"\d", candidate))


def is_scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) or value is None


def normalise_api_url(full_url: str, api_base_url: str) -> str:
    parsed = urlparse(full_url)
    api_base = urlparse(api_base_url)
    path = parsed.path
    if api_base.path and path.startswith(api_base.path):
        path = path[len(api_base.path):]
    if not path.startswith("/"):
        path = "/" + path
    if parsed.query:
        return f"{path}?{parsed.query}"
    return path


def with_query(api_path: str, **params: str | None) -> str:
    parsed = urlparse(api_path)
    merged = parse_qs(parsed.query, keep_blank_values=True)
    for key, value in params.items():
        if value:
            merged[key] = [value]
    query = urlencode({k: v[-1] for k, v in merged.items()})
    return urlunparse(("", "", parsed.path, "", query, ""))


def capture_local_storage_token(page: Page) -> tuple[str | None, str]:
    result = page.evaluate(
        """
        () => {
          const stores = [window.localStorage, window.sessionStorage];
          for (const store of stores) {
            for (let i = 0; i < store.length; i++) {
              const key = store.key(i);
              const value = store.getItem(key);
              if (!value) continue;
              try {
                const parsed = JSON.parse(value);
                if (parsed && typeof parsed === 'object') {
                  for (const nestedValue of Object.values(parsed)) {
                    if (typeof nestedValue === 'string') {
                      return { key, value: nestedValue, source: store === window.localStorage ? 'localStorage-json' : 'sessionStorage-json' };
                    }
                  }
                }
              } catch (e) {}
              if (typeof value === 'string') {
                return { key, value, source: store === window.localStorage ? 'localStorage' : 'sessionStorage' };
              }
            }
          }
          return null;
        }
        """
    )
    if not result:
        return None, ""
    raw_value = str(result.get("value", "")).strip()
    if JWT_RE.match(raw_value):
        return raw_value, str(result.get("source", "storage"))
    token_match = re.search(r'"access"\s*:\s*"([^"]+)"', raw_value)
    if token_match:
        return token_match.group(1), str(result.get("source", "storage"))
    if " " in raw_value:
        first = raw_value.split()[0]
        if JWT_RE.match(first):
            return first, str(result.get("source", "storage"))
    return None, str(result.get("source", "storage"))


def save_json(path: Path, body: Any) -> None:
    path.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")


def first_non_empty(mapping: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return stringify(value)
    return ""


def flatten_json_rows(
    obj: Any,
    *,
    source_kind: str,
    api_path: str = "",
    page_name: str = "",
    page_url: str = "",
    http_status: int | str = "",
    base_path: str = "$",
    inherited_context: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    context = dict(inherited_context or {})

    if isinstance(obj, dict):
        for key in CONTEXT_KEYS:
            if key in obj and is_scalar(obj[key]) and stringify(obj[key]).strip():
                context[key] = stringify(obj[key]).strip()
        for key, value in obj.items():
            path = f"{base_path}.{key}"
            if is_scalar(value):
                scalar_string = stringify(value)
                if key in API_VALUE_KEYS or looks_numeric_like(value):
                    rows.append(
                        {
                            "source_kind": source_kind,
                            "page_name": page_name,
                            "page_url": page_url,
                            "api_path": api_path,
                            "http_status": stringify(http_status),
                            "json_path": path,
                            "field_name": key,
                            "tag": first_non_empty(context, "tag", "key", "code"),
                            "label": first_non_empty(context, "label", "name", "title", "metric", "full", "n", "key"),
                            "row_id": first_non_empty(context, "id", "uid", "code", "key"),
                            "value": scalar_string,
                            "value_type": type(value).__name__ if value is not None else "null",
                            "notes": "",
                        }
                    )
            else:
                rows.extend(
                    flatten_json_rows(
                        value,
                        source_kind=source_kind,
                        api_path=api_path,
                        page_name=page_name,
                        page_url=page_url,
                        http_status=http_status,
                        base_path=path,
                        inherited_context=context,
                    )
                )
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            rows.extend(
                flatten_json_rows(
                    item,
                    source_kind=source_kind,
                    api_path=api_path,
                    page_name=page_name,
                    page_url=page_url,
                    http_status=http_status,
                    base_path=f"{base_path}[{index}]",
                    inherited_context=context,
                )
            )
    return rows


def collect_ui_rows(page: Page, page_name: str, max_rows: int) -> list[dict[str, str]]:
    payload = page.evaluate(
        """
        ({ pageName, maxRows }) => {
          function clean(text) {
            return (text || '')
              .replace(/\u00a0/g, ' ')
              .split('\\n')
              .map((line) => line.trim())
              .filter(Boolean)
              .join('\\n')
              .trim();
          }

          function isVisible(el) {
            if (!el) return false;
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style &&
              style.visibility !== 'hidden' &&
              style.display !== 'none' &&
              rect.width > 0 &&
              rect.height > 0;
          }

          function looksNumeric(text) {
            const t = (text || '').trim();
            if (!t || t.length > 120) return false;
            return /[\d₹$€£]/.test(t) && /(?:₹|\$|€|£)?\s*-?\d[\d,]*(?:\.\d+)?(?:%|Cr|L|M|K|days?|accounts?|slots?)?$/i.test(t);
          }

          function selectorFor(el) {
            const parts = [];
            let current = el;
            while (current && current.nodeType === 1 && current !== document.body && parts.length < 5) {
              let part = current.tagName.toLowerCase();
              if (current.id) {
                part += '#' + current.id;
                parts.unshift(part);
                break;
              }
              if (current.classList && current.classList.length) {
                part += '.' + Array.from(current.classList).slice(0, 2).join('.');
              }
              const parent = current.parentElement;
              if (parent) {
                const siblings = Array.from(parent.children).filter((child) => child.tagName === current.tagName);
                if (siblings.length > 1) {
                  part += `:nth-of-type(${siblings.indexOf(current) + 1})`;
                }
              }
              parts.unshift(part);
              current = current.parentElement;
            }
            return parts.join(' > ');
          }

          const results = [];
          const seen = new Set();
          const leaves = Array.from(document.querySelectorAll('body *')).filter((el) => {
            if (!isVisible(el)) return false;
            if (el.children.length > 0) return false;
            const text = clean(el.innerText || el.textContent || '');
            return looksNumeric(text);
          });

          for (const el of leaves) {
            const valueText = clean(el.innerText || el.textContent || '');
            let container = el.closest('button,[role="tab"],[role="button"],a,article,section,div,li,td,th,tr') || el.parentElement;
            if (!container || !isVisible(container)) continue;
            const containerText = clean(container.innerText || '');
            if (!containerText || containerText.length > 280) continue;
            const lines = containerText.split('\\n').map((line) => line.trim()).filter(Boolean);
            if (!lines.length || lines.length > 8) continue;
            const nonNumeric = lines.filter((line) => !looksNumeric(line));
            const label = nonNumeric[0] || '';
            const tag = nonNumeric[1] || nonNumeric[0] || '';
            const key = [window.location.href, pageName, label, valueText, selectorFor(container)].join(' | ');
            if (seen.has(key)) continue;
            seen.add(key);
            results.push({
              page_name: pageName,
              page_url: window.location.href,
              selector: selectorFor(container),
              label,
              tag,
              value: valueText,
              container_text: containerText,
            });
            if (results.length >= maxRows) break;
          }
          return results;
        }
        """,
        {"pageName": page_name, "maxRows": max_rows},
    )
    rows: list[dict[str, str]] = []
    for item in payload:
        rows.append(
            {
                "source_kind": "ui",
                "page_name": item.get("page_name", page_name),
                "page_url": item.get("page_url", page.url),
                "api_path": "",
                "http_status": "",
                "json_path": "",
                "field_name": "rendered_value",
                "tag": stringify(item.get("tag")),
                "label": stringify(item.get("label")),
                "row_id": stringify(item.get("selector")),
                "value": stringify(item.get("value")),
                "value_type": "rendered_text",
                "notes": stringify(item.get("container_text")),
            }
        )
    return rows


def normalise_label(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


def label_has_letters(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text or ""))


def fingerprint_state(page: Page) -> str:
    return stringify(
        page.evaluate(
            """
            () => {
              function clean(text) {
                return (text || '')
                  .replace(/\u00a0/g, ' ')
                  .split('\\n')
                  .map((line) => line.trim())
                  .filter(Boolean)
                  .join(' | ')
                  .trim();
              }

              function isVisible(el) {
                if (!el) return false;
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style &&
                  style.visibility !== 'hidden' &&
                  style.display !== 'none' &&
                  rect.width > 0 &&
                  rect.height > 0;
              }

              const headings = Array.from(document.querySelectorAll('h1,h2,h3,.tab.active,[role="tab"][aria-selected="true"]'))
                .filter((el) => isVisible(el))
                .map((el) => clean(el.innerText || el.textContent || ''))
                .filter(Boolean)
                .slice(0, 12);

              const visibleNumbers = Array.from(document.querySelectorAll('body *'))
                .filter((el) => isVisible(el) && el.children.length === 0)
                .map((el) => clean(el.innerText || el.textContent || ''))
                .filter((text) => /[\d₹$€£]/.test(text))
                .slice(0, 24);

              return {
                href: window.location.href,
                headings,
                visibleNumbers,
              };
            }
            """
        )
    )


def maybe_capture_screenshot(page: Page, output_dir: Path, page_name: str, enabled: bool) -> None:
    if not enabled:
        return
    screenshot_path = output_dir / "ui_snapshots" / f"{safe_name(page_name)}.png"
    page.screenshot(path=str(screenshot_path), full_page=True)


def capture_current_view(
    page: Page,
    *,
    page_name: str,
    output_dir: Path,
    screenshot: bool,
    max_rows: int,
    seen_states: set[str],
    visited_states: list[dict[str, str]],
    ui_rows: list[dict[str, str]],
) -> bool:
    state_key = fingerprint_state(page)
    if state_key in seen_states:
        return False
    seen_states.add(state_key)
    rows = collect_ui_rows(page, page_name, max_rows)
    maybe_capture_screenshot(page, output_dir, page_name, screenshot)
    ui_rows.extend(rows)
    visited_states.append(
        {
            "page_name": page_name,
            "page_url": page.url,
            "row_count": stringify(len(rows)),
            "captured_at": now_iso(),
            "state_excerpt": state_key[:400],
        }
    )
    return True


def discover_click_targets(page: Page, known_labels: set[str]) -> list[dict[str, str]]:
    selector = ",".join(INTERACTIVE_SELECTORS)
    payload = page.evaluate(
        """
        ({ selector, knownLabels }) => {
          function clean(text) {
            return (text || '')
              .replace(/\u00a0/g, ' ')
              .split('\\n')
              .map((line) => line.trim())
              .filter(Boolean)
              .join(' ')
              .trim();
          }

          function isVisible(el) {
            if (!el) return false;
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style &&
              style.visibility !== 'hidden' &&
              style.display !== 'none' &&
              rect.width > 0 &&
              rect.height > 0;
          }

          function normalise(text) {
            return clean(text).toLowerCase();
          }

          const results = [];
          const seen = new Set();
          for (const el of Array.from(document.querySelectorAll(selector))) {
            if (!isVisible(el)) continue;
            const label = clean(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
            if (!label || label.length < 2 || label.length > 80) continue;
            const normalised = normalise(label);
            const key = `${normalised}|${el.tagName}|${el.getAttribute('href') || ''}|${el.getAttribute('data-page') || ''}|${el.getAttribute('data-t') || ''}`;
            if (seen.has(key)) continue;
            seen.add(key);
            if (!el.dataset.ednsScrapeId) {
              el.dataset.ednsScrapeId = `edns-${Math.random().toString(36).slice(2, 10)}`;
            }
            results.push({
              scrape_id: el.dataset.ednsScrapeId,
              label,
              label_normalized: normalised,
              priority: knownLabels.includes(normalised) ? 0 : 1,
            });
          }
          results.sort((a, b) => {
            if (a.priority !== b.priority) return a.priority - b.priority;
            return a.label.localeCompare(b.label);
          });
          return results;
        }
        """,
        {"selector": selector, "knownLabels": sorted(known_labels)},
    )
    return [item for item in payload if item.get("scrape_id") and item.get("label") and label_has_letters(item.get("label", ""))]


def click_target(page: Page, scrape_id: str, timeout_ms: int) -> bool:
    locator = page.locator(f'[data-edns-scrape-id="{scrape_id}"]')
    if locator.count() == 0:
        return False
    try:
        target = locator.first
        target.scroll_into_view_if_needed(timeout=min(timeout_ms, 3000))
        target.click(timeout=min(timeout_ms, 5000))
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except TimeoutError:
            page.wait_for_timeout(1200)
        return True
    except Exception:
        return False


def click_target_by_label(page: Page, label: str, timeout_ms: int) -> bool:
    selector = ",".join(INTERACTIVE_SELECTORS)
    scrape_id = page.evaluate(
        """
        ({ selector, label }) => {
          function clean(text) {
            return (text || '')
              .replace(/\u00a0/g, ' ')
              .split('\\n')
              .map((line) => line.trim())
              .filter(Boolean)
              .join(' ')
              .trim();
          }

          function isVisible(el) {
            if (!el) return false;
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style &&
              style.visibility !== 'hidden' &&
              style.display !== 'none' &&
              rect.width > 0 &&
              rect.height > 0;
          }

          const normalizedLabel = clean(label).toLowerCase();
          for (const el of Array.from(document.querySelectorAll(selector))) {
            if (!isVisible(el)) continue;
            const current = clean(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
            if (!current || current.toLowerCase() !== normalizedLabel) continue;
            if (!el.dataset.ednsScrapeId) {
              el.dataset.ednsScrapeId = `edns-${Math.random().toString(36).slice(2, 10)}`;
            }
            return el.dataset.ednsScrapeId;
          }
          return '';
        }
        """,
        {"selector": selector, "label": label},
    )
    if not scrape_id:
        return False
    return click_target(page, scrape_id, timeout_ms)


def discover_internal_links(page: Page, app_url: str) -> list[tuple[str, str]]:
    discovered = page.evaluate(
        """
        () => Array.from(document.querySelectorAll('a[href]'))
          .map((a) => ({ href: a.href, text: (a.innerText || a.textContent || '').trim() }))
          .filter((item) => item.href.includes('#/'))
        """
    )
    seen: set[str] = set()
    routes: list[tuple[str, str]] = []
    routes.append(("dashboard", app_url))
    for item in discovered:
        href = str(item.get("href", "")).strip()
        if not href or href in seen:
            continue
        seen.add(href)
        label = str(item.get("text", "")).strip() or href.split("#", 1)[-1]
        routes.append((label, href))
    return routes


def wait_for_post_login_state(page: Page, timeout_ms: int) -> None:
    deadline = time.time() + (timeout_ms / 1000.0)
    while time.time() < deadline:
        try:
            if page.locator('input[type="password"]').count() == 0:
                page.wait_for_load_state("networkidle", timeout=2000)
                return
            if not page.locator('input[type="password"]').first.is_visible():
                page.wait_for_load_state("networkidle", timeout=2000)
                return
        except Exception:
            return
        time.sleep(0.5)
    page.wait_for_load_state("networkidle", timeout=timeout_ms)


def fill_first(page: Page, selectors: list[str], value: str, timeout_ms: int) -> str:
    for selector in selectors:
        locator = page.locator(selector)
        try:
            if locator.count() == 0:
                continue
            first = locator.first
            first.wait_for(state="visible", timeout=min(timeout_ms, 5000))
            first.fill(value)
            return selector
        except Exception:
            continue
    raise RuntimeError(f"Could not find a visible input for selectors: {selectors}")


def submit_login(page: Page, timeout_ms: int) -> str:
    selectors = [
        'button[type="submit"]',
        'button:has-text("Login")',
        'button:has-text("Sign in")',
        'button:has-text("Log in")',
        '[role="button"]:has-text("Login")',
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if locator.count() == 0:
                continue
            first = locator.first
            if not first.is_visible():
                continue
            first.click(timeout=min(timeout_ms, 5000))
            return selector
        except Exception:
            continue
    try:
        page.locator('input[type="password"]').first.press("Enter")
        return "password_enter"
    except Exception as exc:
        raise RuntimeError("Could not submit the login form using known selectors.") from exc


def login(page: Page, username: str, password: str, timeout_ms: int) -> dict[str, str]:
    used_username = fill_first(
        page,
        [
            'input[type="email"]',
            'input[name="email"]',
            'input[name="username"]',
            'input[placeholder*="mail" i]',
            'input[placeholder*="user" i]',
            'input:not([type="password"])',
        ],
        username,
        timeout_ms,
    )
    used_password = fill_first(
        page,
        [
            'input[type="password"]',
            'input[name="password"]',
            'input[placeholder*="password" i]',
        ],
        password,
        timeout_ms,
    )
    used_submit = submit_login(page, timeout_ms)
    wait_for_post_login_state(page, timeout_ms)
    return {"username_selector": used_username, "password_selector": used_password, "submit_selector": used_submit}


def ensure_logged_in(page: Page, username: str, password: str, timeout_ms: int) -> None:
    try:
        if page.locator('input[type="password"]').count() > 0 and page.locator('input[type="password"]').first.is_visible():
            login(page, username, password, timeout_ms)
    except Exception:
        return


def explore_interactive_views(
    page: Page,
    *,
    app_url: str,
    username: str,
    password: str,
    output_dir: Path,
    screenshot: bool,
    max_rows: int,
    timeout_ms: int,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str]]:
    known_labels = {normalise_label(label) for label in UI_TAB_LABELS + NAV_PRIORITY_LABELS}
    ui_rows: list[dict[str, str]] = []
    visited_states: list[dict[str, str]] = []
    clicked_labels: list[str] = []
    seen_states: set[str] = set()
    seen_labels: set[str] = set()

    capture_current_view(
        page,
        page_name="dashboard_after_login",
        output_dir=output_dir,
        screenshot=screenshot,
        max_rows=max_rows,
        seen_states=seen_states,
        visited_states=visited_states,
        ui_rows=ui_rows,
    )

    seed_targets = discover_click_targets(page, known_labels)
    prioritized_seed_targets = [item for item in seed_targets if item.get("priority") == 0]
    if prioritized_seed_targets:
        seed_targets = prioritized_seed_targets[:20]
    else:
        seed_targets = seed_targets[:10]
    for seed in seed_targets:
        seed_label_key = normalise_label(seed["label"])
        if seed_label_key in seen_labels:
            continue
        seen_labels.add(seed_label_key)
        try:
            page.goto(app_url, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except TimeoutError:
            pass
        ensure_logged_in(page, username, password, timeout_ms)
        if not click_target_by_label(page, seed["label"], timeout_ms):
            continue
        clicked_labels.append(seed["label"])
        capture_current_view(
            page,
            page_name=f"view_seed_{safe_name(seed['label'])}",
            output_dir=output_dir,
            screenshot=screenshot,
            max_rows=max_rows,
            seen_states=seen_states,
            visited_states=visited_states,
            ui_rows=ui_rows,
        )

        child_targets = discover_click_targets(page, known_labels)[:20]
        child_seen: set[str] = set()
        for child in child_targets:
            child_key = normalise_label(child["label"])
            if child_key in child_seen or child_key == seed_label_key:
                continue
            child_seen.add(child_key)
            if not click_target_by_label(page, child["label"], timeout_ms):
                continue
            clicked_labels.append(f"{seed['label']} -> {child['label']}")
            capture_current_view(
                page,
                page_name=f"view_{safe_name(seed['label'])}_{safe_name(child['label'])}",
                output_dir=output_dir,
                screenshot=screenshot,
                max_rows=max_rows,
                seen_states=seen_states,
                visited_states=visited_states,
                ui_rows=ui_rows,
            )

    return ui_rows, visited_states, clicked_labels


def write_combined_csv(output_path: Path, rows: list[dict[str, str]]) -> None:
    fieldnames = [
        "source_kind",
        "page_name",
        "page_url",
        "api_path",
        "http_status",
        "json_path",
        "field_name",
        "tag",
        "label",
        "row_id",
        "value",
        "value_type",
        "notes",
    ]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def save_api_record(output_dir: Path, index: int, record: ApiRecord) -> None:
    file_stub = safe_name(f"{index:03d}_{record.api_path.strip('/').replace('/', '_').replace('?', '__')}")
    save_json(
        output_dir / "raw_api" / f"{file_stub}.json",
        {
            "full_url": record.full_url,
            "api_path": record.api_path,
            "status": record.status,
            "source": record.source,
            "captured_at": record.captured_at,
            "body": record.body,
        },
    )


def build_request_context(playwright: Playwright, api_base_url: str, token: str | None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return playwright.request.new_context(base_url=api_base_url.rstrip("/"), extra_http_headers=headers, ignore_https_errors=True)


def api_get_json(request_context, relative_path: str) -> tuple[int, Any, str]:
    response = request_context.get(relative_path)
    content_type = response.headers.get("content-type", "")
    try:
        if "json" in content_type.lower():
            body = response.json()
        else:
            text = response.text()
            body = json.loads(text)
    except Exception:
        body = {"_raw": response.text()}
    return response.status, body, response.url


def fetch_explicit_api_records(playwright: Playwright, api_base_url: str, token: str | None) -> dict[str, ApiRecord]:
    records: dict[str, ApiRecord] = {}
    request_context = build_request_context(playwright, api_base_url, token)
    try:
        command_status, command_body, command_url = api_get_json(request_context, "/command-bar/stats")
        command_path = normalise_api_url(command_url, api_base_url)
        records[command_path] = ApiRecord(
            full_url=command_url,
            api_path=command_path,
            status=command_status,
            body=command_body,
            source="explicit_api_get",
            captured_at=now_iso(),
        )
        run_id = ""
        if isinstance(command_body, dict):
            run_id = command_body.get("meta", {}).get("snapshot", {}).get("runId", "")

        def maybe_as_of(path: str) -> str:
            if run_id and path.startswith("/module1/"):
                return with_query(path, as_of=run_id)
            if run_id and path.startswith("/module2/"):
                return with_query(path, as_of=run_id)
            return path

        explicit_paths = [maybe_as_of(path) for path in CORE_ENDPOINTS if path != "/command-bar/stats"]
        for path_value in explicit_paths:
            status, body, full_url = api_get_json(request_context, path_value)
            api_path = normalise_api_url(full_url, api_base_url)
            records[api_path] = ApiRecord(
                full_url=full_url,
                api_path=api_path,
                status=status,
                body=body,
                source="explicit_api_get",
                captured_at=now_iso(),
            )

        specialties = records.get(maybe_as_of("/module1/specialties"))
        doctors = records.get(maybe_as_of("/module1/doctors"))
        processes = records.get("/process-explorer/processes")
        funnel = records.get(maybe_as_of("/module2/funnel"))

        specialty_id = ""
        doctor_id = ""
        payer_id = ""
        process_name = ""

        if specialties and isinstance(specialties.body, dict) and specialties.body.get("items"):
            specialty_id = stringify(specialties.body["items"][0].get("id"))
        if doctors and isinstance(doctors.body, dict) and doctors.body.get("items"):
            doctor_id = stringify(doctors.body["items"][0].get("id"))
        if processes and isinstance(processes.body, dict) and processes.body.get("items"):
            process_name = stringify(processes.body["items"][0].get("name"))

        dynamic_paths: list[str] = []
        if specialty_id:
            dynamic_paths.append(f"/module1/specialties/{specialty_id}/answer")
        if doctor_id:
            dynamic_paths.extend(
                [
                    maybe_as_of(f"/module1/doctors/{doctor_id}"),
                    f"/module1/doctors/{doctor_id}/answer",
                    maybe_as_of(f"/module1/doctors/{doctor_id}/payers"),
                ]
            )
        if doctor_id:
            payers_path = maybe_as_of(f"/module1/doctors/{doctor_id}/payers")
            payers = records.get(payers_path)
            if payers and isinstance(payers.body, dict) and payers.body.get("items"):
                payer_id = stringify(payers.body["items"][0].get("id"))
        if doctor_id and payer_id:
            dynamic_paths.extend(
                [
                    f"/module1/doctors/{doctor_id}/payers/{payer_id}/answer",
                    f"/module1/doctors/{doctor_id}/payers/{payer_id}/patients",
                ]
            )
        if funnel and isinstance(funnel.body, dict):
            for node in funnel.body.get("nodes", []):
                stage_key = stringify(node.get("key"))
                if stage_key:
                    dynamic_paths.append(maybe_as_of(f"/module2/funnel/{stage_key}/accounts"))
        if process_name:
            dynamic_paths.append(f"/process-explorer/processes/{process_name}/answer")

        for path_value in dynamic_paths:
            status, body, full_url = api_get_json(request_context, path_value)
            api_path = normalise_api_url(full_url, api_base_url)
            records[api_path] = ApiRecord(
                full_url=full_url,
                api_path=api_path,
                status=status,
                body=body,
                source="explicit_api_get",
                captured_at=now_iso(),
            )
    finally:
        request_context.dispose()
    return records


def run_scrape(args: argparse.Namespace) -> Path:
    output_dir = ensure_output_dir(args.output_dir)
    api_records: dict[str, ApiRecord] = {}
    ui_rows: list[dict[str, str]] = []
    visited_ui_states: list[dict[str, str]] = []
    browser_captured = 0
    login_metadata: dict[str, str] = {}
    token: str | None = None
    token_source = ""

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=args.headless, slow_mo=args.slow_mo_ms)
        context = browser.new_context(ignore_https_errors=True)
        context.set_default_timeout(args.timeout_ms)
        page = context.new_page()

        def handle_response(response) -> None:
            nonlocal browser_captured, token, token_source
            url = response.url
            if "/api/v1/" not in url:
                return
            browser_captured += 1
            api_path = normalise_api_url(url, args.api_base_url)
            try:
                body = response.json()
            except Exception:
                try:
                    body = json.loads(response.text())
                except Exception:
                    body = {"_raw": response.text()}
            api_records[api_path] = ApiRecord(
                full_url=url,
                api_path=api_path,
                status=response.status,
                body=body,
                source="browser_network",
                captured_at=now_iso(),
            )
            if api_path.startswith("/auth/token") and isinstance(body, dict) and body.get("access"):
                token = stringify(body["access"])
                token_source = "auth_response"

        page.on("response", handle_response)

        page.goto(args.app_url, wait_until="domcontentloaded")
        login_metadata = login(page, args.username, args.password, args.timeout_ms)

        if not token:
            token, token_source = capture_local_storage_token(page)

        ui_rows, visited_ui_states, clicked_tabs = explore_interactive_views(
            page,
            app_url=args.app_url,
            username=args.username,
            password=args.password,
            output_dir=output_dir,
            screenshot=args.screenshot,
            max_rows=args.max_ui_rows_per_view,
            timeout_ms=args.timeout_ms,
        )

        for route_name, route_url in discover_internal_links(page, args.app_url):
            if route_url != page.url:
                try:
                    page.goto(route_url, wait_until="domcontentloaded")
                    page.wait_for_load_state("networkidle", timeout=args.timeout_ms)
                except TimeoutError:
                    pass
            route_rows = collect_ui_rows(page, f"route_{route_name}", args.max_ui_rows_per_view)
            maybe_capture_screenshot(page, output_dir, f"route_{route_name}", args.screenshot)
            if route_rows:
                ui_rows.extend(route_rows)

        explicit_records = fetch_explicit_api_records(playwright, args.api_base_url, token)
        api_records.update(explicit_records)
        browser.close()

    ordered_records = sorted(api_records.values(), key=lambda item: item.api_path)
    for index, record in enumerate(ordered_records, start=1):
        save_api_record(output_dir, index, record)

    combined_rows: list[dict[str, str]] = []
    for record in ordered_records:
        combined_rows.extend(
            flatten_json_rows(
                record.body,
                source_kind="api",
                api_path=record.api_path,
                http_status=record.status,
            )
        )
    combined_rows.extend(ui_rows)
    combined_rows.sort(
        key=lambda row: (
            row.get("source_kind", ""),
            row.get("api_path", ""),
            row.get("page_name", ""),
            row.get("json_path", ""),
            row.get("label", ""),
            row.get("row_id", ""),
        )
    )

    write_combined_csv(output_dir / "combined_live_numbers.csv", combined_rows)
    save_json(
        output_dir / "manifest.json",
        {
            "generatedAt": now_iso(),
            "appUrl": args.app_url,
            "apiBaseUrl": args.api_base_url,
            "headless": args.headless,
            "timeoutMs": args.timeout_ms,
            "login": login_metadata,
            "tokenCaptured": bool(token),
            "tokenSource": token_source,
            "browserApiResponsesCaptured": browser_captured,
            "apiResponseFiles": len(ordered_records),
            "combinedCsvRows": len(combined_rows),
            "uiRows": len(ui_rows),
            "clickedTabs": clicked_tabs,
            "visitedUiStates": visited_ui_states,
            "outputs": {
                "combinedCsv": "combined_live_numbers.csv",
                "rawApiDir": "raw_api",
                "uiSnapshotsDir": "ui_snapshots",
            },
        },
    )
    (output_dir / "README.txt").write_text(
        "\n".join(
            [
                "Live Playwright scrape output",
                f"Generated: {now_iso()}",
                f"App URL: {args.app_url}",
                f"API base URL: {args.api_base_url}",
                "",
                "Files:",
                "- combined_live_numbers.csv : combined API-derived rows + rendered UI rows",
                "- raw_api/*.json            : one raw JSON file per captured API response",
                "- manifest.json             : scrape metadata",
                "- ui_snapshots/*.png        : optional screenshots when --screenshot is used",
            ]
        ),
        encoding="utf-8",
    )
    return output_dir


def main() -> int:
    args = parse_args()
    try:
        output_dir = run_scrape(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(output_dir)
    print(output_dir / "combined_live_numbers.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
