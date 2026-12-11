# MyVoyageBoard Price Watch

A private, standalone Sea Theme dashboard for `https://pricewatch.myvoyageboard.net`. It has an owner account, invite-only member accounts, a persistent SQLite database, and its own Docker service and volume. It needs no access to `myvoyageboard.com`.

## NCL verification · December 10, 2026

The supplied share link opened NCL’s Vacation Builder for Norwegian Aqua, November 21–28, 2027. It selected Solo Inside for one guest and Early Advantage. The stateroom page showed a **USD 1,739 per-person starting fare**. After **Continue** to Offers, NCL picked cabin 14195 and the sidebar showed a rounded **USD 1,999 per stateroom**. **View Guest Breakdown** displayed the exact **USD 1,998.50 Total**.

| Breakdown item | USD |
| --- | ---: |
| Early Advantage fare after the displayed promotion | 1,529.00 |
| Free at Sea unlimited open bar package gratuities | 199.50 |
| Free at Sea specialty dining package gratuities | 60.00 |
| Government taxes, fees and port expenses | 210.00 |
| **Guest Breakdown total** | **1,998.50** |

This was a point-in-time, pre-booking quote for one guest with no airfare. The browser added cabin, priced category, rate, and promotion parameters after Continue. The original share link is stored unchanged and preloaded as a watch. Its comparison details describe what was actually observed. Price history starts empty so the old quote is never presented as a fresh result. You can record a fresh observation after reviewing the same booking configuration.

NCL’s [robots policy](https://www.ncl.com/robots.txt) disallows automated access to `/vacation-builder/` for the wildcard user agent. The app makes zero NCL requests. A successful interactive browser lookup establishes what to read manually, and does not establish permission or reliability for unattended extraction. There are no proxy, CAPTCHA, login or private-endpoint workarounds.

## Use the dashboard

1. Sign in with your configured owner credentials. The starting Aqua watch contains the supplied link exactly, including its literal `+`. Added watches preserve the full accepted URL, including extra parameters and percent-encoding. Outer whitespace from pasting is trimmed.
2. Click **Check price** to read the instructions, then click **Start price check** to open the saved booking on NCL. If your browser blocks the popup, open **Start price check** in a new tab from the link’s context menu. Continue to Offers and select **View Guest Breakdown**. Verify the sailing, guest count, exact cabin category, rate, packages, airfare and currency. For a specific booked cabin or other price-affecting choice, confirm that choice too. Use the exact **Total** for the full party including taxes, fees and port expenses. Do not enter per-person, rounded sidebar, deposit, balance-due, or starting prices.
3. Under **Manual entry**, type the total or capture a screenshot through the **Check price** popup (up to 5 MB). The Docker service reads the uploaded screenshot with Tesseract in memory and discards it. The screenshot is sent to your Price Watch server and is not written to SQLite or an image file by the app. Check the suggested amount and currency against NCL, then click **Save result**. If NCL explicitly shows the matching selection is unavailable, save that status with an empty amount. If the page fails or the configuration is unclear, leave the amount unrecorded. Create a separate watch when the comparison basis changes. Optional costs outside NCL’s displayed total should be treated consistently when entering a booked total.
   On browsers that support window sharing, **Start price check** opens a separate NCL window. When its breakdown is ready, choose **Take screenshot** in Price Watch and select only the NCL tab or window. Sharing stops after one frame. Review the image and click **Read total** to send it for processing. If sharing is unavailable or the image has multiple totals, enter the exact total manually.

   On iPhone and other touch devices, open NCL in a new tab, save a screenshot of the exact Total to Photos, and switch back to the Price Watch tab. **Choose screenshot → Read total** previews and processes one selected image. You still verify the total before saving.

4. With SMTP configured, **Optional watch settings** lets you enter a target and a booked total in the same currency. Booked minus quote is a price difference and does not account for any rebooking fee. Recorded totals and lowest prices are historical observations. Each watch shows up to 30 recent quote or availability observations and 30 check events in separate panels, and charts up to 20 recent totals. SQLite retains older data.
5. The service records the automated-pricing limitation every four hours while running, without adding a price, altering the last known total, or alerting on a failed check. The worker polls every 30 seconds and records one catch-up status after downtime. Dates and times use the viewer’s browser time zone, with UTC as the fallback.
6. With email configured, open **Email reminder** on any watch, set **Frequency** to **Weekly**, and save. If your account has no email address, open **Account → Reminder email**, request a verification code, and enter that code. An account’s verified address takes precedence over the owner fallback in Dokploy. It sends an email after a week without a saved quote, and a new verified total restarts the timer. Reminders are off by default.
7. With SMTP configured, later manually verified totals trigger alerts when prices rise or fall. A quote at or below target triggers a target alert on the first comparable quote or when crossing from above. One email combines reasons per quote. The dashboard shows the latest queued email’s state. Failed sends retry with backoff and stop after six attempts. A crash after the SMTP relay accepts an email can cause a duplicate on restart.

## Booked and archived watches

Use **Mark as booked** to flag a voyage and pause its reminder emails. You can still save quotes for a booked watch. **Archive watch** moves it to **Archived watches**, keeps its quote history, and pauses quote entry, routine status checks, and reminders. **Restore watch** returns it to the main dashboard. If a restored watch is still booked, reminders remain paused. Otherwise, a previously enabled reminder starts a fresh week when the watch becomes active again.

After saving a quote, Price Watch shows the exact saved amount and the change from the previous quote.

## Invite someone

Sign in with the same owner username and password configured in Dokploy. Open **Admin → Invite a user**, enter their name and email, and select **Send invitation**. The email contains their setup link and sets their alert destination. If mail fails, you can copy the link from the confirmation page. If the SMTP relay accepts an invitation, use the recipient, send time and displayed Message ID with your mail provider to investigate inbox delivery. Each invitation works once and expires after three days. The invitee chooses a username and a password of at least eight characters, then starts with an empty dashboard. They see only their own watches and history. The owner can revoke pending links and disable a member’s access without deleting their watches. There is no public signup or self-service password reset.

On first startup after upgrading from the single-login release, SQLite assigns existing watches to the owner account. The related prices and history stay associated with those watches. Back up the volume before the upgrade. Existing owner credentials work on the new sign-in page.

## Local development

Python 3.9+ is sufficient for the local preview and tests. Install Tesseract with English data and put it on PATH for local screenshot reading. Pillow enables the checkout Price Summary crop fallback. The Docker image includes it.

```sh
python3 -m unittest -v
read -rs 'PRICEWATCH_DEV_PASSWORD?Enter a temporary password (16+ characters): '
ADMIN_PASSWORD="$PRICEWATCH_DEV_PASSWORD" python3 app.py
```

The password prompt above uses zsh. Open [localhost on port 8080](http://127.0.0.1:8080). The default username is `admin`. Preview binds only to loopback and uses `data/price-watch.sqlite3`. Set `SEED_AQUA=0` to start with an empty database. For production, use the Docker image’s Waitress server.

## Docker Compose

1. Extract the source directory and run `cp .env.example .env`. Set a unique, strong `ADMIN_PASSWORD` with at least 16 characters. Set `PUBLIC_ORIGIN` to the exact public HTTPS origin, with no trailing slash. If Docker Compose interprets special characters in your password, use single-quoted values in `.env` or generate a URL-safe random password.
2. For a loopback-only container smoke test, set `PUBLIC_ORIGIN=http://127.0.0.1:8080` and add a temporary `compose.override.yaml`:

   ```yaml
   services:
     pricewatch:
       ports:
         - "127.0.0.1:8080:8080"
   ```

3. Run `docker compose config --quiet`, then `docker compose up -d --build`. Check `docker compose ps` and open the dashboard. `/healthz` returns `ok` when the database can be queried.
4. For production, route HTTPS from your reverse proxy to container port **8080**. Remove the loopback override and restore the HTTPS `PUBLIC_ORIGIN`. Serve via TLS because the owner account uses HTTP Basic authentication. Close the browser session to clear cached credentials. Keep one replica so one process owns SMTP delivery. SQLite is mounted at `/data` in the named volume `pricewatch_data`.

## Dokploy

1. Create a Docker Compose service in a standalone project, backed by a private repository containing this directory. Use `compose.yaml` at the repository root.
2. Enter the variables from `.env.example` in Dokploy’s environment settings. Supply the admin password and optional SMTP secrets there. Keep any real `.env` out of Git.
3. Point the DNS record for `pricewatch.myvoyageboard.net` at the Dokploy ingress. In the service’s Domains tab add the hostname, select service **pricewatch**, set container port **8080**, and enable HTTPS with Let’s Encrypt. Deploy, confirm container health, and verify the dashboard issues an authentication challenge over HTTPS.
4. Keep the deployment at one replica and configure backups of the named volume. For a consistent file backup, stop the service during the snapshot or use SQLite’s online backup interface. Avoid `docker compose down -v` unless you intend to remove all watch history.

See the official [Compose guide](https://docs.dokploy.com/docs/core/docker-compose), [domain setup](https://docs.dokploy.com/docs/core/docker-compose/domains), and [volume backup guide](https://docs.dokploy.com/docs/core/volume-backups).

### SMTP settings

Leave `SMTP_HOST` empty to disable email. Set `SMTP_HOST` and `SMTP_FROM` to enable it. Set `SMTP_USER` and `SMTP_PASSWORD` if the relay requires authentication. Keep the password in Dokploy. Use single quotes around the value if it contains literal dollar signs, since Docker Compose interpolates unquoted and double-quoted values. In **Admin → Email connection**, **Test SMTP login** checks the running container’s login without sending an email. For the Digitaloxide mailbox, set:

```dotenv
SMTP_HOST=mail.digitaloxide.digital
SMTP_PORT=465
SMTP_TLS=ssl
SMTP_USER=no_reply@digitaloxide.digital
SMTP_FROM=no_reply@digitaloxide.digital
```

Also set `SMTP_PASSWORD` to the mailbox password and optionally set `SMTP_TO` to the owner's alert address. Invitations and member alerts use the invitee’s own address. Members invited without an address can use Price Watch without email alerts. `SMTP_TLS=starttls` defaults to port 587. `SMTP_TLS=ssl` defaults to port 465. Use `SMTP_PORT` for a relay’s alternate port. TLS certificates are verified. A disposable test watch can verify delivery with two manually entered test totals after deployment.

## Verification

The included tests cover owner migration, invitation expiry and revocation, account isolation, per-account email routing, raw URL round-tripping, amount validation, authentication and form protections, multi-watch workflows, SQLite persistence, unavailable and blocked states, four-hour scheduling, target and price-change alerts, SMTP TLS setup and retry behavior. Tests use a temporary database and a mock relay. The live NCL quote was verified separately in the browser. Docker, browser rendering of the dashboard, real SMTP delivery and deployment were not exercised in the build environment.
