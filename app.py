"""MyVoyageBoard Price Watch dashboard and single-process scheduler."""
import hmac
import logging
import os
import re
import secrets
import smtplib
import threading
import time
from datetime import datetime, timezone
from html import escape as e
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from accounts import Accounts, COOKIE, MEMBER_PASSWORD_MIN, OWNER_ID, SESSION_TTL
from quote_ocr import MAX_PNG_BYTES, read_png
from tracking import BLOCKED, BLOCK_REASON, Mailer, Store, amount, mail_failure_message, money

QUOTE_SCRIPT = Path(__file__).with_name("quote.js").read_bytes()
CSS = Path(__file__).with_name("style.css").read_bytes()
LABELS = {"manual": BLOCKED, "scheduled": BLOCKED, "total": "Manual quote",
          "unavailable": "Unavailable · manually reported"}
CURRENCIES = ("USD", "CAD", "EUR", "GBP", "AUD", "NZD")


def time_label(timestamp):
    utc = datetime.fromtimestamp(timestamp, timezone.utc)
    readable = utc.strftime("%b %d, %Y · %H:%M UTC")
    return f'<time datetime="{utc.isoformat()}">{readable}</time>'


def decimal_value(cents):
    return "" if cents is None else f"{cents / 100:.2f}"


def price_change(cents, currency):
    if cents is None:
        return None
    if cents == 0:
        return "No change"
    direction = "Up" if cents > 0 else "Down"
    change = f"${abs(cents) / 100:,.2f}" if currency == "USD" else money(abs(cents), currency)
    return f"{direction} {change}"


def watch_description(profile, title, guests, month):
    if "·" not in profile:
        return profile
    repeated = {title.strip().casefold(), f"{guests} guest", f"{guests} guests", month.casefold()}
    return " · ".join(part for part in (item.strip() for item in profile.split("·"))
                      if part and part.casefold() not in repeated)


def history_chart(totals, currency):
    if len(totals) < 2:
        return ""
    totals = list(reversed(totals))
    low, high = min(totals), max(totals)
    levels = []
    for value in totals:
        height = 50 if high == low else round(16 + 67 * (value - low) / (high - low))
        levels.append(f'<li title="{money(value, currency)}" data-level="{height // 10}"></li>')
    return ('<ol class="chart" role="img" aria-label="Relative price history; exact totals in table">'
            + "".join(levels) + "</ol>")


class Dashboard:
    def __init__(self, store, user, password, origin, mailer=None):
        if not user or ":" in user or len(password) < 16:
            raise ValueError("Set ADMIN_USER and an ADMIN_PASSWORD of at least 16 characters.")
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?|http://(?:localhost|127\.0\.0\.1):[0-9]+", origin):
            raise ValueError("Set PUBLIC_ORIGIN to the HTTPS site origin or a loopback HTTP origin with port.")
        self.store = store
        self.mailer = mailer
        self.accounts = Accounts(store, user, password)
        self.origin = origin
        self.csrf_key = secrets.token_bytes(32)

    def csrf_for(self, identity):
        return hmac.new(self.csrf_key, identity.token.encode(), "sha256").hexdigest()

    def session_cookie(self, token="", max_age=SESSION_TTL):
        secure = "; Secure" if self.origin.startswith("https://") else ""
        return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}"

    def __call__(self, env, start):
        def response(status, body, content_type="text/html; charset=utf-8", extra=()):
            body = body.encode() if isinstance(body, str) else body
            start(status, [
                ("Content-Type", content_type), ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"), ("Referrer-Policy", "same-origin"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' blob:; "
                 "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
                *extra,
            ])
            return [body]

        path = env["PATH_INFO"]
        method = env["REQUEST_METHOD"]
        if path == "/healthz" and method == "GET":
            with self.store.connect() as db:
                db.execute("SELECT id FROM watches LIMIT 1").fetchone()
            return response("200 OK", "ok\n", "text/plain")
        if method == "GET" and path == "/style.css":
            return response("200 OK", CSS, "text/css; charset=utf-8")
        if method == "GET" and path == "/quote.js":
            return response("200 OK", QUOTE_SCRIPT, "text/javascript; charset=utf-8")
        now = int(time.time())
        identity = self.accounts.identity(env.get("HTTP_COOKIE", ""), now)
        if path in {"/login", "/join", "/account", "/email-code", "/confirm-email", "/admin", "/test-smtp", "/invite", "/revoke-invite", "/disable-member", "/logout"}:
            return self.account_request(env, response, identity, now)
        if identity is None:
            return response("401 Unauthorized", self.login_page())
        if method == "POST" and path == "/quote-image":
            status, body = self.quote_image(env, identity)
            return response(status, body, "text/plain; charset=utf-8")
        if method == "GET" and path == "/":
            query = env.get("QUERY_STRING", "")
            selected = re.fullmatch(r"quote=([1-9][0-9]{0,18})", query)
            saved = re.fullmatch(r"saved=([1-9][0-9]{0,17})", query)
            return response("200 OK", self.render(
                identity, quote_watch=int(selected[1]) if selected else None, show_add=query == "add=1",
                saved_id=int(saved[1]) if saved else None, show_archived=query == "archived=1",
            ))
        if method != "POST" or path not in {"/add", "/check", "/record", "/prices", "/reminder", "/watch-status"}:
            return response("404 Not Found", "Page not found.", "text/plain")
        if env.get("HTTP_ORIGIN") != self.origin:
            return response("403 Forbidden", "Origin does not match PUBLIC_ORIGIN.", "text/plain")
        try:
            fields = self.form_fields(env)
            if not hmac.compare_digest(fields.get("csrf", "").encode(), self.csrf_for(identity).encode()):
                return response("403 Forbidden", "Reload the dashboard and try again.", "text/plain")
            location = self.submit(path, fields, identity)
        except (ValueError, KeyError) as error:
            return response("400 Bad Request", self.render(identity, error=str(error) if isinstance(error, ValueError)
                                                           else "A required field is missing.", fields=fields if "fields" in locals() else None))
        return response("303 See Other", "", extra=[("Location", location)])

    def form_fields(self, env):
        length = int(env.get("CONTENT_LENGTH") or "0")
        if not 0 < length <= 16384 or env.get("CONTENT_TYPE", "").split(";")[0] != "application/x-www-form-urlencoded":
            raise ValueError("Invalid form.")
        form = parse_qs(env["wsgi.input"].read(length).decode(), keep_blank_values=True, max_num_fields=20)
        return {key: values[0] for key, values in form.items()}

    def account_page(self, title, body, error=""):
        alert = f'<p role="alert" class="error">{e(error)}</p>' if error else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(title)} · Price Watch</title>
<link rel="stylesheet" href="/style.css"><script defer src="/quote.js"></script></head><body>
<header class="brand"><div class="shell"><a href="/">MyVoyageBoard</a></div></header>
<main class="shell account-page"><section class="card"><h1>{e(title)}</h1>{alert}{body}</section></main>
</body></html>"""

    def login_page(self, error=""):
        return self.account_page("Sign in to Price Watch", """<form method="post" action="/login" class="account-form">
<label>Username<input name="username" autocomplete="username" required maxlength="128"></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required maxlength="256"></label>
<div><button class="primary">Sign in</button></div></form>""", error)

    def join_page(self, token, error=""):
        return self.account_page("Join Price Watch", f"""<form method="post" action="/join" class="account-form">
<input type="hidden" name="invite" value="{e(token, quote=True)}">
<label>Username<input name="username" autocomplete="username" required minlength="3" maxlength="32"></label>
<label>Password<input name="password" type="password" autocomplete="new-password" required minlength="{MEMBER_PASSWORD_MIN}" maxlength="256"></label>
<p>Choose a password with at least {MEMBER_PASSWORD_MIN} characters.</p>
<div><button class="primary">Create account</button></div></form>""", error)

    def alert_address(self, identity):
        return bool(self.store.account_email(identity.id) or
                    (identity.id == OWNER_ID and self.store.owner_mail_enabled))

    def reminder_setup_message(self, identity):
        if not self.store.mail_enabled:
            return "Email is not configured yet."
        if not self.alert_address(identity):
            return "Add and verify your email in Account to enable reminders."
        return ""

    def manage_account(self, identity, now, status="", error=""):
        admin_link = '<a href="/admin">Admin</a>' if identity.id == OWNER_ID else ""
        content = f'<p>Signed in as <strong>{e(identity.username)}</strong>.</p>'
        if status:
            content += f'<p role="status">{e(status)}</p>'
        if self.mailer:
            email = self.store.account_email(identity.id)
            current = f'Reminders and price alerts go to <strong>{e(email)}</strong>.' if email else (
                "Your account uses the admin email from Dokploy." if identity.id == OWNER_ID and self.store.owner_mail_enabled
                else "Add an email address to receive reminders and price alerts."
            )
            pending = self.accounts.pending_email(identity.id, now)
            content += f"""<h2 id="reminder-email">Reminder email</h2><p>{current}</p>
<form method="post" action="/email-code" class="account-form">{self.hidden(identity)}
<label>{"New email address" if email else "Email address"}<input type="email" name="email" autocomplete="email" required maxlength="254"></label>
<div><button>Send verification code</button></div></form>"""
            if pending:
                content += f"""<form method="post" action="/confirm-email" class="account-form">
{self.hidden(identity)}<p>Enter the code sent to <strong>{e(pending)}</strong>. It expires after 15 minutes.</p>
<label>Verification code<input name="code" autocomplete="one-time-code" autocapitalize="characters"
 required maxlength="8"></label><div><button class="primary">Verify email</button></div></form>"""
        content += (f'<form method="post" action="/logout" class="account-row">{self.hidden(identity)}'
                    f'<a href="/">Back to watches</a>{admin_link}<button>Sign out</button></form>')
        return self.account_page("Account", content, error)

    def change_email(self, path, fields, identity, now):
        if not self.mailer:
            return self.manage_account(identity, now, error="Email is not configured yet.")
        if path == "/confirm-email":
            if self.accounts.confirm_email(identity.id, fields.get("code", ""), now):
                return self.manage_account(identity, now, status="Email verified. You can now enable reminders on any watch.")
            return self.manage_account(identity, now, error="That code was incorrect or expired. Check it or request another code.")
        email = fields.get("email", "").strip()
        try:
            code = self.accounts.request_email_code(identity.id, email, now)
        except ValueError as failure:
            return self.manage_account(identity, now, error=str(failure))
        try:
            self.mailer.send({
                "recipient": email,
                "subject": "Verify your Price Watch email",
                "body": f"Your Price Watch verification code is {code}.\n\n"
                        "Enter it in your Price Watch account within 15 minutes.\n",
            })
        except (OSError, smtplib.SMTPException) as failure:
            return self.manage_account(identity, now, error=mail_failure_message(failure))
        return self.manage_account(identity, now, status="Verification email accepted by the mail server.")

    def manage_admin(self, identity, now, invite="", error="", sent_to="", name="", email="", status_message="", message_id=""):
        with self.store.connect() as db:
            invites = db.execute(
                "SELECT id,expires,email,display_name FROM invitations WHERE expires>? "
                "AND redeemed IS NULL AND revoked IS NULL ORDER BY id DESC", (now,),
            ).fetchall()
            members = db.execute(
                "SELECT id,username,email,display_name FROM members WHERE id<>? AND active=1 ORDER BY id",
                (OWNER_ID,),
            ).fetchall()
        content = '<p><a href="/">Back to watches</a> · <a href="/account">Account</a></p>'
        if status_message:
            content += f'<p role="status">{e(status_message)}</p>'
        if invite:
            link = f"{self.origin}/join?invite={invite}"
            if sent_to:
                content += (f'<p role="status">Mail server accepted the invitation for <strong>{e(sent_to)}</strong>. '
                            'Check your mail provider for delivery status.</p>')
                if message_id:
                    content += f'<p>Message ID <code>{e(message_id)}</code></p>'
            content += (f'<label class="invite-link">Invitation link<input readonly value="{e(link, quote=True)}"></label>'
                        '<p>This link expires in three days and works once.</p>')
        instructions = ("Price Watch emails a one-time account setup link to this address."
                        if self.mailer else
                        "Email is unavailable. You can create an invitation and share the setup link yourself.")
        button = "Send invitation" if self.mailer else "Create invitation"
        content += f"""<h2>Invite a user</h2>
<form method="post" action="/invite" class="account-form">{self.hidden(identity)}
<label>Name<input name="name" autocomplete="off" required maxlength="80" value="{e(name, quote=True)}"></label>
<label>Email<input type="email" name="email" autocomplete="off" required maxlength="254" value="{e(email, quote=True)}"></label>
<p>{instructions}</p>
<div><button class="primary">{button}</button></div></form>"""
        if self.mailer:
            connection = f"{self.mailer.host}:{self.mailer.port} · {self.mailer.mode.upper()}"
            content += (f'<h2>Email connection</h2><p>{e(connection)}</p>'
                        f'<form method="post" action="/test-smtp">{self.hidden(identity)}'
                        '<button>Test SMTP login</button></form>')
        if invites:
            content += "<h2>Pending invitations</h2>"
            for row in invites:
                label = " · ".join(filter(None, (row["display_name"], row["email"]))) or "Invitation"
                content += (f'<form method="post" action="/revoke-invite" class="account-row">{self.hidden(identity)}'
                            f'<input type="hidden" name="id" value="{row["id"]}"><span>'
                            f'{e(label)} · Expires {time_label(row["expires"])}</span><button>Revoke</button></form>')
        if members:
            content += "<h2>Invited accounts</h2>"
            for row in members:
                label = " · ".join(filter(None, (row["display_name"], row["username"], row["email"])))
                content += (f'<form method="post" action="/disable-member" class="account-row">{self.hidden(identity)}'
                            f'<input type="hidden" name="id" value="{row["id"]}"><span>{e(label)}</span>'
                            '<button>Disable access</button></form>')
        return self.account_page("Admin", content, error)

    def account_request(self, env, response, identity, now):
        path, method = env["PATH_INFO"], env["REQUEST_METHOD"]
        go_home = [("Location", "/")]
        go_admin = [("Location", "/admin")]
        if method == "GET":
            if path == "/login":
                return response("303 See Other", "", extra=go_home) if identity else response("200 OK", self.login_page())
            if path == "/join":
                match = re.fullmatch(r"invite=([A-Za-z0-9_-]{43})", env.get("QUERY_STRING", ""))
                if not match or not self.accounts.valid_invite(match[1], now):
                    return response("404 Not Found", self.account_page("Invitation unavailable", '<a href="/login">Sign in</a>'))
                return response("200 OK", self.join_page(match[1]))
            if path in {"/account", "/admin"}:
                if identity is None:
                    return response("303 See Other", "", extra=[("Location", "/login")])
                if path == "/account":
                    return response("200 OK", self.manage_account(identity, now))
                if identity.id != OWNER_ID:
                    return response("403 Forbidden", "Owner access is required.", "text/plain")
                return response("200 OK", self.manage_admin(identity, now))
        if method != "POST" or path in {"/account", "/admin"}:
            return response("404 Not Found", "Page not found.", "text/plain")
        if env.get("HTTP_ORIGIN") != self.origin:
            return response("403 Forbidden", "Origin does not match PUBLIC_ORIGIN.", "text/plain")
        try:
            fields = self.form_fields(env)
        except ValueError:
            return response("400 Bad Request", "Invalid form.", "text/plain")
        if path in {"/login", "/join"}:
            username, password = fields.get("username", "").strip(), fields.get("password", "")
            if path == "/join":
                try:
                    account_id = self.accounts.redeem(fields.get("invite", ""), username, password, now)
                except ValueError as error:
                    return response("400 Bad Request", self.join_page(fields.get("invite", ""), str(error)))
            else:
                account_id = self.accounts.authenticate(username, password, now)
                if account_id is None:
                    return response("401 Unauthorized", self.login_page("Sign-in failed. Check your credentials or try again in a few minutes."))
            if identity:
                self.accounts.logout(identity.token)
            token = self.accounts.create_session(account_id, now)
            return response("303 See Other", "", extra=go_home + [("Set-Cookie", self.session_cookie(token))])
        if identity is None or not hmac.compare_digest(fields.get("csrf", "").encode(), self.csrf_for(identity).encode()):
            return response("403 Forbidden", "Reload Price Watch and try again.", "text/plain")
        if path == "/logout":
            self.accounts.logout(identity.token)
            return response("303 See Other", "", extra=[("Location", "/login"), ("Set-Cookie", self.session_cookie(max_age=0))])
        if path in {"/email-code", "/confirm-email"}:
            return response("200 OK", self.change_email(path, fields, identity, now))
        if identity.id != OWNER_ID:
            return response("403 Forbidden", "Owner access is required.", "text/plain")
        if path == "/test-smtp":
            if not self.mailer:
                return response("400 Bad Request", self.manage_admin(identity, now, error="SMTP is not configured."))
            try:
                signed_in = self.mailer.test_login()
            except (OSError, smtplib.SMTPException) as failure:
                return response("200 OK", self.manage_admin(identity, now, error=mail_failure_message(failure)))
            message = "SMTP login succeeded." if signed_in else "SMTP TLS connection succeeded. No mailbox login is configured."
            return response("200 OK", self.manage_admin(identity, now, status_message=message + " No email was sent."))
        name = fields.get("name", "").strip()
        recipient = fields.get("email", "").strip()
        try:
            if path == "/invite":
                if not name or not recipient:
                    raise ValueError("Enter the invitee’s name and email address.")
                token = self.accounts.invite(now, recipient, name)
                sent_to = ""
                message_id = ""
                error = ""
                if self.mailer and recipient:
                    try:
                        message_id = self.mailer.send({
                            "recipient": recipient,
                            "subject": "Your invitation to MyVoyageBoard Price Watch",
                            "body": (
                                f"Hi {name},\n\nYou have been invited to MyVoyageBoard Price Watch.\n\n"
                                f"Create your private account: {self.origin}/join?invite={token}\n\n"
                                "This link expires in three days and works once. "
                                "Price alerts for your watches will go to this address.\n"
                            ),
                        })
                        sent_to = recipient
                    except (OSError, smtplib.SMTPException) as failure:
                        error = f"{mail_failure_message(failure)} You can copy the invitation link below."
                return response("200 OK", self.manage_admin(identity, now, invite=token, error=error, sent_to=sent_to, message_id=message_id))
            if not re.fullmatch(r"[1-9][0-9]{0,17}", fields.get("id", "")):
                raise ValueError("Choose a valid account or invitation.")
            item_id = int(fields["id"])
            if path == "/revoke-invite":
                self.accounts.revoke_invite(item_id, now)
            else:
                self.accounts.disable_member(item_id)
        except ValueError as error:
            return response("400 Bad Request", self.manage_admin(identity, now, error=str(error), name=name[:80], email=recipient[:254]))
        return response("303 See Other", "", extra=go_admin)

    def quote_image(self, env, identity):
        token = env.get("HTTP_X_PRICEWATCH_CSRF", "").encode()
        if env.get("HTTP_ORIGIN") != self.origin or not hmac.compare_digest(token, self.csrf_for(identity).encode()):
            return "403 Forbidden", "Reload Price Watch before submitting a screenshot."
        if env.get("CONTENT_TYPE") != "image/png":
            return "415 Unsupported Media Type", "Use a PNG screenshot."
        try:
            length = int(env.get("CONTENT_LENGTH") or "0")
            watch_id = env.get("HTTP_X_PRICEWATCH_WATCH", "")
            if not 0 < length <= MAX_PNG_BYTES or not re.fullmatch(r"[1-9][0-9]{0,17}", watch_id):
                raise ValueError("Choose a watch and a PNG screenshot up to 5 MB.")
            with self.store.connect() as db:
                watch = db.execute("SELECT currency FROM watches WHERE id=? AND owner_id=? AND archived_at IS NULL", (int(watch_id), identity.id)).fetchone()
            if watch is None:
                return "404 Not Found", "Watch not found."
            return "200 OK", read_png(env["wsgi.input"].read(length), watch["currency"])
        except ValueError as error:
            return "400 Bad Request", str(error)
        except RuntimeError as error:
            return "503 Service Unavailable", str(error)

    def submit(self, path, fields, identity):
        account_id = identity.id
        now = int(time.time())
        if path == "/add":
            with self.store.connect() as db:
                watch_id = self.store.add(db, fields["title"], fields["url"], fields["profile"], fields["currency"],
                                          amount(fields.get("target", "")), amount(fields.get("booked", "")), now, account_id)
                return f"/#watch-{watch_id}"
        if not re.fullmatch(r"[1-9][0-9]{0,17}", fields["watch"]):
            raise ValueError("Watch not found.")
        watch_id = int(fields["watch"])
        if path == "/watch-status":
            action = fields.get("action")
            if action not in {"book", "unbook", "archive", "restore"}:
                raise ValueError("Choose a valid watch action.")
            self.store.set_watch_status(watch_id, account_id, action, now)
            return f"/{'?archived=1' if action == 'archive' else ''}#watch-{watch_id}"
        if path == "/prices":
            reminder = fields.get("reminder") == "weekly" if "reminder" in fields else None
            if reminder and (not self.store.mail_enabled or not self.alert_address(identity)):
                raise ValueError("Configure an email address before enabling reminders.")
            self.store.update_preferences(
                watch_id, account_id, amount(fields["target"]), amount(fields["booked"]), reminder, now,
            )
        elif path == "/reminder":
            selection = fields.get("reminder")
            if selection not in {"weekly", "off"}:
                raise ValueError("Choose Weekly or Off.")
            if selection == "weekly":
                setup = self.reminder_setup_message(identity)
                if setup:
                    raise ValueError(setup)
            self.store.set_reminder(watch_id, account_id, selection == "weekly", now)
        elif path == "/check":
            self.store.record(watch_id, "manual", None, now, account_id)
        else:
            kind = fields["result"]
            if kind not in {"total", "unavailable"} or fields.get("confirmed") != "yes":
                raise ValueError("Choose a valid result and click Save result.")
            if kind == "unavailable" and fields["total"].strip():
                raise ValueError("Clear the total before reporting an unavailable booking.")
            total = amount(fields["total"], required=True) if kind == "total" else None
            saved = self.store.record(watch_id, kind, total, now, account_id)
            return f"/?saved={saved}#watch-{watch_id}"
        return f"/#watch-{watch_id}"

    def hidden(self, identity, watch=None):
        fields = f'<input type="hidden" name="csrf" value="{self.csrf_for(identity)}">'
        if watch is not None:
            fields += f'<input type="hidden" name="watch" value="{watch}">'
        return fields

    def render(self, identity, error=None, fields=None, quote_watch=None, show_add=False,
               saved_id=None, show_archived=False):
        fields = fields or {}
        with self.store.connect() as db:
            watches = db.execute("SELECT * FROM watches WHERE owner_id=? ORDER BY id", (identity.id,)).fetchall()
            active = [watch for watch in watches if watch["archived_at"] is None]
            archived = [watch for watch in watches if watch["archived_at"] is not None]
            saved = None if saved_id is None else db.execute(
                "SELECT history.*,"
                "(SELECT amount FROM history AS prior WHERE prior.watch_id=history.watch_id "
                "AND prior.kind='total' AND prior.id<history.id ORDER BY prior.id DESC LIMIT 1) AS previous "
                "FROM history JOIN watches ON watches.id=history.watch_id "
                "WHERE history.id=? AND watches.owner_id=? AND history.kind IN ('total','unavailable')",
                (saved_id, identity.id),
            ).fetchone()
            cards = "".join(self.card(db, identity, watch, fields if fields.get("watch") == str(watch["id"]) else {},
                                      show_quote=watch["id"] == quote_watch, saved=saved)
                            for watch in active)
            archive_cards = "".join(self.card(db, identity, watch, {}, saved=saved) for watch in archived)
        archive = ""
        if archived:
            archive_open = show_archived or (saved is not None and any(watch["id"] == saved["watch_id"] for watch in archived))
            archive = (f'<details class="watch-archive"{" open" if archive_open else ""}>'
                       f'<summary>Archived watches ({len(archived)})</summary>{archive_cards}</details>')
        choices = "".join(f'<option{" selected" if currency == fields.get("currency") else ""}>{currency}</option>'
                          for currency in CURRENCIES)
        alert = f'<p role="alert" class="error">{e(error)}</p>' if error else ""
        add_open = show_add or not watches or "title" in fields
        admin_link = '<a href="/admin">Admin</a>' if identity.id == OWNER_ID else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Price Watch · MyVoyageBoard</title>
<link rel="stylesheet" href="/style.css"><script defer src="/quote.js"></script></head><body>
<header class="brand"><div class="shell"><a href="/" aria-label="MyVoyageBoard Price Watch home">
<span class="brand-mark" aria-hidden="true">≈</span> MyVoyageBoard</a><nav class="brand-nav" aria-label="Account navigation">{admin_link}<a href="/account">Account</a></nav></div></header>
<main class="shell">
<section class="hero"><div><h1>Price Watch</h1><p>{len(active)} {"watch" if len(active) == 1 else "watches"} · NCL quotes</p></div>
<a class="button primary" href="/?add=1#add-watch">Add a watch</a></section>
{alert}<details class="notice pricing-notice"><summary>{BLOCKED}</summary><p>{BLOCK_REASON}
 <a href="https://www.ncl.com/robots.txt" target="_blank" rel="noopener noreferrer">NCL robots policy ↗</a></p></details>
{cards or '<p>No current watches. Add a watch to track an NCL quote.</p>'}
{archive}
<details class="card add" id="add-watch"{" open" if add_open else ""}><summary>Add a watch</summary>
<form method="post" action="/add" class="fields">{self.hidden(identity)}
<label>Watch name<input name="title" required maxlength="100" value="{e(fields.get('title',''), quote=True)}" placeholder="Ship or itinerary"></label>
<label>Currency<select name="currency">{choices}</select></label>
<label class="wide">NCL share URL<input type="url" name="url" required maxlength="4000" value="{e(fields.get('url',''), quote=True)}"></label>
<label class="wide">Comparison details<textarea name="profile" required maxlength="300"
placeholder="Sailing date, guests, exact cabin category, rate, packages and airfare">{e(fields.get('profile',''))}</textarea></label>
<div class="wide"><button class="primary">Create watch</button></div></form></details>
</main></body></html>"""

    def card(self, db, identity, watch, fields, show_quote=False, saved=None):
        key, currency = watch["id"], watch["currency"]
        is_archived = watch["archived_at"] is not None
        is_booked = watch["booked_at"] is not None
        source = dict((key, values[0]) for key, values in parse_qs(urlsplit(watch["url"]).query).items())
        observations = db.execute(
            "SELECT * FROM history WHERE watch_id=? AND kind IN ('total','unavailable') ORDER BY id DESC LIMIT 30",
            (key,),
        ).fetchall()
        checks = db.execute(
            "SELECT * FROM history WHERE watch_id=? AND kind IN ('manual','scheduled') ORDER BY id DESC LIMIT 30",
            (key,),
        ).fetchall()
        quotes = db.execute(
            "SELECT * FROM history WHERE watch_id=? AND kind='total' ORDER BY id DESC LIMIT 20", (key,)
        ).fetchall()
        lowest = db.execute("SELECT MIN(amount) FROM history WHERE watch_id=?", (key,)).fetchone()[0]
        latest_observation = observations[0] if observations else None
        mail = db.execute("SELECT state FROM outbox WHERE watch_id=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        current = quotes[0]["amount"] if quotes else None
        delta = current - quotes[1]["amount"] if len(quotes) > 1 else None
        booked = watch["booked"]
        savings = booked - current if booked is not None and current is not None else None
        quote_status = "Awaiting first manual quote"
        if latest_observation:
            quote_status = f"{LABELS[latest_observation['kind']]} · {time_label(latest_observation['at'])}"
        if latest_observation and latest_observation["kind"] == "unavailable":
            savings = None
        comparisons = "".join(
            f"<div><dt>{label}</dt><dd>{value}</dd></div>"
            for label, value in (
                ("Lowest recorded", money(lowest, currency) if len(quotes) > 1 else None),
                ("Change since last quote", price_change(delta, currency)),
                ("Booked minus quote", money(savings, currency) if savings is not None else None),
            )
            if value is not None
        )
        description = watch_description(watch["profile"], watch["title"], source["guests"], source.get("dates", ""))
        table = "".join(
            f"<tr><td>{time_label(row['at'])}</td><td>{LABELS[row['kind']]}</td>"
            f"<td>{money(row['amount'], currency)}</td></tr>" for row in observations
        ) or '<tr><td colspan="3">No quotes recorded yet.</td></tr>'
        check_rows = "".join(
            f"<li>{time_label(row['at'])} · {LABELS[row['kind']]}"
            f"{' · four-hour' if row['kind'] == 'scheduled' else ''}</li>" for row in checks
        ) or "<li>No check activity yet.</li>"
        booked_field = e(fields.get("booked", decimal_value(booked)), quote=True)
        target_field = e(fields.get("target", decimal_value(watch["target"])), quote=True)
        settings = ""
        setup = self.reminder_setup_message(identity)
        reminder_active = watch["next_reminder"] is not None
        reminder_open = " open" if "reminder" in fields else ""
        reminder_details = f'<details{reminder_open}><summary>Email reminder</summary>'
        if is_booked:
            reminder_details += "<p>Reminder emails are paused while this watch is marked as booked.</p>"
            if reminder_active:
                reminder_details += (f'<form method="post" action="/reminder">{self.hidden(identity, key)}'
                                     '<button name="reminder" value="off">Turn off reminder</button></form>')
        elif setup:
            reminder_details += f'<p>{e(setup)}</p>'
            if self.store.mail_enabled:
                reminder_details += '<p><a href="/account#reminder-email">Set up your email</a></p>'
            if reminder_active:
                reminder_details += (f'<form method="post" action="/reminder">{self.hidden(identity, key)}'
                                     '<button name="reminder" value="off">Turn off reminder</button></form>')
        else:
            next_reminder = (f'<p>Next reminder · {time_label(watch["next_reminder"])}</p>'
                             if reminder_active else "")
            reminder_details += f"""<p>Get an email after a week without a saved quote.</p>{next_reminder}
<form method="post" action="/reminder" class="fields">{self.hidden(identity, key)}
<label>Frequency<select name="reminder">
<option value="off"{" selected" if not reminder_active else ""}>Off</option>
<option value="weekly"{" selected" if reminder_active else ""}>Weekly</option>
</select></label><div class="wide"><button>Save reminder</button></div></form>"""
        reminder_details += "</details>"
        if not setup:
            settings = f"""<details{" open" if "booked" in fields else ""}><summary>Optional watch settings</summary>
<p>Alerts use manually verified totals in {currency}. Latest email status · {e(mail['state'] if mail else 'No alerts queued')}</p>
<form method="post" action="/prices" class="fields">{self.hidden(identity, key)}
<label>Target total<input name="target" inputmode="decimal" value="{target_field}"></label>
<label>Booked total<input name="booked" inputmode="decimal" value="{booked_field}"></label>
<div class="wide"><button>Save settings</button></div></form></details>
"""
        confirmation = ""
        if saved is not None and saved["watch_id"] == key:
            if saved["kind"] == "total":
                previous = saved["previous"]
                change = (price_change(saved["amount"] - previous, currency)
                          if previous is not None else "First quote")
                confirmation = (f'<p class="quote-saved" role="status"><strong>Quote saved</strong> · '
                                f'{money(saved["amount"], currency)} · {change}</p>')
            else:
                confirmation = '<p class="quote-saved" role="status"><strong>Availability saved</strong></p>'
        badges = ('<span class="watch-badge">Booked</span>' if is_booked else '') + (
            '<span class="watch-badge">Archived</span>' if is_archived else '')
        check_link = "" if is_archived else (
            f'<a class="button primary" href="/?quote={key}#quote-{key}" data-show-price-check>Check price</a>')
        status_actions = f'<form class="watch-actions" method="post" action="/watch-status">{self.hidden(identity, key)}'
        if is_archived:
            status_actions += '<button name="action" value="restore">Restore watch</button>'
        else:
            status_actions += ('<button name="action" value="unbook">Unmark as booked</button>' if is_booked else
                               '<button name="action" value="book">Mark as booked</button>')
            status_actions += '<button name="action" value="archive">Archive watch</button>'
        status_actions += "</form>"
        top = f"""<article class="card" id="watch-{key}"><header class="card-top">
<p class="metadata">NCL · {e(source['guests'])} {"guest" if source['guests'] == "1" else "guests"}
 · {e(source['stateroomTypeCode'])} {(' · ' + e(source['dates'])) if 'dates' in source else ''}</p>
<div class="watch-title"><h3>{e(watch['title'])}</h3>{badges}</div>{f"<p>{e(description)}</p>" if description else ""}</header>
{confirmation}<div class="quote-overview">
<div><p class="metadata">Last verified total</p><p class="verified-total">{money(current,currency)}</p>
<p class="metadata">{quote_status}</p></div>
{check_link}
</div>
{f'<dl class="metrics">{comparisons}</dl>' if comparisons else ''}
"""
        history_panel = f"""<details><summary>Quote history</summary>
{history_chart([row['amount'] for row in quotes], currency)}
<div class="table-wrap"><table><thead><tr><th>Time</th><th>Result</th><th>Total</th></tr></thead>
<tbody>{table}</tbody></table></div></details>
"""
        if is_archived:
            return top + history_panel + status_actions + "</article>"
        return top + f"""<details id="quote-{key}"{" open" if show_quote or "result" in fields else ""}>
<summary>Manual entry</summary>
<form method="post" action="/record" class="fields" data-quote-form>{self.hidden(identity, key)}
<p class="wide quote-status" data-screenshot-status role="status"></p>
<dialog class="capture-dialog" data-capture-dialog aria-labelledby="capture-title-{key}">
<div class="capture-heading"><h2 id="capture-title-{key}">Capture the NCL total</h2>
<button type="button" data-close-capture aria-label="Close screenshot instructions">Close</button></div>
<ol data-window-steps>
<li>Click <strong>Start price check</strong>. In the NCL window, click <strong>Continue</strong> and open <strong>View Guest Breakdown</strong> or the checkout <strong>Price Summary</strong>.</li>
<li>Make sure the exact <strong>Total</strong> is visible in the NCL window. Return to Price Watch and click <strong>Take screenshot</strong>.</li>
<li>In Safari, click <strong>Allow to Share Window</strong> when prompted.</li>
<li>Find the NCL booking window and click <strong>Share This Window</strong>. In other browsers, select the NCL window or tab and confirm sharing.</li>
<li>Review the image, click <strong>Read total</strong>, then confirm the suggested quote before saving.</li>
</ol>
<ol data-photo-steps hidden>
<li>Tap <strong>Start price check</strong>. On NCL, open <strong>View Guest Breakdown</strong> or the checkout <strong>Price Summary</strong>.</li>
<li>Take a screenshot with the exact <strong>Total</strong> visible and save it to Photos.</li>
<li>Switch back to Price Watch, tap <strong>Choose screenshot</strong>, then review the image and tap <strong>Read total</strong>.</li>
</ol>
<div class="capture-actions">
<a class="button capture-button" href="{e(watch['url'], quote=True)}" target="_blank" rel="noopener noreferrer" data-start-price-check>Start price check ↗</a>
<button type="button" class="primary capture-button" data-capture-quote>Take screenshot</button>
<button type="button" class="primary capture-button" data-choose-quote hidden>Choose screenshot</button>
<input type="file" accept="image/*" data-quote-photo hidden aria-label="Choose an NCL screenshot">
</div>
<p data-capture-status role="status"></p>
<figure data-snapshot-preview hidden>
<img alt="Snapshot selected for price reading">
<figcaption>Review the image before sending it to your Price Watch server.</figcaption>
<button type="button" data-read-snapshot>Read total</button>
<button type="button" data-discard-snapshot>Discard snapshot</button>
</figure></dialog>
<label>Result<select name="result"><option value="total">Comparable total</option>
<option value="unavailable"{" selected" if fields.get("result") == "unavailable" else ""}>Matching cabin or rate unavailable</option></select></label>
<div class="wide quote-review" data-quote-review data-quote-currency="{currency}" hidden>
<span>Suggested total</span><strong data-suggested-total></strong>
<p>Verify the amount and currency against NCL before saving.</p></div>
<label>Total in {currency}<input name="total" inputmode="decimal" value="{e(fields.get('total',''), quote=True)}" placeholder="0.00"></label>
<div class="wide"><button class="primary" name="confirmed" value="yes">Save result</button></div>
</form></details>
{reminder_details}
{settings}
{history_panel}
<details class="check-activity"><summary>Check activity</summary>
<p>Next status check · {time_label(watch['next_check'])}</p><ul>{check_rows}</ul>
</details>{status_actions}</article>"""


def make_dashboard():
    mail = Mailer()
    store = Store(os.getenv("DB_PATH", "data/price-watch.sqlite3"), bool(mail.host),
                  os.getenv("SEED_AQUA", "1") == "1", owner_mail_enabled=bool(mail.recipient))
    dashboard = Dashboard(store, os.getenv("ADMIN_USER", "asis85"), os.environ["ADMIN_PASSWORD"],
                          os.getenv("PUBLIC_ORIGIN", "http://127.0.0.1:8080"), mailer=mail if mail.host else None)

    def scheduler():
        while True:
            try:
                now = int(time.time())
                store.scheduled(now, dashboard.origin)
                if mail.host:
                    store.deliver(mail.send, now)
            except Exception:
                logging.exception("Price Watch scheduler error")
            time.sleep(30)

    threading.Thread(target=scheduler, name="price-watch-scheduler", daemon=True).start()
    return dashboard


if __name__ == "__main__":
    from wsgiref.simple_server import make_server
    with make_server("127.0.0.1", 8080, make_dashboard()) as server:
        print("Price Watch running at http://127.0.0.1:8080", flush=True)
        server.serve_forever()
