"""Shared HTML cleaning — strips noise, scopes to date elements, normalizes whitespace."""

from __future__ import annotations

import re

import structlog
from bs4 import BeautifulSoup

logger = structlog.get_logger()

# Date pattern used for scoping and coverage checks (supports yearless "15.6." and 20xx)
DATE_RE = re.compile(
    r"(?<!\d)\d{1,2}\.\d{1,2}\.(?:20\d{2})?(?!\d)"
    r"|\b20\d{2}-\d{2}-\d{2}\b"
)

# Attributes worth keeping for event extraction
_KEEP_ATTRS = {"href", "src", "datetime", "alt"}

# Tags that never contain event data
_NOISE_TAGS = [
    "script", "style", "nav", "footer", "header",
    "iframe", "noscript", "svg", "form", "aside",
    "link", "meta", "picture", "source",
]

# Parent tags for scoping
_GOOD_PARENTS = {"article", "section", "li", "tr"}
_OK_PARENTS = {"div", "ul", "ol", "table", "main"}
_STOP_TAGS = {"body", "[document]"}


def clean_html(
    html: str,
    css_selector: str | None = None,
    scope_to_dates: bool = True,
) -> str:
    """Strip non-content elements, attributes, and noise to minimize tokens.

    Used by LlmExtractor for extraction and by the adapter for content hashing.
    """
    soup = BeautifulSoup(html, "lxml")

    # Remove elements that never contain event data (keep header/footer inside <article> cards)
    for tag in soup.find_all(_NOISE_TAGS):
        if tag.name in ("header", "footer") and tag.find_parent("article") is not None:
            continue
        tag.decompose()

    # Remove hidden elements (case-insensitive)
    for tag in soup.find_all(attrs={"style": lambda s: s and "display:none" in s.lower().replace(" ", "")}):
        tag.decompose()

    # Scope to CSS selector if specified
    if css_selector:
        try:
            selected = soup.select(css_selector)
        except Exception as e:
            logger.warning("css_selector_error", selector=css_selector, error=str(e))
            selected = []
        if selected:
            soup = BeautifulSoup("\n".join(str(el) for el in selected), "lxml")
        else:
            logger.warning("css_selector_miss", selector=css_selector)

    # Strip attributes to reduce token count — keep only href, src, datetime, alt
    for tag in soup.find_all(True):
        attrs = dict(tag.attrs)
        for attr in attrs:
            if attr not in _KEEP_ATTRS:
                del tag[attr]

    # Scope to date-containing elements to minimize tokens
    body = soup.find("body") or soup
    if scope_to_dates:
        result = _scope_to_dated_elements(body)
    else:
        result = str(body)

    # Normalize whitespace to reduce token count
    result = re.sub(r'\n\s*\n', '\n', result)  # Collapse blank lines
    result = re.sub(r'  +', ' ', result)  # Collapse multiple spaces
    return result.strip()


def _scope_to_dated_elements(root) -> str:
    """Keep only DOM elements that contain or are near date patterns.

    Walks the tree, finds text nodes with dates, climbs to the nearest
    block-level parent that likely represents an event card/item,
    and keeps those blocks. Falls back to full content if scoping
    removes too much.
    """
    dated_blocks: set[int] = set()

    for text_node in root.find_all(string=DATE_RE):
        el = text_node.parent
        best = None
        # Walk up — prefer article/section/li, accept div if nothing better
        while el and el.name not in _STOP_TAGS:
            if el.name in _GOOD_PARENTS:
                best = el
                break
            if el.name in _OK_PARENTS:
                best = el
                # Don't break — keep walking up in case there's an article above
            el = el.parent
        # If the best block is small, walk up one more level for context
        if best is not None:
            text_len = len(best.get_text())
            if text_len < 100 and best.parent and best.parent.name not in _STOP_TAGS:
                best = best.parent
            dated_blocks.add(id(best))

    if not dated_blocks:
        return str(root)

    # Collect the dated blocks (preserving document order, skipping nested duplicates)
    parts = []
    seen: set[int] = set()
    for el in root.descendants:
        if hasattr(el, "name") and id(el) in dated_blocks and id(el) not in seen:
            if any(id(p) in seen for p in el.parents):
                continue
            parts.append(str(el))
            seen.add(id(el))

    result = "\n".join(parts)

    # If scoping removed too much content, fall back to full
    full = str(root)
    if len(result) < min(500, len(full) * 0.1):
        return full

    return result
