import io
import smtplib
import sqlite3
import time
import re
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from wsgiref.validate import validator

from accounts import ACCOUNT_SCHEMA, COOKIE, INVITE_TTL
from app import Dashboard, price_change, watch_description
from quote_ocr import read_png, suggest_total
from tracking import AQUA_URL, INTERVAL, REMINDER_INTERVAL, REMINDER_SUBJECT, SCHEMA, Mailer, Store, amount, share_url


class PriceWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "pricewatch.sqlite"
        self.store = Store(self.path, mail_enabled=True, seed=False)
        self.origin = "https://pricewatch.myvoyageboard.net"
        self.dashboard = Dashboard(self.store, "admin", "test-password-only", self.origin)
        self.app = validator(self.dashboard)
        now = int(time.time())
        session = self.dashboard.accounts.create_session(1, now)
        self.owner_cookie = f"{COOKIE}={session}"
        self.csrf = self.csrf_for(self.owner_cookie)

    def csrf_for(self, cookie):
        return self.dashboard.csrf_for(self.dashboard.accounts.identity(cookie, int(time.time())))

    def request(self, path="/", fields=None, authorised=True, origin=None, query="", png=None, token=None, cookie=None, screenshot_watch="1"):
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
            env["HTTP_X_PRICEWATCH_WATCH"] = screenshot_watch
        if authorised:
            env["HTTP_COOKIE"] = cookie if cookie is not None else self.owner_cookie
        result = self.app(env, lambda status, response_headers, *args: headers.extend([status, response_headers]))
        try:
            return headers[0], dict(headers[1]), b"".join(result).decode()
        finally:
            result.close()

    def create(self, title="Aqua <test>"):
        return self.request("/add", {
            "csrf": self.csrf, "title": title, "currency": "USD",
            "url": AQUA_URL + "&extra=foo%2Bbar&extra=%2f", "profile": "Solo Inside / Early Advantage / no air",
            "target": "1700", "booked": "2100",
        })

    def test_invitation_is_single_use_and_watches_are_private(self):
        self.create("Owner voyage")
        status, _, body = self.request("/invite", {"csrf": self.csrf, "name": "Member Person", "email": "member@example.net"})
        self.assertEqual(status, "200 OK")
        invite = re.search(r"/join\?invite=([A-Za-z0-9_-]{43})", body)[1]
        self.assertNotIn("Invitation link", self.request("/admin")[2])
        self.assertIn('>Admin</a>', self.request()[2])
        self.assertTrue(self.request("/join", query=f"invite={invite}", authorised=False)[0].startswith("200"))
        credentials = {"username": "voyager", "password": "member-8"}
        registration = dict(credentials, invite=invite)
        self.assertTrue(self.request("/join", dict(registration, password="short-7"), authorised=False)[0].startswith("400"))
        status, headers, _ = self.request("/join", registration, authorised=False)
        self.assertEqual(status, "303 See Other")
        member_cookie = headers["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertTrue(self.request("/join", registration, authorised=False)[0].startswith("400"))
        self.assertNotIn("Owner voyage", self.request(cookie=member_cookie)[2])
        self.assertNotIn('>Admin</a>', self.request(cookie=member_cookie)[2])
        self.assertTrue(self.request("/admin", cookie=member_cookie)[0].startswith("403"))
        member_csrf = self.csrf_for(member_cookie)
        self.assertTrue(self.request("/invite", {"csrf": member_csrf}, cookie=member_cookie)[0].startswith("403"))
        status, _, _ = self.request("/add", {
            "csrf": member_csrf, "title": "Member voyage", "url": AQUA_URL,
            "profile": "Private Solo Inside", "currency": "USD", "target": "2100",
        }, cookie=member_cookie)
        self.assertEqual(status, "303 See Other")
        self.assertIn("Member voyage", self.request(cookie=member_cookie)[2])
        self.assertNotIn("Member voyage", self.request()[2])
        for path, fields in (
            ("/prices", {"target": "", "booked": ""}), ("/check", {}),
            ("/watch-status", {"action": "archive"}),
            ("/record", {"result": "total", "total": "1998.50", "confirmed": "yes"}),
        ):
            result = self.request(path, dict(fields, watch="1", csrf=member_csrf), cookie=member_cookie)
            self.assertTrue(result[0].startswith("400"), path)
        self.assertTrue(self.request("/quote-image", png=b"sample", token=member_csrf,
                                     cookie=member_cookie)[0].startswith("404"))
        self.assertTrue(self.request("/check", {"watch": "2", "csrf": self.csrf},
                                     cookie=member_cookie)[0].startswith("403"))
        result = self.request("/record", {
            "watch": "2", "csrf": member_csrf, "result": "total", "total": "1998.50", "confirmed": "yes",
        }, cookie=member_cookie)
        self.assertEqual(result[0], "303 See Other")
        with self.store.connect() as db:
            outbox = db.execute("SELECT recipient,body FROM outbox").fetchall()
            self.assertEqual(len(outbox), 1)
            self.assertEqual(outbox[0]["recipient"], "member@example.net")
            self.assertIn("Private Solo Inside", outbox[0]["body"])
            self.assertEqual(db.execute("SELECT display_name FROM members WHERE id=2").fetchone()[0], "Member Person")
        self.assertIn("USD 1,998.50", self.request(cookie=member_cookie)[2])
        self.assertNotIn("USD 1,998.50", self.request()[2])

        self.assertEqual(self.request("/logout", {"csrf": member_csrf}, cookie=member_cookie)[0], "303 See Other")
        self.assertTrue(self.request(cookie=member_cookie)[0].startswith("401"))
        login = self.request("/login", credentials, authorised=False)
        self.assertEqual(login[0], "303 See Other")
        logged_in_again = login[1]["Set-Cookie"].split(";")[0]
        self.assertEqual(self.request("/disable-member", {"csrf": self.csrf, "id": "2"})[0], "303 See Other")
        self.assertTrue(self.request(cookie=logged_in_again)[0].startswith("401"))
        self.assertTrue(self.request("/login", credentials, authorised=False)[0].startswith("401"))

    def test_invite_email_uses_invitee_address_and_preserves_link_if_delivery_fails(self):
        mailer = Mock(host="mail.digitaloxide.digital", port=465, mode="ssl")
        mailer.send.return_value = "<test-message-id@digitaloxide.digital>"
        self.dashboard.mailer = mailer
        self.store.owner_mail_enabled = False
        invite_form = {"csrf": self.csrf, "name": "Aqua Friend", "email": "friend@example.net"}
        status, _, html = self.request("/invite", invite_form)
        self.assertEqual(status, "200 OK")
        self.assertIn("Mail server accepted the invitation for <strong>friend@example.net</strong>", html)
        self.assertIn("&lt;test-message-id@digitaloxide.digital&gt;", html)
        message = mailer.send.call_args.args[0]
        self.assertEqual(message["recipient"], "friend@example.net")
        self.assertIn("Hi Aqua Friend,", message["body"])
        self.assertIn("Send invitation", html)
        link = re.search(r"https://[^\s]+/join\?invite=[A-Za-z0-9_-]{43}", message["body"])[0]
        self.assertIn(link, html)
        self.assertEqual(self.request("/join", query=link.split("?")[1], authorised=False)[0], "200 OK")

        mailer.send.reset_mock()
        self.assertTrue(self.request("/invite", dict(invite_form, email="bad@example.net,other@example.net"))[0].startswith("400"))
        self.assertTrue(self.request("/invite", dict(invite_form, email=""))[0].startswith("400"))
        self.assertTrue(self.request("/invite", dict(invite_form, name=""))[0].startswith("400"))
        mailer.send.assert_not_called()

        mailer.send.side_effect = smtplib.SMTPServerDisconnected()
        status, _, html = self.request("/invite", invite_form)
        self.assertEqual(status, "200 OK")
        self.assertIn("mail server connection was interrupted", html)
        self.assertIn("Invitation link", html)

        mailer.send.side_effect = smtplib.SMTPAuthenticationError(535, b"private relay details")
        status, _, html = self.request("/invite", invite_form)
        self.assertEqual(status, "200 OK")
        self.assertIn("SMTP_USER and SMTP_PASSWORD", html)
        self.assertNotIn("private relay details", html)

    def test_owner_can_check_smtp_without_sending_mail(self):
        mailer = Mock(host="mail.digitaloxide.digital", port=465, mode="ssl")
        self.dashboard.mailer = mailer
        form = {"csrf": self.csrf}
        self.assertIn("Test SMTP login", self.request("/admin")[2])
        self.assertTrue(self.request("/test-smtp", form, authorised=False)[0].startswith("403"))
        mailer.test_login.assert_not_called()
        self.assertIn("SMTP login succeeded. No email was sent.", self.request("/test-smtp", form)[2])
        mailer.send.assert_not_called()
        mailer.test_login.side_effect = smtplib.SMTPAuthenticationError(535, b"private server response")
        result = self.request("/test-smtp", form)[2]
        self.assertIn("SMTP 535", result)
        self.assertNotIn("private server response", result)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM invitations").fetchone()[0], 0)

    def test_owner_login_and_invitation_expiry(self):
        self.assertTrue(self.request("/login", {"username": "admin", "password": "wrong"}, authorised=False)[0].startswith("401"))
        login = self.request("/login", {"username": "admin", "password": "test-password-only"}, authorised=False)
        self.assertEqual(login[0], "303 See Other")
        self.assertIn("Invite a user", self.request("/admin", cookie=login[1]["Set-Cookie"].split(";")[0])[2])
        updated = Dashboard(self.store, "admin", "owner-password-changed", self.origin)
        self.assertIsNone(updated.accounts.identity(self.owner_cookie, int(time.time())))
        now = int(time.time())
        expired = self.dashboard.accounts.invite(now - INVITE_TTL)
        self.assertFalse(self.dashboard.accounts.valid_invite(expired, now))
        token = self.dashboard.accounts.invite(now)
        with self.store.connect() as db:
            invite_id = db.execute("SELECT MAX(id) FROM invitations").fetchone()[0]
        self.assertEqual(self.request("/revoke-invite", {"csrf": self.csrf, "id": str(invite_id)})[0], "303 See Other")
        self.assertFalse(self.dashboard.accounts.valid_invite(token, now))

    def test_existing_sqlite_watches_and_history_migrate_to_owner(self):
        legacy = Path(self.temp.name) / "legacy.sqlite"
        with sqlite3.connect(legacy) as db:
            db.executescript(SCHEMA.replace(", recipient TEXT NOT NULL DEFAULT ''", "")
                             .replace(", next_reminder INTEGER", "") + ACCOUNT_SCHEMA.replace(", display_name TEXT NOT NULL DEFAULT ''", ""))
            db.execute("INSERT INTO members(username,salt,password_hash,email) VALUES('existing',X'00',X'00','old@example.net')")
            db.execute("INSERT INTO watches VALUES(1,?,?,?,?,?,?,?)",
                       ("Original voyage", AQUA_URL, "Solo Inside", "USD", None, None, 100))
            db.execute("INSERT INTO history(watch_id,at,kind,amount) VALUES(1,10,'total',199850)")
        for _ in range(2):
            migrated = Store(legacy, seed=True)
            with migrated.connect() as db:
                self.assertEqual(tuple(db.execute("SELECT title,owner_id FROM watches").fetchone()), ("Original voyage", 1))
                self.assertEqual(db.execute("SELECT count(*) FROM watches").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT amount FROM history").fetchone()[0], 199850)
                self.assertIsNone(db.execute("SELECT next_reminder FROM watches").fetchone()[0])
                existing = db.execute("SELECT email,display_name FROM members WHERE username='existing'").fetchone()
                self.assertEqual(tuple(existing), ("old@example.net", ""))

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
        self.assertIn('data-choose-quote hidden>Choose screenshot', quote_view)
        self.assertIn('data-photo-steps hidden', quote_view)
        self.assertIn('type="file" accept="image/*" data-quote-photo hidden', quote_view)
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
        self.assertIn('<summary>Email reminder</summary>', quote_view)
        self.assertIn('action="/reminder"', quote_view)
        self.store.mail_enabled = False
        self.assertNotIn('Optional watch settings', self.request()[2])
        self.assertIn('<summary>Email reminder</summary>', self.request()[2])
        self.assertIn('Email is not configured yet.', self.request()[2])
        self.store.mail_enabled = True
        self.store.owner_mail_enabled = False
        self.assertIn('Add and verify your email in Account', self.request()[2])
        self.assertNotIn('>Save reminder</button>', self.request()[2])
        self.store.owner_mail_enabled = True
        self.assertIn('data-read-snapshot', quote_view)
        self.assertIn("img-src 'self' blob:", self.request()[1]["Content-Security-Policy"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 0)
        base = {"csrf": self.csrf, "watch": "1"}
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
        self.assertRegex(dashboard, r'<time datetime="[^"]+\+00:00">[^<]+ UTC</time>')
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

    def test_quote_saved_confirmation_uses_the_saved_quote_and_previous_total(self):
        self.create()
        fields = {"csrf": self.csrf, "watch": "1", "result": "total", "confirmed": "yes"}
        first = self.request("/record", dict(fields, total="1998.50"))[1]["Location"]
        second = self.request("/record", dict(fields, total="2167.50"))[1]["Location"]
        self.assertIn('Quote saved</strong> · USD 1,998.50 · First quote',
                      self.request(query=first.split("?")[1].split("#")[0])[2])
        self.assertIn('Quote saved</strong> · USD 2,167.50 · Up $169.00',
                      self.request(query=second.split("?")[1].split("#")[0])[2])

    def test_booked_and_archived_watches_do_not_send_reminders(self):
        self.create()
        now = int(time.time())
        due = now + REMINDER_INTERVAL
        self.store.record(1, "total", 199850, now)
        self.store.set_reminder(1, 1, True, now)
        self.store.scheduled(due, self.origin)
        status_form = {"csrf": self.csrf, "watch": "1"}
        self.assertEqual(self.request("/watch-status", dict(status_form, action="book"))[0], "303 See Other")
        sent = []
        self.store.deliver(sent.append, due)
        self.assertEqual(sent, [])
        booked = self.request()[2]
        self.assertIn('watch-badge">Booked', booked)
        self.assertIn("Reminder emails are paused", booked)
        self.assertIn('data-show-price-check', booked)
        self.store.scheduled(due + REMINDER_INTERVAL, self.origin)

        response = self.request("/watch-status", dict(status_form, action="archive"))
        self.assertEqual(response[1]["Location"], "/?archived=1#watch-1")
        archive = self.request(query="archived=1")[2]
        self.assertIn('class="watch-archive" open', archive)
        self.assertIn('Archived watches (1)', archive)
        self.assertIn('USD 1,998.50', archive)
        self.assertNotIn('data-show-price-check', archive)
        self.assertIn("Restore watch", archive)
        self.assertTrue(self.request("/record", dict(status_form, result="total", total="1900",
                                                     confirmed="yes"))[0].startswith("400"))
        self.store.scheduled(due + 2 * REMINDER_INTERVAL, self.origin)
        self.store.deliver(sent.append, due + 2 * REMINDER_INTERVAL)
        self.assertEqual(sent, [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history WHERE kind='total'").fetchone()[0], 1)
            self.assertEqual([row["state"] for row in db.execute("SELECT state FROM outbox")], ["cancelled"])

        with patch("app.time.time", return_value=now):
            self.request("/watch-status", dict(status_form, action="restore"))
            self.assertIn('watch-badge">Booked', self.request()[2])
            self.request("/watch-status", dict(status_form, action="unbook"))
        self.store.scheduled(due, self.origin)
        self.store.deliver(sent.append, due)
        self.assertEqual([row["subject"] for row in sent], [REMINDER_SUBJECT])

        archived_due = due + REMINDER_INTERVAL
        self.store.scheduled(archived_due, self.origin)
        self.request("/watch-status", dict(status_form, action="archive"))
        self.store.deliver(sent.append, archived_due)
        self.store.scheduled(archived_due + REMINDER_INTERVAL, self.origin)
        self.store.deliver(sent.append, archived_due + REMINDER_INTERVAL)
        self.assertEqual(len(sent), 1)

    def test_weekly_reminder_is_opt_in_rescheduled_and_cancelled(self):
        self.create()
        payload = {"csrf": self.csrf, "watch": "1", "reminder": "weekly"}
        now = int(time.time())
        with patch("app.time.time", return_value=now):
            self.assertEqual(self.request("/reminder", payload)[0], "303 See Other")
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT target,booked FROM watches").fetchone()), (170000, 210000))
        due = now + REMINDER_INTERVAL
        self.store.scheduled(due - 1, self.origin)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        self.store.scheduled(due, self.origin)
        self.store.scheduled(due, self.origin)
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM outbox").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["subject"], REMINDER_SUBJECT)
            self.assertIn(self.origin + "/#watch-1", rows[0]["body"])
        self.store.record(1, "total", 199850, due + 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT next_reminder FROM watches").fetchone()[0],
                             due + 1 + REMINDER_INTERVAL)
            self.assertEqual(db.execute("SELECT state FROM outbox").fetchone()[0], "cancelled")
        self.assertEqual(self.request("/reminder", dict(payload, reminder="off"))[0], "303 See Other")
        self.store.scheduled(due + 2 + REMINDER_INTERVAL, self.origin)
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT next_reminder FROM watches").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

    def test_any_account_can_verify_a_reminder_email(self):
        self.store.owner_mail_enabled = False
        self.dashboard.mailer = Mock()
        self.create()
        alert_form = {"csrf": self.csrf, "watch": "1", "reminder": "weekly"}
        self.assertTrue(self.request("/reminder", alert_form)[0].startswith("400"))
        email_form = {"csrf": self.csrf, "email": "owner-verified@example.net"}
        self.assertIn("Set up your email", self.request()[2])
        self.assertTrue(self.request("/email-code", email_form, authorised=False)[0].startswith("403"))
        self.assertIn("Verification email accepted", self.request("/email-code", email_form)[2])
        message = self.dashboard.mailer.send.call_args.args[0]
        self.assertEqual(message["recipient"], email_form["email"])
        code = re.search(r"code is ([A-Z2-9]{8})", message["body"])[1]
        self.assertEqual(self.store.account_email(1), "")
        self.assertIn("Wait one minute", self.request("/email-code", email_form)[2])
        self.assertIn("incorrect or expired", self.request("/confirm-email", {"csrf": self.csrf, "code": "WRONG"})[2])
        self.assertIn("Email verified", self.request("/confirm-email", {"csrf": self.csrf, "code": code})[2])
        now = int(time.time())
        with patch("app.time.time", return_value=now):
            self.assertEqual(self.request("/reminder", alert_form)[0], "303 See Other")
        self.store.scheduled(now + REMINDER_INTERVAL, self.origin)
        sent = []
        self.store.deliver(sent.append, now + REMINDER_INTERVAL)
        self.assertEqual([row["recipient"] for row in sent], ["owner-verified@example.net"])

        member = self.dashboard.accounts.redeem(self.dashboard.accounts.invite(now), "sailor", "sailor-8", now)
        cookie = f"{COOKIE}={self.dashboard.accounts.create_session(member, now)}"
        member_csrf = self.csrf_for(cookie)
        self.assertIn("Add an email address", self.request("/account", cookie=cookie)[2])
        self.request("/email-code", {"csrf": member_csrf, "email": "guest-verified@example.net"}, cookie=cookie)
        member_mail = self.dashboard.mailer.send.call_args.args[0]
        self.assertEqual(member_mail["recipient"], "guest-verified@example.net")
        member_code = re.search(r"code is ([A-Z2-9]{8})", member_mail["body"])[1]
        self.assertIn("Email verified", self.request("/confirm-email",
                      {"csrf": member_csrf, "code": member_code}, cookie=cookie)[2])
        self.assertEqual(self.store.account_email(member), "guest-verified@example.net")
        self.assertEqual(self.store.account_email(1), "owner-verified@example.net")

    def test_member_reminders_use_their_email_with_owner_email_disabled(self):
        self.store.owner_mail_enabled = False
        now = int(time.time())
        token = self.dashboard.accounts.invite(now, "cruise@example.net")
        member = self.dashboard.accounts.redeem(token, "cruiser", "cruise-8", now)
        with self.store.connect() as db:
            watch_id = self.store.add(db, "Private cruise", AQUA_URL, "Solo Inside", "USD",
                                      None, None, now, owner_id=member)
        self.store.update_preferences(watch_id, member, None, None, True, now)
        self.store.scheduled(now + REMINDER_INTERVAL, self.origin)
        delivered = []
        self.store.deliver(delivered.append, now + REMINDER_INTERVAL)
        self.assertEqual([item["recipient"] for item in delivered], ["cruise@example.net"])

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
        token = self.csrf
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

    @patch("tracking.smtplib.SMTP_SSL")
    def test_smtp_ssl_uses_member_recipient(self, smtp):
        from unittest.mock import ANY
        client = smtp.return_value.__enter__.return_value
        with patch.dict("os.environ", {
            "SMTP_HOST": "mail.digitaloxide.digital", "SMTP_TLS": "ssl", "SMTP_PORT": "465",
            "SMTP_FROM": "no_reply@digitaloxide.digital", "SMTP_TO": "",
            "SMTP_USER": "no_reply@digitaloxide.digital", "SMTP_PASSWORD": "example-test-secret",
        }):
            Mailer().send({"subject": "Price Watch", "body": "Verified quote", "recipient": "member@example.net"})
        smtp.assert_called_once_with("mail.digitaloxide.digital", 465, timeout=15, context=ANY)
        message = client.send_message.call_args.args[0]
        self.assertEqual(message["To"], "member@example.net")
        self.assertTrue(message["Date"])
        self.assertTrue(str(message["Message-ID"]).endswith("@digitaloxide.digital>"))
        self.assertEqual(client.send_message.call_args.kwargs["to_addrs"], ["member@example.net"])

    @patch("tracking.smtplib.SMTP")
    def test_smtp_tls_and_envelope(self, smtp):
        client = smtp.return_value.__enter__.return_value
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
