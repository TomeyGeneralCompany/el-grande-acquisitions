"""Private pickup queue. The scanner reads only an opt-in alert folder, never listing sites."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import imaplib
import re
import sqlite3
import ssl
from threading import Lock, Thread
from time import sleep
from urllib.parse import urlsplit

from config import OUTLEAD_HOME, SMTP

FOLDER = "ElGrande-Scrap"
SCAN_EVERY = 300
BATCH = 40
STATES = ("new", "reviewed", "claimed", "done", "skipped")
KINDS = ("Free pickup", "Cleanout lead", "Scrap / salvage", "Needs review")
_scan_lock = Lock()
_start_lock = Lock()
_started = False
_CRAIG = re.compile(r"/(?:[a-z0-9_-]+/)?[a-z]{3}/(?:d/)?(?:[\w%-]+/)?([0-9]{7,15})\.html$", re.I)
_FACE = re.compile(r"/marketplace/item/([0-9]{6,22})/?$", re.I)
_LINK = re.compile(r'https?://[^\s"<>]+', re.I)
_SCRAP = re.compile(r"\b(scrap|metal|appliance|washers?|dryers?|stoves?|furnaces?|freezers?|tools?|salvage)\b", re.I)
_CLEAN = re.compile(r"\b(clean[ -]?out|estate clear[ -]?out|junk removal|garage clear[ -]?out)\b", re.I)
_FREE = re.compile(r"\b(free|curb(?:side)?|no charge)\b", re.I)


def canonical(raw):
    try:
        u = urlsplit(raw.strip().rstrip(".,);"))
        host = u.netloc.lower()
        if u.scheme not in {"https", "http"}:
            return None
        if re.fullmatch(r"[a-z0-9-]+\.craigslist\.org", host) and _CRAIG.fullmatch(u.path):
            return ("Craigslist", "https://" + host + u.path, "cl:" + _CRAIG.fullmatch(u.path)[1])
        if host in {"www.facebook.com", "facebook.com", "m.facebook.com"} and _FACE.fullmatch(u.path):
            item = _FACE.fullmatch(u.path)[1]
            return ("Facebook Marketplace", f"https://www.facebook.com/marketplace/item/{item}/", "fb:" + item)
    except ValueError:
        pass
    return None


class AnchorText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.active = (dict(attrs).get("href") or "", [])

    def handle_data(self, data):
        if self.active is not None:
            self.active[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.active is not None:
            self.links.append((self.active[0], " ".join(self.active[1])))
            self.active = None


def kind_of(url, excerpt):
    if _CLEAN.search(excerpt):
        return "Cleanout lead"
    if "/zip/" in url or _FREE.search(excerpt):
        return "Free pickup"
    if _SCRAP.search(excerpt):
        return "Scrap / salvage"
    return "Needs review"


def from_alert(raw):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    candidates = []
    for part in msg.walk():
        if part.get_content_disposition() == "attachment" or part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        body = part.get_payload(decode=True) or b""
        try:
            decoded = body.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            decoded = body.decode("utf-8", errors="replace")
        if part.get_content_type() == "text/html":
            parser = AnchorText()
            parser.feed(decoded)
            candidates += parser.links
        else:
            for line in decoded.splitlines():
                candidates.extend((m[0], line) for m in _LINK.finditer(line))
    found = {}
    for raw_url, around in candidates:
        link = canonical(raw_url)
        if not link:
            continue
        source, url, key = link
        # The original site remains the source of truth. Don't retain messages,
        # listing text, sender names, tracking tokens, or unpublished contacts.
        category = kind_of(url, around + " " + urlsplit(url).path.replace("-", " "))
        if key not in found or found[key][2] == "Needs review":
            found[key] = (source, url, category)
    return found


@contextmanager
def connect():
    OUTLEAD_HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(OUTLEAD_HOME / "pickup-leads.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS leads (
                key TEXT PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL,
                kind TEXT NOT NULL, added TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                stage TEXT NOT NULL DEFAULT 'new', notes TEXT NOT NULL DEFAULT '',
                proceeds INTEGER, costs INTEGER)""")
            yield db
    finally:
        db.close()


def get_meta(db, key, default=""):
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_meta(db, key, val):
    db.execute("INSERT INTO meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(val)))


def add(db, key, source, url, category):
    return db.execute("INSERT OR IGNORE INTO leads(key,source,url,kind) VALUES (?,?,?,?)",
                      (key, source, url, category)).rowcount


def scan_once():
    if not _scan_lock.acquire(blocking=False):
        return
    try:
        _scan_once()
    except (imaplib.IMAP4.error, OSError, ValueError, TypeError):
        with connect() as db:
            set_meta(db, "status", "Could not read the alert folder. Check the mailbox settings and exact label name.")
    finally:
        _scan_lock.release()


def _scan_once():
    with connect() as db:
        if get_meta(db, "enabled") != "1":
            return
        set_meta(db, "status", "Checking the alert folder…")
        old_epoch, cursor = get_meta(db, "epoch"), int(get_meta(db, "uid", "0"))
    if not SMTP.get("email") or not SMTP.get("password"):
        with connect() as db:
            set_meta(db, "status", "No mailbox configured. Set up your existing El Grande email account first.")
        return
    client = imaplib.IMAP4_SSL(SMTP["imap_host"], SMTP["imap_port"], ssl_context=ssl.create_default_context(), timeout=15)
    try:
        client.login(SMTP["email"], SMTP["password"])
        if client.select(FOLDER, readonly=True)[0] != "OK":
            with connect() as db:
                set_meta(db, "status", f"The {FOLDER} folder was not found; no other mail was read.")
            return
        _, epochs = client.response("UIDVALIDITY")
        if not epochs or not epochs[0] or not epochs[0].isdigit():
            raise ValueError("Invalid alert mailbox UIDVALIDITY")
        epoch = epochs[0].decode("ascii")
        if epoch != old_epoch:
            cursor = 0
        if cursor:
            status, values = client.uid("SEARCH", None, "UID", f"{cursor+1}:*")
        else:
            since = datetime.now(timezone.utc) - timedelta(days=7)
            months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
            status, values = client.uid("SEARCH", None, "SINCE", f"{since.day:02d}-{months[since.month-1]}-{since.year}")
        if status != "OK":
            raise ValueError("Alert search failed")
        ids = sorted({int(x) for x in (values[0] or b"").split() if x.isdigit() and int(x) > cursor})
        ids = ids[:BATCH] if cursor else ids[-BATCH:]
        total = 0
        for uid in ids:
            with connect() as db:
                if get_meta(db, "enabled") != "1":
                    return
            status, chunks = client.uid("FETCH", str(uid), "(BODY.PEEK[]<0.262144>)")
            if status != "OK":
                raise ValueError("Alert read failed")
            payload = next((x[1] for x in chunks if isinstance(x, tuple) and isinstance(x[1], bytes)), b"")
            results = from_alert(payload) if payload else {}
            with connect() as db:
                if get_meta(db, "enabled") != "1":
                    return
                for key, (source, url, category) in results.items():
                    total += add(db, key, source, url, category)
                set_meta(db, "uid", uid)
                set_meta(db, "epoch", epoch)
        with connect() as db:
            if get_meta(db, "enabled") != "1":
                return
            set_meta(db, "status", f"Checked {len(ids)} alert(s); added {total} new pickup lead(s).")
            set_meta(db, "checked", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    finally:
        try:
            client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def start_background():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True

    def work():
        while True:
            try:
                with connect() as db:
                    enabled = get_meta(db, "enabled") == "1"
                if enabled:
                    scan_once()
            except sqlite3.Error:
                pass
            sleep(SCAN_EVERY)

    Thread(target=work, name="el-grande-pickup-alerts", daemon=True).start()


def scan_in_background():
    Thread(target=scan_once, name="el-grande-pickup-scan-once", daemon=True).start()
