import base64
import io
import smtplib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.validate import validator

from app import Dashboard, price_change, watch_description
from quote_ocr import read_png, suggest_total
from tracking import AQUA_URL, INTERVAL, Mailer, Store, amount, share_url


class PriceWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "pricewatch.sqlite"
        self.store = Store(self.path, mail_enabled=True, seed=False)
        self.origin = "https://pricewatch.myvoyageboard.net"
        self.dashboard = Dashboard(self.store, "admin", "test-password-only", self.origin)
        self.app = validator(self.dashboard)

    def request(self, path="/", fields=None, authorised=True, origin=None, query="", png=None, token=None):
        headers = []
        body = png if png is not None else urlencode(fields or {}).encode()
        env = {
            "REQUEST_METHOD": "GET" if fields is None and png is None else "POST", "SCRIPT_NAME": "",
            "PATH_INFO": path, "QUERY_STRING": query, "SERVER_PROTOCOL": "HTTP/1.1",
            "SERVER_NAME": "localhost", "SERVER_PORT": "8080", "wsgi.version": (1, 0),
            "wsgi.url_scheme": "https", "wsgi.input": io.BytesIO(body), "wsgi.errors": io.StringIO(),
            "wsgi.multithread": False, "wsgi.multiprocess": False, "wsgi.run_once": False,
            "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "HTTP_ORIGIN": origin or self.origin,
        }
        if png is not None:
            env["CONTENT_TYPE"] = "image/png"
            env["HTTP_X_PRICEWATCH_CSRF"] = token or ""
            env["HTTP_X_PRICEWATCH_WATCH"] = "1"
        if authorised:
            env["HTTP_AUTHORIZATION"] = "Basic " + base64.b64encode(b"admin:test-password-only").decode()
        result = self.app(env, lambda status, response_headers, *args: headers.extend([status, response_headers]))
        try:
            return headers[0], dict(headers[1]), b"".join(result).decode()
        finally:
            result.close()

    def create(self, title="Aqua <test>"):
        return self.request("/add", {
            "csrf": self.dashboard.csrf, "title": title, "currency": "USD",
            "url": AQUA_URL + "&extra=foo%2Bbar&extra=%2f", "profile": "Solo Inside / Early Advantage / no air",
            "target": "1700", "booked": "2100",
        })

    def test_watch_card_shows_direction_and_keeps_exact_booking_details(self):
        self.assertEqual(price_change(16900, "USD"), "Up $169.00")
        self.assertEqual(price_change(-16900, "USD"), "Down $169.00")
        self.assertEqual(price_change(-16900, "CAD"), "Down CAD 169.00")
        self.assertEqual(price_change(0, "USD"), "No change")
        self.assertIsNone(price_change(None, "USD"))

        details = "Nov 21–28, 2027 · Solo Inside · Early Advantage · Free at Sea · No air"
        profile = f"Norwegian Aqua · 1 guest · Nov-2027 · {details}"
        self.assertEqual(watch_description(profile, "Norwegian Aqua", "1", "Nov-2027"), details)
        self.assertEqual(watch_description("Booked a cabin for 1 guest", "Aqua", "1", ""),
                         "Booked a cabin for 1 guest")
        self.assertEqual(watch_description("Aqua · 2 guests", "Aqua", "1", ""), "2 guests")

    def test_url_and_amount_validation(self):
        raw = AQUA_URL + "&extra=foo%2Bbar&extra=%2f"
        self.assertEqual(share_url(raw), raw)
        for bad in (AQUA_URL.replace("www.ncl.com", "www.ncl.com.evil.example"),
                    AQUA_URL + "&guests=2", AQUA_URL.replace("https:", "http:"), AQUA_URL + "#x y"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                share_url(bad)
        self.assertEqual(amount("1998.50"), 199850)
        self.assertIsNone(amount(""))
        for bad in ("0", "-1", "1.001", "NaN", "1e3"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                amount(bad)

    def test_web_workflow_and_persistence(self):
        self.assertTrue(self.request(authorised=False)[0].startswith("401"))
        self.assertTrue(self.request("/healthz", authorised=False)[0].startswith("200"))
        self.assertTrue(self.request("/style.css")[0].startswith("200"))
        self.assertEqual(self.request()[1]["Referrer-Policy"], "same-origin")
        self.assertTrue(self.request("/check", {"watch": 1}, origin="null")[0].startswith("403"))
        self.assertTrue(self.request("/check", {"watch": 1}, origin="https://other.example")[0].startswith("403"))
        self.assertTrue(self.request("/check", {"watch": 1})[0].startswith("403"))
        status, headers, _ = self.create()
        self.assertEqual(status, "303 See Other")
        self.assertEqual(headers["Location"], "/#watch-1")
        self.assertEqual(self.create("Second voyage")[1]["Location"], "/#watch-2")
        quote_view = self.request(query="quote=2")[2]
        self.assertIn('id="quote-2" open', quote_view)
        self.assertNotIn('id="quote-1" open', quote_view)
        self.assertIn('data-start-price-check>Start price check', quote_view)
        self.assertNotIn('>Open on NCL', quote_view)
        self.assertNotIn('type="file"', quote_view)
        self.assertIn('>Check price</a>', quote_view)
        self.assertIn('<summary>Quote history</summary>', quote_view)
        self.assertIn('<summary>Check activity</summary>', quote_view)
        self.assertIn('id="add-watch" open', self.request(query="add=1")[2])
        self.assertNotIn('id="add-watch" open', quote_view)
        self.assertIn(f'href="{AQUA_URL.replace("&", "&amp;")}&amp;extra=foo%2Bbar', quote_view)
        self.assertIn('data-show-price-check>Check price', quote_view)
        self.assertIn('data-capture-quote>Take screenshot', quote_view)
        self.assertIn('data-capture-dialog aria-labelledby="capture-title-2"', quote_view)
        self.assertIn('data-quote-review data-quote-currency="USD"', quote_view)
        self.assertIn('Optional watch settings', quote_view)
        self.assertIn('<summary>Manual entry</summary>', quote_view)
        self.assertIn('name="confirmed" value="yes">Save result', quote_view)
        self.assertNotIn('type="checkbox"', quote_view)
        self.store.mail_enabled = False
        self.assertNotIn('Optional watch settings', self.request()[2])
        self.store.mail_enabled = True
        self.assertIn('data-read-snapshot', quote_view)
        self.assertIn("img-src 'self' blob:", self.request()[1]["Content-Security-Policy"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)
        base = {"csrf": self.dashboard.csrf, "watch": "1"}
        self.assertEqual(self.request("/check", base)[0], "303 See Other")
        self.assertIn("Awaiting first manual quote", self.request()[2])
        valid = dict(base, result="total", total="1998.50", confirmed="yes")
        self.assertTrue(self.request("/record", dict(valid, confirmed=""))[0].startswith("400"))
        self.assertEqual(self.request("/record", valid)[0], "303 See Other")
        self.assertEqual(self.request("/record", dict(valid, total="1690"))[0], "303 See Other")
        dashboard = self.request()[2]
        self.assertIn("USD 1,690.00", dashboard)
        self.assertIn("USD 410.00", dashboard)
        self.assertIn("Down $308.50", dashboard)
        self.assertIn("Aqua &lt;test&gt;", dashboard)
        self.assertNotIn("Aqua <test>", dashboard)
        self.assertIn("Second voyage", dashboard)
        self.assertIn("Relative price history", dashboard)
        self.assertEqual(self.request("/record", dict(valid, result="unavailable", total=""))[0], "303 See Other")
        self.assertIn("Unavailable · manually reported", self.request()[2])
        self.assertEqual(self.request("/prices", dict(base, target="1600", booked=""))[0], "303 See Other")
        reopened = Store(self.path, seed=False)
        with reopened.connect() as db:
            first = db.execute("SELECT * FROM watches WHERE id=1").fetchone()
            self.assertEqual(first["url"], AQUA_URL + "&extra=foo%2Bbar&extra=%2f")
            self.assertEqual(first["target"], 160000)
            self.assertIsNone(first["booked"])
            entries = db.execute("SELECT kind,amount FROM history WHERE watch_id=1 ORDER BY id").fetchall()
            self.assertEqual([tuple(entry) for entry in entries],
                             [("manual", None), ("total", 199850), ("total", 169000), ("unavailable", None)])

    def test_schedule_never_creates_price(self):
        self.create()
        with self.store.connect() as db:
            due = db.execute("SELECT next_check FROM watches").fetchone()[0]
        self.store.scheduled(due - 1)
        self.store.scheduled(due)
        self.store.scheduled(due)
        with self.store.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT kind,amount FROM history")],
                             [("scheduled", None)])
            self.assertEqual(db.execute("SELECT next_check FROM watches").fetchone()[0], due + INTERVAL)
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_alert_crossings_and_retry(self):
        self.create()
        for at, cents in enumerate((180000, 169000, 169000, 170000, 180000, 170000)):
            self.store.record(1, "total", cents, at)
        with self.store.connect() as db:
            rows = db.execute("SELECT subject FROM outbox ORDER BY id").fetchall()
            self.assertEqual([row["subject"] for row in rows], [
                "Price Watch | Price dropped · Target reached", "Price Watch | Price increased",
                "Price Watch | Price increased", "Price Watch | Price dropped · Target reached",
            ])
        def offline(_):
            raise smtplib.SMTPServerDisconnected()
        self.store.deliver(offline, 10)
        delivered = []
        self.store.deliver(delivered.append, 129)
        self.assertEqual(len(delivered), 0)
        self.store.deliver(delivered.append, 130)
        self.store.deliver(delivered.append, 130)
        self.assertEqual(len(delivered), 4)
        self.assertIn("USD 1,690.00", delivered[0]["body"])

    def test_screenshot_total_selection(self):
        quote = "Subtotal\n$1,788.50\nTaxes\n$210.00\nTotal\n$1,998.50"
        self.assertEqual(suggest_total(quote, "USD"), "1998.50")
        self.assertEqual(suggest_total("Total per stateroom: CAD $1,998.50", "CAD"), "1998.50")
        for bad in ("Subtotal: $1,788.50", "Total: $1,999", "Total: EUR €1,998.50",
                    "Total: $1,998.50\nTotal: $1,739.00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                suggest_total(bad, "USD")
        with self.assertRaises(ValueError):
            read_png(b"bad file", "USD")

    @patch("quote_ocr.crop_price_summary", return_value=b"sidebar")
    @patch("quote_ocr.recognize")
    def test_checkout_screenshot_retries_price_summary(self, recognize, crop):
        header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 2186, 1962)
        screenshot = header + bytes(9)
        recognize.side_effect = ["Guest Information Total $1,998.50",
                                 "Price Summary\nSubtotal $1,788.50\nTotal $1,998.50"]
        self.assertEqual(read_png(screenshot, "USD"), "1998.50")
        crop.assert_called_once_with(screenshot, 2186, 1962)
        self.assertEqual(recognize.call_args.args, (b"sidebar", 6))

        recognize.reset_mock(side_effect=True)
        crop.reset_mock()
        recognize.return_value = "Total $1,998.50\nTotal $1,739.00"
        with self.assertRaises(ValueError):
            read_png(screenshot, "USD")
        crop.assert_not_called()

    @patch("app.read_png", return_value="1998.50")
    def test_screenshot_requires_verified_form_before_saving(self, read):
        self.create()
        url = "/quote-image"
        png = b"mock PNG"
        token = self.dashboard.csrf
        self.assertTrue(self.request(url, png=png, token=token, authorised=False)[0].startswith("401"))
        self.assertTrue(self.request(url, png=png)[0].startswith("403"))
        self.assertTrue(self.request(url, png=png, token=token, origin="https://other.example")[0].startswith("403"))
        status, _, suggested = self.request(url, png=png, token=token)
        self.assertEqual((status, suggested), ("200 OK", "1998.50"))
        read.assert_called_once_with(png, "USD")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)
        result, _, _ = self.request("/record", {
            "csrf": token, "watch": "1", "result": "total", "total": suggested, "confirmed": "yes",
        })
        self.assertEqual(result, "303 See Other")

    @patch("tracking.smtplib.SMTP")
    def test_smtp_tls_and_envelope(self, smtp):
        client = smtp.return_value
        with patch.dict("os.environ", {
            "SMTP_HOST": "relay.example", "SMTP_PORT": "2525", "SMTP_TLS": "starttls",
            "SMTP_FROM": "sender@example.net", "SMTP_TO": "owner@example.net",
            "SMTP_USER": "test", "SMTP_PASSWORD": "test",
        }):
            Mailer().send({"subject": "Price Watch", "body": "Verified quote"})
        smtp.assert_called_once_with("relay.example", 2525, timeout=15)
        client.starttls.assert_called_once()
        client.login.assert_called_once_with("test", "test")
        message = client.send_message.call_args.args[0]
        self.assertEqual(message["To"], "owner@example.net")
        self.assertIn("Verified quote", message.get_content())


if __name__ == "__main__":
    unittest.main()
