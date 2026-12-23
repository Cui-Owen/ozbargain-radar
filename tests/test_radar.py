import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
import install
import ozb
import ozb_relay


class FakeResponse:
    def __init__(self, body: str):
        self.body = body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return self.body


def make_rss(items_xml: str) -> str:
    return f'<rss xmlns:oz="https://www.ozbargain.com.au"><channel>{items_xml}</channel></rss>'


def make_item(
    nid: int,
    title: str,
    *,
    pub: str = "Wed, 04 Nov 2026 10:00:00 +1100",
    vp: int = 5,
    vn: int = 0,
    comments: int = 2,
    cats=("Computing",),
    url: str = "https://www.amazon.com.au/dp/B001",
    desc: str = "Sample description text.",
    expiry: str = "",
    title_msg: str = "",
) -> str:
    cat_xml = "".join(f"<category>{c}</category>" for c in cats)
    attrs = [f'votes-pos="{vp}"', f'votes-neg="{vn}"', f'comment-count="{comments}"']
    if url:
        attrs.append(f'url="{url}"')
    if expiry:
        attrs.append(f'expiry="{expiry}"')
    if title_msg:
        attrs.append(f'title-msg="{title_msg}"')
    return (
        f"<item><title>{title}</title>"
        f"<link>https://www.ozbargain.com.au/node/{nid}</link>"
        f"<pubDate>{pub}</pubDate>"
        f"<description>{desc}</description>"
        f"{cat_xml}"
        f'<oz:meta {" ".join(attrs)} /></item>'
    )


class RadarV2Tests(unittest.TestCase):
    def test_status_priority(self):
        now = datetime(2026, 11, 4, tzinfo=timezone.utc)
        cases = [
            ({"expiry": "2027-01-01T00:00:00Z", "title-msg": "Expired"}, "expired"),
            ({"title-msg": "Out of stock"}, "out_of_stock"),
            ({"expiry": "2026-11-04T00:00:00Z"}, "expired"),
            ({"starting": "2026-11-05T00:00:00+00:00"}, "upcoming"),
            ({"expiry": "2027-01-01T00:00:00Z"}, "active"),
            ({"expiry": "bad"}, "unknown"),
            ({"expiry": "2027-01-01T00:00:00"}, "unknown"),
            ({}, "unknown"),
        ]
        for meta, expected in cases:
            with self.subTest(meta=meta):
                self.assertEqual(ozb.deal_status(meta, now=now), expected)

    def test_signals_and_freebie_precision(self):
        flags, coupon = ozb.extract_signals("SSD 2TB $199 ATL @ Amazon AU", "Use code: SAVE20 at checkout")
        self.assertIn("atl_claim", flags)
        self.assertEqual(coupon, "SAVE20")

        # True freebies
        for title in [
            "[PC, Epic] Free: Highway Driving @ Epic Games",
            "[Android] Free: PDF Creator $0 @ Google Play",
            "Free Whopper - Pickup Only @ Hungry Jack's",
        ]:
            f, _ = ozb.extract_signals(title)
            self.assertIn("free", f, msg=title)

        # False positive freebies must NOT be tagged free
        for title in [
            "Gillette Cartridges $16 +Delivery ($0 Prime/$59 Spend) @ Amazon AU",
            "60% off Selected Items + $10 Delivery ($0 over $70 Spend) @ Dickies",
            "Buy 2, Get 1 Free Select Movies @ JB Hi-Fi",
            "Buy One Get One Free Burrito at Taco Bell @ DoorDash",
            "Bunnings Bucket $0.50 (Was $2) @ Bunnings",
            "Car Finance: $0 Deposit, 0.68% p.a. @ Geely",
            "Extra 10% off, Free Fitting for 4 Tyres @ Tyroola",
            "Battery $899 + Free Ecoflow Adapter @ WattCycle",
            "Surfshark 95% Cashback + 3 Months Free @ TopCashback",
        ]:
            f, _ = ozb.extract_signals(title)
            self.assertNotIn("free", f, msg=title)

        # Space-separated uppercase coupon works; generic placeholder rejected
        _, sp_coupon = ozb.extract_signals("Whisky $209", "Price matched and used code GET10 at checkout")
        self.assertEqual(sp_coupon, "GET10")
        _, bad_coupon = ozb.extract_signals("Deal", "Code: required for members")
        self.assertIsNone(bad_coupon)

    def test_price_lookup_unverified_and_clean_query(self):
        info = ozb.build_price_lookup("[Targeted] Sony WH-1000XM5 $349 (Was $1,000, 50% off) @ Amazon AU", "amazon.com.au")
        self.assertFalse(info["history_verified"])
        self.assertEqual(info["clean_query"], "Sony WH-1000XM5")
        self.assertTrue(info["links"]["price_hipster"].startswith("https://pricehipster.com/?q="))
        self.assertIn("camelcamelcamel", info["links"])

        bike = ozb.build_price_lookup("Dunlop 26 Inch Mountain Bike $49 + Delivery ( $0 C&C / in-Store) @ Bunnings", "bunnings.com.au")
        self.assertEqual(bike["clean_query"], "Dunlop 26 Inch Mountain Bike")

        non_amz = ozb.build_price_lookup("LG OLED Monitor $999 @ JB Hi-Fi", "jbhifi.com.au")
        self.assertNotIn("camelcamelcamel", non_amz["links"])

    def test_merchant_and_category_mapping(self):
        self.assertEqual(ozb.extract_merchant("Item @ Coles", "https://files.ozbargain.com.au/upload/1.png"), "Coles")
        self.assertEqual(ozb.extract_merchant("[Targeted] Voucher", "https://files.ozbargain.com.au/upload/1.png"), "")
        self.assertEqual(ozb.extract_merchant("Deal @ Shop", "https://www.jbhifi.com.au/p/1"), "jbhifi.com.au")
        self.assertEqual(ozb.map_category_zh(["Other", "Cashback", "Gift Card"]), "金融返现")
        self.assertEqual(ozb.map_category_zh(["Computing", "Laptop"]), "电脑办公")

    def test_feed_url_resolution(self):
        self.assertEqual(ozb.resolve_feed_url("electronics"), "https://www.ozbargain.com.au/cat/electrical-electronics/deals/feed")
        self.assertEqual(ozb.resolve_feed_url("deals", "popular"), "https://www.ozbargain.com.au/feed")
        self.assertEqual(ozb.resolve_feed_url("amazon.com.au"), "https://www.ozbargain.com.au/deals/amazon.com.au/feed")

    def test_supermarket_half_price_filter(self):
        titles = [
            "Coles Half Price Weekly Specials",
            "Woolworths 50% Off Coffee",
            "Woolies Half-Price Offers",
            "WWS 半价",
            "Coles Weekly Catalogue 11 Nov",
            "Amazon 50% Off Coffee",
            "Coles Mobile $99 Plan",
            "Coffee Half Price",
        ]
        rss = make_rss("".join(make_item(i + 1, t, url="https://www.example.com/") for i, t in enumerate(titles)))
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: FakeResponse(rss)):
            res = ozb.scan_deals(scope="latest", hours=0)
            self.assertEqual([d["title"] for d in res["deals"]], titles[5:])
            res_inc = ozb.scan_deals(scope="latest", hours=0, include_supermarket_half_price=True)
            self.assertEqual(len(res_inc["deals"]), 8)
        self.assertTrue(ozb.is_supermarket_half_price("Coffee 50% Off", "https://www.coles.com.au/"))
        self.assertFalse(ozb.is_supermarket_half_price("Coffee 50% Off", "https://www.amazon.com.au/"))

    def test_scan_dedupe_time_window_timezone_and_pagination(self):
        now = datetime(2026, 11, 4, 12, 0, tzinfo=timezone(timedelta(hours=11)))
        rss_latest = make_rss(
            make_item(101, "Fresh Deal", pub="Wed, 04 Nov 2026 11:00:00 +1100", vp=0, vn=1, cats=("Other",), desc="Short")
            + make_item(102, "Expired Deal", pub="Wed, 04 Nov 2026 10:00:00 +1100", title_msg="Expired")
        )
        rss_cat = make_rss(
            make_item(101, "Fresh Deal", pub="Wed, 04 Nov 2026 11:00:00 +1100", vp=0, vn=1, cats=("Computing",), desc="Longer category description")
            + make_item(103, "Old Sticky Deal", pub="Tue, 07 Nov 2023 14:20:17 +1100", cats=("Computing",))
        )
        page1_html = """
        <div class="node node-ozbdeal">
          <h2 class="title"><a href="/node/104">Paginated Deal Within 24h @ Amazon AU</a></h2>
          <span class="voteup"><span>9</span></span>
          <div class="submitted">Posted on 03/11/2026 - 18:00</div>
          <div class="content"><p>Paginated body snippet</p></div>
          <a href="/cat/gaming">Gaming</a>
        </div>
        <div class="node node-ozbdeal">
          <h2 class="title"><a href="/node/105">Too Old Page Deal</a></h2>
          <time datetime="2026-11-01T10:00:00+11:00"></time>
        </div>
        """

        def fake_open(req, **kwargs):
            u = req.full_url
            if u == "https://www.ozbargain.com.au/deals/feed":
                return FakeResponse(rss_latest)
            if "/deals?page=1" in u:
                return FakeResponse(page1_html)
            if "/cat/computing/" in u:
                return FakeResponse(rss_cat)
            if "/cat/travel/" in u:
                raise OSError("temporary timeout")
            return FakeResponse(make_rss(""))

        with patch("urllib.request.urlopen", side_effect=fake_open):
            res = ozb.scan_deals(scope="all", hours=24, now=now)
            ids = [d["node_id"] for d in res["deals"]]
            self.assertEqual(ids, ["101", "104"])
            self.assertTrue(res["deals"][1]["published"].endswith("+11:00"))
            self.assertEqual(res["deals"][0]["category_zh"], "电脑办公")
            self.assertEqual(res["deals"][0]["net_votes"], -1)
            self.assertEqual(res["deals"][0]["votes_neg"], 1)
            self.assertEqual(res["meta"]["pages_fetched"], 1)
            self.assertEqual(res["meta"]["feeds_failed"], 1)
            self.assertTrue(res["meta"]["warnings"])

            # Date-only --since must align to feed's +11:00 midnight (keeps 101 at 11:00+11, drops 104 on Nov 3)
            res_since = ozb.scan_deals(scope="all", since="2026-11-04", now=now)
            self.assertEqual([d["node_id"] for d in res_since["deals"]], ["101"])

    def test_scan_query_popular_and_total_failure(self):
        rss = make_rss(
            make_item(201, "LG 27 OLED Monitor $899", vp=25, cats=("Computing",))
            + make_item(202, "Coffee Beans 1kg $25", vp=3, cats=("Groceries",))
        )
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: FakeResponse(rss)):
            pop = ozb.scan_deals(scope="popular")
            self.assertEqual([d["node_id"] for d in pop["deals"]], ["201"])
            q = ozb.scan_deals(cats=["computing"], query="oled monitor")
            self.assertEqual([d["node_id"] for d in q["deals"]], ["201"])

        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            with self.assertRaisesRegex(RuntimeError, "All RSS feeds failed"):
                ozb.scan_deals(scope="latest")

    def test_cloudflare_403_fail_fast(self):
        calls = []

        def fake_open(req, **kwargs):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url,
                403,
                "Forbidden",
                {"server": "cloudflare", "cf-mitigated": "challenge"},
                None,
            )

        with patch("urllib.request.urlopen", side_effect=fake_open):
            with self.assertRaises(RuntimeError) as ctx:
                ozb.scan_deals(scope="all", hours=24)
        self.assertEqual(len(calls), 1, msg="Must fail fast on first 403 probe instead of fanning out")
        self.assertIn("Cloudflare challenge", str(ctx.exception))
        self.assertIn("fail-fast", str(ctx.exception))

    def test_groceries_and_unit_prices(self):
        for title, expected in [
            ("Prawns 500g $12", "$24.00/kg"),
            ("Milk 1.5L $3", "$2.00/L"),
            ("Spice 12.5g $2", "$160.00/kg"),
            ("Dishwasher 40 Tabs $10", "$0.25/unit"),
            ("Milk 2 x 1L $5", ""),
        ]:
            with self.subTest(title=title):
                self.assertEqual(ozb.estimate_unit_price(title), expected)

        def resp(req, **kwargs):
            store = "Coles" if "coles.com.au" in req.full_url else "Woolworths"
            offset = 0 if store == "Coles" else 100
            items = "".join(make_item(i + offset + 1, f"{store} Half Price Item {i} 500g $5", vp=0) for i in range(10))
            return FakeResponse(make_rss(items))

        with patch("urllib.request.urlopen", side_effect=resp):
            res = ozb.fetch_groceries(half_price_only=True)
            self.assertEqual(res["meta"]["total_deals"], 20)
            self.assertEqual(res["deals"][0]["unit_price"], "$10.00/kg")
            coles_only = ozb.fetch_groceries(store_filter="coles", limit=3)
            self.assertEqual(len(coles_only["deals"]), 3)
            self.assertTrue(all(d["store"] == "Coles" for d in coles_only["deals"]))

    def test_detail_nested_body_coupons_comments_and_blocked(self):
        page = """
        <html><head><title>LG Monitor $499 @ Amazon AU - OzBargain</title></head><body>
        <div class="node node-ozbdeal">
          <h1 id="title999">LG Monitor $499 @ Amazon AU</h1>
          <span class="voteup"><span>42</span></span>
          <span class="votedown"><span>2</span></span>
          <div class="content">
            <p>First paragraph details.</p>
            <div class="couponcode"><strong>SAVE50</strong><span>Copy</span></div>
            <p>Second paragraph after nested div must survive!</p>
          </div>
        </div>
        <div id="comments">
          <div class="comment-wrap">
            <div class="meta"><div class="submitted"><strong>Alice</strong></div></div>
            <div class="content"><blockquote>Quoted text</blockquote><p>Requires Australian invoice for warranty claim.</p></div>
          </div>
          <div class="comment-wrap">
            <div class="submitted"><strong>Bob</strong></div>
            <div class="content"><p>Thanks!</p></div>
          </div>
        </div></body></html>
        """
        with patch("urllib.request.urlopen", return_value=FakeResponse(page)):
            detail = ozb.fetch_detail("999")
        self.assertEqual(detail["net_votes"], 40)
        self.assertIn("SAVE50", detail["coupons"])
        self.assertIn("Second paragraph after nested div must survive!", detail["body"])
        self.assertEqual(detail["substantive_count"], 1)
        self.assertEqual(detail["comments"][0]["author"], "Alice")
        self.assertNotIn("Quoted text", detail["comments"][0]["text"])
        self.assertIn("camelcamelcamel", detail["price_lookup"]["links"])

        # No comments section does not treat deal body as comment
        no_cmt = '<div class="node node-ozbdeal"><div class="submitted">OP</div><div class="content"><p>Deal body only.</p></div></div>'
        with patch("urllib.request.urlopen", return_value=FakeResponse(no_cmt)):
            self.assertEqual(ozb.fetch_detail("123")["comments"], [])

        # Batch mode omits price_lookup when include_price_lookup=False
        with patch("urllib.request.urlopen", return_value=FakeResponse(page)):
            lean = ozb.fetch_detail("999", comment_limit=8, include_price_lookup=False)
        self.assertNotIn("price_lookup", lean)

        # HTTP 403 reports blocked=True cleanly
        err_403 = urllib.error.HTTPError("https://www.ozbargain.com.au/node/1", 403, "Forbidden", {}, None)
        with patch("urllib.request.urlopen", side_effect=err_403):
            blocked = ozb.fetch_detail("1")
        self.assertTrue(blocked["blocked"])
        self.assertIn("403", blocked["error"])

    def test_render_validation_ordering_and_clean_markdown(self):
        snap = {
            "meta": {
                "kind": "scan",
                "supermarket_half_price_excluded": True,
                "oldest_deal": "2026-11-03T10:00:00+11:00",
                "newest_deal": "2026-11-04T10:00:00+11:00",
                "warnings": [],
            },
            "deals": [
                {
                    "node_id": "1",
                    "title": "Other Deal & Co (> $10)",
                    "link": "https://www.ozbargain.com.au/node/1",
                    "merchant": "example.com",
                    "category_zh": "其他",
                    "net_votes": 2,
                    "comments": 1,
                    "status": "unknown",
                    "published": "2026-11-04T10:00:00+11:00",
                    "published_short": "11-04 10:00",
                },
                {
                    "node_id": "2",
                    "title": "SSD 2TB $199 ATL @ Amazon AU",
                    "link": "https://www.ozbargain.com.au/node/2",
                    "merchant": "amazon.com.au",
                    "category_zh": "电脑办公",
                    "net_votes": 0,
                    "comments": 0,
                    "status": "active",
                    "published": "2026-11-03T10:00:00+11:00",
                    "published_short": "11-03 10:00",
                    "flags": ["atl_claim"],
                    "coupon": "SAVE10",
                },
                {
                    "node_id": "3",
                    "title": "Mouse $49 @ Scorptec",
                    "link": "https://www.ozbargain.com.au/node/3",
                    "merchant": "scorptec.com.au",
                    "category_zh": "电脑办公",
                    "net_votes": 15,
                    "comments": 5,
                    "status": "active",
                    "published": "2026-11-04T09:00:00+11:00",
                    "published_short": "11-04 09:00",
                },
            ],
        }
        notes = ozb._parse_notes_text(
            '{"id":"1","p":2,"zh":"综合百货 10 美元满减，需注意门槛"}\n'
            '{"id":"2","p":1,"zh":"2TB 固态硬盘 $199，用码再省 10%"}\n'
            '{"id":"3","p":2,"zh":"游戏鼠标 $49"}\n'
        )
        md = ozb.render_report(snap, notes)
        # Logical category order: 电脑办公 MUST appear before 其他
        self.assertLess(md.index("### 电脑办公"), md.index("### 其他"))
        # Inside 电脑办公: P1 (node 2, 0 votes) MUST appear before P2 (node 3, 15 votes)
        self.assertLess(md.index("/node/2"), md.index("/node/3"))
        # Clean KaTeX-safe Markdown: \$ escaped outside backticks, > preserved, no &amp; or &gt;
        self.assertIn(r"Other Deal & Co (> \$10)", md)
        self.assertIn("码 `SAVE10`", md)
        self.assertIn("声称史低", md)
        raw_md = ozb.render_report(snap, notes, escape_dollar=False)
        self.assertIn("Other Deal & Co (> $10)", raw_md)

        # Validation guards
        with self.assertRaisesRegex(ValueError, "Missing notes"):
            ozb.render_report(snap, notes[:2])
        with self.assertRaisesRegex(ValueError, "URLs"):
            ozb.render_report(snap, [notes[0], notes[1], {"id": "3", "zh": "查看 https://evil.example"}])
        with self.assertRaisesRegex(ValueError, "Chinese"):
            ozb.render_report(snap, [notes[0], notes[1], {"id": "3", "zh": "Mouse only English"}])

        # Anti-laziness boilerplate check
        big_deals = [
            {
                "node_id": str(i),
                "title": f"Deal {i}",
                "link": f"https://www.ozbargain.com.au/node/{i}",
                "merchant": "shop.au",
                "category_zh": "其他",
                "net_votes": 1,
                "comments": 0,
                "status": "unknown",
                "published": "2026-11-04T10:00:00+11:00",
            }
            for i in range(1, 11)
        ]
        lazy_notes = [{"id": str(i), "zh": "综合百货与日常特惠"} for i in range(1, 11)]
        with self.assertRaisesRegex(ValueError, "Boilerplate"):
            ozb.render_report({"meta": {}, "deals": big_deals}, lazy_notes)

        # Chunking, empty state, warnings banner, and temp snapshot isolation
        chunked = ozb.render_report(snap, notes, batch_rows=1)
        self.assertIn("### 电脑办公（续 2）", chunked)
        empty_md = ozb.render_report({"meta": {"warnings": ["feed:x failed"]}, "deals": []}, [])
        self.assertIn("共 0 条", empty_md)
        self.assertIn("部分来源未读取成功", empty_md)
        tmp_snap = {"meta": {"kind": "scan"}, "deals": []}
        saved = ozb._save_snapshot(tmp_snap, use_tmp=True)
        try:
            self.assertTrue(Path(saved).is_file())
            self.assertEqual(Path(saved).parent.name, "ozbargain-radar")
            self.assertNotIn(str(ROOT), saved)
        finally:
            Path(saved).unlink(missing_ok=True)

    def test_cli_help_and_stdin_render(self):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "ozb.py"), "--help"], check=True, capture_output=True)
        for cmd in ("scan", "groceries", "detail", "render"):
            subprocess.run([sys.executable, str(ROOT / "scripts" / "ozb.py"), cmd, "--help"], check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "snap.json"
            snap_path.write_text(
                json.dumps(
                    {
                        "meta": {"kind": "scan", "supermarket_half_price_excluded": True},
                        "deals": [
                            {
                                "node_id": "42",
                                "title": "Keyboard $79 @ Amazon AU",
                                "link": "https://www.ozbargain.com.au/node/42",
                                "merchant": "amazon.com.au",
                                "category_zh": "电脑办公",
                                "net_votes": 5,
                                "comments": 1,
                                "status": "unknown",
                                "published": "2026-11-04T10:00:00+11:00",
                                "published_short": "11-04 10:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ozb.py"), "render", "--snapshot", str(snap_path), "--notes", "-"],
                input='{"id":"42","p":1,"zh":"机械键盘好价"}\n',
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("### 电脑办公", proc.stdout)
            self.assertIn("[原帖](https://www.ozbargain.com.au/node/42)", proc.stdout)


class RelayAndConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmp.name) / "relay.json"
        self.token = "test-secret-token-xyz"
        self.server = ozb_relay.RelayServer(
            ("127.0.0.1", 0),
            token=self.token,
            scan_ttl=300,
            detail_ttl=300,
            min_refresh_interval=60,
            quiet=True,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def test_relay_config_save_show_clear_and_precedence(self):
        env_patch = {
            "OZB_RELAY_CONFIG": str(self.cfg_path),
            "OZB_RELAY_URL": "",
            "OZB_RELAY_TOKEN": "",
            "OZB_NO_RELAY_CONFIG": "",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            saved = ozb.save_relay_config(relay_url=f"{self.base_url}/", relay_token=self.token)
            self.assertEqual(saved["relay_url"], self.base_url)
            self.assertTrue(saved["has_token"])
            self.assertNotIn("relay_token", saved)

            url, tok = ozb.resolve_relay_config()
            self.assertEqual((url, tok), (self.base_url, self.token))

            # --direct bypasses saved config
            self.assertEqual(ozb.resolve_relay_config(direct=True), ("", ""))

            # Explicit --relay does not leak stored token from relay.json
            self.assertEqual(ozb.resolve_relay_config(relay_url="https://other.ts.net"), ("https://other.ts.net", ""))

            # Clear removes file
            cleared = ozb.save_relay_config(clear=True)
            self.assertTrue(cleared["cleared"])
            self.assertFalse(self.cfg_path.exists())

    def test_relay_health_auth_methods_and_ssrf_guards(self):
        # /healthz works without auth
        with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(health["ok"])
        self.assertTrue(health["auth_required"])

        # Missing Bearer token -> 401
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.base_url}/v1/scan?scope=latest", timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        # POST -> 405
        post_req = urllib.request.Request(
            f"{self.base_url}/v1/scan",
            data=b"{}",
            method="POST",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(post_req, timeout=5)
        self.assertEqual(ctx.exception.code, 405)

        # SSRF / injection attempts -> 400
        bad_paths = [
            "/v1/scan?feed=http://169.254.169.254/latest/meta-data",
            "/v1/scan?feed=https://evil.example/deals/feed",
            "/v1/scan?feed=https://www.ozbargain.com.au/../secret/feed",
            "/v1/scan?store=localhost:8080",
            "/v1/scan?cat=../../etc/passwd",
            "/v1/groceries?store=evil",
            "/v1/detail?targets=http://127.0.0.1:22",
            "/v1/detail?targets=abc",
        ]
        for path in bad_paths:
            with self.subTest(path=path):
                req = urllib.request.Request(
                    f"{self.base_url}{path}",
                    headers={"Authorization": f"Bearer {self.token}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)

    def test_relay_scan_groceries_detail_caching_and_cli_pipeline(self):
        scan_calls = []
        groc_calls = []
        detail_calls = []

        def fake_scan(**kwargs):
            scan_calls.append(kwargs)
            return {
                "meta": {
                    "kind": "scan",
                    "scanned_at": "2026-12-23T09:00:00+00:00",
                    "scope": kwargs["scope"],
                    "hours": 0,
                    "cutoff": None,
                    "feeds_ok": 1,
                    "feeds_failed": 0,
                    "pages_fetched": 0,
                    "supermarket_half_price_excluded": True,
                    "total_deals": 1,
                    "oldest_deal": "2026-12-23T18:00:00+11:00",
                    "newest_deal": "2026-12-23T18:00:00+11:00",
                    "warnings": [],
                },
                "deals": [
                    {
                        "node_id": "555",
                        "title": "Relay SSD 2TB $179 @ Amazon AU",
                        "link": "https://www.ozbargain.com.au/node/555",
                        "merchant": "amazon.com.au",
                        "category_zh": "电脑办公",
                        "net_votes": 12,
                        "comments": 3,
                        "status": "active",
                        "published": "2026-12-23T18:00:00+11:00",
                        "published_short": "12-23 18:00",
                    }
                ],
            }

        def fake_groceries(**kwargs):
            groc_calls.append(kwargs)
            return {
                "meta": {"kind": "groceries", "total_deals": 1, "warnings": []},
                "deals": [
                    {
                        "node_id": "777",
                        "title": "Half Price Coffee 500g $10 @ Coles",
                        "link": "https://www.ozbargain.com.au/node/777",
                        "merchant": "Coles",
                        "store": "Coles",
                        "category_zh": "超市半价",
                        "net_votes": 20,
                        "comments": 4,
                        "status": "active",
                        "published": "2026-12-23T17:00:00+11:00",
                        "published_short": "12-23 17:00",
                    }
                ],
            }

        def fake_detail(target, comment_limit=25, include_price_lookup=True):
            detail_calls.append((target, comment_limit, include_price_lookup))
            if target == "9999":
                return {"node_id": "9999", "url": "https://www.ozbargain.com.au/node/9999", "error": "HTTP 403", "blocked": True, "comments": []}
            return {
                "node_id": target,
                "url": f"https://www.ozbargain.com.au/node/{target}",
                "title": f"Deal {target}",
                "merchant": "amazon.com.au",
                "status": "active",
                "net_votes": 10,
                "votes_pos": 10,
                "votes_neg": 0,
                "flags": [],
                "coupons": [],
                "body": "Body text",
                "total_comments_on_page": 0,
                "substantive_count": 0,
                "coverage": "Current page only",
                "comments": [],
            }

        with (
            patch.object(ozb, "scan_deals", side_effect=fake_scan),
            patch.object(ozb, "fetch_groceries", side_effect=fake_groceries),
            patch.object(ozb, "fetch_detail", side_effect=fake_detail),
        ):
            # 1. Scan miss -> hit cache on second call
            r1 = ozb.relay_scan(self.base_url, token=self.token, scope="latest", hours=0)
            r2 = ozb.relay_scan(self.base_url, token=self.token, scope="latest", hours=0)
            self.assertEqual(len(scan_calls), 1)
            self.assertTrue(r1["meta"]["via_relay"])
            self.assertFalse(r1["meta"]["cached"])
            self.assertTrue(r2["meta"]["cached"])
            self.assertEqual(r2["deals"][0]["node_id"], "555")

            # 2. Groceries via relay
            g1 = ozb.relay_groceries(self.base_url, token=self.token, store_filter="coles", half_price_only=True)
            self.assertEqual(len(groc_calls), 1)
            self.assertEqual(g1["deals"][0]["node_id"], "777")

            # 3. Detail single & batch caching, and error not cached
            d1 = ozb.relay_detail(self.base_url, ["https://www.ozbargain.com.au/node/555"], token=self.token, comment_limit=8, include_price_lookup=False)
            self.assertEqual(d1["node_id"], "555")
            d_batch = ozb.relay_detail(self.base_url, ["555", "556"], token=self.token, comment_limit=8, include_price_lookup=False)
            self.assertEqual([x["node_id"] for x in d_batch], ["555", "556"])
            self.assertEqual(len(detail_calls), 2, msg="555 should be served from cache in batch")

            # Error detail must NOT be cached
            ozb.relay_detail(self.base_url, ["9999"], token=self.token)
            ozb.relay_detail(self.base_url, ["9999"], token=self.token)
            self.assertEqual(sum(1 for x in detail_calls if x[0] == "9999"), 2)

            # 4. End-to-end CLI via relay.json -> --save-tmp -> render
            env_patch = {"OZB_RELAY_CONFIG": str(self.cfg_path), "OZB_RELAY_URL": "", "OZB_RELAY_TOKEN": "", "OZB_NO_RELAY_CONFIG": ""}
            with patch.dict(os.environ, env_patch, clear=False):
                ozb.save_relay_config(relay_url=self.base_url, relay_token=self.token)
                snap_file = Path(self._tmp.name) / "relay-snap.json"
                buf = io.StringIO()
                with patch("sys.stdout", buf):
                    rc = ozb.main(["scan", "--scope", "latest", "--hours", "0", "--save", str(snap_file)])
                self.assertEqual(rc, 0)
                self.assertTrue(snap_file.is_file())
                md = ozb.render_report(json.loads(snap_file.read_text(encoding="utf-8")), [{"id": "555", "p": 1, "zh": "2TB 固态硬盘特价"}])
                self.assertIn("[原帖](https://www.ozbargain.com.au/node/555)", md)


class InstallationTests(unittest.TestCase):
    def test_clone_update_pin_and_protect(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source, dest = base / "source", base / "installed"
            source.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=source, text=True)

            git("init", "-b", "main")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (source / "SKILL.md").write_text("test")
            (source / "VERSION").write_text("2.0.0")
            git("add", ".")
            git("commit", "-m", "initial")
            git("tag", "v2.0.0")
            install.install(str(source), dest, "main")
            self.assertEqual((dest / "VERSION").read_text(), "2.0.0")
            (source / "VERSION").write_text("2.0.1")
            git("add", ".")
            git("commit", "-m", "update")
            install.install(str(source), dest, "main")
            self.assertEqual((dest / "VERSION").read_text(), "2.0.1")
            install.install(str(source), dest, "v2.0.0")
            self.assertEqual((dest / "VERSION").read_text(), "2.0.0")
            install.install(str(source), dest, "main")
            self.assertEqual((dest / "VERSION").read_text(), "2.0.1")
            (dest / "VERSION").write_text("local")
            with self.assertRaisesRegex(ValueError, "Local changes"):
                install.install(str(source), dest, "main")
            self.assertEqual((dest / "VERSION").read_text(), "local")

    def test_unmanaged_directory_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "SKILL.md").write_text("private local skill")
            with self.assertRaisesRegex(ValueError, "unmanaged"):
                install.install("unused", dest, "main")
            self.assertEqual((dest / "SKILL.md").read_text(), "private local skill")


if __name__ == "__main__":
    unittest.main()
