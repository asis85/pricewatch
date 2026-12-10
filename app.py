"""MyVoyageBoard Price Watch dashboard and single-process scheduler."""
import base64
import binascii
import hmac
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from html import escape as e
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from quote_ocr import MAX_PNG_BYTES, read_png
from tracking import BLOCKED, BLOCK_REASON, Mailer, Store, amount, money

QUOTE_SCRIPT = Path(__file__).with_name("quote.js").read_bytes()
CSS = Path(__file__).with_name("style.css").read_bytes()
LABELS = {"manual": BLOCKED, "scheduled": BLOCKED, "total": "Manual quote",
          "unavailable": "Unavailable · manually reported"}
CURRENCIES = ("USD", "CAD", "EUR", "GBP", "AUD", "NZD")


def time_label(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%b %d, %Y · %H:%M UTC")


def decimal_value(cents):
    return "" if cents is None else f"{cents / 100:.2f}"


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
    def __init__(self, store, user, password, origin):
        if not user or ":" in user or len(password) < 16:
            raise ValueError("Set ADMIN_USER and an ADMIN_PASSWORD of at least 16 characters.")
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?|http://(?:localhost|127\.0\.0\.1):[0-9]+", origin):
            raise ValueError("Set PUBLIC_ORIGIN to the HTTPS site origin or a loopback HTTP origin with port.")
        self.store = store
        self.credentials = f"{user}:{password}".encode()
        self.origin = origin
        self.csrf = secrets.token_urlsafe(32)

    def authorised(self, env):
        scheme, _, credential = env.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            return hmac.compare_digest(base64.b64decode(credential, validate=True), self.credentials)
        except (ValueError, binascii.Error):
            return False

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
        if not self.authorised(env):
            return response("401 Unauthorized", "Sign in to Price Watch.", "text/plain",
                            [("WWW-Authenticate", 'Basic realm="MyVoyageBoard Price Watch", charset="UTF-8"')])
        if method == "GET" and path == "/style.css":
            return response("200 OK", CSS, "text/css; charset=utf-8")
        if method == "GET" and path == "/quote.js":
            return response("200 OK", QUOTE_SCRIPT, "text/javascript; charset=utf-8")
        if method == "POST" and path == "/quote-image":
            status, body = self.quote_image(env)
            return response(status, body, "text/plain; charset=utf-8")
        if method == "GET" and path == "/":
            query = env.get("QUERY_STRING", "")
            selected = re.fullmatch(r"quote=([1-9][0-9]{0,18})", query)
            return response("200 OK", self.render(quote_watch=int(selected[1]) if selected else None))
        if method != "POST" or path not in {"/add", "/check", "/record", "/prices"}:
            return response("404 Not Found", "Page not found.", "text/plain")
        if env.get("HTTP_ORIGIN") != self.origin:
            return response("403 Forbidden", "Origin does not match PUBLIC_ORIGIN.", "text/plain")
        try:
            length = int(env.get("CONTENT_LENGTH") or "0")
            if not 0 < length <= 16384 or env.get("CONTENT_TYPE", "").split(";")[0] != "application/x-www-form-urlencoded":
                raise ValueError("Invalid form.")
            form = parse_qs(env["wsgi.input"].read(length).decode(), keep_blank_values=True, max_num_fields=20)
            fields = {key: values[0] for key, values in form.items()}
            if not hmac.compare_digest(fields.get("csrf", "").encode(), self.csrf.encode()):
                return response("403 Forbidden", "Reload the dashboard and try again.", "text/plain")
            watch_id = self.submit(path, fields)
        except (ValueError, KeyError) as error:
            return response("400 Bad Request", self.render(error=str(error) if isinstance(error, ValueError)
                                                           else "A required field is missing.", fields=fields if "fields" in locals() else None))
        return response("303 See Other", "", extra=[("Location", f"/#watch-{watch_id}")])

    def quote_image(self, env):
        token = env.get("HTTP_X_PRICEWATCH_CSRF", "").encode()
        if env.get("HTTP_ORIGIN") != self.origin or not hmac.compare_digest(token, self.csrf.encode()):
            return "403 Forbidden", "Reload Price Watch before submitting a screenshot."
        if env.get("CONTENT_TYPE") != "image/png":
            return "415 Unsupported Media Type", "Use a PNG screenshot."
        try:
            length = int(env.get("CONTENT_LENGTH") or "0")
            watch_id = env.get("HTTP_X_PRICEWATCH_WATCH", "")
            if not 0 < length <= MAX_PNG_BYTES or not re.fullmatch(r"[1-9][0-9]{0,17}", watch_id):
                raise ValueError("Choose a watch and a PNG screenshot up to 5 MB.")
            with self.store.connect() as db:
                watch = db.execute("SELECT currency FROM watches WHERE id=?", (int(watch_id),)).fetchone()
            if watch is None:
                return "404 Not Found", "Watch not found."
            return "200 OK", read_png(env["wsgi.input"].read(length), watch["currency"])
        except ValueError as error:
            return "400 Bad Request", str(error)
        except RuntimeError as error:
            return "503 Service Unavailable", str(error)

    def submit(self, path, fields):
        now = int(time.time())
        if path == "/add":
            with self.store.connect() as db:
                return self.store.add(db, fields["title"], fields["url"], fields["profile"], fields["currency"],
                                      amount(fields["target"]), amount(fields["booked"]), now)
        watch_id = int(fields["watch"])
        if path == "/prices":
            with self.store.connect() as db:
                updated = db.execute("UPDATE watches SET target=?,booked=? WHERE id=?",
                                     (amount(fields["target"]), amount(fields["booked"]), watch_id))
                if not updated.rowcount:
                    raise ValueError("Watch not found.")
        elif path == "/check":
            self.store.record(watch_id, "manual", None, now)
        else:
            kind = fields["result"]
            if kind not in {"total", "unavailable"} or fields.get("confirmed") != "yes":
                raise ValueError("Confirm that you reviewed the matching NCL booking before saving.")
            if kind == "unavailable" and fields["total"].strip():
                raise ValueError("Clear the total before reporting an unavailable booking.")
            total = amount(fields["total"], required=True) if kind == "total" else None
            self.store.record(watch_id, kind, total, now)
        return watch_id

    def hidden(self, watch=None):
        fields = f'<input type="hidden" name="csrf" value="{self.csrf}">'
        if watch is not None:
            fields += f'<input type="hidden" name="watch" value="{watch}">'
        return fields

    def render(self, error=None, fields=None, quote_watch=None):
        fields = fields or {}
        with self.store.connect() as db:
            watches = db.execute("SELECT * FROM watches ORDER BY id").fetchall()
            cards = "".join(self.card(db, watch, fields if fields.get("watch") == str(watch["id"]) else {},
                                      show_quote=watch["id"] == quote_watch)
                            for watch in watches)
        choices = "".join(f'<option{" selected" if currency == fields.get("currency") else ""}>{currency}</option>'
                          for currency in CURRENCIES)
        alert = f'<p role="alert" class="error">{e(error)}</p>' if error else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Price Watch · MyVoyageBoard</title>
<link rel="stylesheet" href="/style.css"><script defer src="/quote.js"></script></head><body>
<header class="brand"><div class="shell"><a href="/" aria-label="MyVoyageBoard Price Watch home">
<span class="brand-mark" aria-hidden="true">≈</span> MyVoyageBoard</a><span>PRICE WATCH</span></div></header>
<main class="shell">
<section class="hero"><div><h1>Price Watch</h1><p>Track comparable cruise totals, price changes and booked fares.</p></div>
<a class="button primary" href="#add-watch">Add a watch</a></section>
{alert}<aside class="notice"><strong>{BLOCKED}</strong><p>{BLOCK_REASON}
 <a href="https://www.ncl.com/robots.txt" target="_blank" rel="noopener noreferrer">NCL robots policy ↗</a></p></aside>
<div class="section-title"><h2>Your watches</h2><span>{len(watches)} tracked · SMTP {"configured" if self.store.mail_enabled else "disabled"}</span></div>
{cards or '<p>No watches yet. Paste an NCL share link below to add one.</p>'}
<section class="card add" id="add-watch"><h2>Add a watch</h2>
<form method="post" action="/add" class="fields">{self.hidden()}
<label>Watch name<input name="title" required maxlength="100" value="{e(fields.get('title',''), quote=True)}" placeholder="Ship or itinerary"></label>
<label>Currency<select name="currency">{choices}</select></label>
<label class="wide">NCL share URL<input type="url" name="url" required maxlength="4000" value="{e(fields.get('url',''), quote=True)}"></label>
<label class="wide">Comparison details<textarea name="profile" required maxlength="300"
placeholder="Sailing date, guests, exact cabin category, rate, packages and airfare">{e(fields.get('profile',''))}</textarea></label>
<label>Target total<input name="target" inputmode="decimal" value="{e(fields.get('target','') if 'watch' not in fields else '', quote=True)}"></label>
<label>Booked total<input name="booked" inputmode="decimal" value="{e(fields.get('booked','') if 'watch' not in fields else '', quote=True)}"></label>
<div class="wide"><button class="primary">Create watch</button></div></form></section>
</main><footer class="shell">MyVoyageBoard Price Watch</footer></body></html>"""

    def card(self, db, watch, fields, show_quote=False):
        key, currency = watch["id"], watch["currency"]
        source = dict((key, values[0]) for key, values in parse_qs(urlsplit(watch["url"]).query).items())
        sample = db.execute("SELECT * FROM history WHERE watch_id=? ORDER BY id DESC LIMIT 30", (key,)).fetchall()
        quotes = db.execute(
            "SELECT * FROM history WHERE watch_id=? AND kind='total' ORDER BY id DESC LIMIT 20", (key,)
        ).fetchall()
        lowest = db.execute("SELECT MIN(amount) FROM history WHERE watch_id=?", (key,)).fetchone()[0]
        latest_observation = db.execute(
            "SELECT * FROM history WHERE watch_id=? AND kind IN ('total','unavailable') ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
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
        recent = (f"{time_label(sample[0]['at'])} · {LABELS[sample[0]['kind']]}" if sample else "Awaiting first check")
        table = "".join(
            f"<tr><td>{time_label(row['at'])}</td><td>{LABELS[row['kind']]}"
            f"{' · four-hour' if row['kind'] == 'scheduled' else ''}</td>"
            f"<td>{money(row['amount'], currency)}</td></tr>" for row in sample
        ) or '<tr><td colspan="3">No check history yet.</td></tr>'
        booked_field = e(fields.get("booked", decimal_value(booked)), quote=True)
        target_field = e(fields.get("target", decimal_value(watch["target"])), quote=True)
        return f"""<article class="card" id="watch-{key}"><div class="card-top">
<div><p class="metadata">NCL · Package {e(source['packageId'])} · Guests {e(source['guests'])}
 · {e(source['stateroomTypeCode'])} {(' · ' + e(source['dates'])) if 'dates' in source else ''}</p>
<h3>{e(watch['title'])}</h3><p>{e(watch['profile'])}</p></div>
<a class="button" href="{e(watch['url'], quote=True)}" target="_blank" rel="noopener noreferrer">Open on NCL ↗</a></div>
<dl class="metrics"><div><dt>Last verified total</dt><dd>{money(current,currency)}</dd></div>
<div><dt>Lowest recorded</dt><dd>{money(lowest,currency)}</dd></div>
<div><dt>Price change</dt><dd>{money(delta,currency)}</dd></div>
<div><dt>Booked minus quote</dt><dd>{money(savings,currency)}</dd></div></dl>
<p class="metadata">{quote_status}</p>
<div class="check-row"><a class="button primary" href="/?quote={key}#quote-{key}" data-check-ncl="{e(watch['url'], quote=True)}">Check now</a>
<span>Last activity · {recent}<br>Next status check · {time_label(watch['next_check'])}</span></div>
<details id="quote-{key}"{" open" if show_quote or "result" in fields else ""}>
<summary>Save an NCL quote or report an unavailable cabin</summary>
<p><a href="{e(watch['url'], quote=True)}" target="_blank" rel="noopener noreferrer">Open this booking on NCL ↗</a>.
Continue to Offers and open View Guest Breakdown. Confirm the sailing, guest count,
cabin category, rate, currency, packages and airfare match this watch. Use the exact Total including taxes and fees.</p>
<form method="post" action="/record" class="fields" data-quote-form>{self.hidden(key)}
<div class="wide screenshot" data-screenshot hidden tabindex="0">
<label>Paste a PNG here or choose a screenshot<input type="file" accept="image/png"></label>
<p>Crop to the exact Total in View Guest Breakdown. Price Watch discards the image after reading it.</p>
<button type="button" data-show-capture hidden>Screenshot instructions</button>
<p data-screenshot-status role="status"></p></div>
<dialog class="capture-dialog" data-capture-dialog aria-labelledby="capture-title-{key}">
<div class="capture-heading"><h2 id="capture-title-{key}">Capture the NCL total</h2>
<button type="button" data-close-capture aria-label="Close screenshot instructions">Close</button></div>
<ol>
<li>In the NCL window, click <strong>Continue</strong> and open <strong>View Guest Breakdown</strong> or the checkout <strong>Price Summary</strong>.</li>
<li>Return here and take a screenshot. In the sharing picker, select the NCL window or tab showing the exact <strong>Total</strong>.</li>
<li>Review the image, click <strong>Read total</strong>, then confirm the suggested quote before saving.</li>
</ol>
<div class="capture-actions">
<button type="button" class="primary capture-button" data-capture-quote>Take screenshot</button>
<a href="{e(watch['url'], quote=True)}" target="_blank" rel="noopener noreferrer">Open booking on NCL ↗</a>
</div>
<p data-capture-unavailable hidden>Window capture is unavailable in this browser. Close this popup and paste or choose a cropped PNG in the quote form.</p>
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
<label class="wide checkbox"><input type="checkbox" name="confirmed" value="yes" required>
I reviewed the matching NCL booking and verified this result.</label><div class="wide"><button class="primary">Save quote or status</button></div>
</form></details>
<details{" open" if fields else ""}><summary>Optional watch settings</summary>
<p>Alerts use manually verified totals in {currency}. Latest email status · {e(mail['state'] if mail else 'No alerts queued')}</p>
<form method="post" action="/prices" class="fields">{self.hidden(key)}
<label>Target total<input name="target" inputmode="decimal" value="{target_field}"></label>
<label>Booked total<input name="booked" inputmode="decimal" value="{booked_field}"></label>
<div class="wide"><button>Save prices</button></div></form></details>
<details><summary>Price and check history</summary>
{history_chart([row['amount'] for row in quotes], currency)}
<div class="table-wrap"><table><thead><tr><th>Time</th><th>Result</th><th>Total</th></tr></thead>
<tbody>{table}</tbody></table></div></details></article>"""


def make_dashboard():
    mail = Mailer()
    store = Store(os.getenv("DB_PATH", "data/price-watch.sqlite3"), bool(mail.host),
                  os.getenv("SEED_AQUA", "1") == "1")
    dashboard = Dashboard(store, os.getenv("ADMIN_USER", "admin"), os.environ["ADMIN_PASSWORD"],
                          os.getenv("PUBLIC_ORIGIN", "http://127.0.0.1:8080"))

    def scheduler():
        while True:
            try:
                now = int(time.time())
                store.scheduled(now)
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
