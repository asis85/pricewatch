"""Invite redemption and authenticated sessions for Price Watch."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie

OWNER_ID = 1
MEMBER_PASSWORD_MIN = 8
SESSION_TTL = 7 * 86400
INVITE_TTL = 3 * 86400
EMAIL_CODE_TTL = 15 * 60
EMAIL_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,31}")
COOKIE = "pricewatch_session"
KDF_SLOTS = threading.BoundedSemaphore(2)

ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
 id INTEGER PRIMARY KEY,
 username TEXT NOT NULL UNIQUE COLLATE NOCASE,
 salt BLOB NOT NULL, password_hash BLOB NOT NULL,
 active INTEGER NOT NULL DEFAULT 1, email TEXT NOT NULL DEFAULT '', display_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS invitations (
 id INTEGER PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
 expires INTEGER NOT NULL, redeemed INTEGER, revoked INTEGER, email TEXT NOT NULL DEFAULT '', display_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
 digest TEXT PRIMARY KEY, account_id INTEGER NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS email_confirmations (
 account_id INTEGER PRIMARY KEY REFERENCES members(id), email TEXT NOT NULL,
 digest TEXT NOT NULL, issued INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO members(id,username,salt,password_hash,active)
VALUES (1,':owner',X'',X'',0);
"""


@dataclass(frozen=True)
class Identity:
    id: int
    username: str
    token: str


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def valid_email(email):
    return len(email) <= 254 and bool(re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", email,
    ))


def password_hash(password, salt):
    with KDF_SLOTS:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


class Accounts:
    def __init__(self, store, owner, owner_password):
        self.store = store
        self.owner = owner
        self.owner_password = owner_password.encode()
        self.attempts = {}
        self.lock = threading.Lock()

    def authenticate(self, username, password, now):
        if len(password) > 256 or not username or len(username) > 128:
            return None
        key = username.casefold()
        with self.lock:
            attempts = self.attempts.get(key)
            if attempts is None:
                if len(self.attempts) >= 256:
                    self.attempts.pop(next(iter(self.attempts)))
                attempts = self.attempts[key] = deque()
            while attempts and attempts[0] <= now - 300:
                attempts.popleft()
            if len(attempts) >= 10:
                return None
            attempts.append(now)
        if hmac.compare_digest(key.encode(), self.owner.casefold().encode()):
            account_id = OWNER_ID if hmac.compare_digest(password.encode(), self.owner_password) else None
        else:
            with self.store.connect() as db:
                member = db.execute("SELECT * FROM members WHERE username=? AND active=1", (username,)).fetchone()
            account_id = None
            salt = member["salt"] if member else bytes(16)
            hashed = password_hash(password, salt)
            if member and hmac.compare_digest(hashed, member["password_hash"]):
                account_id = member["id"]
        if account_id is not None:
            with self.lock:
                self.attempts.pop(key, None)
        return account_id

    def owner_session_digest(self, token):
        return hmac.new(self.owner_password, token.encode(), "sha256").hexdigest()

    def create_session(self, account_id, now):
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (self.owner_session_digest(token) if account_id == OWNER_ID else digest(token), account_id, now + SESSION_TTL))
        return token

    def identity(self, cookie, now):
        jar = SimpleCookie()
        try:
            jar.load(cookie)
        except (ValueError, CookieError):
            return None
        token = jar[COOKIE].value if COOKIE in jar else ""
        if not TOKEN_PATTERN.fullmatch(token):
            return None
        with self.store.connect() as db:
            row = db.execute(
                "SELECT account_id, username FROM sessions JOIN members ON members.id=sessions.account_id "
                "WHERE expires>? AND ((account_id=1 AND digest=?) OR (account_id<>1 AND active=1 AND digest=?))",
                (now, self.owner_session_digest(token), digest(token)),
            ).fetchone()
        if row is None:
            return None
        if row["account_id"] != OWNER_ID and row["username"].casefold() == self.owner.casefold():
            return None
        return Identity(row["account_id"], self.owner if row["account_id"] == OWNER_ID else row["username"], token)

    def logout(self, token):
        with self.store.connect() as db:
            db.execute("DELETE FROM sessions WHERE digest IN (?,?)", (digest(token), self.owner_session_digest(token)))

    def request_email_code(self, account_id, email, now):
        email = email.strip()
        if not email or not valid_email(email):
            raise ValueError("Enter one valid email address.")
        code = "".join(secrets.choice(EMAIL_CODE_ALPHABET) for _ in range(8))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT issued FROM email_confirmations WHERE account_id=?", (account_id,)).fetchone()
            if existing and existing["issued"] > now - 60:
                raise ValueError("Wait one minute before requesting another code.")
            db.execute(
                "INSERT INTO email_confirmations(account_id,email,digest,issued,attempts) VALUES(?,?,?,?,0) "
                "ON CONFLICT(account_id) DO UPDATE SET email=excluded.email,digest=excluded.digest,"
                "issued=excluded.issued,attempts=0",
                (account_id, email, digest(code), now),
            )
        return code

    def pending_email(self, account_id, now):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT email FROM email_confirmations WHERE account_id=? AND issued>? AND attempts<6",
                (account_id, now - EMAIL_CODE_TTL),
            ).fetchone()
        return row["email"] if row else ""

    def confirm_email(self, account_id, code, now):
        code = code.strip().upper()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM email_confirmations WHERE account_id=?", (account_id,)).fetchone()
            if row is None or row["issued"] <= now - EMAIL_CODE_TTL or row["attempts"] >= 6:
                return False
            if not hmac.compare_digest(digest(code), row["digest"]):
                db.execute("UPDATE email_confirmations SET attempts=attempts+1 WHERE account_id=?", (account_id,))
                return False
            db.execute("UPDATE members SET email=? WHERE id=?", (row["email"], account_id))
            db.execute("DELETE FROM email_confirmations WHERE account_id=?", (account_id,))
            db.execute(
                "UPDATE outbox SET state='cancelled' WHERE state='pending' AND watch_id IN "
                "(SELECT id FROM watches WHERE owner_id=?)", (account_id,),
            )
            return True

    def invite(self, now, email="", display_name=""):
        email = email.strip()
        display_name = display_name.strip()
        if len(display_name) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in display_name):
            raise ValueError("Enter a name up to 80 characters.")
        if email and not valid_email(email):
            raise ValueError("Enter one email address for this invitation.")
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            db.execute("INSERT INTO invitations(digest,expires,email,display_name) VALUES(?,?,?,?)", (digest(token), now + INVITE_TTL, email, display_name))
        return token

    def valid_invite(self, token, now):
        if not TOKEN_PATTERN.fullmatch(token):
            return False
        with self.store.connect() as db:
            return db.execute(
                "SELECT 1 FROM invitations WHERE digest=? AND expires>? AND redeemed IS NULL AND revoked IS NULL",
                (digest(token), now),
            ).fetchone() is not None

    def redeem(self, token, username, password, now):
        if not self.valid_invite(token, now):
            raise ValueError("This invitation is invalid, expired, or already used.")
        if not USERNAME_PATTERN.fullmatch(username) or username.casefold() == self.owner.casefold():
            raise ValueError("Choose a different username with 3–32 letters, digits, dots, dashes or underscores.")
        if not MEMBER_PASSWORD_MIN <= len(password) <= 256:
            raise ValueError(f"Choose a password with {MEMBER_PASSWORD_MIN}–256 characters.")
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        try:
            with self.store.connect() as db:
                used = db.execute(
                    "UPDATE invitations SET redeemed=? WHERE digest=? AND expires>? "
                    "AND redeemed IS NULL AND revoked IS NULL",
                    (now, digest(token), now),
                )
                if not used.rowcount:
                    raise ValueError("This invitation is invalid, expired, or already used.")
                invite = db.execute("SELECT email,display_name FROM invitations WHERE digest=?", (digest(token),)).fetchone()
                return db.execute("INSERT INTO members(username,salt,password_hash,email,display_name) VALUES(?,?,?,?,?)",
                                  (username, salt, hashed, invite["email"], invite["display_name"])).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError("Choose a different username.") from None

    def revoke_invite(self, invite_id, now):
        with self.store.connect() as db:
            db.execute("UPDATE invitations SET revoked=? WHERE id=? AND redeemed IS NULL AND revoked IS NULL",
                       (now, invite_id))

    def disable_member(self, member_id):
        if member_id <= OWNER_ID:
            raise ValueError("Choose an invited member.")
        with self.store.connect() as db:
            db.execute("UPDATE members SET active=0 WHERE id=?", (member_id,))
            db.execute("DELETE FROM sessions WHERE account_id=?", (member_id,))
            db.execute("UPDATE outbox SET state='failed' WHERE state='pending' AND watch_id IN "
                       "(SELECT id FROM watches WHERE owner_id=?)", (member_id,))
