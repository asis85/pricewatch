"""Watch storage, check scheduling and SMTP delivery."""
import os
import re
import smtplib
import sqlite3
import ssl
import time
import threading
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from accounts import ACCOUNT_SCHEMA, OWNER_ID

INTERVAL = 4 * 60 * 60
REMINDER_INTERVAL = 7 * 24 * 60 * 60
REMINDER_SUBJECT = "Price Watch | Time to check your cruise price"
BLOCKED = "Automated pricing unavailable"
BLOCK_REASON = "NCL’s robots policy disallows automated access to the Vacation Builder. Review the booking in your browser."
AQUA_URL = "https://www.ncl.com/vacation-builder/planning/stateroom?itineraryCode=AQUA7PCVNPIFMHGECCZMPCV&packageId=25332018&guests=1&stateroomTypeCode=INSIDE&stateroomCode=AQUA.INSIDE-IT-SOLO+INSIDE.R2-2023&gateway=NONE&dates=Nov-2027"
AQUA_PROFILE = ("Norwegian Aqua · Nov 21–28, 2027 · 1 guest · Solo Inside · Early Advantage · "
                "Free at Sea open bar and 3-meal dining selected · No air")

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, profile TEXT NOT NULL,
 currency TEXT NOT NULL, target INTEGER, booked INTEGER, next_check INTEGER NOT NULL, next_reminder INTEGER
);
CREATE TABLE IF NOT EXISTS history (
 id INTEGER PRIMARY KEY, watch_id INTEGER NOT NULL REFERENCES watches(id),
 at INTEGER NOT NULL, kind TEXT NOT NULL, amount INTEGER
);
CREATE INDEX IF NOT EXISTS watch_history ON history(watch_id, id DESC);
CREATE TABLE IF NOT EXISTS outbox (
 id INTEGER PRIMARY KEY, watch_id INTEGER NOT NULL REFERENCES watches(id),
 subject TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL, sent_at INTEGER, recipient TEXT NOT NULL DEFAULT ''
);
"""


def share_url(value):
    value = value.strip()
    if len(value) > 4000 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("Enter a valid NCL share URL.")
    url = urlsplit(value)
    if (url.scheme != "https" or url.netloc.lower() != "www.ncl.com"
            or url.path != "/vacation-builder/planning/stateroom"):
        raise ValueError("Use an HTTPS NCL Vacation Builder stateroom link.")
    params = parse_qs(url.query, keep_blank_values=True, max_num_fields=100)
    for key in ("itineraryCode", "packageId", "guests", "stateroomTypeCode"):
        if len(params.get(key, [])) != 1 or not params[key][0]:
            raise ValueError(f"The share link needs exactly one {key} value.")
    if not re.fullmatch(r"[1-9][0-9]*", params["guests"][0]):
        raise ValueError("The link needs a valid guest count.")
    return value


def amount(value, required=False):
    value = value.strip()
    if not value and not required:
        return None
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Enter a positive amount with up to two decimal places.")
    whole, _, fraction = value.partition(".")
    cents = int(whole) * 100 + int(fraction.ljust(2, "0"))
    if not cents:
        raise ValueError("Enter a positive amount.")
    return cents


def money(cents, currency):
    return "—" if cents is None else f"{currency} {cents / 100:,.2f}"


class Store:
    def __init__(self, path, mail_enabled=False, seed=True, owner_mail_enabled=True):
        self.path = Path(path)
        self.mail_enabled = mail_enabled
        self.owner_mail_enabled = owner_mail_enabled
        self.reminder_delivery = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + ACCOUNT_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            watch_columns = {column["name"] for column in db.execute("PRAGMA table_info(watches)")}
            if "owner_id" not in watch_columns:
                db.execute("ALTER TABLE watches ADD COLUMN owner_id INTEGER NOT NULL DEFAULT 1")
            if "next_reminder" not in watch_columns:
                db.execute("ALTER TABLE watches ADD COLUMN next_reminder INTEGER")
            for column in ("booked_at", "archived_at"):
                if column not in watch_columns:
                    db.execute(f"ALTER TABLE watches ADD COLUMN {column} INTEGER")
            if "recipient" not in {column["name"] for column in db.execute("PRAGMA table_info(outbox)")}:
                db.execute("ALTER TABLE outbox ADD COLUMN recipient TEXT NOT NULL DEFAULT ''")
            for table in ("invitations", "members"):
                if "display_name" not in {column["name"] for column in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN display_name TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE INDEX IF NOT EXISTS watch_owner ON watches(owner_id, id)")
            if seed and not db.execute("SELECT 1 FROM watches LIMIT 1").fetchone():
                self.add(db, "Norwegian Aqua", AQUA_URL, AQUA_PROFILE, "USD", None, None, int(time.time()))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, db, title, url, profile, currency, target, booked, now, owner_id=OWNER_ID):
        if not title.strip() or len(title) > 100 or not profile.strip() or len(profile) > 300:
            raise ValueError("Enter a name and comparison details within the field limits.")
        if currency not in {"USD", "CAD", "EUR", "GBP", "AUD", "NZD"}:
            raise ValueError("Choose a supported currency.")
        result = db.execute(
            "INSERT INTO watches(title,url,profile,currency,target,booked,next_check,owner_id) VALUES(?,?,?,?,?,?,?,?)",
            (title.strip(), share_url(url), profile.strip(), currency, target, booked, now + INTERVAL, owner_id),
        )
        return result.lastrowid

    def account_email(self, account_id):
        with self.connect() as db:
            row = db.execute("SELECT email FROM members WHERE id=?", (account_id,)).fetchone()
        return row["email"] if row else ""

    def cancel_reminders(self, db, watch_id):
        db.execute("UPDATE outbox SET state='cancelled' WHERE watch_id=? AND subject=? AND state='pending'",
                   (watch_id, REMINDER_SUBJECT))

    def update_preferences(self, watch_id, owner_id, target, booked, reminder, now):
        with self.connect() as db:
            updated = db.execute(
                "UPDATE watches SET target=?,booked=?,next_reminder="
                "CASE WHEN ? IS NULL THEN next_reminder WHEN ? THEN COALESCE(next_reminder,?) ELSE NULL END "
                "WHERE id=? AND owner_id=?",
                (target, booked, reminder, reminder, now + REMINDER_INTERVAL, watch_id, owner_id),
            )
            if not updated.rowcount:
                raise ValueError("Watch not found.")
            if reminder is False:
                self.cancel_reminders(db, watch_id)

    def set_reminder(self, watch_id, owner_id, enabled, now):
        with self.connect() as db:
            next_due = now + REMINDER_INTERVAL if enabled else None
            updated = db.execute(
                "UPDATE watches SET next_reminder=CASE WHEN ? THEN COALESCE(next_reminder,?) ELSE NULL END "
                "WHERE id=? AND owner_id=? "
                "AND (?=0 OR (booked_at IS NULL AND archived_at IS NULL))",
                (enabled, next_due, watch_id, owner_id, enabled),
            )
            if not updated.rowcount:
                raise ValueError("Reminders are available only for active watches you own.")
            if not enabled:
                self.cancel_reminders(db, watch_id)

    def set_watch_status(self, watch_id, owner_id, action, now):
        column, timestamp = {
            "book": ("booked_at", now), "unbook": ("booked_at", None),
            "archive": ("archived_at", now), "restore": ("archived_at", None),
        }[action]
        with self.reminder_delivery, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            watch = db.execute("SELECT * FROM watches WHERE id=? AND owner_id=?", (watch_id, owner_id)).fetchone()
            if watch is None:
                raise ValueError("Watch not found.")
            if (watch[column] is None) == (timestamp is None):
                return
            db.execute(f"UPDATE watches SET {column}=? WHERE id=?", (timestamp, watch_id))
            if timestamp is not None:
                self.cancel_reminders(db, watch_id)
            elif ((column == "archived_at" and watch["booked_at"] is None) or
                  (column == "booked_at" and watch["archived_at"] is None)):
                db.execute("UPDATE watches SET next_reminder=? WHERE id=? AND next_reminder IS NOT NULL",
                           (now + REMINDER_INTERVAL, watch_id))
            if action == "restore":
                db.execute("UPDATE watches SET next_check=? WHERE id=?", (now + INTERVAL, watch_id))

    def scheduled(self, now, dashboard_url=""):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            due = db.execute("SELECT id FROM watches WHERE archived_at IS NULL AND next_check<=?", (now,)).fetchall()
            db.executemany("INSERT INTO history(watch_id,at,kind) VALUES(?,?,'scheduled')",
                           [(row["id"], now) for row in due])
            db.execute("UPDATE watches SET next_check=? WHERE archived_at IS NULL AND next_check<=?", (now + INTERVAL, now))
            if not self.mail_enabled or not dashboard_url:
                return
            reminders = db.execute(
                "SELECT watches.*,members.email FROM watches JOIN members ON members.id=watches.owner_id "
                "WHERE booked_at IS NULL AND archived_at IS NULL AND next_reminder<=? "
                "AND ((owner_id=? AND (members.email<>'' OR ?)) "
                "OR (members.active=1 AND members.email<>''))",
                (now, OWNER_ID, self.owner_mail_enabled),
            ).fetchall()
            for watch in reminders:
                recipient = watch["email"]
                body = (f"Time to check the latest quote for {watch['title']}.\n\n"
                        "Open Price Watch and select Check price to review the booking and save an updated total.\n\n"
                        f"{dashboard_url}/#watch-{watch['id']}\n")
                db.execute(
                    "INSERT INTO outbox(watch_id,subject,body,retry_at,recipient) VALUES(?,?,?,?,?)",
                    (watch["id"], REMINDER_SUBJECT, body, now, recipient),
                )
                db.execute("UPDATE watches SET next_reminder=? WHERE id=?", (now + REMINDER_INTERVAL, watch["id"]))

    def record(self, watch_id, kind, cents, now, owner_id=OWNER_ID):
        if kind not in {"total", "unavailable", "manual"} or (
            kind == "total" and (type(cents) is not int or cents <= 0)
        ) or (kind != "total" and cents is not None):
            raise ValueError("Invalid check result.")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            watch = db.execute("SELECT * FROM watches WHERE id=? AND owner_id=?", (watch_id, owner_id)).fetchone()
            if watch is None:
                raise ValueError("Watch not found.")
            if watch["archived_at"] is not None:
                raise ValueError("Restore this watch before recording a quote.")
            previous = db.execute(
                "SELECT amount FROM history WHERE watch_id=? AND kind='total' ORDER BY id DESC LIMIT 1",
                (watch_id,),
            ).fetchone()
            saved_id = db.execute("INSERT INTO history(watch_id,at,kind,amount) VALUES(?,?,?,?)",
                                  (watch_id, now, kind, cents)).lastrowid
            if kind != "total":
                return saved_id
            if watch["next_reminder"] is not None and watch["booked_at"] is None:
                db.execute("UPDATE watches SET next_reminder=? WHERE id=?", (now + REMINDER_INTERVAL, watch_id))
                self.cancel_reminders(db, watch_id)
            if not self.mail_enabled:
                return saved_id
            member = db.execute(
                "SELECT email FROM members WHERE id=? AND (id=? OR active=1)", (owner_id, OWNER_ID),
            ).fetchone()
            if not member or (not member["email"] and (owner_id != OWNER_ID or not self.owner_mail_enabled)):
                return saved_id
            recipient = member["email"]
            old = previous["amount"] if previous else None
            target = watch["target"]
            reasons = []
            if old is not None and cents != old:
                reasons.append("Price dropped" if cents < old else "Price increased")
            if target is not None and cents <= target and (old is None or old > target):
                reasons.append("Target reached")
            if reasons:
                currency = watch["currency"]
                body = (f"{watch['title']}\n{watch['profile']}\n"
                        f"Manually verified total: {money(cents, currency)}\n"
                        f"Previous: {money(old, currency)}\nTarget: {money(target, currency)}\n"
                        f"Booked: {money(watch['booked'], currency)}\n\n{watch['url']}\n")
                db.execute("INSERT INTO outbox(watch_id,subject,body,retry_at,recipient) VALUES(?,?,?,?,?)",
                           (watch_id, "Price Watch | " + " · ".join(reasons), body, now, recipient))
            return saved_id

    def deliver(self, send, now):
        # One scheduler process per deployment. A relay acknowledgement can precede a crash.
        with self.connect() as db:
            pending = db.execute(
                "SELECT * FROM outbox WHERE state='pending' AND retry_at<=? "
                "AND (recipient<>'' OR ?) ORDER BY id LIMIT 10", (now, self.owner_mail_enabled)
            ).fetchall()
        for row in pending:
            if row["subject"] == REMINDER_SUBJECT:
                with self.reminder_delivery:
                    with self.connect() as db:
                        eligible = db.execute(
                            "SELECT 1 FROM outbox JOIN watches ON watches.id=outbox.watch_id "
                            "WHERE outbox.id=? AND outbox.state='pending' "
                            "AND booked_at IS NULL AND archived_at IS NULL AND next_reminder IS NOT NULL",
                            (row["id"],),
                        ).fetchone()
                    if eligible:
                        self.deliver_message(send, now, row)
            else:
                self.deliver_message(send, now, row)

    def deliver_message(self, send, now, row):
        try:
            send(row)
        except (OSError, smtplib.SMTPException):
            attempts = row["attempts"] + 1
            with self.connect() as db:
                db.execute("UPDATE outbox SET attempts=?,retry_at=?,state=? WHERE id=? AND state='pending'",
                           (attempts, now + min(3600, 60 * 2 ** attempts),
                            "failed" if attempts >= 6 else "pending", row["id"]))
        else:
            with self.connect() as db:
                db.execute("UPDATE outbox SET state='sent',sent_at=? WHERE id=? AND state='pending'",
                           (now, row["id"]))


def mail_failure_message(error):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        code = error.smtp_code
        status = f" (SMTP {code})" if type(code) is int and 400 <= code < 600 else ""
        if type(code) is int and 400 <= code < 500:
            return f"The mail server temporarily refused authentication{status}. Retry later or check the provider’s mail logs."
        return f"The mail server rejected the mailbox login{status}. Check SMTP_USER and SMTP_PASSWORD in Dokploy."
    if isinstance(error, smtplib.SMTPSenderRefused):
        return "The mail server rejected the sender. Check SMTP_FROM in Dokploy."
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return "The mail server rejected the invitee address. Check the address and the mailbox’s relay permissions."
    if isinstance(error, smtplib.SMTPDataError):
        return "The mail server declined the message after accepting the address."
    if isinstance(error, ssl.SSLError):
        return "The mail server’s secure connection failed. Check SMTP_HOST, SMTP_PORT and SMTP_TLS in Dokploy."
    return "The mail server connection was interrupted or could not be opened from Dokploy."


class Mailer:
    def __init__(self):
        self.host = os.getenv("SMTP_HOST", "")
        self.sender = os.getenv("SMTP_FROM", "")
        self.recipient = os.getenv("SMTP_TO", "")
        self.user = os.getenv("SMTP_USER", "")
        self.password = os.getenv("SMTP_PASSWORD", "")
        self.mode = os.getenv("SMTP_TLS", "starttls")
        self.port = int(os.getenv("SMTP_PORT") or (465 if self.mode == "ssl" else 587))
        if self.host and (not self.sender or self.mode not in {"starttls", "ssl"}
                          or bool(self.user) != bool(self.password)
                          or any("\n" in x or "\r" in x for x in (self.sender, self.recipient))):
            raise ValueError("Check SMTP_FROM, SMTP_TO, SMTP_TLS and relay credentials.")

    def connect(self, context):
        if self.mode == "ssl":
            return smtplib.SMTP_SSL(self.host, self.port, timeout=15, context=context)
        return smtplib.SMTP(self.host, self.port, timeout=15)

    def authenticate(self, client, context):
        if self.mode == "starttls":
            client.starttls(context=context)
        if self.user:
            client.login(self.user, self.password)

    def test_login(self):
        context = ssl.create_default_context()
        with self.connect(context) as client:
            self.authenticate(client, context)
        return bool(self.user)

    def send(self, row):
        message = EmailMessage()
        message["Subject"] = row["subject"]
        message["From"] = self.sender
        sender_domain = parseaddr(self.sender)[1].rpartition("@")[2]
        message["Date"] = formatdate(usegmt=True)
        message["Message-ID"] = make_msgid(domain=sender_domain or None)
        recipient = (row["recipient"] if "recipient" in row.keys() else "") or self.recipient
        if not recipient:
            raise ValueError("An email recipient is required.")
        message["To"] = recipient
        message.set_content(row["body"])
        context = ssl.create_default_context()
        accepted = False
        try:
            with self.connect(context) as client:
                self.authenticate(client, context)
                client.send_message(message, from_addr=self.sender, to_addrs=[recipient])
                accepted = True
        except (OSError, smtplib.SMTPException):
            if not accepted:
                raise
        return str(message["Message-ID"])
