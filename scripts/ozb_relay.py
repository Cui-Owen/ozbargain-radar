#!/usr/bin/env python3
"""Read-only HTTP relay for OzBargain Radar (Python 3.9+ stdlib, zero dependencies).

Intended to run on a trusted home/residential machine (e.g. bound to 127.0.0.1 and
exposed privately over Tailscale Serve) so cloud-hosted agents such as Meta Muse
can query OzBargain without hitting datacenter-IP Cloudflare challenges.
"""
import argparse
import concurrent.futures
import hmac
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import ozb  # noqa: E402

RELAY_VERSION = "2.1.0"
VALID_SCOPES = {"all", "latest", "popular"}
VALID_GROCERY_STORES = {"all", "coles", "woolworths", "aldi", "iga", "amazon"}
STORE_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,62}\.[a-z]{2,}$")
SAFE_FEED_PATH_RE = re.compile(r"^/[A-Za-z0-9/_.-]+$")
NODE_ID_RE = re.compile(r"^\d{1,10}$")


def _parse_bool(raw: str, default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean parameter: {raw!r}")


def _parse_int(raw: str, default, *, min_val=None, max_val=None, name: str = "param"):
    if raw is None or raw == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    if min_val is not None and val < min_val:
        raise ValueError(f"{name} must be >= {min_val}")
    if max_val is not None and val > max_val:
        raise ValueError(f"{name} must be <= {max_val}")
    return val


def validate_safe_feed_url(raw_feed: str, mode: str = "latest") -> str:
    """Resolve feed key and strictly confine upstream requests to https://www.ozbargain.com.au/.../feed."""
    resolved = ozb.resolve_feed_url(raw_feed, mode)
    parsed = urllib.parse.urlsplit(resolved)
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() != "www.ozbargain.com.au"
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or ".." in parsed.path
        or not SAFE_FEED_PATH_RE.fullmatch(parsed.path or "")
        or not (parsed.path == "/feed" or parsed.path.endswith("/feed"))
    ):
        raise ValueError(f"Disallowed feed target (only https://www.ozbargain.com.au/.../feed is allowed): {raw_feed!r}")
    return resolved


def validate_scan_params(qs: dict) -> tuple:
    def one(k, default=""):
        vals = qs.get(k)
        return vals[0].strip() if vals else default

    scope = one("scope", "all").lower() or "all"
    if scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope: {scope!r}")

    popular = _parse_bool(one("popular"), False)
    mode = "popular" if (popular or scope == "popular") else "latest"

    cats_raw = [c.strip().lower() for c in one("cat").split(",") if c.strip()]
    if len(cats_raw) > 20:
        raise ValueError("Too many categories (max 20)")
    cats = []
    for c in cats_raw:
        if c not in ozb.CATEGORY_ALIASES:
            raise ValueError(f"Unknown category slug: {c!r}")
        cats.append(ozb.CATEGORY_ALIASES[c])

    feeds_raw = [f.strip() for f in one("feed").split(",") if f.strip()]
    if len(feeds_raw) > 10:
        raise ValueError("Too many feeds (max 10)")
    feeds = [validate_safe_feed_url(f, mode) for f in feeds_raw]

    store = one("store").lower()
    if store and not STORE_DOMAIN_RE.fullmatch(store):
        raise ValueError(f"Invalid store domain: {store!r}")

    hours = _parse_int(one("hours"), None, min_val=0, max_val=720, name="hours")
    since = one("since")
    if since and len(since) > 40:
        raise ValueError("Invalid since timestamp")
    max_pages = _parse_int(one("max_pages"), 3, min_val=0, max_val=5, name="max_pages")
    min_votes = _parse_int(one("min_votes"), None, min_val=-500, max_val=10000, name="min_votes")
    include_expired = _parse_bool(one("include_expired"), False)
    atl_only = _parse_bool(one("atl_only"), False)
    include_supermarket = _parse_bool(one("include_supermarket_half_price"), False)
    query = one("query")
    if len(query) > 200:
        raise ValueError("query too long (max 200 chars)")
    limit = _parse_int(one("limit"), 0, min_val=0, max_val=500, name="limit")
    force_refresh = _parse_bool(one("refresh"), False)

    kwargs = {
        "scope": scope,
        "cats": cats or None,
        "feeds": feeds or None,
        "store": store,
        "popular": popular,
        "hours": hours,
        "since": since,
        "max_pages": max_pages,
        "min_votes": min_votes,
        "include_expired": include_expired,
        "atl_only": atl_only,
        "include_supermarket_half_price": include_supermarket,
        "query": query,
        "limit": limit,
    }
    cache_key = ("scan", json.dumps(kwargs, sort_keys=True, ensure_ascii=False))
    return kwargs, cache_key, force_refresh


def validate_groceries_params(qs: dict) -> tuple:
    def one(k, default=""):
        vals = qs.get(k)
        return vals[0].strip() if vals else default

    store = one("store", "all").lower() or "all"
    if store not in VALID_GROCERY_STORES:
        raise ValueError(f"Invalid grocery store filter: {store!r}")
    half_price_only = _parse_bool(one("half_price_only"), False)
    hours = _parse_int(one("hours"), 0, min_val=0, max_val=720, name="hours")
    min_votes = _parse_int(one("min_votes"), None, min_val=-500, max_val=10000, name="min_votes")
    limit = _parse_int(one("limit"), 0, min_val=0, max_val=500, name="limit")
    force_refresh = _parse_bool(one("refresh"), False)

    kwargs = {
        "store_filter": store,
        "half_price_only": half_price_only,
        "hours": hours,
        "min_votes": min_votes,
        "limit": limit,
    }
    cache_key = ("groceries", json.dumps(kwargs, sort_keys=True, ensure_ascii=False))
    return kwargs, cache_key, force_refresh


def validate_detail_params(qs: dict) -> tuple:
    def one(k, default=""):
        vals = qs.get(k)
        return vals[0].strip() if vals else default

    raw_targets = one("targets") or one("id")
    targets = [t.strip() for t in raw_targets.split(",") if t.strip()]
    if not targets:
        raise ValueError("Missing required 'targets' query parameter (comma-separated numeric node IDs)")
    if len(targets) > 15:
        raise ValueError("Too many detail targets (max 15 per request)")
    for t in targets:
        if not NODE_ID_RE.fullmatch(t):
            raise ValueError(f"Invalid node ID (digits only): {t!r}")

    default_comments = 8 if len(targets) > 1 else 25
    comments = _parse_int(one("comments"), default_comments, min_val=1, max_val=50, name="comments")
    with_price_links = _parse_bool(one("with_price_links"), len(targets) == 1)
    force_refresh = _parse_bool(one("refresh"), False)
    return targets, comments, with_price_links, force_refresh


class SingleFlightTTLCache:
    """Thread-safe bounded TTL cache with single-flight coalescing per key."""

    def __init__(self, *, max_entries: int = 128, min_refresh_interval: int = 60):
        self.max_entries = max(1, int(max_entries))
        self.min_refresh_interval = max(0, int(min_refresh_interval))
        self._lock = threading.Lock()
        self._entries = {}  # key -> (ts, ttl, value)
        self._inflight = {}  # key -> threading.Event

    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (ts, ttl, _) in self._entries.items() if (now - ts) >= ttl]
        for k in expired:
            del self._entries[k]
        while len(self._entries) > self.max_entries:
            oldest_key = min(self._entries.items(), key=lambda kv: kv[1][0])[0]
            del self._entries[oldest_key]

    def get_or_fetch(self, key, ttl: int, fetcher, *, force_refresh: bool = False, should_cache=None) -> tuple:
        while True:
            now = time.monotonic()
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None:
                    ts, entry_ttl, val = entry
                    age = now - ts
                    fresh = age < min(ttl, entry_ttl)
                    cooldown_blocks_refresh = force_refresh and age < self.min_refresh_interval
                    if fresh and (not force_refresh or cooldown_blocks_refresh):
                        return val, True, int(age)
                wait_ev = self._inflight.get(key)
                if wait_ev is None:
                    ev = threading.Event()
                    self._inflight[key] = ev
                    leader = True
                else:
                    leader = False

            if not leader:
                if not wait_ev.wait(timeout=35):
                    raise RuntimeError("Upstream fetch timed out while waiting for in-flight request")
                # After leader completes, loop once to read fresh cache (or retry if leader failed).
                force_refresh = False
                continue

            try:
                val = fetcher()
                cache_ok = True if should_cache is None else bool(should_cache(val))
                if cache_ok and ttl > 0:
                    with self._lock:
                        self._entries[key] = (time.monotonic(), ttl, val)
                        self._prune_locked(time.monotonic())
                return val, False, 0
            finally:
                with self._lock:
                    done_ev = self._inflight.pop(key, None)
                    if done_ev is not None:
                        done_ev.set()


class RelayServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address,
        *,
        token: str = "",
        scan_ttl: int = 900,
        detail_ttl: int = 600,
        min_refresh_interval: int = 60,
        max_cache_entries: int = 128,
        quiet: bool = False,
    ):
        self.relay_token = (token or "").strip()
        self.scan_ttl = max(0, int(scan_ttl))
        self.detail_ttl = max(0, int(detail_ttl))
        self.quiet = quiet
        self.cache = SingleFlightTTLCache(max_entries=max_cache_entries, min_refresh_interval=min_refresh_interval)
        super().__init__(server_address, RelayHandler)


def _with_relay_meta(payload: dict, *, cached: bool, age_sec: int) -> dict:
    out = dict(payload)
    meta = dict(payload.get("meta") or {})
    meta["via_relay"] = True
    meta["cached"] = cached
    meta["cache_age_sec"] = age_sec
    out["meta"] = meta
    return out


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if not getattr(self.server, "quiet", False):
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            sys.stderr.write(f"[{ts}] {self.address_string()} {fmt % args}\n")

    def _send_json(self, status: int, payload) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        expected = self.server.relay_token
        if not expected:
            return True
        auth = (self.headers.get("Authorization") or "").strip()
        if not auth.startswith("Bearer "):
            return False
        provided = auth[7:].strip()
        return hmac.compare_digest(provided, expected)

    def _reject_method(self):
        self._send_json(405, {"error": "Method not allowed; read-only GET relay"})

    do_POST = do_PUT = do_DELETE = do_PATCH = _reject_method

    def do_HEAD(self):
        if urllib.parse.urlsplit(self.path).path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._reject_method()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if path == "/healthz":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "ozbargain-radar-relay",
                    "version": RELAY_VERSION,
                    "auth_required": bool(self.server.relay_token),
                    "cache_entries": self.server.cache.size(),
                },
            )
            return

        if not self._check_auth():
            self._send_json(401, {"error": "Unauthorized; missing or invalid Bearer token"})
            return

        try:
            if path == "/v1/scan":
                kwargs, key, refresh = validate_scan_params(qs)
                data, cached, age = self.server.cache.get_or_fetch(
                    key,
                    self.server.scan_ttl,
                    lambda: ozb.scan_deals(**kwargs),
                    force_refresh=refresh,
                )
                self._send_json(200, _with_relay_meta(data, cached=cached, age_sec=age))
                return

            if path == "/v1/groceries":
                kwargs, key, refresh = validate_groceries_params(qs)
                data, cached, age = self.server.cache.get_or_fetch(
                    key,
                    self.server.scan_ttl,
                    lambda: ozb.fetch_groceries(**kwargs),
                    force_refresh=refresh,
                )
                self._send_json(200, _with_relay_meta(data, cached=cached, age_sec=age))
                return

            if path == "/v1/detail":
                targets, comments, with_links, refresh = validate_detail_params(qs)

                def _one(nid: str):
                    k = ("detail", nid, comments, with_links)
                    item, hit, age = self.server.cache.get_or_fetch(
                        k,
                        self.server.detail_ttl,
                        lambda: ozb.fetch_detail(nid, comment_limit=comments, include_price_lookup=with_links),
                        force_refresh=refresh,
                        should_cache=lambda res: isinstance(res, dict) and not res.get("error"),
                    )
                    return item, hit, age

                if len(targets) == 1:
                    rows = [_one(targets[0])]
                else:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(targets))) as ex:
                        rows = list(ex.map(_one, targets))
                items = [r[0] for r in rows]
                cached_hits = sum(1 for r in rows if r[1])
                self._send_json(
                    200,
                    {
                        "meta": {
                            "via_relay": True,
                            "cached_hits": cached_hits,
                            "fetched": len(items) - cached_hits,
                        },
                        "items": items,
                    },
                )
                return

            self._send_json(404, {"error": f"Unknown endpoint: {path}"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            blocked = "403" in str(exc) or "429" in str(exc) or "Cloudflare" in str(exc)
            self._send_json(502, {"error": str(exc), "blocked": blocked})
        except Exception as exc:
            self.log_message("internal error on %s: %s", path, exc)
            self._send_json(500, {"error": "Internal relay error"})


def _load_token(token_arg: str, token_file: str) -> str:
    if token_arg:
        return token_arg.strip()
    env_tok = os.environ.get("OZB_RELAY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if token_file:
        return Path(token_file).expanduser().read_text(encoding="utf-8").strip()
    return ""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1 for Tailscale Serve)")
    p.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p.add_argument("--scan-ttl", type=int, default=900, help="Cache TTL in seconds for scan/groceries (default: 900)")
    p.add_argument("--detail-ttl", type=int, default=600, help="Cache TTL in seconds for detail (default: 600)")
    p.add_argument("--min-refresh-interval", type=int, default=60, help="Cooldown seconds before ?refresh=1 refetches")
    p.add_argument("--max-cache-entries", type=int, default=128, help="Max in-memory cache entries")
    p.add_argument("--token", default="", help="Optional Bearer token (prefer OZB_RELAY_TOKEN or --token-file)")
    p.add_argument("--token-file", default="", help="Path to file containing optional Bearer token")
    p.add_argument("--quiet", action="store_true", help="Suppress per-request access logs")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    token = _load_token(args.token, args.token_file)
    server = RelayServer(
        (args.host, args.port),
        token=token,
        scan_ttl=args.scan_ttl,
        detail_ttl=args.detail_ttl,
        min_refresh_interval=args.min_refresh_interval,
        max_cache_entries=args.max_cache_entries,
        quiet=args.quiet,
    )

    def _handle_signal(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except ValueError:
            pass

    if not args.quiet:
        auth_note = "enabled" if token else "disabled (rely on Tailscale ACL)"
        sys.stderr.write(
            f"ozbargain-radar-relay v{RELAY_VERSION} listening on http://{args.host}:{args.port} "
            f"(scan_ttl={args.scan_ttl}s, detail_ttl={args.detail_ttl}s, bearer_auth={auth_note})\n"
        )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
