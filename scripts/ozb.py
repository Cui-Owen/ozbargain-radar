#!/usr/bin/env python3
"""OzBargain Radar v2 — Unified stdlib CLI for scanning, inspecting, and rendering OzBargain deals."""
import argparse
import concurrent.futures
import html
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

OZB_BASE = "https://www.ozbargain.com.au"
OZB_NS = "{https://www.ozbargain.com.au}"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) OzBargainRadar/2.0"
DEFAULT_RELAY_CONFIG = Path.home() / ".config" / "ozbargain-radar" / "relay.json"

# (slug, zh_name, core_scan, aliases_and_rss_names)
CATEGORY_SPECS = [
    ("computing", "电脑办公", True, ("pc", "computing")),
    ("electrical-electronics", "数码电器", True, ("electronics", "electrical & electronics")),
    ("mobile", "手机通信", True, ("phones", "mobile", "mobile phone")),
    ("gaming", "游戏", True, ("games", "gaming", "video game", "pc game")),
    ("home-garden", "家居园艺", True, ("home", "garden", "home & garden")),
    ("fashion-apparel", "服饰鞋包", True, ("fashion", "apparel", "clothing", "fashion & apparel")),
    ("groceries", "食品日百", True, ("supermarket", "groceries", "alcohol")),
    ("dining-takeaway", "餐饮外卖", True, ("dining", "takeaway", "food", "dining & takeaway")),
    ("health-beauty", "个护健康", False, ("health", "beauty", "health & beauty")),
    ("sports-outdoors", "运动户外", False, ("sports", "outdoors", "sports & outdoors")),
    ("automotive", "汽车养护", True, ("auto", "cars", "automotive")),
    ("travel", "旅行出行", True, ("flights", "travel")),
    ("internet", "宽带网络", True, ("broadband", "internet")),
    ("entertainment", "影音娱乐", True, ("entertainment", "movie")),
    ("financial", "金融返现", False, ("finance", "financial")),
    ("toys-kids", "母婴玩具", False, ("toys", "kids", "toys & kids")),
    ("books-magazines", "图书音像", False, ("books", "books & magazines")),
    ("education", "教育软件", False, ("education",)),
    ("pets", "宠物用品", False, ("pets",)),
    ("other", "其他", True, ("other",)),
]

CORE_CATEGORIES = [slug for slug, _, is_core, _ in CATEGORY_SPECS if is_core]
CATEGORY_ALIASES = {alias: slug for slug, _, _, aliases in CATEGORY_SPECS for alias in (slug,) + aliases}
CATEGORY_ZH_MAP = {alias: zh for slug, zh, _, aliases in CATEGORY_SPECS for alias in (slug,) + aliases}
CATEGORY_ORDER = ["超市半价", "超市优惠"] + [zh for _, zh, _, _ in CATEGORY_SPECS]

GROCERY_FEEDS = [
    ("Coles", f"{OZB_BASE}/deals/coles.com.au/feed", "groceries"),
    ("Woolworths", f"{OZB_BASE}/deals/woolworths.com.au/feed", "groceries"),
    ("General", f"{OZB_BASE}/cat/groceries/deals/feed", "groceries"),
]

IMAGE_HOSTS = {"files.ozbargain.com.au", "imgur.com", "i.imgur.com"}
SOCIAL_HOSTS = {"facebook.com", "m.facebook.com", "x.com", "twitter.com", "instagram.com", "youtube.com", "youtu.be"}

TRIVIAL_COMMENT_RE = re.compile(
    r"^\s*(?:thanks|thank\s*you|cheers|nice\s*find|good\s*morning|great\s*find|"
    r"voted|\+1|bought\s*one|ordered|in\s*for\s*one|repost)\b",
    re.I,
)

FLAG_LABELS = {
    "atl_claim": "声称史低",
    "matches_atl_claim": "声称平史低",
    "half_price": "半价",
    "free": "免费",
    "targeted": "定向",
}


class FetchError(RuntimeError):
    def __init__(self, url: str, message: str, status: int = 0, cloudflare_blocked: bool = False):
        super().__init__(f"Unable to read {url}: {message}")
        self.url = url
        self.status = status
        self.cloudflare_blocked = cloudflare_blocked
        self.blocked = status in (403, 429) or cloudflare_blocked


def _ssl_context():
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    return ssl.create_default_context(cafile=cafile) if (cafile and os.path.isfile(cafile)) else ssl.create_default_context()


def http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/html, */*;q=0.8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raw_hdrs = exc.headers or {}
        hdrs = {str(k).lower(): str(v).lower() for k, v in raw_hdrs.items()} if hasattr(raw_hdrs, "items") else {}
        cf_blocked = exc.code in (403, 429) and ("challenge" in hdrs.get("cf-mitigated", "") or "cloudflare" in hdrs.get("server", ""))
        if cf_blocked:
            hint = " (Cloudflare challenge; configure OZB_RELAY_URL/--relay or run from a non-datacenter network)"
        elif exc.code in (403, 429):
            hint = " (blocked/rate-limited; configure OZB_RELAY_URL/--relay or use browser/search fallback)"
        else:
            hint = ""
        raise FetchError(url, f"HTTP {exc.code} {exc.reason}{hint}", status=exc.code, cloudflare_blocked=cf_blocked) from exc
    except Exception as exc:
        raise FetchError(url, str(exc)) from exc


def _relay_config_path() -> Path:
    override = os.environ.get("OZB_RELAY_CONFIG", "").strip()
    return Path(override).expanduser() if override else DEFAULT_RELAY_CONFIG


def _validate_relay_url(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if not clean:
        return ""
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Relay URL must be http:// or https:// with a host: {url}")
    return clean


def resolve_relay_config(relay_url: str = "", relay_token: str = "", direct: bool = False) -> tuple:
    if direct:
        return "", ""
    url = (relay_url or os.environ.get("OZB_RELAY_URL", "")).strip()
    token = (relay_token or os.environ.get("OZB_RELAY_TOKEN", "")).strip()
    if not url and not os.environ.get("OZB_NO_RELAY_CONFIG"):
        cfg_path = _relay_config_path()
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ValueError(f"Invalid relay config {cfg_path}: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"Relay config {cfg_path} must be a JSON object")
            url = str(data.get("relay_url") or "").strip()
            if not token:
                token = str(data.get("relay_token") or "").strip()
    return _validate_relay_url(url), token


def save_relay_config(relay_url: str = "", relay_token: str = None, clear: bool = False) -> dict:
    cfg_path = _relay_config_path()
    if clear:
        cfg_path.unlink(missing_ok=True)
        return {"config_path": str(cfg_path), "cleared": True}
    existing = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}
    url = _validate_relay_url(relay_url) if relay_url else _validate_relay_url(str(existing.get("relay_url") or ""))
    if not url:
        raise ValueError("Provide --relay URL (e.g. https://owenstudio.tailnet.ts.net)")
    token = str(existing.get("relay_token") or "") if relay_token is None else relay_token.strip()
    payload = {"relay_url": url}
    if token:
        payload["relay_token"] = token
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return {
        "config_path": str(cfg_path),
        "relay_url": url,
        "has_token": bool(token),
    }


def relay_get_json(relay_url: str, path: str, params: dict = None, token: str = "", timeout: int = 30):
    base = _validate_relay_url(relay_url)
    clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None and str(v) != ""}
    qs = urllib.parse.urlencode(clean_params)
    full_url = f"{base}{path}?{qs}" if qs else f"{base}{path}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(full_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = f"HTTP {exc.code} {exc.reason}"
        try:
            body = json.loads(exc.read().decode("utf-8", errors="ignore"))
            if isinstance(body, dict) and body.get("error"):
                detail = f"HTTP {exc.code}: {body['error']}"
        except Exception:
            pass
        raise RuntimeError(f"Relay request failed ({full_url}): {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"Unable to reach relay {base}: {exc}") from exc


def relay_scan(
    relay_url: str,
    *,
    token: str = "",
    scope="all",
    cats=None,
    feeds=None,
    store="",
    popular=False,
    hours=None,
    since="",
    max_pages=3,
    min_votes=None,
    include_expired=False,
    atl_only=False,
    include_supermarket_half_price=False,
    query="",
    limit=0,
) -> dict:
    params = {
        "scope": scope,
        "cat": ",".join(cats) if cats else "",
        "feed": ",".join(feeds) if feeds else "",
        "store": store,
        "popular": "1" if popular else "",
        "hours": "" if hours is None else str(hours),
        "since": since,
        "max_pages": str(max_pages),
        "min_votes": "" if min_votes is None else str(min_votes),
        "include_expired": "1" if include_expired else "",
        "atl_only": "1" if atl_only else "",
        "include_supermarket_half_price": "1" if include_supermarket_half_price else "",
        "query": query,
        "limit": str(limit) if limit else "",
    }
    return relay_get_json(relay_url, "/v1/scan", params=params, token=token)


def relay_groceries(
    relay_url: str,
    *,
    token: str = "",
    store_filter="all",
    half_price_only=False,
    hours=0,
    min_votes=None,
    limit=0,
) -> dict:
    params = {
        "store": store_filter,
        "half_price_only": "1" if half_price_only else "",
        "hours": str(hours) if hours else "",
        "min_votes": "" if min_votes is None else str(min_votes),
        "limit": str(limit) if limit else "",
    }
    return relay_get_json(relay_url, "/v1/groceries", params=params, token=token)


def relay_detail(
    relay_url: str,
    targets: list,
    *,
    token: str = "",
    comment_limit: int = 25,
    include_price_lookup: bool = True,
):
    nids = []
    for t in targets:
        s = str(t).strip()
        nid = s if s.isdigit() else extract_node_id(s)
        if not nid or not nid.isdigit():
            raise ValueError(f"Relay detail requires numeric node ID or OzBargain /node/<id> URL: {t}")
        nids.append(nid)
    params = {
        "targets": ",".join(nids),
        "comments": str(comment_limit),
        "with_price_links": "1" if include_price_lookup else "0",
    }
    data = relay_get_json(relay_url, "/v1/detail", params=params, token=token)
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        raise RuntimeError(f"Unexpected relay detail response from {relay_url}")
    return items[0] if len(nids) == 1 else items


def _extract_balanced_div(html_text: str, class_token: str) -> str:
    """Extract inner HTML of the first <div> matching class_token, respecting nested <div> tags."""
    m = re.search(r'<div\b(?=[^>]*\bclass="[^"]*\b' + re.escape(class_token) + r'\b)[^>]*>', html_text, re.I)
    if not m:
        return ""
    start, depth = m.end(), 1
    for tok in re.finditer(r"<div\b[^>]*>|</div>", html_text[start:], re.I):
        depth += -1 if tok.group(0).lower().startswith("</div") else 1
        if depth == 0:
            return html_text[start : start + tok.start()]
    return html_text[start:]


def clean_html(raw_html: str, strip_blockquotes: bool = False) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"<blockquote[^>]*>.*?</blockquote>", " ", raw_html, flags=re.DOTALL | re.I) if strip_blockquotes else raw_html
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.DOTALL | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def extract_node_id(link: str) -> str:
    m = re.search(r"/node/(\d+)", str(link))
    return m.group(1) if m else ""


def parse_iso_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else None
    except ValueError:
        return None


def parse_pubdate(value: str):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return parse_iso_time(value)


def format_short_time(dt) -> str:
    return dt.strftime("%m-%d %H:%M") if dt else ""


def deal_status(meta: dict, title: str = "", now=None) -> str:
    """Interpret explicit OzBargain availability without inferring missing dates."""
    now = now or datetime.now(timezone.utc)
    flags = f"{title or ''} {meta.get('title-msg', '') or ''}".lower()
    if re.search(r"out of stock|sold out", flags):
        return "out_of_stock"
    if re.search(r"\bexpired\b", flags):
        return "expired"
    expiry = parse_iso_time(meta.get("expiry"))
    if expiry and expiry <= now:
        return "expired"
    starting = parse_iso_time(meta.get("starting"))
    if (starting and starting > now) or re.search(r"upcoming|not yet available", flags):
        return "upcoming"
    return "active" if (expiry or starting) else "unknown"


def is_supermarket_half_price(title: str, merchant_url: str = "") -> bool:
    store = re.search(r"\b(coles|woolworths|woolies|wws)\b", f"{title} {merchant_url}", re.I)
    half = re.search(r"half[\s-]*price|half[\s-]*off|(?:1/2|½)[\s-]*price|50\s*%\s*(?:off|discount)|weekly\s+(?:specials|catalogue)|半价", title, re.I)
    return bool(store and half)


def extract_merchant(title: str, merchant_url: str = "", default: str = "") -> str:
    host = (urllib.parse.urlsplit(merchant_url or "").hostname or "").lower().removeprefix("www.")
    if host and host not in IMAGE_HOSTS and host not in SOCIAL_HOSTS:
        return host
    m = re.search(r"@\s*([^@(\[\n]+?)(?:\s*[\(\[]|$)", title or "")
    if m and m.group(1).strip(" -|/,;"):
        return m.group(1).strip(" -|/,;")
    if host in IMAGE_HOSTS:
        return default
    return host or default


def map_category_zh(categories, fallback_slug: str = "") -> str:
    cats = list(categories or [])
    for c in cats:
        mapped = CATEGORY_ZH_MAP.get(str(c).strip().lower())
        if mapped:
            if mapped == "其他":
                tags = " ".join(str(x).lower() for x in cats)
                if any(k in tags for k in ("cashback", "gift card", "credit card", "reward points", "bank")):
                    return "金融返现"
            return mapped
    return CATEGORY_ZH_MAP.get((fallback_slug or "").strip().lower(), "其他")


def extract_signals(title: str, description: str = "") -> tuple:
    corpus = f"{title} {description}"
    flags = []
    if re.search(r"matches?[\s\-](?:previous[\s\-])?ATL|平史低", corpus, re.I):
        flags.append("matches_atl_claim")
    elif re.search(r"\bATL\b|all[\s\-]time[\s\-]low|cheapest[\s\-]ever|lowest[\s\-]ever|record[\s\-]low|追踪史低", corpus, re.I):
        flags.append("atl_claim")
    if re.search(r"½\s*price|1/2\s*price|half[\s\-]*price|50\s*%\s*off|半价", corpus, re.I):
        flags.append("half_price")
    t_clean = re.sub(r"\([^)]*\)", " ", title or "")
    has_paid_price = bool(re.search(r"(?:A|AU|US)?\$(?:[1-9]\d*(?:\.\d+)?|0\.(?:0[1-9]|[1-9]\d*))", t_clean))
    not_true_freebie = bool(
        re.search(
            r"buy\s+(?:\d+|one|two|three|four),?\s+get|\bbogo\b|\+\s*free\b|\bwith\b.*(?:spend|purchase|order|meal|plan|trade)|\b\d+[\s\-]*(?:day|week|month|year)s?\s+free\b|"
            r"\bfree\s+(?:shipping|delivery|postage|pickup|click\s*&\s*collect|c&c|returns?|trial|\d+[\s\-]*day\s+trial|annual\s+fee|brokerage|investing|gift|bonus|fitting)\b|"
            r"\$0(?:\.00)?\s+deposit\b|fee[\s\-]*free|interest[\s\-]*free|gluten[\s\-]*free|sugar[\s\-]*free|dairy[\s\-]*free",
            t_clean,
            re.I,
        )
    )
    if not has_paid_price and not not_true_freebie and re.search(r"(?:^|\W)(?:free|\$0(?:\.00)?(?![\d.]))(?:\W|$)", t_clean, re.I):
        flags.append("free")
    if re.search(r"\[?\btargeted\b\]?", title or "", re.I):
        flags.append("targeted")
    if re.search(r"\brepost\b|back\s+in\s+stock", corpus, re.I):
        flags.append("repost")

    coupon = None
    m = re.search(r"(?:code|coupon|promocode|promo\s*code|折扣码|优惠码)\s*[:：]\s*([A-Z0-9][A-Z0-9\-_]{2,19})\b", corpus, re.I)
    if not m:
        m = re.search(r"(?i:code|coupon|promo\s*code)\s+([A-Z0-9][A-Z0-9\-_]{3,17})\b", corpus)
    if m and not re.fullmatch(r"required|needed|applied|auto|automatic|below|above|inside|link|here|only|for|with|from|that|this", m.group(1), re.I):
        coupon = m.group(1).strip()
    return flags, coupon


def clean_product_query(title: str) -> str:
    s = re.sub(r"\s*@\s*[\w.\s'\-&]+$", "", title or "", flags=re.I)
    s = re.sub(r"^\s*\[[^\]]+\]\s*", "", s)
    s = re.sub(r"\([^)]*?(?:was|\$|off|save|prime|spend|subscribe|c&c|delivery|postage|code|coupon|delivered|shipped|in-store)[^)]*?\)", "", s, flags=re.I)
    s = re.sub(r"\s*\+\s*(?:free\s+)?(?:delivery|shipping|postage|freight|c&c)\b.*$", "", s, flags=re.I)
    s = re.sub(r"(?:A|AU|US)?\$[\d,]+(?:\.\d+)?|\b\d+%\s*off\b|\b(?:½|1/2|half)[\s\-]*price:?\b|\b(?:delivered|shipped|free\s+shipping|free\s+delivery)\b", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", re.sub(r"[\(\)\[\]\{\}]", " ", s)).strip(" ,:-–—+")
    return s if len(s) >= 3 else (title or "").strip()


def build_price_lookup(title: str, merchant: str = "", merchant_url: str = "") -> dict:
    query = clean_product_query(title)
    q = urllib.parse.quote_plus(query)
    links = {
        "price_hipster": f"https://pricehipster.com/?q={q}",
        "google_shopping": f"https://www.google.com.au/search?tbm=shop&q={q}",
    }
    if "amazon" in f"{title} {merchant} {merchant_url}".lower():
        links["camelcamelcamel"] = f"https://au.camelcamelcamel.com/search?sq={q}"
    return {"history_verified": False, "clean_query": query, "links": links}


def resolve_feed_url(feed_key: str, mode: str = "latest") -> str:
    if feed_key.startswith(("http://", "https://")):
        return feed_key
    key = feed_key.lower().strip()
    if key in ("all", "deals", "latest"):
        return f"{OZB_BASE}/feed" if mode == "popular" else f"{OZB_BASE}/deals/feed"
    if key == "popular":
        return f"{OZB_BASE}/feed"
    if "." in key and "/" not in key:
        return f"{OZB_BASE}/deals/{key}/feed"
    slug = CATEGORY_ALIASES.get(key, key)
    return f"{OZB_BASE}/cat/{slug}/feed" if mode == "popular" else f"{OZB_BASE}/cat/{slug}/deals/feed"


def parse_rss_items(xml_bytes: bytes, source_slug: str = "", now=None) -> list:
    now = now or datetime.now(timezone.utc)
    items = []
    for elem in ET.fromstring(xml_bytes).findall(".//item"):
        title = (elem.findtext("title") or "").strip()
        node_id = extract_node_id(elem.findtext("link") or "")
        if not node_id or not title:
            continue
        pub_raw = (elem.findtext("pubDate") or "").strip()
        pub_dt = parse_pubdate(pub_raw)
        desc = clean_html(elem.findtext("description") or "")
        cats = [c.text.strip() for c in elem.findall("category") if c.text and c.text.strip()]
        meta_el = elem.find(f"{OZB_NS}meta")
        meta = dict(meta_el.attrib) if meta_el is not None else {}
        vp, vn = int(meta.get("votes-pos", 0) or 0), int(meta.get("votes-neg", 0) or 0)
        murl = meta.get("url") or ""
        flags, coupon = extract_signals(title, desc)
        items.append({
            "node_id": node_id, "title": title, "link": f"{OZB_BASE}/node/{node_id}",
            "merchant": extract_merchant(title, murl), "merchant_url": murl,
            "category_zh": map_category_zh(cats, source_slug), "categories": cats[:3],
            "net_votes": vp - vn, "votes_pos": vp, "votes_neg": vn,
            "comments": int(meta.get("comment-count", 0) or 0),
            "status": deal_status(meta, title, now), "expiry": meta.get("expiry") or None,
            "published": pub_dt.isoformat() if pub_dt else pub_raw,
            "published_short": format_short_time(pub_dt), "_ts": pub_dt.timestamp() if pub_dt else 0.0,
            "flags": flags, "coupon": coupon,
            "snippet": desc[:140] + ("..." if len(desc) > 140 else ""),
        })
    return items


def parse_listing_html(page_html: str, now=None, tz_hint=None) -> list:
    """Parse OzBargain public listing page (/deals?page=N) for pagination beyond RSS."""
    now = now or datetime.now(timezone.utc)
    au_tz = tz_hint or timezone(timedelta(hours=10))
    items = []
    for block in re.split(r'<div\b(?=[^>]*\bclass="[^"]*\bnode-ozbdeal\b)[^>]*>', page_html)[1:]:
        m_title = re.search(r'<h2[^>]*class="[^"]*\btitle\b[^"]*"[^>]*>.*?<a[^>]*href="/node/(\d+)"[^>]*>(.*?)</a>', block, re.DOTALL | re.I)
        if not m_title:
            continue
        node_id, title = m_title.group(1), clean_html(m_title.group(2))
        if not title:
            continue
        m_up = re.search(r'class="[^"]*\bvoteup\b[^"]*"[^>]*>.*?(\d+)', block, re.DOTALL | re.I)
        m_dn = re.search(r'class="[^"]*\bvotedown\b[^"]*"[^>]*>.*?(\d+)', block, re.DOTALL | re.I)
        m_cm = re.search(r'class="[^"]*\bcomment\b[^"]*"[^>]*>.*?(\d+)', block, re.DOTALL | re.I)
        vp, vn = int(m_up.group(1)) if m_up else 0, int(m_dn.group(1)) if m_dn else 0

        m_iso = re.search(r'datetime="([^"]+)"', block)
        pub_dt = parse_iso_time(m_iso.group(1)) if m_iso else None
        if not pub_dt:
            m_dmy = re.search(r"(\d{2}/\d{2}/\d{4})\s*-\s*(\d{2}:\d{2})", block)
            if m_dmy:
                try:
                    pub_dt = datetime.strptime(f"{m_dmy.group(1)} {m_dmy.group(2)}", "%d/%m/%Y %H:%M").replace(tzinfo=au_tz)
                except ValueError:
                    pass

        tags = " ".join(clean_html(t) for t in re.findall(r'<span[^>]*class="[^"]*\btagger\b[^"]*"[^>]*>(.*?)</span>', block, re.DOTALL | re.I))
        cats = [clean_html(c) for c in re.findall(r'<a[^>]*href="/cat/[^"]+"[^>]*>(.*?)</a>', block, re.DOTALL | re.I)]
        m_via = re.search(r'class="[^"]*\bvia\b[^"]*"[^>]*>.*?<a[^>]*>(.*?)</a>', block, re.DOTALL | re.I)
        via = clean_html(m_via.group(1)) if m_via else ""
        desc = clean_html(_extract_balanced_div(block, "content"))
        flags, coupon = extract_signals(title, desc)
        items.append({
            "node_id": node_id, "title": title, "link": f"{OZB_BASE}/node/{node_id}",
            "merchant": via or extract_merchant(title), "merchant_url": f"https://{via}" if via and "." in via else "",
            "category_zh": map_category_zh(cats), "categories": cats[:3],
            "net_votes": vp - vn, "votes_pos": vp, "votes_neg": vn,
            "comments": int(m_cm.group(1)) if m_cm else 0,
            "status": deal_status({"title-msg": tags}, title, now), "expiry": None,
            "published": pub_dt.isoformat() if pub_dt else "",
            "published_short": format_short_time(pub_dt), "_ts": pub_dt.timestamp() if pub_dt else 0.0,
            "flags": flags, "coupon": coupon,
            "snippet": desc[:140] + ("..." if len(desc) > 140 else ""),
        })
    return items


def detect_store(title: str, default_store: str = "General") -> str:
    low = (title or "").lower()
    for name, keys in [("Coles", ("coles",)), ("Woolworths", ("woolworths", "woolies", "everyday rewards", "wws")), ("Amazon AU", ("amazon",)), ("ALDI", ("aldi",))]:
        if any(k in low for k in keys):
            return name
    return "IGA" if re.search(r"\biga\b", low) else default_store


def estimate_unit_price(title: str) -> str:
    m_p = re.search(r"\$(\d+(?:\.\d{1,2})?)", title or "")
    if not m_p or re.search(r"\b\d+\s*[x×]\s*\d", title or "", re.I):
        return ""
    price = float(m_p.group(1))
    for pat, mult, suffix in [
        (r"(\d+(?:\.\d+)?)\s*g\b", 1000.0, "/kg"),
        (r"(\d+(?:\.\d+)?)\s*kg\b", 1.0, "/kg"),
        (r"(\d+(?:\.\d+)?)\s*ml\b", 1000.0, "/L"),
        (r"(\d+(?:\.\d+)?)\s*l\b", 1.0, "/L"),
        (r"(\d+)\s*(?:rolls?|pk|pack|cans|tabs?|caps?|capsules?)\b", 1.0, "/unit"),
    ]:
        m = re.search(pat, title or "", re.I)
        if m and float(m.group(1)) > 0:
            return f"${(price / float(m.group(1))) * mult:.2f}{suffix}"
    return ""


def _fetch_feeds_parallel(targets: list, now: datetime) -> tuple:
    raw_items, warnings, ok, latest_oldest_ts = [], [], 0, None
    if not targets:
        return raw_items, warnings, ok, latest_oldest_ts

    def _one(target):
        label, url, slug = target
        return label, parse_rss_items(http_get(url), source_slug=slug, now=now)

    def _record(label, parsed):
        nonlocal ok, latest_oldest_ts
        ok += 1
        for p in parsed:
            p["_feed_label"] = label
        raw_items.extend(parsed)
        if label == "latest":
            ts = [x["_ts"] for x in parsed if x["_ts"] > 0]
            if ts:
                latest_oldest_ts = min(ts)

    # Probe the first feed before fanning out so Cloudflare/rate-limit blocks fail fast.
    first_label = targets[0][0]
    try:
        _, first_parsed = _one(targets[0])
        _record(first_label, first_parsed)
    except FetchError as exc:
        warnings.append(f"{first_label} -> {exc}")
        if exc.blocked:
            if len(targets) > 1:
                warnings.append(
                    f"fail-fast: skipped {len(targets) - 1} remaining feeds after HTTP {exc.status} block"
                )
            return raw_items, warnings, ok, latest_oldest_ts
    except Exception as exc:
        warnings.append(f"{first_label} -> {exc}")

    rest = targets[1:]
    if not rest:
        return raw_items, warnings, ok, latest_oldest_ts

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(rest))) as ex:
        fut_map = {ex.submit(_one, t): t for t in rest}
        for fut in concurrent.futures.as_completed(fut_map):
            label = fut_map[fut][0]
            try:
                _, parsed = fut.result()
                _record(label, parsed)
            except Exception as exc:
                warnings.append(f"{label} -> {exc}")
    return raw_items, warnings, ok, latest_oldest_ts


def _parse_cutoff(hours, since: str, now: datetime, tz_hint=None) -> tuple:
    if since:
        s = since.strip()
        dt = datetime.fromisoformat(s).replace(tzinfo=tz_hint or now.tzinfo or timezone.utc) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else parse_iso_time(s)
        if not dt:
            raise ValueError(f"Invalid --since format (use YYYY-MM-DD or ISO8601): {since}")
        return dt.timestamp(), dt.isoformat()
    if hours and hours > 0:
        dt = now - timedelta(hours=hours)
        return dt.timestamp(), dt.isoformat()
    return 0.0, None


def _strip_internal(item: dict) -> dict:
    clean = {k: v for k, v in item.items() if not k.startswith("_") and k not in ("merchant_url", "categories", "votes_pos")}
    if not clean.get("votes_neg"):
        clean.pop("votes_neg", None)
    for opt in ("coupon", "expiry", "flags", "unit_price"):
        if not clean.get(opt):
            clean.pop(opt, None)
    return clean


def format_compact_json(payload: dict) -> str:
    if not isinstance(payload, dict) or "deals" not in payload:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    meta_str = json.dumps(payload["meta"], ensure_ascii=False, indent=2)
    lines = [json.dumps(d, ensure_ascii=False, separators=(",", ":")) for d in payload["deals"]]
    deals_str = "[\n  " + ",\n  ".join(lines) + "\n]" if lines else "[]"
    return f'{{\n"meta": {meta_str},\n"deals": {deals_str}\n}}'


def _save_snapshot(payload: dict, path=None, use_tmp: bool = False) -> str:
    if path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
    elif use_tmp:
        tmp_dir = Path(tempfile.gettempdir()) / "ozbargain-radar"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        now_ts = time.time()
        for old in tmp_dir.glob("*.json"):
            try:
                if now_ts - old.stat().st_mtime > 86400:
                    old.unlink()
            except OSError:
                pass
        target = tmp_dir / f"snapshot-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.json"
    else:
        return ""
    payload["meta"]["snapshot_path"] = str(target)
    target.write_text(format_compact_json(payload) + "\n", encoding="utf-8")
    return str(target)


def scan_deals(
    *, scope="all", cats=None, feeds=None, store="", popular=False, hours=None, since="",
    max_pages=3, min_votes=None, include_expired=False, atl_only=False,
    include_supermarket_half_price=False, query="", limit=0, now=None,
) -> dict:
    if limit < 0:
        raise ValueError("--limit must be 0 (all) or a positive integer")
    now = now or datetime.now(timezone.utc)
    is_popular = popular or (scope == "popular" and not (cats or feeds or store))
    mode = "popular" if is_popular else "latest"

    if feeds:
        targets = [(f, resolve_feed_url(f, mode), "") for f in feeds]
    elif store:
        targets = [(store, resolve_feed_url(store, mode), "")]
    elif cats:
        targets = [(CATEGORY_ALIASES.get(c.lower(), c.lower()), resolve_feed_url(c, mode), CATEGORY_ALIASES.get(c.lower(), c.lower())) for c in cats]
    elif is_popular:
        targets = [("popular", resolve_feed_url("popular", "popular"), "")]
    elif scope == "latest":
        targets = [("latest", resolve_feed_url("latest", "latest"), "")]
    else:
        targets = [("latest", resolve_feed_url("latest", "latest"), "")] + [(s, resolve_feed_url(s, "latest"), s) for s in CORE_CATEGORIES]

    effective_hours = hours
    if effective_hours is None and not since:
        effective_hours = 24 if (not (feeds or store or cats or is_popular or query) and scope == "all") else 0
    if min_votes is None and is_popular:
        min_votes = 10

    raw_items, warnings, feeds_ok, latest_oldest_ts = _fetch_feeds_parallel(targets, now)
    if feeds_ok == 0:
        raise RuntimeError("All RSS feeds failed: " + "; ".join(warnings))

    tz_hint = next((dt.tzinfo for it in raw_items for dt in [parse_pubdate(it.get("published", ""))] if dt and dt.tzinfo), None)
    cutoff_ts, cutoff_iso = _parse_cutoff(effective_hours, since, now, tz_hint=tz_hint)

    pages_fetched = 0
    if cutoff_ts > 0 and max_pages > 0 and not (cats or feeds or store or is_popular) and latest_oldest_ts and latest_oldest_ts > cutoff_ts:
        for page in range(1, max_pages + 1):
            try:
                page_items = parse_listing_html(http_get(f"{OZB_BASE}/deals?page={page}").decode("utf-8", errors="ignore"), now=now, tz_hint=tz_hint)
                pages_fetched += 1
                if not page_items:
                    break
                raw_items.extend(page_items)
                pts = [x["_ts"] for x in page_items if x["_ts"] > 0]
                if pts and min(pts) <= cutoff_ts:
                    break
            except Exception as exc:
                warnings.append(f"page:{page} -> {exc}")
                break

    by_id = {}
    for item in raw_items:
        nid = item["node_id"]
        if nid not in by_id:
            by_id[nid] = item
        else:
            if by_id[nid]["category_zh"] == "其他" and item["category_zh"] != "其他":
                by_id[nid]["category_zh"] = item["category_zh"]
            if len(item.get("snippet", "")) > len(by_id[nid].get("snippet", "")):
                by_id[nid]["snippet"] = item["snippet"]

    q_terms = [t.lower() for t in query.split() if t] if query else []
    filtered = []
    for it in by_id.values():
        if not include_expired and it["status"] in ("expired", "out_of_stock", "upcoming"):
            continue
        if min_votes is not None and it["net_votes"] < min_votes:
            continue
        if not include_supermarket_half_price and is_supermarket_half_price(it["title"], it.get("merchant_url", "")):
            continue
        if atl_only and not any(f in it.get("flags", []) for f in ("atl_claim", "matches_atl_claim")):
            continue
        if cutoff_ts > 0 and it["_ts"] and it["_ts"] < cutoff_ts:
            continue
        if q_terms:
            hay = f"{it['title']} {it.get('snippet', '')} {it.get('merchant', '')} {' '.join(it.get('categories', []))}".lower()
            if not all(t in hay for t in q_terms):
                continue
        filtered.append(it)

    filtered.sort(key=lambda x: x["_ts"], reverse=True)
    if limit > 0:
        filtered = filtered[:limit]

    oldest = next((x["published"] for x in reversed(filtered) if x["_ts"] > 0), None)
    newest = next((x["published"] for x in filtered if x["_ts"] > 0), None)
    return {
        "meta": {
            "kind": "scan", "scanned_at": now.isoformat(),
            "scope": "custom" if (cats or feeds or store) else ("popular" if is_popular else scope),
            "hours": effective_hours, "cutoff": cutoff_iso,
            "feeds_ok": feeds_ok, "feeds_failed": len(targets) - feeds_ok,
            "pages_fetched": pages_fetched,
            "supermarket_half_price_excluded": not include_supermarket_half_price,
            "total_deals": len(filtered), "oldest_deal": oldest, "newest_deal": newest,
            "warnings": warnings,
        },
        "deals": [_strip_internal(x) for x in filtered],
    }


def fetch_groceries(*, store_filter="all", half_price_only=False, hours=0, min_votes=None, limit=0, now=None) -> dict:
    if limit < 0:
        raise ValueError("--limit must be 0 (all) or a positive integer")
    now = now or datetime.now(timezone.utc)
    cutoff_ts, cutoff_iso = _parse_cutoff(hours, "", now)
    raw_items, warnings, feeds_ok, _ = _fetch_feeds_parallel(GROCERY_FEEDS, now)
    if feeds_ok == 0:
        raise RuntimeError("No grocery RSS sources could be read: " + "; ".join(warnings))

    by_id = {}
    for it in raw_items:
        if it["node_id"] not in by_id:
            it["store"] = detect_store(it["title"], it.get("_feed_label", "General"))
            by_id[it["node_id"]] = it

    sf = (store_filter or "all").lower().strip()
    results = []
    for it in by_id.values():
        if it["status"] in ("expired", "out_of_stock", "upcoming"):
            continue
        if min_votes is not None and it["net_votes"] < min_votes:
            continue
        if cutoff_ts > 0 and it["_ts"] and it["_ts"] < cutoff_ts:
            continue
        if sf != "all" and sf not in it["store"].lower():
            continue
        is_half = "half_price" in it.get("flags", [])
        if half_price_only and not is_half:
            continue
        it["is_half_price"] = is_half
        it["unit_price"] = estimate_unit_price(it["title"])
        it["category_zh"] = "超市半价" if is_half else "超市优惠"
        if not it["merchant"] or it["merchant"] in ("coles.com.au", "woolworths.com.au"):
            it["merchant"] = it["store"]
        results.append(it)

    results.sort(key=lambda x: (x["is_half_price"], x["net_votes"], x["_ts"]), reverse=True)
    if limit > 0:
        results = results[:limit]
    return {
        "meta": {
            "kind": "groceries", "scanned_at": now.isoformat(),
            "store_filter": store_filter, "half_price_only": half_price_only,
            "hours": hours, "cutoff": cutoff_iso,
            "feeds_ok": feeds_ok, "feeds_failed": len(GROCERY_FEEDS) - feeds_ok,
            "total_deals": len(results), "warnings": warnings,
        },
        "deals": [_strip_internal(x) for x in results],
    }


def is_substantive_comment(text: str) -> bool:
    return len(text) >= 15 and not (TRIVIAL_COMMENT_RE.search(text) and len(text) < 45)


def parse_detail_html(page_html: str, node_id: str, url: str, comment_limit: int = 25, include_price_lookup: bool = True) -> dict:
    parts = re.split(r'<div[^>]*id="comments"[^>]*>|<section[^>]*id="comments"[^>]*>', page_html, maxsplit=1, flags=re.I)
    main_html, comments_html = parts[0], (parts[1] if len(parts) > 1 else page_html)

    m_title = re.search(r'<h1[^>]*id="title\d*"[^>]*>(.*?)</h1>', main_html, re.DOTALL | re.I) or re.search(r"<title>(.*?)</title>", main_html, re.DOTALL | re.I)
    title = re.sub(r"\s*-\s*OzBargain$", "", clean_html(m_title.group(1)) if m_title else "").strip()

    m_node = re.search(r'<div[^>]*class="[^"]*\bnode-ozbdeal\b[^"]*"[^>]*>(.*)', main_html, re.DOTALL | re.I)
    area = m_node.group(1) if m_node else main_html
    body = clean_html(_extract_balanced_div(area, "content"))
    body = re.sub(r"^This post contains affiliate links\s*\.\s*OzBargain might earn commissions.*?more information\.\s*", "", body, flags=re.I)

    m_up = re.search(r'class="[^"]*\bvoteup\b[^"]*"[^>]*>.*?(\d+)', area, re.DOTALL | re.I)
    m_dn = re.search(r'class="[^"]*\bvotedown\b[^"]*"[^>]*>.*?(\d+)', area, re.DOTALL | re.I)
    vp, vn = int(m_up.group(1)) if m_up else 0, int(m_dn.group(1)) if m_dn else 0
    tags = " ".join(clean_html(t) for t in re.findall(r'<span[^>]*class="[^"]*\btagger\b[^"]*"[^>]*>(.*?)</span>', area, re.DOTALL | re.I))

    coupons = []
    for raw_c in re.findall(r'class="[^"]*\bcouponcode\b[^"]*"[^>]*>(.*?)</div>', area, re.DOTALL | re.I):
        c = re.sub(r"\b(?:copy|click to copy)\b", "", clean_html(raw_c), flags=re.I).strip()
        if c and c not in coupons:
            coupons.append(c)
    flags, rx_coupon = extract_signals(title, body)
    if rx_coupon and rx_coupon not in coupons:
        coupons.append(rx_coupon)

    substantive, total = [], 0
    for block in re.split(r'<div\b(?=[^>]*\bclass="[^"]*\bcomment-wrap\b)[^>]*>', comments_html)[1:]:
        sub_html, cont_html = _extract_balanced_div(block, "submitted"), _extract_balanced_div(block, "content")
        if not (sub_html and cont_html):
            continue
        total += 1
        m_au = re.search(r"<strong>(?:<a[^>]*>)?([^<]+)(?:</a>)?</strong>", sub_html)
        author = html.unescape(m_au.group(1)).strip() if m_au else "Community Member"
        text = clean_html(cont_html, strip_blockquotes=True)
        if is_substantive_comment(text):
            substantive.append({"author": author, "text": text})
            if len(substantive) >= comment_limit:
                break

    merchant = extract_merchant(title)
    res = {
        "node_id": node_id, "url": url, "title": title, "merchant": merchant,
        "status": deal_status({"title-msg": tags}, title),
        "net_votes": vp - vn, "votes_pos": vp, "votes_neg": vn,
        "flags": flags, "coupons": coupons, "body": body,
        "total_comments_on_page": total, "substantive_count": len(substantive),
        "coverage": "Current page only; filtered substantive comments, no pagination",
        "comments": substantive,
    }
    if include_price_lookup:
        res["price_lookup"] = build_price_lookup(title, merchant)
    return res


def fetch_detail(target: str, comment_limit: int = 25, include_price_lookup: bool = True) -> dict:
    s = str(target).strip()
    node_id, url = (s, f"{OZB_BASE}/node/{s}") if s.isdigit() else (extract_node_id(s), s)
    try:
        return parse_detail_html(http_get(url).decode("utf-8", errors="ignore"), node_id, url, comment_limit, include_price_lookup=include_price_lookup)
    except FetchError as exc:
        return {"node_id": node_id, "url": url, "error": str(exc), "blocked": exc.blocked, "comments": []}


def _cell(value: str, block_links: bool = False, escape_dollar: bool = True) -> str:
    text = str(value or "").replace("<", "&lt;").replace("|", "\\|")
    if block_links:
        text = text.replace("](", "]\\(")
    if escape_dollar:
        text = re.sub(r"(?<!\\)\$", r"\\$", text)
    return re.sub(r"[\r\n]+", " ", text).strip()


def _parse_notes_text(raw: str) -> list:
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("["):
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError("Notes JSON must be a list of objects")
        return data
    items = []
    for idx, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict):
            raise ValueError(f"Line {idx} must be a JSON object")
        items.append(obj)
    return items


def render_report(snapshot: dict, notes: list = None, batch_rows: int = 20, escape_dollar: bool = True) -> str:
    """Deterministically bind compact Chinese notes to immutable snapshot records."""
    if batch_rows < 0:
        raise ValueError("--batch-rows must be >= 0")
    if isinstance(snapshot, list):
        meta, deals = {}, snapshot
    elif isinstance(snapshot, dict) and isinstance(snapshot.get("deals"), list):
        meta, deals = snapshot.get("meta") or {}, snapshot["deals"]
    else:
        raise ValueError("Snapshot must be a scan/groceries JSON object or deal list")

    sources = {}
    for d in deals:
        nid, link = str(d.get("node_id", "")), str(d.get("link", ""))
        if not re.fullmatch(r"\d+", nid) or not link.endswith(f"/node/{nid}") or nid in sources:
            raise ValueError(f"Invalid or duplicate snapshot node/link: {nid}")
        sources[nid] = d

    note_map = {}
    if notes is not None:
        zh_freq = Counter()
        for item in notes:
            if not isinstance(item, dict) or (set(item) - {"id", "node_id", "zh", "p", "cat"}):
                raise ValueError(f"Invalid note entry or keys: {sorted(item) if isinstance(item, dict) else item}")
            nid = str(item.get("id", item.get("node_id", ""))).strip()
            if nid not in sources or nid in note_map:
                raise ValueError(f"Unknown or duplicate node_id in notes: {nid}")
            zh = str(item.get("zh", "")).strip()
            if not zh or not re.search(r"[\u4e00-\u9fff]", zh):
                raise ValueError(f"Missing Chinese summary (zh) for node {nid}")
            if re.search(r"https?://|/node/\d+", zh, re.I):
                raise ValueError(f"Notes must not contain URLs (node {nid})")
            p = item.get("p", 2)
            if type(p) is not int or not (1 <= p <= 3):
                raise ValueError(f"Priority p must be 1..3 (node {nid})")
            note_map[nid] = {"zh": zh, "p": p, "cat": str(item.get("cat", "")).strip() or sources[nid].get("category_zh") or "其他"}
            zh_freq[zh] += 1
        missing = set(sources) - set(note_map)
        if missing:
            raise ValueError(f"Missing notes for {len(missing)} deals (e.g. {', '.join(sorted(missing)[:5])})")
        if len(sources) >= 10:
            top_zh, count = zh_freq.most_common(1)[0]
            if count >= 5 and (count / len(sources)) >= 0.25:
                raise ValueError(f"Boilerplate summary repeated {count} times ({top_zh!r}); write distinct summaries")

    rows = []
    for nid, src in sources.items():
        n = note_map.get(nid)
        cat = n["cat"] if n else (src.get("category_zh") or "其他")
        p = n["p"] if n else 2
        zh = n["zh"] if n else src["title"]
        dt = parse_pubdate(src.get("published", ""))
        rows.append((cat, p, -(dt.timestamp() if dt else 0.0), src, zh))
    rows.sort(key=lambda r: (CATEGORY_ORDER.index(r[0]) if r[0] in CATEGORY_ORDER else len(CATEGORY_ORDER) - 1, r[0], r[1], r[2]))

    parts = [f"共 {len(rows)} 条"]
    if meta.get("oldest_deal") and meta.get("newest_deal"):
        o_s, n_s = format_short_time(parse_pubdate(meta["oldest_deal"])), format_short_time(parse_pubdate(meta["newest_deal"]))
        if o_s and n_s:
            parts.append(f"覆盖 {o_s} 至 {n_s}")
    elif meta.get("hours"):
        parts.append(f"近 {meta['hours']} 小时")
    if meta.get("kind") == "scan" and meta.get("supermarket_half_price_excluded"):
        parts.append("已排除 Coles/Woolworths 半价")
    hdr = f"{parts[0]}（{'，'.join(parts[1:])}）" if len(parts) > 1 else parts[0]

    if not rows:
        out = [f"{hdr}；当前范围内无符合条件的优惠。"]
        if meta.get("warnings"):
            out += ["", f"> 部分来源未读取成功（{len(meta['warnings'])} 项），实际覆盖以已读来源为准。"]
        return "\n".join(out) + "\n"

    lines = [f"{hdr}；原帖报价、热度与链接均直接绑定抓取快照。", ""]
    if meta.get("warnings"):
        lines += [f"> 部分来源未读取成功（{len(meta['warnings'])} 项），实际覆盖以已读来源为准。", ""]

    cur_cat, idx = None, 0
    status_zh_map = {"expired": "已过期", "out_of_stock": "缺货", "upcoming": "未开始"}
    for cat, _p, _ts, src, zh in rows:
        if cat != cur_cat:
            if cur_cat is not None and lines[-1] != "":
                lines.append("")
            cur_cat, idx = cat, 0
        if (batch_rows > 0 and idx % batch_rows == 0) or (batch_rows == 0 and idx == 0):
            if idx > 0 and lines[-1] != "":
                lines.append("")
            suffix = f"（续 {idx // batch_rows + 1}）" if (batch_rows > 0 and idx) else ""
            lines += [f"### {_cell(cat)}{suffix}", "", "| 商品与中文说明 | 原帖报价与条件 | 热度与时间 | 商家与来源 |", "| --- | --- | --- | --- |"]

        offer = [_cell(src["title"], block_links=True, escape_dollar=escape_dollar)]
        if src.get("unit_price"):
            offer.append(f"约 {_cell(src['unit_price'], escape_dollar=escape_dollar)}")
        if src.get("coupon"):
            offer.append(f"码 `{_cell(src['coupon'], escape_dollar=False)}`")
        if src.get("status") in status_zh_map:
            offer.append(f"[{status_zh_map[src['status']]}]")

        t_short = src.get("published_short") or format_short_time(parse_pubdate(src.get("published", "")))
        votes = src.get("net_votes", 0)
        stats = [x for x in [t_short, f"+{votes}票" if votes > 0 else f"{votes}票"] if x]
        if src.get("comments"):
            stats.append(f"{src['comments']}评")
        badges = [FLAG_LABELS[f] for f in src.get("flags", []) if f in FLAG_LABELS]
        if badges:
            stats.append("/".join(badges))

        merchant = _cell(src.get("merchant") or src.get("store") or "", block_links=True, escape_dollar=escape_dollar)
        origin = f"{merchant} · [原帖]({src['link']})" if merchant else f"[原帖]({src['link']})"
        lines.append(f"| {_cell(zh, block_links=True, escape_dollar=escape_dollar)} | {' · '.join(offer)} | {' · '.join(stats)} | {origin} |")
        idx += 1

    return "\n".join(lines).rstrip() + "\n"


def _add_relay_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--relay", default="", help="Read-only relay base URL (overrides OZB_RELAY_URL and relay.json)")
    parser.add_argument("--relay-token", default="", help="Optional Bearer token for relay (overrides OZB_RELAY_TOKEN)")
    parser.add_argument("--direct", action="store_true", help="Force direct OzBargain fetch, ignoring relay config")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("scan", help="Scan OzBargain deals (deduped, compact JSON)")
    s.add_argument("--scope", choices=["all", "latest", "popular"], default="all")
    s.add_argument("--cat", default="", help="Comma-separated category slugs")
    s.add_argument("--feed", default="", help="Comma-separated custom RSS URLs or slugs")
    s.add_argument("--store", default="", help="Merchant domain (e.g. amazon.com.au)")
    s.add_argument("--popular", action="store_true", help="Frontpage/popular feed (min-votes defaults to 10)")
    s.add_argument("--hours", type=int, default=None, help="Time window in hours (default: 24 for broad scan, 0 otherwise)")
    s.add_argument("--since", default="", help="Start date YYYY-MM-DD or ISO8601 (overrides --hours)")
    s.add_argument("--max-pages", type=int, default=3, help="Max /deals?page=N pagination depth")
    s.add_argument("--min-votes", type=int, default=None)
    s.add_argument("--include-expired", action="store_true")
    s.add_argument("--atl-only", action="store_true")
    s.add_argument("--include-supermarket-half-price", action="store_true")
    s.add_argument("--query", default="", help="Space-separated case-insensitive keyword filter")
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--save", default="")
    s.add_argument("--save-tmp", action="store_true")
    _add_relay_args(s)

    g = sub.add_parser("groceries", help="Scan Coles/Woolworths/groceries specials")
    g.add_argument("--store", default="all", help="all, coles, woolworths, aldi, iga, amazon")
    g.add_argument("--half-price-only", action="store_true")
    g.add_argument("--hours", type=int, default=0)
    g.add_argument("--min-votes", type=int, default=None)
    g.add_argument("--limit", type=int, default=0)
    g.add_argument("--save", default="")
    g.add_argument("--save-tmp", action="store_true")
    _add_relay_args(g)

    d = sub.add_parser("detail", help="Fetch full deal body, substantive comments, and price lookup links")
    d.add_argument("targets", nargs="+", help="One or more node IDs or OzBargain URLs")
    d.add_argument("--comments", type=int, default=None, help="Max substantive comments per deal (default: 25 single, 8 batch)")
    d.add_argument("--with-price-links", action="store_true", help="Include price lookup links in batch detail output")
    _add_relay_args(d)

    r = sub.add_parser("render", help="Bind compact Chinese notes (JSON/JSONL) to snapshot -> Markdown tables")
    r.add_argument("--snapshot", required=True)
    r.add_argument("--notes", default="", help="Notes JSON/JSONL file path or '-' for stdin")
    r.add_argument("--batch-rows", type=int, default=20)
    r.add_argument("--raw-dollar", action="store_true", help="Do not escape '$' to '\\$' (default escapes for KaTeX-safe Markdown)")
    r.add_argument("--output", default="")

    c = sub.add_parser("config", help="View or save persistent relay settings (~/.config/ozbargain-radar/relay.json)")
    c.add_argument("--relay", default="", help="Set persistent relay base URL")
    c.add_argument("--token", default=None, help="Set persistent relay Bearer token (empty string clears token)")
    c.add_argument("--show", action="store_true", help="Show effective relay settings (token masked)")
    c.add_argument("--clear", action="store_true", help="Remove saved relay config file")
    return p


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)

    if args.command == "config":
        if args.clear:
            print(json.dumps(save_relay_config(clear=True), ensure_ascii=False, indent=2))
            return 0
        if args.relay or args.token is not None:
            print(json.dumps(save_relay_config(relay_url=args.relay, relay_token=args.token), ensure_ascii=False, indent=2))
            return 0
        url, token = resolve_relay_config()
        print(
            json.dumps(
                {
                    "config_path": str(_relay_config_path()),
                    "relay_url": url or None,
                    "has_token": bool(token),
                    "mode": "relay" if url else "direct",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "scan":
        relay_url, relay_token = resolve_relay_config(args.relay, args.relay_token, direct=args.direct)
        scan_kwargs = dict(
            scope=args.scope,
            cats=[c.strip() for c in args.cat.split(",") if c.strip()] or None,
            feeds=[f.strip() for f in args.feed.split(",") if f.strip()] or None,
            store=args.store.strip(), popular=args.popular, hours=args.hours, since=args.since,
            max_pages=args.max_pages, min_votes=args.min_votes, include_expired=args.include_expired,
            atl_only=args.atl_only, include_supermarket_half_price=args.include_supermarket_half_price,
            query=args.query, limit=args.limit,
        )
        payload = relay_scan(relay_url, token=relay_token, **scan_kwargs) if relay_url else scan_deals(**scan_kwargs)
        _save_snapshot(payload, path=args.save, use_tmp=args.save_tmp)
        print(format_compact_json(payload))
        return 0

    if args.command == "groceries":
        relay_url, relay_token = resolve_relay_config(args.relay, args.relay_token, direct=args.direct)
        groc_kwargs = dict(
            store_filter=args.store, half_price_only=args.half_price_only,
            hours=args.hours, min_votes=args.min_votes, limit=args.limit,
        )
        payload = relay_groceries(relay_url, token=relay_token, **groc_kwargs) if relay_url else fetch_groceries(**groc_kwargs)
        _save_snapshot(payload, path=args.save, use_tmp=args.save_tmp)
        print(format_compact_json(payload))
        return 0

    if args.command == "detail":
        relay_url, relay_token = resolve_relay_config(args.relay, args.relay_token, direct=args.direct)
        is_batch = len(args.targets) > 1
        cmt_limit = args.comments if args.comments is not None else (8 if is_batch else 25)
        with_links = (not is_batch) or args.with_price_links
        if relay_url:
            res = relay_detail(relay_url, args.targets, token=relay_token, comment_limit=cmt_limit, include_price_lookup=with_links)
            if not is_batch:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                lines = [json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in res]
                print("[\n  " + ",\n  ".join(lines) + "\n]")
            return 0
        if not is_batch:
            result = fetch_detail(args.targets[0], comment_limit=cmt_limit, include_price_lookup=with_links)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(args.targets))) as ex:
                results = list(ex.map(lambda t: fetch_detail(t, comment_limit=cmt_limit, include_price_lookup=with_links), args.targets))
            lines = [json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in results]
            print("[\n  " + ",\n  ".join(lines) + "\n]")
        return 0

    if args.command == "render":
        snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
        notes = _parse_notes_text(sys.stdin.read() if args.notes == "-" else Path(args.notes).read_text(encoding="utf-8")) if args.notes else None
        md = render_report(snapshot, notes=notes, batch_rows=args.batch_rows, escape_dollar=not args.raw_dollar)
        if args.output:
            Path(args.output).write_text(md, encoding="utf-8")
        else:
            print(md, end="")
        return 0

    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, RuntimeError) as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
