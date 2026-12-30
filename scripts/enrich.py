#!/usr/bin/env python3
"""Standalone deep website contact enricher for Google Maps Scraper Kit.

Decouples website crawling (emails, phones, WhatsApp, addresses, social links) from Google Maps
grid scraping so both steps can be run, resumed, and tuned independently:

  # Step 1: Scrape Google Maps / grid listings ONLY (no website crawl)
  python3 scripts/scrape.py --city "Austin, TX" --grid 6 --depth 10 --maps-only --out leads_raw.csv "coffee shops"

  # Step 2: Deep-crawl every nook and corner of each business's website
  python3 scripts/enrich.py --in leads_raw.csv --out leads_enriched.csv --max-pages 12 --verify-emails

Zero third-party dependencies (Python standard library only; optional Playwright via --browser-sites).
"""
import argparse
import csv
import html as _html
import json
import os
import re
import sys
import threading
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

if sys.platform == "win32":
    for _s in (sys.stdout, sys.stderr):
        if hasattr(_s, "reconfigure"):
            try:
                _s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import scrape  # reuses SSRF guards, owns_site, is_real_email, filter_emails_for_row, cross-row scrubbers


# ── Deep page-discovery patterns (generalized for local businesses) ───────────
# Ranked from highest-yield contact pages down to team, locations, and legal/policy pages.
DEEP_PAGE_TIERS = (
    # Tier 0: direct contact & enquiry pages
    re.compile(
        r"contact|reach[-_ ]?us|get[-_ ]?in[-_ ]?touch|connect[-_ ]?with|kontakt|impressum|"
        r"enquir|inquir|locate[-_ ]?us|write[-_ ]?to[-_ ]?us",
        re.I,
    ),
    # Tier 1: about, company overview & public info pages
    re.compile(
        r"about|who[-_ ]?we[-_ ]?are|our[-_ ]?story|overview|company|disclosure|public[-_ ]?info",
        re.I,
    ),
    # Tier 2: team, leadership, management & directory pages
    re.compile(
        r"our[-_ ]?team|team|leadership|management|staff|people|directory|founder|director|administration",
        re.I,
    ),
    # Tier 3: locations, branches, stores, offices & bookings
    re.compile(
        r"location|locations|branch|branches|store|stores|office|offices|find[-_ ]?us|visit[-_ ]?us|booking|appointment|quote",
        re.I,
    ),
    # Tier 4: support, helpdesk & legal/policy pages (often carry the official inbox)
    re.compile(
        r"support|helpdesk|customer[-_ ]?service|feedback|faq|privacy|terms|legal|disclaimer",
        re.I,
    ),
)

_SKIP_URL_EXT = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".avif", ".ico", ".bmp",
    ".mp4", ".mp3", ".avi", ".mov", ".webm", ".wav", ".ogg",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".dmg", ".apk",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf", ".eot",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
)
_SKIP_URL_PATH = re.compile(
    r"/(?:wp-json|wp-content/uploads|wp-admin|wp-login|cart|checkout|my-account|login|register|"
    r"tag|category|author|feed|search|gallery|photos|videos|events/\d{4}|blog/\d{4})/",
    re.I,
)
_BROCHURE_PDF_RE = re.compile(
    r"contact|brochure|catalog|catalogue|menu|profile|info|disclosure|about|directory|factsheet",
    re.I,
)
_ROOT_FALLBACKS = (
    "/contact", "/contact-us", "/about", "/about-us",
    "/team", "/locations", "/support", "/privacy-policy",
)

# ── Deep email / contact extraction patterns ──────────────────────────────────
_IFRAME_RE = re.compile(r"<iframe\b[^>]{0,1000}?src\s*=\s*[\"']([^\"']{1,2000})[\"']", re.I)
_DATA_EMAIL_RE = re.compile(
    r"\bdata-(?:email|mail|contact|e-mail|address)\s*=\s*[\"']([^\"']{3,120})[\"']",
    re.I,
)
_DATA_SPLIT_RE = re.compile(
    r"\bdata-(?:user|name|mail-user)\s*=\s*[\"']([A-Za-z0-9._%+-]{1,64})[\"'][^>]{0,200}?"
    r"\bdata-(?:domain|host|mail-domain)\s*=\s*[\"']([A-Za-z0-9.-]+\.[A-Za-z]{2,24})[\"']",
    re.I | re.S,
)
_DATA_SPLIT_REV_RE = re.compile(
    r"\bdata-(?:domain|host|mail-domain)\s*=\s*[\"']([A-Za-z0-9.-]+\.[A-Za-z]{2,24})[\"'][^>]{0,200}?"
    r"\bdata-(?:user|name|mail-user)\s*=\s*[\"']([A-Za-z0-9._%+-]{1,64})[\"']",
    re.I | re.S,
)
# Explicit JS email concatenation: 'info' + '@' + 'example.com' or ['info', 'example.com'].join('@')
_JS_CONCAT_RE = re.compile(
    r"['\"]([A-Za-z0-9._%+-]{1,64})['\"]\s*\+\s*['\"]@['\"]\s*\+\s*['\"]([A-Za-z0-9.-]+\.[A-Za-z]{2,24})['\"]"
    r"|['\"]([A-Za-z0-9._%+-]{1,64})@['\"]\s*\+\s*['\"]([A-Za-z0-9.-]+\.[A-Za-z]{2,24})['\"]"
    r"|\[\s*['\"]([A-Za-z0-9._%+-]{1,64})['\"]\s*,\s*['\"]([A-Za-z0-9.-]+\.[A-Za-z]{2,24})['\"]\s*\]\s*\.join\(\s*['\"]@['\"]\s*\)",
    re.I,
)
# CSS RTL reversed email spans: <span style="unicode-bidi:bidi-override;direction:rtl;">moc.elpmaxe@ofni</span>
_RTL_SPAN_RE = re.compile(
    r"<(?:span|a|div|p)\b[^>]{0,300}?(?:bidi-override|direction\s*:\s*rtl)[^>]{0,300}>([^<]{5,120})</(?:span|a|div|p)>",
    re.I | re.S,
)
# Next.js / structured script JSON explicit email fields (never blind regex over arbitrary JS)
_NEXT_DATA_RE = re.compile(
    r"<script\b[^>]{0,200}id=[\"']__NEXT_DATA__[\"'][^>]{0,200}>(.{0,300000}?)</script>",
    re.I | re.S,
)
_JSON_EMAIL_KEY_RE = re.compile(
    r'"(?:email|e_mail|email_id|emailId|emailAddress|officialEmail|contactEmail|businessEmail|salesEmail|supportEmail)"\s*:\s*"(?:mailto:)?([^"\\\s]{3,120})"',
    re.I,
)
_JSON_PHONE_KEY_RE = re.compile(
    r'"(?:telephone|phone|phoneNumber|mobile|contactNumber)"\s*:\s*"([^"\\]{7,40})"',
    re.I,
)
_JSONLD_SAMEAS_RE = re.compile(r'"sameAs"\s*:\s*(\[[^\]]{1,4000}\]|"[^"]{5,300}")', re.I | re.S)
_ADDRESS_TAG_RE = re.compile(r"<address\b[^>]{0,300}>(.{10,600}?)</address>", re.I | re.S)
_ITEMPROP_ADDR_RE = re.compile(
    r'itemprop=["\'](?:streetAddress|addressLocality|addressRegion|postalCode)["\'][^>]{0,200}>([^<]{2,200})<',
    re.I,
)
# Visible phone numbers explicitly labeled with phone/call/tel/mobile/helpline (horizontal whitespace only so phone never bleeds into next block)
_LABELED_PHONE_RE = re.compile(
    r"(?:phone|ph\.?|tel\.?|mobile|mob\.?|call(?:\s+us)?|helpline|contact\s+no\.?)[ \t]*[:\-]?[ \t]*"
    r"(\+?\d[\d \t\-().]{6,18}\d)",
    re.I,
)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|li|tr|td|th|br|address|section|article|header|footer|h[1-6])\b[^>]{0,500}>", re.I)
_SITEMAP_LOC_RE = re.compile(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", re.I)
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
_PDF_MAILTO_RE = re.compile(rb"mailto:([A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})", re.I)


_SCRIPT_SRC_RE = re.compile(r"<script\b[^>]{0,600}?\bsrc\s*=\s*[\"']([^\"']{1,1000}\.js(?:\?[^\"']*)?)[\"']", re.I)
_VENDOR_JS_RE = re.compile(r"(?:jquery|bootstrap|polyfill|vendor|chunk-vendors|analytics|gtag|gtm|fbevents|recaptcha|swiper|owl|aos|fontawesome|gsap|slick)", re.I)


def _iter_inline_scripts(html_doc):
    """Linear-time O(N) iterator over inline <script> bodies (without src=). Zero regex backtracking."""
    if not html_doc:
        return
    src = html_doc[:scrape._MAX_HTML_BYTES]
    low = src.lower()
    i, n = 0, len(src)
    while i < n:
        pos = low.find("<script", i)
        if pos == -1:
            break
        nxt = low[pos + 7:pos + 8]
        if nxt and nxt not in (" ", "\t", "\r", "\n", ">", "/"):
            i = pos + 7
            continue
        gt = low.find(">", pos + 7)
        if gt == -1:
            break
        end = low.find("</script>", gt + 1)
        if end == -1:
            break
        open_tag = low[pos:gt]
        if "src=" not in open_tag and "src =" not in open_tag:
            yield src[gt + 1:end]
        i = end + 9


def _fetch_bytes(url, timeout=8, cap=600_000):
    """Fetch up to `cap` raw bytes from a public URL using scrape.py's SSRF + hard-stop opener
    (strict TLS verification, respecting _BLOCKED_HOSTS)."""
    if not url:
        return b""
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    try:
        host = scrape._host(url)
        if not host or host in scrape._BLOCKED_HOSTS:
            return b""
        if not scrape._is_public_host(urllib.parse.urlparse(url).hostname or ""):
            return b""
        headers = {
            "User-Agent": scrape._BROWSER_UA,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
        }
        req = urllib.request.Request(scrape._ascii_url(url), headers=headers)
        try:
            with scrape._fetch_window(), scrape._OPENER.open(req, timeout=timeout) as resp:
                raw = scrape._read_capped(resp, cap, 2 * timeout)
                enc = (resp.headers.get("Content-Encoding") or "").lower()
        except Exception as e:
            if scrape._ALLOW_EXPIRED_SSL and scrape._is_cert_verify_error(e):
                with scrape._fetch_window(), scrape._OPENER_INSECURE.open(req, timeout=timeout) as resp:
                    raw = scrape._read_capped(resp, cap, 2 * timeout)
                    enc = (resp.headers.get("Content-Encoding") or "").lower()
            else:
                return b""
        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            try:
                raw = scrape.gzip.decompress(raw)
            except Exception:
                pass
        return raw[:cap]
    except Exception:
        return b""


def extract_emails_from_pdf(pdf_bytes, site_host=""):
    """Pure-stdlib email extractor for business brochure / info / catalog PDFs.
    Scans /URI (mailto:...) annotations and FlateDecode compressed text streams."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF"):
        return []
    found = []
    # 1. Raw mailto: URIs in PDF annotations
    for m in _PDF_MAILTO_RE.findall(pdf_bytes):
        e = m.decode("latin-1", "ignore").strip().lower()
        if scrape.is_real_email(e) and e not in found:
            found.append(e)
    # 2. Uncompressed text + zlib-decompressed FlateDecode streams
    chunks = [pdf_bytes[:200_000].decode("latin-1", "ignore")]
    for stream in _PDF_STREAM_RE.findall(pdf_bytes)[:80]:
        try:
            raw = zlib.decompress(stream)
        except Exception:
            try:
                raw = zlib.decompress(stream, -zlib.MAX_WBITS)
            except Exception:
                continue
        text = raw.decode("latin-1", "ignore")
        if "@" in text:
            # PDF text operators split strings like (info)(@example.com) or (info@example.com)
            joined = re.sub(r"\)\s*-?\d*(?:\.\d+)?\s*\(", "", text)
            chunks.append(joined)
    site = scrape._host(site_host or "")
    for blob in chunks:
        for e in scrape.EMAIL_RE.findall(blob):
            e = e.strip().lower()
            if scrape.is_real_email(e) and e not in found:
                found.append(e)
    return sorted(found, key=lambda e: not scrape._on_site(e, site))


def extract_deep_emails(html_doc, site_host=""):
    """Extract emails from every nook and corner of an HTML page:
      - mailto: links (including HTML-encoded entities & percent encoding)
      - Cloudflare data-cfemail & /cdn-cgi/l/email-protection
      - JSON-LD (application/ld+json) & Next.js (__NEXT_DATA__) explicit email fields
      - data-email / data-mail / split data-user + data-domain attributes
      - JS string-concatenation ('a' + '@' + 'b.com', ['a','b.com'].join('@'))
      - CSS RTL / bidi-override reversed emails
      - Multi-dot bracketed de-obfuscation (info [at] example [dot] co [dot] uk)
      - Plain visible text (with scripts, styles, comments and agency credits stripped)
    """
    if not html_doc:
        return []
    raw = html_doc[:scrape._MAX_HTML_BYTES]
    site = scrape._host(site_host or "")
    candidates = []

    # 1. Mailto, Cloudflare, bracketed de-obfuscation, plain visible emails & JSON-LD (uncapped so
    #    high-priority contact/sales emails are never truncated before ranking)
    cleaned = _html.unescape(scrape._clean_html_for_extraction(raw))
    candidates.extend(scrape.MAILTO_RE.findall(cleaned))
    candidates.extend(scrape._cf_decode(a or b) for a, b in scrape._CFEMAIL_RE.findall(cleaned))
    candidates.extend(
        f"{m[0]}@{re.sub(scrape._DOT, '.', m[1], flags=re.I).replace(' ', '')}.{m[2]}"
        for m in scrape._DEOBF_RE.findall(cleaned)
    )
    candidates.extend(scrape.EMAIL_RE.findall(cleaned))

    # 2. Next.js __NEXT_DATA__ & JSON-LD explicit email keys
    for blk in _NEXT_DATA_RE.findall(raw):
        candidates.extend(_JSON_EMAIL_KEY_RE.findall(blk))
    for blk in scrape._JSONLD_BLOCK_RE.findall(raw):
        candidates.extend(scrape._JSONLD_EMAIL_RE.findall(blk))
        candidates.extend(_JSON_EMAIL_KEY_RE.findall(blk))

    # 3. Explicit JS email concatenation patterns (only safe, targeted assembly patterns)
    for groups in _JS_CONCAT_RE.findall(raw):
        pairs = [(groups[0], groups[1]), (groups[2], groups[3]), (groups[4], groups[5])]
        for loc, dom in pairs:
            if loc and dom:
                candidates.append(f"{loc}@{dom}")

    # 4. data-* attributes & CSS RTL reversed spans on cleaned HTML
    candidates.extend(_DATA_EMAIL_RE.findall(cleaned))
    for loc, dom in _DATA_SPLIT_RE.findall(cleaned):
        candidates.append(f"{loc}@{dom}")
    for dom, loc in _DATA_SPLIT_REV_RE.findall(cleaned):
        candidates.append(f"{loc}@{dom}")
    for rtl_text in _RTL_SPAN_RE.findall(cleaned):
        rev = rtl_text.strip()[::-1]
        candidates.extend(scrape.EMAIL_RE.findall(rev))

    found = []
    for e in candidates:
        e = scrape._normalize_email(e)
        if scrape.is_real_email(e) and e not in found:
            found.append(e)
    return sorted(found, key=lambda e: not scrape._on_site(e, site))


def _is_brand_matched_email(email, row):
    """True when `email` clearly belongs to `row` (own domain OR brand-token match in domain/local).
    Used as a strict gate when extracting emails from JS hydration payloads or SPA JS bundles so
    third-party plugin / package-author emails never leak."""
    site = scrape._host(row.get("website") or "")
    if scrape._on_site(email, site):
        return True
    local, _, dom = email.rpartition("@")
    brand_tokens = scrape._row_brand_tokens(row)
    own_label = scrape._host_brand_label(site)
    dom_label = scrape._host_brand_label(dom)
    if dom not in scrape._FREE_MAIL_DOMAINS:
        if own_label and dom_label and (
            own_label == dom_label
            or (len(own_label) >= 5 and own_label in dom)
            or (len(dom_label) >= 5 and dom_label in site)
        ):
            return True
        return scrape._matches_tokens(dom, brand_tokens) or scrape._matches_tokens(local, brand_tokens)
    # For free-mail inside JS/SPA bundles, require explicit business brand match in local part
    return scrape._matches_tokens(local, brand_tokens)


def extract_brand_script_emails(html_doc, row):
    """Extract strictly brand-matched emails from inline SSR/hydration <script> payloads
    (Next.js self.__next_f.push, SingleInterface/Wix JSON, Nuxt, React initial state)."""
    if not html_doc:
        return []
    found = []
    for blk in _iter_inline_scripts(html_doc):
        if "@" not in blk:
            continue
        # Decode common JSON escapes (\/ and \u0040)
        text = blk.replace("\\/", "/").replace("\\u0040", "@")
        for e in scrape.EMAIL_RE.findall(text):
            e = scrape._normalize_email(e)
            if scrape.is_real_email(e) and _is_brand_matched_email(e, row) and e not in found:
                found.append(e)
    return found


def extract_spa_bundle_emails(home_html, site_url, row):
    """When the homepage is a tiny JS-only SPA shell (e.g. Vite/React/Vue < 8 KB with < 250 chars
    of visible text), scan up to 2 same-host non-vendor app JS bundles for strictly brand-matched emails."""
    if not home_html or len(home_html) > 8000:
        return []
    visible = " ".join(scrape._TAG_RE.sub(" ", scrape._strip_html_noise_linear(home_html)).split())
    if len(visible) >= 250:
        return []
    host = scrape._host(site_url or "")
    if not host:
        return []
    bundles = []
    for src in _SCRIPT_SRC_RE.findall(home_html):
        if _VENDOR_JS_RE.search(src):
            continue
        try:
            u = urllib.parse.urljoin(site_url, src.strip())
        except ValueError:
            continue
        if u.startswith(("http://", "https://")) and scrape._host(u) == host and u not in bundles:
            bundles.append(u)
            if len(bundles) >= 2:
                break
    found = []
    for bu in bundles:
        js_bytes = _fetch_bytes(bu, timeout=8, cap=2_000_000)
        if not js_bytes:
            continue
        js_text = js_bytes.decode("utf-8", "ignore")
        if "@" not in js_text:
            continue
        for e in scrape.EMAIL_RE.findall(js_text):
            e = scrape._normalize_email(e)
            if scrape.is_real_email(e) and _is_brand_matched_email(e, row) and e not in found:
                found.append(e)
    return found


def extract_deep_phones(html_doc):
    """Extract (phone, whatsapp) from wa.me, tel:, JSON-LD telephone, and labeled contact numbers."""
    if not html_doc:
        return "", ""
    phone, whatsapp = scrape.extract_phone(html_doc)
    raw = html_doc[:scrape._MAX_HTML_BYTES]
    cleaned = _html.unescape(scrape._clean_html_for_extraction(raw))

    if not phone:
        # Check tel: separately in case wa.me returned early in scrape.extract_phone
        for m in scrape._TEL_RE.finditer(cleaned):
            val = re.sub(r"[^\d+]", "", urllib.parse.unquote(m.group(1)).strip())
            digits = val.lstrip("+")
            if scrape._is_valid_phone_digits(digits):
                phone = f"+{digits}" if val.startswith("+") else digits
                break

    if not phone:
        # Check JSON-LD / __NEXT_DATA__ explicit phone fields
        for blk in scrape._JSONLD_BLOCK_RE.findall(raw) + _NEXT_DATA_RE.findall(raw):
            for m in _JSON_PHONE_KEY_RE.findall(blk):
                val = re.sub(r"[^\d+]", "", m.strip())
                digits = val.lstrip("+")
                if scrape._is_valid_phone_digits(digits):
                    phone = f"+{digits}" if val.startswith("+") else digits
                    break
            if phone:
                break

    if not phone:
        # Check visibly labeled phone numbers ("Phone: +91 80 1234 5678"), preserving block boundaries
        # so trailing house numbers / pin codes in the next element never glue onto the phone digits.
        visible = scrape._TAG_RE.sub(" ", _BLOCK_TAG_RE.sub("\n", cleaned))
        for m in _LABELED_PHONE_RE.finditer(visible):
            val = re.sub(r"[^\d+]", "", m.group(1).strip())
            digits = val.lstrip("+")
            if scrape._is_valid_phone_digits(digits):
                phone = f"+{digits}" if val.startswith("+") else digits
                break

    return phone, whatsapp


def extract_deep_address(html_doc):
    """Extract a clean physical address from JSON-LD PostalAddress, schema microdata, or <address>."""
    if not html_doc:
        return ""
    raw = html_doc[:scrape._MAX_HTML_BYTES]

    # 1. JSON-LD PostalAddress
    for blk in scrape._JSONLD_BLOCK_RE.findall(raw):
        try:
            data = json.loads(blk)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if isinstance(item.get("@graph"), list):
                    stack.extend(item["@graph"])
                addr = item.get("address")
                if isinstance(addr, str) and 12 <= len(addr.strip()) <= 220:
                    return " ".join(addr.split())
                if isinstance(addr, dict):
                    parts = [
                        str(addr.get(k) or "").strip()
                        for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode")
                    ]
                    joined = ", ".join(p for p in parts if p)
                    if 12 <= len(joined) <= 240:
                        return " ".join(joined.split())
            elif isinstance(item, list):
                stack.extend(item)

    # 2. Schema.org microdata itemprop
    cleaned = scrape._clean_html_for_extraction(raw)
    micro = [p.strip() for p in _ITEMPROP_ADDR_RE.findall(cleaned) if p.strip()]
    if micro:
        joined = ", ".join(dict.fromkeys(micro))
        if 12 <= len(joined) <= 240:
            return " ".join(_html.unescape(joined).split())

    # 3. HTML <address> tag
    for m in _ADDRESS_TAG_RE.findall(cleaned):
        text = " ".join(_html.unescape(scrape._TAG_RE.sub(" ", m)).split())
        if 15 <= len(text) <= 220 and not scrape.EMAIL_RE.fullmatch(text):
            return text

    return ""


def extract_deep_socials(html_doc):
    """Extract social links from HTML body + JSON-LD sameAs arrays."""
    out = scrape._find_socials(html_doc)
    if all(out.values()) or not html_doc:
        return out
    for blk in scrape._JSONLD_BLOCK_RE.findall(html_doc[:scrape._MAX_HTML_BYTES]):
        for same_as in _JSONLD_SAMEAS_RE.findall(blk):
            extra = scrape._find_socials(same_as)
            for k, v in extra.items():
                if v and not out[k]:
                    out[k] = v
    return out


def _rank_url(url, anchor_text=""):
    """Return tier rank (0..4) for a URL + anchor text, or None if not a contact/info page."""
    haystack = urllib.parse.unquote(url) + " " + (anchor_text or "")
    for i, rx in enumerate(DEEP_PAGE_TIERS):
        if rx.search(haystack):
            return i
    return None


def _canon_url_key(url):
    return re.sub(r"^https?://(?:www\.)?", "", url).rstrip("/").lower()


def _discover_sitemap_urls(base_url, host, max_urls=15):
    """Fetch /sitemap.xml (and up to 2 page sub-sitemaps) to uncover deep contact/about pages."""
    p = urllib.parse.urlsplit(base_url)
    root = f"{p.scheme}://{p.netloc}"
    xml = scrape._fetch_html(root + "/sitemap.xml", timeout=6)
    if not xml or "<loc>" not in xml.lower():
        return []
    locs = _SITEMAP_LOC_RE.findall(xml)
    urls = []
    sub_sitemaps = [u for u in locs if u.lower().endswith(".xml") and scrape._host(u) == host]
    if sub_sitemaps:
        # Prefer page-sitemap.xml over post/image sitemaps
        sub_sitemaps.sort(key=lambda u: (0 if "page" in u.lower() else 1, len(u)))
        for sm in sub_sitemaps[:2]:
            sub_xml = scrape._fetch_html(sm, timeout=6)
            if sub_xml:
                urls.extend(_SITEMAP_LOC_RE.findall(sub_xml))
    else:
        urls.extend(locs)

    ranked = []
    for u in urls:
        if scrape._host(u) != host or _SKIP_URL_PATH.search(u):
            continue
        low = u.lower().split("?")[0]
        if low.endswith(_SKIP_URL_EXT) or low.endswith(".pdf"):
            continue
        r = _rank_url(u)
        if r is not None:
            ranked.append((r, len(u), u))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [u for _, _, u in ranked[:max_urls]]


def discover_site_pages(home_html, base_url, max_pages=12, fetch_sitemap=True, include_pdfs=True):
    """Discover prioritized same-site HTML pages (and up to 2 brochure/info PDFs) from homepage links,
    same-origin iframes, optional sitemap.xml, and root fallbacks.

    Branch subpages and shared hosts stay strictly scoped to their own path prefix.
    Returns (html_urls, pdf_urls).
    """
    if not base_url:
        return [], []
    if not base_url.startswith(("http://", "https://")):
        base_url = "http://" + base_url
    host = scrape._host(base_url)
    if not host:
        return [], []

    prefix = scrape._scope_prefix(base_url)
    base_key = _canon_url_key(base_url)
    cleaned = scrape._clean_html_for_extraction(home_html or "")
    ranked_html = []
    pdf_candidates = []

    def in_scope(url):
        if not (url.startswith(("http://", "https://")) and scrape._host(url) == host):
            return False
        if prefix:
            u_path = (urllib.parse.urlsplit(url).path or "").lower().rstrip("/")
            if not (u_path == prefix or u_path.startswith(prefix + "/")):
                return False
        return True

    # 1. Same-origin <iframe> sources (embedded contact/about sections)
    for src in _IFRAME_RE.findall(cleaned):
        try:
            url = urllib.parse.urldefrag(urllib.parse.urljoin(base_url, src.strip()))[0]
        except ValueError:
            continue
        if in_scope(url) and not url.lower().split("?")[0].endswith(_SKIP_URL_EXT):
            ranked_html.append((0, len(url), url))

    # 2. All <a href="..."> links on homepage
    for href, text in scrape.HREF_RE.findall(cleaned):
        href = href.strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")) or "{{" in href or "}}" in href:
            continue
        try:
            url = urllib.parse.urldefrag(urllib.parse.urljoin(base_url, href))[0]
        except ValueError:
            continue
        if not in_scope(url) or _SKIP_URL_PATH.search(url):
            continue
        path_low = url.lower().split("?")[0]
        if path_low.endswith(".pdf"):
            if include_pdfs and _BROCHURE_PDF_RE.search(urllib.parse.unquote(url) + " " + text):
                pdf_candidates.append(url)
            continue
        if path_low.endswith(_SKIP_URL_EXT):
            continue
        rank = _rank_url(url, text)
        if rank is not None:
            ranked_html.append((rank, len(url), url))

    # 3. Optional sitemap.xml discovery (root sites only, never shared hosts or branch subpages)
    if fetch_sitemap and not prefix and len(ranked_html) < max_pages:
        for u in _discover_sitemap_urls(base_url, host, max_urls=max_pages):
            rank = _rank_url(u)
            if rank is not None:
                ranked_html.append((rank, len(u), u))

    # 4. Root fallbacks (root sites only)
    fallbacks = [] if prefix else [urllib.parse.urljoin(base_url, p) for p in _ROOT_FALLBACKS]

    seen = {base_key}
    html_urls = []
    for _, _, u in sorted(ranked_html, key=lambda x: (x[0], x[1])):
        k = _canon_url_key(u)
        if k not in seen:
            seen.add(k)
            html_urls.append(u)
            if len(html_urls) >= max_pages:
                break
    if len(html_urls) < max_pages:
        for u in fallbacks:
            k = _canon_url_key(u)
            if k not in seen:
                seen.add(k)
                html_urls.append(u)
                if len(html_urls) >= max_pages:
                    break

    pdf_urls, seen_pdf = [], set()
    for u in pdf_candidates:
        k = _canon_url_key(u)
        if k not in seen_pdf:
            seen_pdf.add(k)
            pdf_urls.append(u)
            if len(pdf_urls) >= 2:
                break

    return html_urls, pdf_urls


def classify_email_confidence(emails_str, row):
    """Rate confidence of a row's primary email:
      - 'high'   : own website domain or verified brand-matching custom domain
      - 'medium' : free-mail whose local part matches the business/branch name, or non-vendor custom domain
      - 'low'    : generic/personal free-mail without brand match
      - ''       : no email
    """
    emails = [x.strip().lower() for x in (emails_str or "").split(",") if x.strip()]
    if not emails:
        return ""
    primary = emails[0]
    local, _, dom = primary.rpartition("@")
    site = scrape._host(row.get("website") or "")
    if scrape._on_site(primary, site):
        return "high"
    brand_tokens = scrape._row_brand_tokens(row)
    branch_tokens = scrape._row_branch_tokens(row)
    own_label = scrape._host_brand_label(site)
    dom_label = scrape._host_brand_label(dom)
    if dom not in scrape._FREE_MAIL_DOMAINS:
        same_brand = (
            (own_label and dom_label and (own_label == dom_label or (len(own_label) >= 5 and own_label in dom) or (len(dom_label) >= 5 and dom_label in site)))
            or scrape._matches_tokens(dom, brand_tokens)
            or scrape._matches_tokens(local, brand_tokens)
        )
        return "high" if same_brand else "medium"
    if scrape._matches_tokens(local, brand_tokens) or scrape._matches_tokens(local, branch_tokens):
        return "medium"
    return "low"


def _has_verified_own_or_brand_email(emails, row):
    if not emails:
        return False
    return classify_email_confidence(emails[0], row) == "high"


def enrich_single_site(
    row,
    *,
    do_emails=True,
    do_phones=True,
    do_socials=True,
    do_addresses=True,
    max_pages=12,
    use_sitemap=True,
    use_pdfs=True,
    browser_sites=False,
):
    """Deep-crawl one business website and merge verified emails, phone, WhatsApp, address and socials."""
    site = scrape.clean_website(row.get("website") or "")
    row["website"] = site
    if do_phones:
        row.setdefault("whatsapp", "")
    if do_socials:
        for k in scrape.SOCIAL_FIELDS:
            row.setdefault(k, "")

    if not site or scrape.is_uncrawlable_site(site):
        if do_socials and site and scrape.is_social(site):
            row.update({k: v for k, v in scrape._find_socials(site).items() if v})
        return

    home = scrape._fetch_cached(site)
    if browser_sites:
        row.setdefault("website_fetch_status", "http" if home else "error")

    if home and not scrape.owns_site(home, row):
        scrape._NOT_THEIRS.add(site)
        if do_emails:
            row["emails"] = ""
        return

    existing_emails = [x.strip().lower() for x in (row.get("emails") or "").split(",") if x.strip()]
    found_emails = list(existing_emails)
    found_socials = {k: (row.get(k) or "").strip() for k in scrape.SOCIAL_FIELDS}
    found_phone = (row.get("phone") or "").strip()
    found_whatsapp = (row.get("whatsapp") or "").strip()
    found_address = (row.get("address") or "").strip()

    def absorb_page(page_html):
        nonlocal found_phone, found_whatsapp, found_address
        if not page_html:
            return
        if do_emails:
            for e in extract_deep_emails(page_html, site):
                if e not in found_emails:
                    found_emails.append(e)
            # Also pull strictly brand-matched emails from SSR/hydration <script> payloads
            for e in extract_brand_script_emails(page_html, row):
                if e not in found_emails:
                    found_emails.append(e)
        if do_phones and (not found_phone or not found_whatsapp):
            ph, wa = extract_deep_phones(page_html)
            if not found_phone and ph:
                found_phone = ph
            if not found_whatsapp and wa:
                found_whatsapp = wa
        if do_socials and not all(found_socials.values()):
            for k, v in extract_deep_socials(page_html).items():
                if v and not found_socials[k]:
                    found_socials[k] = v
        if do_addresses and not found_address:
            addr = extract_deep_address(page_html)
            if addr:
                found_address = addr

    absorb_page(home)

    subpage = scrape.is_subpage_url(site) or scrape.is_shared_host(site)
    # Branch subpages stop once their own page already yielded a valid email (prevents cross-branch bleed)
    filtered_so_far = scrape.filter_emails_for_row(found_emails, row) if do_emails else []
    need_deep = bool(home) and max_pages > 0 and not (subpage and filtered_so_far)

    if need_deep:
        html_urls, pdf_urls = discover_site_pages(
            home, site, max_pages=max_pages, fetch_sitemap=use_sitemap, include_pdfs=use_pdfs
        )
        # Crawl in small parallel batches of 4 so we can stop early once high-confidence contacts are found
        batch_size = 4
        for idx in range(0, len(html_urls), batch_size):
            batch = html_urls[idx:idx + batch_size]
            with ThreadPoolExecutor(max_workers=len(batch)) as ex:
                pages = list(ex.map(lambda u: scrape._fetch_html(u, timeout=8), batch))
            for page_html in pages:
                absorb_page(page_html)
                # Discover second-hop brochure/info PDFs linked from /contact or /about pages
                if use_pdfs and page_html and len(pdf_urls) < 2:
                    for href, text in scrape.HREF_RE.findall(scrape._clean_html_for_extraction(page_html)):
                        if href.lower().split("?")[0].endswith(".pdf") and _BROCHURE_PDF_RE.search(href + " " + text):
                            try:
                                pu = urllib.parse.urldefrag(urllib.parse.urljoin(site, href.strip()))[0]
                            except ValueError:
                                continue
                            if scrape._host(pu) == scrape._host(site) and pu not in pdf_urls:
                                pdf_urls.append(pu)
                                if len(pdf_urls) >= 2:
                                    break
            filtered_so_far = scrape.filter_emails_for_row(found_emails, row) if do_emails else []
            # Early-stop once we have a high-confidence own/brand email AND (if requested) phone/socials
            # after scanning at least the first batch (Tier 0/1 contact & about pages).
            have_good_email = (not do_emails) or (len(filtered_so_far) >= 2 and _has_verified_own_or_brand_email(filtered_so_far, row))
            have_phone = (not do_phones) or bool(found_phone)
            have_social = (not do_socials) or any(found_socials.values())
            if subpage and filtered_so_far:
                break
            if have_good_email and have_phone and have_social:
                break

        # If we still lack a high-confidence email, scan up to 2 brochure / profile PDFs
        if do_emails and use_pdfs and pdf_urls and not _has_verified_own_or_brand_email(filtered_so_far, row):
            for pu in pdf_urls[:2]:
                pdf_bytes = _fetch_bytes(pu, timeout=10, cap=600_000)
                for e in extract_emails_from_pdf(pdf_bytes, site):
                    if e not in found_emails:
                        found_emails.append(e)

        # Guarded parent-root fallback for non-shared-host landing/branch subpages (e.g. brand.com/program/...)
        # that had ZERO emails on their own page and ZERO sub-links under that prefix: fetch up to 5 root
        # contact/about/location links on the same host, accepting ONLY custom-domain emails (never personal
        # gmail/yahoo, preventing cross-branch franchisee bleed).
        if do_emails and subpage and not scrape.is_shared_host(site) and not html_urls and not scrape.filter_emails_for_row(found_emails, row):
            p_site = urllib.parse.urlsplit(site if "://" in site else "http://" + site)
            root_url = f"{p_site.scheme}://{p_site.netloc}/"
            root_urls, _ = discover_site_pages(home, root_url, max_pages=5, fetch_sitemap=False, include_pdfs=False)
            with ThreadPoolExecutor(max_workers=len(root_urls) or 1) as ex:
                root_pages = list(ex.map(lambda u: scrape._fetch_html(u, timeout=8), root_urls))
            for rp in root_pages:
                if not rp:
                    continue
                for e in extract_deep_emails(rp, root_url) + extract_brand_script_emails(rp, row):
                    dom = e.rpartition("@")[2]
                    if dom not in scrape._FREE_MAIL_DOMAINS and e not in found_emails:
                        found_emails.append(e)

    # For tiny JS-only SPA shells (Vite/React/Vue), inspect same-host app JS bundles for brand-matched emails
    if do_emails and home and not scrape.filter_emails_for_row(found_emails, row):
        for e in extract_spa_bundle_emails(home, site, row):
            if e not in found_emails:
                found_emails.append(e)

    # Optional headless browser fallback for JS-only / SPA websites when HTTP yielded no email
    if browser_sites and do_emails and not scrape.filter_emails_for_row(found_emails, row):
        rendered = scrape._render_site(site)
        scrape._set_fetch_status(row, rendered["status"])
        r_html = rendered.get("html") or ""
        if r_html and scrape.owns_site(r_html, row):
            absorb_page(r_html)
            if not scrape.filter_emails_for_row(found_emails, row):
                r_urls, _ = discover_site_pages(r_html, site, max_pages=min(3, max_pages), fetch_sitemap=False, include_pdfs=False)
                for u in r_urls:
                    sub = scrape._render_site(u)
                    if sub["status"] == "budget_exhausted":
                        scrape._set_fetch_status(row, "budget_exhausted")
                        break
                    absorb_page(sub.get("html") or "")
                    if scrape.filter_emails_for_row(found_emails, row):
                        break

    if do_emails:
        row["emails"] = ", ".join(scrape.filter_emails_for_row(found_emails, row))
    if do_phones:
        if found_phone:
            row["phone"] = found_phone
        row["whatsapp"] = found_whatsapp
    if do_socials:
        row.update(found_socials)
    if do_addresses and found_address:
        row["address"] = found_address


def enrich_rows(
    rows,
    *,
    mode="upgrade",
    do_emails=True,
    do_phones=True,
    do_socials=True,
    do_addresses=True,
    max_pages=12,
    workers=12,
    use_sitemap=True,
    use_pdfs=True,
    verify_emails=False,
    browser_sites=False,
    checkpoint_path=None,
    checkpoint_every=100,
):
    """Deep-enrich a list of scraped rows in place, then run cross-row scrubbing and confidence scoring."""
    scrape._NOT_THEIRS.clear()

    # First clean any pre-existing contacts so junk/mismatched emails don't mask missing leads
    if do_emails or do_socials:
        pre_em, pre_soc = scrape.clean_rows_contacts(rows)
        if pre_em or pre_soc:
            print(f"  pre-clean removed {pre_em} bad email(s) and {pre_soc} junk social(s) from existing rows")

    def needs_crawl(r):
        w = (r.get("website") or "").strip()
        if not w or scrape.is_uncrawlable_site(w):
            return False
        if mode == "all":
            return True
        has_em = bool((r.get("emails") or "").strip())
        if mode == "missing":
            return not has_em
        # Default 'upgrade': crawl rows with no email OR only low-confidence email OR missing phone/socials
        conf = classify_email_confidence(r.get("emails", ""), r)
        if do_emails and conf != "high":
            return True
        if do_phones and not (r.get("phone") or "").strip():
            return True
        if do_socials and not any((r.get(k) or "").strip() for k in scrape.SOCIAL_FIELDS):
            return True
        return False

    # Always extract social profiles directly when a social URL sits in the website slot
    if do_socials:
        for r in rows:
            for k in scrape.SOCIAL_FIELDS:
                r.setdefault(k, "")
            w = r.get("website") or ""
            if w and scrape.is_social(w):
                r.update({k: v for k, v in scrape._find_socials(w).items() if v})

    todo = [r for r in rows if needs_crawl(r)]
    print(f"▶ Deep-enriching {len(todo)}/{len(rows)} websites (mode={mode}, max_pages={max_pages}, workers={workers})…")

    done, failed = 0, 0
    lock = threading.Lock()

    def safe(r):
        try:
            enrich_single_site(
                r,
                do_emails=do_emails,
                do_phones=do_phones,
                do_socials=do_socials,
                do_addresses=do_addresses,
                max_pages=max_pages,
                use_sitemap=use_sitemap,
                use_pdfs=use_pdfs,
                browser_sites=browser_sites,
            )
            return 0
        except Exception:
            return 1

    try:
        from concurrent.futures import as_completed
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(safe, r) for r in todo]
            for fut in as_completed(futs):
                done += 1
                failed += fut.result()
                print(f"\r  sites: {done}/{len(todo)} checked", end="", flush=True)
                if checkpoint_path and checkpoint_every and done % checkpoint_every == 0:
                    with lock:
                        _write_rows(checkpoint_path, rows)
    except KeyboardInterrupt:
        print("\n⚠ Interrupted! Scrubbing and saving partial progress…")
        if checkpoint_path:
            _finalize_and_score(rows, do_emails=do_emails, do_socials=do_socials, verify_emails=False)
            _write_rows(checkpoint_path, rows)
            print(f"  saved partial progress → {checkpoint_path}")
        raise

    print(f"  ({failed} skipped after an error)" if failed else "")
    scrape._not_theirs_note(todo)

    _finalize_and_score(rows, do_emails=do_emails, do_socials=do_socials, verify_emails=verify_emails)
    return rows


def _finalize_and_score(rows, *, do_emails=True, do_socials=True, verify_emails=False):
    if do_emails:
        em_dropped = scrape.scrub_cross_row_emails(rows)
        if em_dropped:
            print(f"  cross-row scrubber removed {em_dropped} agency/cross-branch leaked email(s)")
        if verify_emails:
            print("▶ Verifying email domains (MX records via dns.google)…")
            before_em = sum(1 for r in rows if (r.get("emails") or "").strip())
            scrape.verify_emails(rows)
            dead = before_em - sum(1 for r in rows if (r.get("emails") or "").strip())
            print(f"  dropped {dead} row(s) with non-existent email domains")
        for r in rows:
            r["email_confidence"] = classify_email_confidence(r.get("emails", ""), r)
    if do_socials:
        soc_dropped = scrape.scrub_cross_row_socials(rows)
        if soc_dropped:
            print(f"  cross-row scrubber removed {soc_dropped} agency/mismatched social link(s)")


def _load_rows(path):
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("JSON input must be a list of objects")
        return [dict(r) for r in data]
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        return [dict(r) for r in csv.DictReader(f)]


def _write_rows(path, rows):
    if not rows:
        return
    # Preserve existing column order and append any newly added columns (whatsapp, email_confidence, socials, email_host)
    fields = []
    for r in rows:
        for k in r.keys():
            if k not in fields:
                fields.append(k)
    if path.lower().endswith(".json"):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2, ensure_ascii=False)
    else:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows([{k: scrape.csv_safe(r.get(k, "")) for k in fields} for r in rows])


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Deep-crawl scraped business websites to extract verified emails, phones, WhatsApp, addresses and socials."
    )
    ap.add_argument("--in", dest="inp", required=True, metavar="FILE",
                    help="input CSV or JSON file from scripts/scrape.py")
    ap.add_argument("--out", default=None, metavar="FILE",
                    help="output CSV or JSON file (default: <input_stem>_enriched.csv)")
    ap.add_argument("--mode", choices=("missing", "upgrade", "all"), default="upgrade",
                    help="which websites to crawl: 'missing' (only rows with no email), "
                         "'upgrade' (default: rows lacking a high-confidence email or missing phone/socials), "
                         "or 'all' (re-crawl every website)")
    ap.add_argument("--max-pages", type=int, default=12, metavar="N",
                    help="max subpages to scan per website (default: 12, max: 30)")
    ap.add_argument("--workers", type=int, default=12, metavar="N",
                    help="concurrent websites to crawl at once (default: 12)")
    ap.add_argument("--no-emails", dest="emails", action="store_false", default=True,
                    help="skip email extraction")
    ap.add_argument("--no-phones", dest="phones", action="store_false", default=True,
                    help="skip phone & WhatsApp extraction")
    ap.add_argument("--no-socials", dest="socials", action="store_false", default=True,
                    help="skip social profile extraction")
    ap.add_argument("--no-addresses", dest="addresses", action="store_false", default=True,
                    help="skip address extraction")
    ap.add_argument("--no-sitemap", dest="sitemap", action="store_false", default=True,
                    help="skip /sitemap.xml URL discovery")
    ap.add_argument("--no-pdfs", dest="pdfs", action="store_false", default=True,
                    help="skip brochure / company-profile PDF email extraction")
    ap.add_argument("--verify-emails", action="store_true",
                    help="check each email domain's MX record over DNS (dns.google) and add email_host")
    ap.add_argument("--allow-expired-ssl", action="store_true",
                    help="retry read-only fetches when a business website has an expired/incomplete SSL "
                         "certificate (still respects antivirus/403 blocks and SSRF guards)")
    ap.add_argument("--browser-sites", action="store_true",
                    help="retry JS-only websites with Playwright when HTTP finds no email")
    ap.add_argument("--has-email", action="store_true",
                    help="keep only rows where a verified email was found")
    ap.add_argument("--min-confidence", choices=("any", "medium", "high"), default="any",
                    help="filter output rows by email_confidence (default: any)")
    ap.add_argument("--checkpoint-every", type=int, default=100, metavar="N",
                    help="save progress to --out every N sites (default: 100; 0 disables)")
    ap.add_argument("--limit", type=int, default=None, metavar="N",
                    help="process only the first N rows (handy for testing)")
    a = ap.parse_args(argv)

    if not os.path.exists(a.inp):
        sys.exit(f"✗ Input file not found: {a.inp}")
    if not 0 <= a.max_pages <= 30:
        sys.exit("✗ --max-pages must be between 0 and 30.")
    if a.workers < 1:
        sys.exit("✗ --workers must be at least 1.")
    if a.browser_sites:
        try:
            scrape._web().check_available()
        except RuntimeError as e:
            sys.exit(f"✗ {e}")
        scrape._render_site.cache_clear()
        scrape._BROWSER_BUDGET = None

    stem, ext = os.path.splitext(a.inp)
    out_path = a.out or f"{stem}_enriched{ext if ext.lower() in ('.csv', '.json') else '.csv'}"
    if os.path.splitext(out_path)[1].lower() not in (".csv", ".json"):
        sys.exit("✗ --out must name a .csv or .json file.")
    if os.path.dirname(out_path):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

    rows = _load_rows(a.inp)
    if a.limit is not None:
        rows = rows[:a.limit]
    print(f"ℹ Loaded {len(rows)} row(s) from {a.inp}")

    before_em = sum(1 for r in rows if (r.get("emails") or "").strip())
    prev_expired_ssl = scrape._ALLOW_EXPIRED_SSL
    scrape._ALLOW_EXPIRED_SSL = bool(a.allow_expired_ssl)
    try:
        enrich_rows(
            rows,
            mode=a.mode,
            do_emails=a.emails,
            do_phones=a.phones,
            do_socials=a.socials,
            do_addresses=a.addresses,
            max_pages=a.max_pages,
            workers=a.workers,
            use_sitemap=a.sitemap,
            use_pdfs=a.pdfs,
            verify_emails=a.verify_emails,
            browser_sites=a.browser_sites,
            checkpoint_path=out_path if a.checkpoint_every > 0 else None,
            checkpoint_every=a.checkpoint_every,
        )
    except KeyboardInterrupt:
        sys.exit(130)
    finally:
        scrape._ALLOW_EXPIRED_SSL = prev_expired_ssl
        if a.browser_sites and scrape._BROWSER_BUDGET is not None:
            scrape._BROWSER_BUDGET.close()

    after_em = sum(1 for r in rows if (r.get("emails") or "").strip())
    high_em = sum(1 for r in rows if r.get("email_confidence") == "high")
    med_em = sum(1 for r in rows if r.get("email_confidence") == "medium")
    low_em = sum(1 for r in rows if r.get("email_confidence") == "low")
    wa_cnt = sum(1 for r in rows if (r.get("whatsapp") or "").strip())
    soc_cnt = sum(1 for r in rows if any((r.get(k) or "").strip() for k in scrape.SOCIAL_FIELDS))

    out_rows = rows
    if a.has_email:
        out_rows = [r for r in out_rows if (r.get("emails") or "").strip()]
    if a.min_confidence != "any":
        allowed = {"high"} if a.min_confidence == "high" else {"high", "medium"}
        out_rows = [r for r in out_rows if r.get("email_confidence") in allowed]

    _write_rows(out_path, out_rows)
    print(f"✓ Done — emails: {before_em} → {after_em} rows (high={high_em}, medium={med_em}, low={low_em})")
    if a.phones:
        print(f"  WhatsApp links found: {wa_cnt}")
    if a.socials:
        print(f"  Social profiles found: {soc_cnt}")
    print(f"  saved {len(out_rows)} row(s) → {os.path.abspath(out_path)}")


if __name__ == "__main__":
    main()
