#!/usr/bin/env python3
"""Openite server: accounts, devices, tags, catalog, profiles, scripts, desired state and a job queue.

Stdlib only.
  python server.py --host 0.0.0.0    # home lab / team: accounts, many devices
(Managing just this one PC? Use the `openite` binary instead: it needs no server.)
"""
import argparse
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import datetime
import logging
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # catalog/ and web/ live at the repo root, shared with the Go binary
BUILTIN_CATALOG = json.loads((ROOT / "catalog" / "catalog.json").read_text("utf-8"))
PACKS = json.loads((ROOT / "catalog" / "packs.json").read_text("utf-8"))
# built-in Windows setup actions; the PowerShell runs from the agent's own copy, only ids and KB numbers are sent
SETUP = {it["id"]: {k: v for k, v in it.items() if k != "ps"} for it in json.loads((ROOT / "catalog" / "setup.json").read_text("utf-8"))}
SAFE_KB = re.compile(r"^KB\d{6,8}$")
DEVICE_STATUSES = ("active", "planned", "staged", "maintenance", "decommissioning", "retired")
META_FIELDS = ("role", "site", "location", "owner", "asset_tag", "status", "purchased", "warranty_until", "description")
PRESENCE_BUCKET = 300  # reachability is recorded in 5-minute slots
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@/-]{0,127}$")
SAFE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~:-]{0,63}$")
VERSION = "0.10.0"
MANAGERS = ("winget", "brew", "apt")
SESSION_TTL = 30 * 86400
ENROLL_TTL = 15 * 60
ONLINE_WINDOW = 90
RECONCILE_COOLDOWN = 6 * 3600
MAX_BODY = 1_000_000
STATE = {"db": str(HERE / "openite.db"), "allow_registration": True}

class _JsonFormatter(logging.Formatter):
    def format(self, r):
        out = {"ts": datetime.datetime.fromtimestamp(r.created).isoformat(timespec="seconds"), "level": r.levelname.lower(), "msg": r.getMessage()}
        out.update(getattr(r, "fields", {}))
        return json.dumps(out)


def setup_logging():
    """Console logs for admins: OPENITE_LOG_LEVEL=debug|info|warning, OPENITE_LOG_FORMAT=text|json (json suits Loki/ELK)."""
    h = logging.StreamHandler(sys.stdout)
    if os.environ.get("OPENITE_LOG_FORMAT", "text").lower() == "json":
        h.setFormatter(_JsonFormatter())
    else:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    LOG.handlers[:] = [h]
    LOG.setLevel(os.environ.get("OPENITE_LOG_LEVEL", "info").upper())
    LOG.propagate = False


LOG = logging.getLogger("openite")


def log(level, msg, **fields):
    """One line per event with key=value context: easy to read in `docker logs`, and real fields in JSON mode."""
    if not LOG.isEnabledFor(level):
        return
    as_json = bool(LOG.handlers) and isinstance(LOG.handlers[0].formatter, _JsonFormatter)
    if fields and not as_json:
        msg += "  " + " ".join(f"{k}={json.dumps(v) if isinstance(v, str) and (' ' in v or not v) else v}" for k, v in fields.items())
    LOG.log(level, msg, extra={"fields": fields})

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, salt BLOB NOT NULL, pw BLOB NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, account_id INTEGER NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS enroll_codes(code TEXT PRIMARY KEY, account_id INTEGER NOT NULL, expires REAL, reusable INTEGER DEFAULT 0, tags TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS devices(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, name TEXT, os TEXT, manager TEXT,
  token TEXT UNIQUE, last_seen REAL, inventory TEXT DEFAULT '{}', agent_version TEXT, created REAL, tags TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS custom_apps(account_id INTEGER, key TEXT, data TEXT, PRIMARY KEY(account_id, key));
CREATE TABLE IF NOT EXISTS scripts(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, name TEXT, shell TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS profiles(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, name TEXT, apps TEXT, script_ids TEXT);
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, device_id INTEGER NOT NULL, title TEXT,
  steps TEXT, status TEXT, log TEXT DEFAULT '', created REAL, started REAL, finished REAL,
  source TEXT DEFAULT 'manual', rollout_id TEXT, batch INTEGER DEFAULT 0, rollout_max_fail INTEGER DEFAULT 20);
CREATE TABLE IF NOT EXISTS assignments(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, tag TEXT, profile_id INTEGER, auto_update INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS schedules(id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, tag TEXT, hour INTEGER, minute INTEGER,
  days TEXT DEFAULT '[]', rollout INTEGER DEFAULT 1, last_run TEXT);
CREATE TABLE IF NOT EXISTS server_settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, account_id INTEGER, ts REAL, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS cve_products(product TEXT PRIMARY KEY, fetched REAL, data TEXT);
CREATE TABLE IF NOT EXISTS presence(device_id INTEGER NOT NULL, slot INTEGER NOT NULL, PRIMARY KEY(device_id, slot));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, account_id INTEGER, ts REAL, level TEXT, kind TEXT, device_id INTEGER, message TEXT);
CREATE INDEX IF NOT EXISTS events_by_account ON events(account_id, id);
"""
# columns added after the first release: (table, column, definition)
MIGRATIONS = [
    ("devices", "tags", "TEXT DEFAULT '[]'"),
    ("devices", "sysinfo", "TEXT DEFAULT '{}'"),
    ("devices", "notes", "TEXT DEFAULT ''"),
    ("devices", "settings", "TEXT DEFAULT '{}'"),
    ("enroll_codes", "reusable", "INTEGER DEFAULT 0"),
    ("enroll_codes", "tags", "TEXT DEFAULT '[]'"),
    ("jobs", "source", "TEXT DEFAULT 'manual'"),
    ("jobs", "rollout_id", "TEXT"),
    ("jobs", "batch", "INTEGER DEFAULT 0"),
    ("jobs", "rollout_max_fail", "INTEGER DEFAULT 20"),
    ("jobs", "progress", "TEXT DEFAULT '[]'"),
    ("profiles", "setup", "TEXT DEFAULT '[]'"),
    ("profiles", "description", "TEXT DEFAULT ''"),
    ("devices", "meta", "TEXT DEFAULT '{}'"),
    ("devices", "was_online", "INTEGER DEFAULT 0"),
]


class Broker:
    """Wakes every open /api/events stream of an account when anything about it changes. Streams carry no data, only
    "something changed": the browser then refetches what it shows. Simple, and nothing can go stale."""

    def __init__(self):
        self.cond = threading.Condition()
        self.ver = {}

    def notify(self, account):
        with self.cond:
            self.ver[account] = self.ver.get(account, 0) + 1
            self.cond.notify_all()

    def version(self, account):
        with self.cond:
            return self.ver.get(account, 0)

    def wait(self, account, last, timeout):
        with self.cond:
            if self.ver.get(account, 0) == last:
                self.cond.wait(timeout)
            return self.ver.get(account, 0)


BROKER = Broker()
_pending = threading.local()


def queue_notify(key):
    """Wake whoever waits on `key` once the current transaction is committed (see flush_notify)."""
    if not hasattr(_pending, "keys"):
        _pending.keys = set()
    _pending.keys.add(key)


def flush_notify():
    for k in getattr(_pending, "keys", ()):
        BROKER.notify(k)
    _pending.keys = set()


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def connect():
    c = sqlite3.connect(STATE["db"], timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db():
    with connect() as c:
        c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            if col not in [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def hash_pw(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)


def need(body, *keys):
    for k in keys:
        if body.get(k) in (None, ""):
            raise ApiError(400, f"missing field: {k}")
    return [body[k] for k in keys]


def clean_tags(tags):
    if not isinstance(tags, list):
        raise ApiError(400, "tags must be a list")
    out = []
    for t in tags:
        t = str(t).strip().lower()
        if t and not re.fullmatch(r"[a-z0-9][a-z0-9._:=-]{0,39}", t):
            raise ApiError(400, f"bad tag '{t}': use letters, digits and . _ : = -")
        if t and t != "all" and t not in out:
            out.append(t)
    return out


def audit(db, account, actor, action, detail=""):
    db.execute("INSERT INTO audit(account_id,ts,actor,action,detail) VALUES(?,?,?,?,?)",
               (account, time.time(), actor, action, detail))


def event(db, account, level, kind, message, device_id=None):
    """A fleet event for the Events page and the console log: devices coming and going, jobs finishing, enrolments."""
    db.execute("INSERT INTO events(account_id,ts,level,kind,device_id,message) VALUES(?,?,?,?,?,?)",
               (account, time.time(), level, kind, device_id, message))
    log({"error": logging.ERROR, "warning": logging.WARNING}.get(level, logging.INFO), message, kind=kind, account=account,
        **({"device": device_id} if device_id else {}))


def mark_seen(db, device_id):
    now = time.time()
    db.execute("UPDATE devices SET last_seen=? WHERE id=?", (now, device_id))
    db.execute("INSERT OR IGNORE INTO presence VALUES(?,?)", (device_id, int(now // PRESENCE_BUCKET)))


def is_online(dev):
    return bool(dev["last_seen"]) and time.time() - dev["last_seen"] < ONLINE_WINDOW


# ---------------------------------------------------------------- catalog & desired state
def get_setting(db, key, default=None):
    r = db.execute("SELECT value FROM server_settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def set_setting(db, key, value):
    db.execute("INSERT OR REPLACE INTO server_settings VALUES(?,?)", (key, json.dumps(value)))


def registration_open(db):
    if not db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
        return True  # the very first account can always be created
    v = get_setting(db, "registration")
    return STATE["allow_registration"] if v is None else bool(v)


def poll_interval(db):
    return int(get_setting(db, "poll_interval", 15))


def is_admin(db, account):
    r = db.execute("SELECT MIN(id) AS m FROM accounts").fetchone()
    return r["m"] == account  # the first account administers the server


def _hhmm(text):
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(text or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def in_window(settings, now=None):
    """True when the device's maintenance window (if any) is open. Windows may cross midnight."""
    w = (settings or {}).get("maintenance")
    s_, e_ = (_hhmm(w.get("start")), _hhmm(w.get("end"))) if isinstance(w, dict) else (None, None)
    if s_ is None or e_ is None:
        return True
    now = now or datetime.datetime.now()
    t = now.hour * 60 + now.minute
    return s_ <= t < e_ if s_ <= e_ else (t >= s_ or t < e_)


def norm_apps(apps):
    """Profile apps may be plain keys (old format) or {key, version}. Always returns [{key, version}]."""
    out = []
    for a in apps or []:
        if isinstance(a, str):
            out.append({"key": a, "version": ""})
        elif isinstance(a, dict) and a.get("key"):
            v = str(a.get("version") or "")
            if v and not SAFE_VERSION.match(v):
                raise ApiError(400, f"invalid version '{v}'")
            out.append({"key": str(a["key"]), "version": v})
        else:
            raise ApiError(400, "apps must be app keys or {key, version}")
    return out


def cmp_versions(a, b):
    """Numeric dotted-version compare: -1, 0, 1 ("2.9" < "2.10")."""
    x, y = [int(n) for n in re.findall(r"\d+", str(a))], [int(n) for n in re.findall(r"\d+", str(b))]
    for i in range(max(len(x), len(y))):
        p, q = (x[i] if i < len(x) else 0), (y[i] if i < len(y) else 0)
        if p != q:
            return -1 if p < q else 1
    return 0


def full_catalog(c, account_id):
    apps = {a["key"]: dict(a, custom=False) for a in BUILTIN_CATALOG}
    for r in c.execute("SELECT data FROM custom_apps WHERE account_id=?", (account_id,)):
        a = json.loads(r["data"])
        apps[a["key"]] = dict(a, custom=True)
    return apps


def load_assignments(db, account):
    rows = db.execute("SELECT a.tag,a.auto_update,p.apps FROM assignments a JOIN profiles p ON p.id=a.profile_id "
                      "WHERE a.account_id=?", (account,)).fetchall()
    return [(r["tag"], bool(r["auto_update"]), norm_apps(json.loads(r["apps"]))) for r in rows]


def dev_tags(dev):
    return set(json.loads(dev["tags"] or "[]")) | {"all"}


def desired_keys(assigns, dev):
    """{app_key: {auto, version}} this device should have, from profiles assigned to its tags."""
    out, tags = {}, dev_tags(dev)
    for tag, au, apps in assigns:
        if tag in tags:
            for e in apps:
                cur = out.setdefault(e["key"], {"auto": False, "version": ""})
                cur["auto"] = cur["auto"] or au
                cur["version"] = cur["version"] or e["version"]
    return out


def _norm(s):
    return " ".join(str(s).lower().split())


def name_matches(have, alias):
    """Installed display name == alias, optionally followed by a version/arch ("Python 3" ~ "Python 3.12.10 (64-bit)").
    Mirrors catalog.NameMatches in Go."""
    h, a = _norm(have), _norm(alias)
    if not a or not h.startswith(a):
        return False
    if len(h) == len(a):
        return True
    if h[len(a)] not in " (." and not h[len(a)].isdigit():
        return False
    rest = h[len(a):].strip()
    return not rest or rest[0].isdigit() or rest[0] in "(.-" or (rest[0] == "v" and len(rest) > 1 and rest[1].isdigit())


class InvIndex:
    """An inventory prepared for many lookups: ids lower-cased once, display names grouped by their first word, so
    matching the whole catalog against a device costs a few dictionary hits instead of catalog x installed comparisons.
    Names are bucketed by their first two characters: a match always starts with the whole alias ("Python" ~ "Python3.12")."""

    def __init__(self, inv):
        self.ids = {key: {str(k).lower(): str(v) for k, v in (inv.get(key) or {}).items()} for key in ("installed", "upgradable", "pinned")}
        self.names = {}
        for key in ("installed_names", "upgradable_names", "pinned_names"):
            by_word = {}
            for n, v in (inv.get(key) or {}).items():
                by_word.setdefault(_norm(n)[:2], []).append((n, str(v)))
            self.names[key] = by_word

    def find_name(self, key, aliases):
        for al in aliases:
            for n, v in self.names[key].get(_norm(al)[:2], ()):
                if name_matches(n, al):
                    return v
        return None


def app_status(app, manager, inv):
    """Installed / upgradable / held flags plus versions for one catalog app. winget lists apps installed outside winget
    (Vivaldi, ...) under ARP ids with no package id, so besides the id we also match by display name."""
    ix = inv if isinstance(inv, InvIndex) else InvIndex(inv)
    aliases = [app["name"]] + list(app.get("match", []))
    st = {"installed": False, "upgradable": False, "held": False, "version": "", "available": ""}
    pkg = app.get(manager)
    if pkg:
        low = pkg.lower()
        if low in ix.ids["installed"]:
            st["installed"], st["version"] = True, ix.ids["installed"][low]
        if low in ix.ids["upgradable"]:
            st["upgradable"], st["available"] = True, ix.ids["upgradable"][low]
        st["held"] = low in ix.ids["pinned"]
    if not st["installed"]:
        v = ix.find_name("installed_names", aliases)
        if v is not None:
            st["installed"], st["version"] = True, v
    if not st["upgradable"]:
        v = ix.find_name("upgradable_names", aliases)
        if v is not None:
            st["upgradable"], st["available"] = True, v
    if not st["held"]:
        st["held"] = ix.find_name("pinned_names", aliases) is not None
    st["installed"] = st["installed"] or st["upgradable"]
    return st


# Catalog status per device only changes when its inventory (or the catalog) does; devices check in every few seconds
# with the same inventory, and every open browser tab asks for the device list, so the result is remembered.
_STATUS_CACHE = {}
_STATUS_LOCK = threading.Lock()


def catalog_status(inventory_text, manager, catalog):
    fp = (hashlib.sha1((inventory_text or "{}").encode()).hexdigest(), manager, catalog_fingerprint(catalog))
    with _STATUS_LOCK:
        hit = _STATUS_CACHE.get(fp)
    if hit:
        return hit
    ix = InvIndex(json.loads(inventory_text or "{}"))
    status = {key: app_status(app, manager, ix) for key, app in catalog.items()}
    with _STATUS_LOCK:
        if len(_STATUS_CACHE) > 20000:
            _STATUS_CACHE.clear()
        _STATUS_CACHE[fp] = status
    return status


def catalog_fingerprint(catalog):
    return hashlib.sha1(json.dumps(catalog, sort_keys=True).encode()).hexdigest()


def app_state(app, manager, inv):
    st = app_status(app, manager, inv)
    return st["installed"], st["upgradable"]


def maybe_reconcile(db, account, dev):
    """Queue a job that brings the device in line with its assigned profiles (idempotent, rate-limited)."""
    want = desired_keys(load_assignments(db, account), dev)
    if not want:
        return
    catalog = full_catalog(db, account)
    inv = json.loads(dev["inventory"] or "{}")
    steps = []
    for k, cfg in sorted(want.items()):
        app = catalog.get(k)
        pkg = app and app.get(dev["manager"])
        if not pkg:
            continue
        st = app_status(app, dev["manager"], inv)
        ver = cfg["version"]
        step = {"type": "install", "key": k, "app": app["name"], "pkg": pkg, "aliases": [app["name"]] + list(app.get("match", []))}
        if ver:
            step["version"] = ver
        if not st["installed"]:
            steps.append(step)
        elif ver:
            if st["version"] and cmp_versions(st["version"], ver) < 0:  # older than pinned: move up (never auto-downgrade)
                steps.append(dict(step, type="upgrade"))
        elif cfg["auto"] and st["upgradable"] and not st["held"]:
            steps.append(dict(step, type="upgrade"))
    if not steps:
        return
    if db.execute("SELECT 1 FROM jobs WHERE device_id=? AND source='reconcile' AND status IN ('queued','running')",
                  (dev["id"],)).fetchone():
        return
    last = db.execute("SELECT steps, finished FROM jobs WHERE device_id=? AND source='reconcile' ORDER BY id DESC LIMIT 1",
                      (dev["id"],)).fetchone()
    if last and json.loads(last["steps"]) == steps and time.time() - (last["finished"] or 0) < RECONCILE_COOLDOWN:
        return  # identical attempt recently; don't loop forever on something that can't succeed
    db.execute("INSERT INTO jobs(account_id,device_id,title,steps,status,created,source) VALUES(?,?,?,?,?,?,'reconcile')",
               (account, dev["id"], "Auto-sync with assigned profiles", json.dumps(steps), "queued", time.time()))
    queue_notify(("d", dev["id"]))


def resolve_step(step, device, catalog, scripts, profiles):
    """Turn a UI-level step into concrete steps for one device."""
    kind, mgr = step.get("type"), device["manager"]
    out = []
    if kind in ("install", "uninstall", "upgrade", "pin", "unpin"):
        keys = step.get("apps")
        if kind == "upgrade" and keys == "all":
            return [{"type": "upgrade", "all": True}]
        if not isinstance(keys, list) or not keys:
            raise ApiError(400, f"{kind}: 'apps' must be a non-empty list")
        versions = step.get("versions") or {}
        for k in keys:
            app = catalog.get(k)
            if not app:
                raise ApiError(400, f"unknown app: {k}")
            ver = str(versions.get(k) or "") if kind in ("install", "upgrade") else ""
            if ver and not SAFE_VERSION.match(ver):
                raise ApiError(400, f"invalid version for {app['name']}")
            pkg = app.get(mgr)
            if pkg:
                entry = {"type": kind, "key": k, "app": app["name"], "pkg": pkg, "aliases": [app["name"]] + list(app.get("match", []))}
                if ver:
                    entry["version"] = ver
                out.append(entry)
            else:
                out.append({"type": "skip", "key": k, "app": app["name"], "reason": f"no {mgr or 'package manager'} package id"})
    elif kind == "setup":
        for pick in step.get("items") or []:
            if not isinstance(pick, dict) or pick.get("id") not in SETUP:
                raise ApiError(400, f"unknown setup action: {pick.get('id') if isinstance(pick, dict) else pick}")
            it, args = SETUP[pick["id"]], []
            for a in pick.get("args") or []:
                a = str(a).strip().upper()
                a = a if a.startswith("KB") else "KB" + a
                if not SAFE_KB.match(a):
                    raise ApiError(400, f"'{a}' is not a KB number like KB5066835")
                args.append(a)
            if it.get("arg") == "kb" and not args:
                raise ApiError(400, f"{it['name']} needs at least one KB number")
            if not ((device["os"] or "").lower().startswith("windows") or mgr == "winget"):
                out.append({"type": "skip", "key": it["id"], "app": it["name"], "reason": "Windows only"})
                continue
            out.append({"type": "setup", "key": it["id"], "app": it["name"] + (f" ({', '.join(args)})" if args else ""), "args": args})
    elif kind == "script":
        s = scripts.get(step.get("script_id"))
        if not s:
            raise ApiError(400, "unknown script")
        out.append({"type": "script", "name": s["name"], "shell": s["shell"], "body": s["body"]})
    elif kind == "profile":
        p = profiles.get(step.get("profile_id"))
        if not p:
            raise ApiError(400, "unknown profile")
        entries = norm_apps(json.loads(p["apps"]))
        setup = json.loads(p["setup"] or "[]") if "setup" in p.keys() else []
        if [x for x in setup if x.get("id") == "restore-point"]:  # a restore point only helps if it comes first
            out += resolve_step({"type": "setup", "items": [x for x in setup if x.get("id") == "restore-point"]}, device, catalog, scripts, profiles)
        if entries:
            out += resolve_step({"type": "install", "apps": [e["key"] for e in entries],
                                 "versions": {e["key"]: e["version"] for e in entries if e["version"]}}, device, catalog, scripts, profiles)
        rest = [x for x in setup if x.get("id") != "restore-point"]
        if rest:
            out += resolve_step({"type": "setup", "items": rest}, device, catalog, scripts, profiles)
        for sid in json.loads(p["script_ids"]):
            if sid in scripts:
                out += resolve_step({"type": "script", "script_id": sid}, device, catalog, scripts, profiles)
    else:
        raise ApiError(400, f"unknown step type: {kind}")
    return out


def plan_batches(n):
    """Canary first (~10%), then ~40%, then the rest. Sizes sum to n."""
    first = max(1, math.ceil(n * 0.1))
    second = min(n - first, math.ceil(n * 0.4))
    return [s for s in (first, second, n - first - second) if s > 0]


# ---------------------------------------------------------------- auth / account handlers
def new_session(db, account_id):
    db.execute("DELETE FROM sessions WHERE created<?", (time.time() - SESSION_TTL,))
    tok = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions VALUES(?,?,?)", (tok, account_id, time.time()))
    return tok


def h_register(ctx, body):
    if not registration_open(ctx.db):
        raise ApiError(403, "registration is disabled on this server")
    email, pw = need(body, "email", "password")
    email = email.strip().lower()
    if len(pw) < 8:
        raise ApiError(400, "password must be at least 8 characters")
    salt = os.urandom(16)
    try:
        cur = ctx.db.execute("INSERT INTO accounts(email,salt,pw,created) VALUES(?,?,?,?)",
                             (email, salt, hash_pw(pw, salt), time.time()))
    except sqlite3.IntegrityError:
        raise ApiError(409, "account already exists")
    audit(ctx.db, cur.lastrowid, email, "account.create")
    return {"token": new_session(ctx.db, cur.lastrowid), "email": email}


def h_login(ctx, body):  # noqa: C901
    email, pw = need(body, "email", "password")
    row = ctx.db.execute("SELECT * FROM accounts WHERE email=?", (email.strip().lower(),)).fetchone()
    salt = row["salt"] if row else b"\0" * 16
    ok = hmac.compare_digest(hash_pw(pw, salt), row["pw"] if row else b"x")
    if not (row and ok):
        raise ApiError(401, "invalid email or password")
    audit(ctx.db, row["id"], row["email"], "login")
    return {"token": new_session(ctx.db, row["id"]), "email": row["email"]}


def h_info(ctx, body):
    return {"home": False, "lite": False, "registration": registration_open(ctx.db), "version": VERSION}


# ---------------------------------------------------------------- catalog / apps
def h_catalog(ctx, body):
    return list(full_catalog(ctx.db, ctx.account).values())


def h_packs(ctx, body):
    return PACKS


def h_icons(ctx, body):
    d = ROOT / "web" / "icons"
    return sorted(p.stem for p in d.glob("*.svg")) if d.is_dir() else []


def h_add_app(ctx, body):
    key, name = need(body, "key", "name")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", key):
        raise ApiError(400, "key must be lowercase letters, digits, . _ -")
    if key in {a["key"] for a in BUILTIN_CATALOG}:
        raise ApiError(409, "key collides with a built-in app")
    app = {"key": key, "name": name, "category": body.get("category") or "Custom"}
    for m in MANAGERS:
        if body.get(m):
            if not SAFE_ID.match(str(body[m])):
                raise ApiError(400, f"invalid {m} package id (letters, digits and . _ + @ / - only)")
            app[m] = str(body[m])
    if body.get("match"):
        app["match"] = [str(x) for x in body["match"]][:10]
    if not any(m in app for m in MANAGERS):
        raise ApiError(400, "give at least one of: winget, brew, apt")
    ctx.db.execute("INSERT OR REPLACE INTO custom_apps VALUES(?,?,?)", (ctx.account, key, json.dumps(app)))
    audit(ctx.db, ctx.account, ctx.actor, "app.add", key)
    return app


def h_del_app(ctx, body, key):
    ctx.db.execute("DELETE FROM custom_apps WHERE account_id=? AND key=?", (ctx.account, str(key)))
    return {}


# ---------------------------------------------------------------- devices
def device_view(r, assigns, catalog):
    inv = json.loads(r["inventory"] or "{}")
    mgr = r["manager"]
    have, outdated, held, versions, available = [], [], [], {}, {}
    status = catalog_status(r["inventory"], mgr, catalog)
    for key, app in catalog.items():
        st = status[key]
        if st["installed"]:
            have.append(key)
            if st["version"]:
                versions[key] = st["version"]
        if st["upgradable"]:
            outdated.append(key)
            available[key] = st["available"]
        if st["held"]:
            held.append(key)
    want = desired_keys(assigns, r)
    missing = []
    for k in sorted(want):
        app = catalog.get(k)
        if not app or not app.get(mgr):
            continue
        st, ver = status[k], want[k]["version"]
        if not st["installed"]:
            missing.append(app["name"] + (f" {ver}" if ver else ""))
        elif ver and st["version"] and cmp_versions(st["version"], ver) != 0:
            missing.append(f"{app['name']} {ver} (has {st['version']})")
    return {"id": r["id"], "name": r["name"], "os": r["os"], "manager": mgr, "tags": json.loads(r["tags"] or "[]"),
            "last_seen": r["last_seen"], "online": is_online(r), "agent_version": r["agent_version"],
            "have": have, "outdated": outdated, "held": held, "versions": versions, "available": available,
            "n_installed": len(inv.get("installed", {})), "n_upgradable": len(inv.get("upgradable", {})),
            "managed": bool(want), "missing": missing, "sysinfo": json.loads(r["sysinfo"] or "{}"),
            "notes": r["notes"] or "", "settings": json.loads(r["settings"] or "{}"), "meta": json.loads(r["meta"] or "{}"),
            "vulns": device_vulns(DB_LOCAL.db, r, catalog, status) if getattr(DB_LOCAL, "db", None) else {},
            "created": r["created"]}


DB_LOCAL = threading.local()  # lets device_view reach the request's connection for the CVE cache


def h_devices(ctx, body):
    assigns, catalog = load_assignments(ctx.db, ctx.account), full_catalog(ctx.db, ctx.account)
    return [device_view(r, assigns, catalog) for r in ctx.db.execute(
        "SELECT * FROM devices WHERE account_id=? ORDER BY name", (ctx.account,))]


def h_update_device(ctx, body, did):
    if not ctx.db.execute("SELECT 1 FROM devices WHERE id=? AND account_id=?", (did, ctx.account)).fetchone():
        raise ApiError(404, "device not found")
    if "name" in body and body["name"]:
        ctx.db.execute("UPDATE devices SET name=? WHERE id=? AND account_id=?", (str(body["name"])[:80], did, ctx.account))
    if "notes" in body:
        ctx.db.execute("UPDATE devices SET notes=? WHERE id=? AND account_id=?", (str(body["notes"] or "")[:1000], did, ctx.account))
    if "settings" in body:
        raw = body["settings"] if isinstance(body["settings"], dict) else {}
        settings = {}
        w = raw.get("maintenance")
        if w:
            if not isinstance(w, dict) or _hhmm(w.get("start")) is None or _hhmm(w.get("end")) is None:
                raise ApiError(400, "maintenance window needs start and end like 22:00")
            settings["maintenance"] = {"start": w["start"], "end": w["end"]}
        ctx.db.execute("UPDATE devices SET settings=? WHERE id=? AND account_id=?", (json.dumps(settings), did, ctx.account))
        audit(ctx.db, ctx.account, ctx.actor, "device.settings", f"{did}: {settings or 'cleared'}")
    if "meta" in body:
        raw = body["meta"] if isinstance(body["meta"], dict) else {}
        meta = {k: str(raw.get(k) or "").strip()[:200] for k in META_FIELDS if str(raw.get(k) or "").strip()}
        if meta.get("status") and meta["status"] not in DEVICE_STATUSES:
            raise ApiError(400, "status must be one of " + ", ".join(DEVICE_STATUSES))
        custom = []
        for c in (raw.get("custom") or [])[:40]:
            k, v = str((c or {}).get("key") or "").strip()[:60], str((c or {}).get("value") or "").strip()[:500]
            if k:
                custom.append({"key": k, "value": v})
        if custom:
            meta["custom"] = custom
        ctx.db.execute("UPDATE devices SET meta=? WHERE id=? AND account_id=?", (json.dumps(meta), did, ctx.account))
        audit(ctx.db, ctx.account, ctx.actor, "device.record", f"{did}: {', '.join(sorted(meta)) or 'cleared'}")
    if "tags" in body:
        ctx.db.execute("UPDATE devices SET tags=? WHERE id=? AND account_id=?",
                       (json.dumps(clean_tags(body["tags"])), did, ctx.account))
        audit(ctx.db, ctx.account, ctx.actor, "device.tags", f"{did}: {body['tags']}")
        dev = ctx.db.execute("SELECT * FROM devices WHERE id=?", (did,)).fetchone()
        if dev:
            maybe_reconcile(ctx.db, ctx.account, dev)
    return {}


def h_del_device(ctx, body, did):
    if not ctx.db.execute("SELECT 1 FROM devices WHERE id=? AND account_id=?", (did, ctx.account)).fetchone():
        raise ApiError(404, "device not found")
    ctx.db.execute("DELETE FROM jobs WHERE device_id=? AND account_id=?", (did, ctx.account))
    ctx.db.execute("DELETE FROM presence WHERE device_id=?", (did,))
    ctx.db.execute("DELETE FROM devices WHERE id=? AND account_id=?", (did, ctx.account))
    audit(ctx.db, ctx.account, ctx.actor, "device.remove", str(did))
    return {}


def h_enroll_code(ctx, body):
    """One-time code (15 min) by default; {reusable:true} makes a long-lived key for images/automation."""
    reusable = bool(body.get("reusable"))
    tags = clean_tags(body.get("tags") or [])
    code = secrets.token_hex(16).upper() if reusable else secrets.token_hex(4).upper()
    ctx.db.execute("DELETE FROM enroll_codes WHERE expires<?", (time.time(),))
    ttl = 10 * 365 * 86400 if reusable else ENROLL_TTL
    ctx.db.execute("INSERT INTO enroll_codes VALUES(?,?,?,?,?)",
                   (code, ctx.account, time.time() + ttl, int(reusable), json.dumps(tags)))
    audit(ctx.db, ctx.account, ctx.actor, "enroll.key" if reusable else "enroll.code", f"tags={tags}")
    return {"code": code, "expires_in": ttl, "reusable": reusable}


# ---------------------------------------------------------------- scripts / profiles / assignments
def h_list_scripts(ctx, body):
    return [dict(r) for r in ctx.db.execute(
        "SELECT id,name,shell,body FROM scripts WHERE account_id=? ORDER BY name", (ctx.account,))]


def h_add_script(ctx, body):
    name, shell, text = need(body, "name", "shell", "body")
    if shell not in ("powershell", "bash", "cmd"):
        raise ApiError(400, "shell must be powershell, bash or cmd")
    cur = ctx.db.execute("INSERT INTO scripts(account_id,name,shell,body) VALUES(?,?,?,?)", (ctx.account, name, shell, text))
    audit(ctx.db, ctx.account, ctx.actor, "script.add", name)
    return {"id": cur.lastrowid}


def h_del_script(ctx, body, sid):
    ctx.db.execute("DELETE FROM scripts WHERE id=? AND account_id=?", (sid, ctx.account))
    audit(ctx.db, ctx.account, ctx.actor, "script.delete", str(sid))
    return {}


def norm_setup(items):
    """[{id, args?}] with known ids and valid KB numbers only."""
    out = []
    for it in items or []:
        if isinstance(it, str):
            it = {"id": it}
        if not isinstance(it, dict) or it.get("id") not in SETUP:
            raise ApiError(400, f"unknown setup action: {it}")
        args = [str(a).strip().upper() for a in it.get("args") or []]
        args = [a if a.startswith("KB") else "KB" + a for a in args]
        bad = [a for a in args if not SAFE_KB.match(a)]
        if bad:
            raise ApiError(400, f"'{bad[0]}' is not a KB number like KB5066835")
        if SETUP[it["id"]].get("arg") == "kb" and not args:
            raise ApiError(400, f"{SETUP[it['id']]['name']} needs at least one KB number")
        out.append({"id": it["id"], **({"args": args} if args else {})})
    return out


def profile_view(r):
    return {"id": r["id"], "name": r["name"], "description": r["description"] or "", "apps": norm_apps(json.loads(r["apps"])),
            "script_ids": json.loads(r["script_ids"]), "setup": json.loads(r["setup"] or "[]")}


def h_list_profiles(ctx, body):
    return [profile_view(r) for r in ctx.db.execute("SELECT * FROM profiles WHERE account_id=? ORDER BY name", (ctx.account,))]


def h_setup(ctx, body):
    return list(SETUP.values())


def h_add_profile(ctx, body):
    (name,) = need(body, "name")
    apps, sids, setup = norm_apps(body.get("apps")), body.get("script_ids") or [], norm_setup(body.get("setup"))
    cur = ctx.db.execute("INSERT INTO profiles(account_id,name,apps,script_ids,setup,description) VALUES(?,?,?,?,?,?)",
                         (ctx.account, name, json.dumps(apps), json.dumps(sids), json.dumps(setup), str(body.get("description") or "")[:500]))
    audit(ctx.db, ctx.account, ctx.actor, "profile.add", name)
    return {"id": cur.lastrowid}


def h_update_profile(ctx, body, pid):
    row = ctx.db.execute("SELECT * FROM profiles WHERE id=? AND account_id=?", (pid, ctx.account)).fetchone()
    if not row:
        raise ApiError(404, "profile not found")
    ctx.db.execute("UPDATE profiles SET name=?, apps=?, script_ids=?, setup=?, description=? WHERE id=?",
                   (body.get("name") or row["name"], json.dumps(norm_apps(body["apps"]) if "apps" in body else json.loads(row["apps"])),
                    json.dumps(body.get("script_ids", json.loads(row["script_ids"]))),
                    json.dumps(norm_setup(body["setup"]) if "setup" in body else json.loads(row["setup"] or "[]")),
                    str(body.get("description", row["description"] or ""))[:500], pid))
    audit(ctx.db, ctx.account, ctx.actor, "profile.update", str(pid))
    return {}


def h_del_profile(ctx, body, pid):
    ctx.db.execute("DELETE FROM assignments WHERE profile_id=? AND account_id=?", (pid, ctx.account))
    ctx.db.execute("DELETE FROM profiles WHERE id=? AND account_id=?", (pid, ctx.account))
    audit(ctx.db, ctx.account, ctx.actor, "profile.delete", str(pid))
    return {}


def h_list_assignments(ctx, body):
    return [{"id": r["id"], "tag": r["tag"], "profile_id": r["profile_id"], "auto_update": bool(r["auto_update"])}
            for r in ctx.db.execute("SELECT * FROM assignments WHERE account_id=? ORDER BY id", (ctx.account,))]


def h_add_assignment(ctx, body):
    """Keep devices with <tag> (or 'all') in sync with a profile's apps."""
    tag, pid = need(body, "tag", "profile_id")
    tag = str(tag).strip().lower()
    if tag != "all":
        clean_tags([tag])
    if not ctx.db.execute("SELECT 1 FROM profiles WHERE id=? AND account_id=?", (pid, ctx.account)).fetchone():
        raise ApiError(404, "profile not found")
    cur = ctx.db.execute("INSERT INTO assignments(account_id,tag,profile_id,auto_update) VALUES(?,?,?,?)",
                         (ctx.account, tag, pid, int(bool(body.get("auto_update")))))
    audit(ctx.db, ctx.account, ctx.actor, "assignment.add", f"tag={tag} profile={pid}")
    for dev in ctx.db.execute("SELECT * FROM devices WHERE account_id=?", (ctx.account,)).fetchall():
        maybe_reconcile(ctx.db, ctx.account, dev)
    return {"id": cur.lastrowid}


def h_del_assignment(ctx, body, aid):
    ctx.db.execute("DELETE FROM assignments WHERE id=? AND account_id=?", (aid, ctx.account))
    audit(ctx.db, ctx.account, ctx.actor, "assignment.delete", str(aid))
    return {}


def h_audit(ctx, body):
    return [dict(r) for r in ctx.db.execute(
        "SELECT ts,actor,action,detail FROM audit WHERE account_id=? ORDER BY id DESC LIMIT 200", (ctx.account,))]


# ---------------------------------------------------------------- jobs
def h_create_jobs(ctx, body):
    """body: {device_ids?:[..], tags?:[..], steps:[..], title?, rollout?:bool, max_failure_pct?:int}"""
    return create_jobs(ctx.db, ctx.account, ctx.actor, body)


def create_jobs(db, account, actor, body, source="manual"):
    (steps,) = need(body, "steps")
    devs = {}
    for r in db.execute("SELECT * FROM devices WHERE account_id=?", (account,)):
        if r["id"] in (body.get("device_ids") or []) or dev_tags(r) & set(body.get("tags") or []):
            devs[r["id"]] = r
    missing = set(body.get("device_ids") or []) - set(devs)
    if missing:
        raise ApiError(404, f"device not found: {sorted(missing)}")
    if not devs:
        raise ApiError(400, "no matching devices")
    catalog = full_catalog(db, account)
    scripts = {r["id"]: dict(r) for r in db.execute("SELECT * FROM scripts WHERE account_id=?", (account,))}
    profiles = {r["id"]: dict(r) for r in db.execute("SELECT * FROM profiles WHERE account_id=?", (account,))}
    order = sorted(devs.values(), key=lambda d: (not is_online(d), d["id"]))  # online devices go first (canary)
    rollout = bool(body.get("rollout")) and len(order) > 1
    rid = secrets.token_hex(6) if rollout else None
    batch_of = []
    if rollout:
        for i, size in enumerate(plan_batches(len(order))):
            batch_of += [i] * size
    title = body.get("title") or ", ".join(str(s.get("type")) for s in steps)
    max_fail = int(body.get("max_failure_pct", 20))
    ids = []
    for i, dev in enumerate(order):
        resolved = []
        for s in steps:
            resolved += resolve_step(s, dev, catalog, scripts, profiles)
        cur = db.execute(
            "INSERT INTO jobs(account_id,device_id,title,steps,status,created,rollout_id,batch,rollout_max_fail,source) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (account, dev["id"], title, json.dumps(resolved), "queued", time.time(), rid, batch_of[i] if rollout else 0, max_fail, source))
        ids.append(cur.lastrowid)
        queue_notify(("d", dev["id"]))
    audit(db, account, actor, "job.create",
          f"{title} on {len(order)} device(s)" + (f", staged rollout {plan_batches(len(order))}" if rollout else ""))
    return {"job_ids": ids, "rollout_id": rid, "batches": plan_batches(len(order)) if rollout else None}


def job_steps(r):
    """Planned steps merged with the status the agent reported while running (so the UI can show progress per app)."""
    prog = {p["i"]: p for p in json.loads(r["progress"] or "[]")}
    out = []
    for i, st in enumerate(json.loads(r["steps"])):
        p = prog.get(i, {})
        if p.get("status"):
            status = p["status"]
            if status == "running" and r["status"] in ("done", "failed", "cancelled"):
                status = "done" if r["status"] == "done" else "unknown"  # a last update was lost; don't leave a spinner on a finished job
        elif st.get("type") == "skip":
            status = "skipped"
        elif r["status"] == "done":
            status = "done"
        elif r["status"] == "failed":
            status = "unknown"  # an older agent that didn't report per-step results
        else:
            status = "queued"
        out.append({"key": st.get("key", ""), "app": "everything" if st.get("all") else (st.get("app") or st.get("name") or ""),
                    "type": st.get("type", ""), "version": st.get("version", ""), "status": status,
                    "hint": p.get("hint") or (st.get("reason", "") if st.get("type") == "skip" else "")})
    return out


def job_view(r):
    return {"id": r["id"], "device_id": r["device_id"], "title": r["title"], "status": r["status"], "log": r["log"],
            "created": r["created"], "started": r["started"], "finished": r["finished"], "source": r["source"],
            "rollout_id": r["rollout_id"], "batch": r["batch"], "steps": job_steps(r)}


def h_jobs(ctx, body):
    q, args = "SELECT * FROM jobs WHERE account_id=?", [ctx.account]
    if ctx.query.get("device_id"):
        q += " AND device_id=?"
        args.append(int(ctx.query["device_id"]))
    return [job_view(r) for r in ctx.db.execute(q + " ORDER BY id DESC LIMIT 100", args)]


def h_cancel_job(ctx, body, jid):
    ctx.db.execute("UPDATE jobs SET status='cancelled', finished=? WHERE id=? AND account_id=? AND status IN ('queued','halted')",
                   (time.time(), jid, ctx.account))
    return {}


def evaluate_rollout(db, rid, max_fail, account):
    rows = db.execute("SELECT status FROM jobs WHERE rollout_id=?", (rid,)).fetchall()
    fin = [r["status"] for r in rows if r["status"] in ("done", "failed")]
    if fin and fin.count("failed") * 100 / len(fin) > max_fail:
        n = db.execute("UPDATE jobs SET status='halted', finished=? WHERE rollout_id=? AND status='queued'",
                       (time.time(), rid)).rowcount
        if n:
            audit(db, account, "system", "rollout.halted", f"{rid}: {fin.count('failed')} failed, {n} job(s) not started")


# ---------------------------------------------------------------- scheduled updates
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def h_list_schedules(ctx, body):
    return [{"id": r["id"], "tag": r["tag"], "time": f"{r['hour']:02d}:{r['minute']:02d}", "days": json.loads(r["days"]),
             "rollout": bool(r["rollout"])} for r in ctx.db.execute("SELECT * FROM schedules WHERE account_id=? ORDER BY id", (ctx.account,))]


def h_add_schedule(ctx, body):
    """Update everything on devices with <tag> (or 'all') at HH:MM server time, on the given weekdays (empty = daily)."""
    tag, at = need(body, "tag", "time")
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(at))
    if not m:
        raise ApiError(400, "time must look like 03:00")
    days = [str(d).lower() for d in (body.get("days") or [])]
    if any(d not in DAYS for d in days):
        raise ApiError(400, "days must be from: " + ", ".join(DAYS))
    tag = str(tag).strip().lower()
    if tag != "all":
        clean_tags([tag])
    cur = ctx.db.execute("INSERT INTO schedules(account_id,tag,hour,minute,days,rollout) VALUES(?,?,?,?,?,?)",
                         (ctx.account, tag, int(m.group(1)), int(m.group(2)), json.dumps(days), int(body.get("rollout", True))))
    audit(ctx.db, ctx.account, ctx.actor, "schedule.add", f"tag={tag} at {at} days={days or 'daily'}")
    return {"id": cur.lastrowid}


def h_del_schedule(ctx, body, sid):
    ctx.db.execute("DELETE FROM schedules WHERE id=? AND account_id=?", (sid, ctx.account))
    audit(ctx.db, ctx.account, ctx.actor, "schedule.delete", str(sid))
    return {}


def run_due_schedules(now=None):
    """Start 'update everything' jobs for schedules whose time has come today. Safe to call often; each runs once a day.
    A schedule still fires up to 6 hours late, so a short server outage doesn't skip a night's updates."""
    now = now or datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    started = 0
    db = connect()
    try:
        for sc in db.execute("SELECT * FROM schedules").fetchall():
            due = now.replace(hour=sc["hour"], minute=sc["minute"], second=0, microsecond=0)
            days = json.loads(sc["days"])
            if sc["last_run"] == today or now < due or (now - due).total_seconds() > 6 * 3600:
                continue
            if days and DAYS[now.weekday()] not in days:
                continue
            db.execute("UPDATE schedules SET last_run=? WHERE id=?", (today, sc["id"]))
            try:
                create_jobs(db, sc["account_id"], "system", {"tags": [sc["tag"]], "steps": [{"type": "upgrade", "apps": "all"}],
                                                             "title": "Scheduled update", "rollout": bool(sc["rollout"])}, source="schedule")
                started += 1
            except ApiError:
                pass  # no devices with that tag right now
        db.commit()
        flush_notify()
    finally:
        db.close()
    return started


def prune_old(db):
    """Keep the database small: drop finished jobs older than the retention setting, audit entries older than a year."""
    days = int(get_setting(db, "retention_days", 90))
    db.execute("DELETE FROM jobs WHERE finished IS NOT NULL AND finished<? AND status IN ('done','failed','cancelled','halted')",
               (time.time() - days * 86400,))
    db.execute("DELETE FROM audit WHERE ts<?", (time.time() - 365 * 86400,))
    db.execute("DELETE FROM events WHERE ts<?", (time.time() - days * 86400,))
    db.execute("DELETE FROM presence WHERE slot<?", (int((time.time() - 31 * 86400) // PRESENCE_BUCKET),))


def watch_presence(db):
    """Turn last_seen into events: a device that stops checking in goes offline, one that comes back is online again."""
    for d in db.execute("SELECT id, account_id, name, last_seen, was_online FROM devices").fetchall():
        on = is_online(d)
        if on != bool(d["was_online"]):
            db.execute("UPDATE devices SET was_online=? WHERE id=?", (int(on), d["id"]))
            event(db, d["account_id"], "info" if on else "warning", "device.online" if on else "device.offline",
                  f"{d['name']} is {'back online' if on else 'offline (no check-in for ' + str(ONLINE_WINDOW) + ' s)'}", d["id"])
            queue_notify(d["account_id"])


def scheduler_loop():
    last_prune = last_cve = 0
    while True:
        try:
            run_due_schedules()
            db = connect()
            try:
                watch_presence(db)
                db.commit()
                flush_notify()
            finally:
                db.close()
            if time.time() - last_cve > 600:
                last_cve = time.time()
                threading.Thread(target=refresh_cves, daemon=True).start()
            if time.time() - last_prune > 3600:
                db = connect()
                try:
                    prune_old(db)
                    db.commit()
                finally:
                    db.close()
                last_prune = time.time()
        except Exception as e:  # noqa: BLE001
            log(logging.ERROR, "scheduler error", error=str(e))
        time.sleep(30)


# ---------------------------------------------------------------- settings & overview
def h_get_settings(ctx, body):
    return {"registration": registration_open(ctx.db), "poll_interval": poll_interval(ctx.db),
            "retention_days": int(get_setting(ctx.db, "retention_days", 90)), "is_admin": is_admin(ctx.db, ctx.account),
            "server_time": datetime.datetime.now().isoformat(timespec="seconds"), "timezone": time.tzname[0],
            "version": VERSION, "accounts": ctx.db.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"],
            "metrics": bool(get_setting(ctx.db, "metrics_token_hash")), "cve_checks": bool(get_setting(ctx.db, "cve_checks", True)),
            "cve_env_off": bool(os.environ.get("OPENITE_NO_CVE")), "nvd_key": bool(os.environ.get("OPENITE_NVD_API_KEY"))}


def h_put_settings(ctx, body):
    if not is_admin(ctx.db, ctx.account):
        raise ApiError(403, "only the first account (the administrator) can change server settings")
    if "registration" in body:
        set_setting(ctx.db, "registration", bool(body["registration"]))
    if "poll_interval" in body:
        v = int(body["poll_interval"])
        if not 5 <= v <= 300:
            raise ApiError(400, "poll_interval must be 5-300 seconds")
        set_setting(ctx.db, "poll_interval", v)
    if "cve_checks" in body:
        set_setting(ctx.db, "cve_checks", bool(body["cve_checks"]))
    if "retention_days" in body:
        v = int(body["retention_days"])
        if not 7 <= v <= 3650:
            raise ApiError(400, "retention_days must be 7-3650")
        set_setting(ctx.db, "retention_days", v)
    audit(ctx.db, ctx.account, ctx.actor, "settings.update", json.dumps({k: body[k] for k in body if k in ("registration", "poll_interval", "retention_days", "cve_checks")}))
    return {}


def h_overview(ctx, body):
    """One-screen fleet summary: health, what needs attention, where updates are pending."""
    assigns, catalog = load_assignments(ctx.db, ctx.account), full_catalog(ctx.db, ctx.account)
    rows = ctx.db.execute("SELECT * FROM devices WHERE account_id=?", (ctx.account,)).fetchall()
    views = [device_view(r, assigns, catalog) for r in rows]
    now = time.time()
    by_os, pending, attention = {}, {}, []
    ram_mb = 0
    for v in views:
        si = v["sysinfo"] or {}
        label = (si.get("os") or v["os"] or "unknown").split(" ")[0:3]
        by_os[" ".join(label)] = by_os.get(" ".join(label), 0) + 1
        ram_mb += si.get("mem_total_mb") or 0
        for k in v["outdated"]:
            pending[k] = pending.get(k, 0) + 1
        if not v["online"] and v["last_seen"] and now - v["last_seen"] > 86400:
            attention.append({"id": v["id"], "name": v["name"], "reason": "offline for over a day"})
        free, total = si.get("disk_free_gb") or 0, si.get("disk_total_gb") or 0
        if total and (free < 5 or (free < total * 0.1 and free < 50)):  # small in absolute terms, not just a percentage of a huge disk
            attention.append({"id": v["id"], "name": v["name"], "reason": f"low disk space ({si['disk_free_gb']} GB free)"})
        if v["managed"] and v["missing"]:
            attention.append({"id": v["id"], "name": v["name"], "reason": "out of sync: " + ", ".join(v["missing"][:3])})
    jobs = {}
    for r in ctx.db.execute("SELECT status, COUNT(*) AS n FROM jobs WHERE account_id=? AND created>? GROUP BY status", (ctx.account, now - 86400)):
        jobs[r["status"]] = r["n"]
    failed = [{"id": r["id"], "device_id": r["device_id"], "title": r["title"], "finished": r["finished"]} for r in ctx.db.execute(
        "SELECT id, device_id, title, finished FROM jobs WHERE account_id=? AND status='failed' ORDER BY id DESC LIMIT 5", (ctx.account,))]
    top = sorted(pending.items(), key=lambda kv: -kv[1])[:8]
    return {"devices": len(views), "online": sum(1 for v in views if v["online"]),
            "with_updates": sum(1 for v in views if v["outdated"]), "managed": sum(1 for v in views if v["managed"]),
            "by_os": sorted(({"name": k, "count": n} for k, n in by_os.items()), key=lambda x: -x["count"]),
            "pending": [{"key": k, "name": catalog[k]["name"], "count": n} for k, n in top if k in catalog],
            "attention": attention[:500], "jobs_24h": jobs, "recent_failed": failed, "ram_total_gb": round(ram_mb / 1024)}


# ---------------------------------------------------------------- known vulnerabilities (CVE) from NVD
# Mirrors cmd/openite/vuln.go. The server downloads each product's CVE list once a day (only "vendor:product" leaves the
# server) and matches it against every installed version locally. OPENITE_NO_CVE=1 or the admin setting turns it off.
NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
CVE_TTL = 86400
_CVE_MEM = {}  # product -> (fetched, cves)
_CVE_STATE = {"busy": False, "error": "", "last": 0}
_CVE_SUMMARY = {}
_VER_SPLIT = re.compile(r"[.\-_+]")


def _ver_parts(v):
    return [int(x) if x.isdigit() else x for x in _VER_SPLIT.split(str(v).lower())]


def ver_cmp(a, b):
    pa, pb = _ver_parts(a), _ver_parts(b)
    for x, y in zip(pa, pb):
        if x != y:
            if type(x) is not type(y):
                x, y = str(x), str(y)
            return -1 if x < y else 1
    return (len(pa) > len(pb)) - (len(pa) < len(pb))


def _comparable(a, b):
    x, y = _VER_SPLIT.split(str(a), 1)[0], _VER_SPLIT.split(str(b), 1)[0]
    if not (x.isdigit() and y.isdigit()):
        return True
    return (int(x) >= 1000) == (int(y) >= 1000)


def cve_affects(m, v):
    if m["v"] not in ("*", "-"):
        return ver_cmp(m["v"], v) == 0
    if not (m.get("e") or m.get("ei")):
        return False  # "any version" with no range: too vague to count
    for b in (m.get("s"), m.get("si"), m.get("e"), m.get("ei")):
        if b and not _comparable(b, v):
            return False  # a date or build stamp, not the same numbering as the release
    if m.get("s") and ver_cmp(v, m["s"]) < 0 or m.get("si") and ver_cmp(v, m["si"]) <= 0:
        return False
    if m.get("e") and ver_cmp(v, m["e"]) > 0 or m.get("ei") and ver_cmp(v, m["ei"]) >= 0:
        return False
    return True


def severity(score):
    return "CRITICAL" if score >= 9 else "HIGH" if score >= 7 else "MEDIUM" if score >= 4 else "LOW" if score > 0 else "UNKNOWN"


def clean_version(v):
    v = str(v or "").strip().lstrip("<>= ").strip()
    return re.split(r"[ ~]", v, 1)[0] if v else ""


def cve_summary(cves, version):
    version = clean_version(version)
    if not cves and cves != [] or not version or version.lower() == "unknown":
        return None
    hits = [e for e in cves if any(cve_affects(m, version) for m in e["m"])]
    hits.sort(key=lambda e: (not e.get("kev"), -e["score"]))
    top = [{k: v for k, v in e.items() if k != "m"} for e in hits[:15]]
    mx = max((e["score"] for e in hits), default=0)
    return {"count": len(hits), "max": mx, "sev": severity(mx), "kev": sum(1 for e in hits if e.get("kev")), "version": version, "top": top}


def _nvd_entry(c, vp):
    ms = []
    for cfg in c.get("configurations") or []:
        for n in cfg.get("nodes") or []:
            for m in n.get("cpeMatch") or []:
                p = m.get("criteria", "").split(":")
                if m.get("vulnerable") and len(p) > 5 and p[3] + ":" + p[4] == vp:
                    ms.append({k: v for k, v in (("v", p[5]), ("s", m.get("versionStartIncluding")), ("si", m.get("versionStartExcluding")),
                                                 ("e", m.get("versionEndIncluding")), ("ei", m.get("versionEndExcluding"))) if v})
    if not ms:
        return None
    met = c.get("metrics") or {}
    cv = (met.get("cvssMetricV31") or met.get("cvssMetricV30") or [{}])[0].get("cvssData") or {}
    score = cv.get("baseScore") or ((met.get("cvssMetricV2") or [{}])[0].get("cvssData") or {}).get("baseScore") or 0
    desc = next((d["value"] for d in c.get("descriptions") or [] if d.get("lang") == "en"), "")
    return {"id": c["id"], "score": score, "sev": cv.get("baseSeverity") or severity(score), "kev": bool(c.get("cisaExploitAdd")),
            "pub": (c.get("published") or "")[:10], "sum": desc[:297] + "..." if len(desc) > 300 else desc, "m": ms}


_NVD_LAST = [0.0]


def nvd_fetch(vp):
    key = os.environ.get("OPENITE_NVD_API_KEY", "")
    gap = 0.7 if key else 6.5  # NVD asks key-less clients for at most 5 requests per 30 seconds
    out, start = [], 0
    while True:
        time.sleep(max(0, _NVD_LAST[0] + gap - time.time()))
        q = urllib.parse.urlencode({"virtualMatchString": "cpe:2.3:a:" + vp, "resultsPerPage": 2000, "startIndex": start})
        req = urllib.request.Request(f"{NVD_URL}?{q}", headers={"User-Agent": "openite-server/" + VERSION, **({"apiKey": key} if key else {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read())
        finally:
            _NVD_LAST[0] = time.time()
        out += [e for e in (_nvd_entry(v["cve"], vp) for v in d.get("vulnerabilities") or []) if e]
        start += d.get("resultsPerPage") or 0
        if not d.get("resultsPerPage") or start >= d.get("totalResults", 0):
            return out


def cve_product(db, vp):
    """Cached CVE list for vendor:product, or None if never fetched."""
    hit = _CVE_MEM.get(vp)
    r = db.execute("SELECT fetched, data FROM cve_products WHERE product=?", (vp,)).fetchone()
    if r and (not hit or hit[0] != r["fetched"]):
        hit = _CVE_MEM[vp] = (r["fetched"], json.loads(r["data"]))
    return hit[1] if hit else None


def cve_enabled(db):
    return not os.environ.get("OPENITE_NO_CVE") and bool(get_setting(db, "cve_checks", True))


def device_vulns(db, r, catalog, status):
    if not cve_enabled(db):
        return {}
    out = {}
    for key, st in status.items():
        app = catalog.get(key) or {}
        if app.get("cpe") and st["installed"] and st["version"]:
            cves = cve_product(db, app["cpe"])
            if cves is not None:
                mk = (app["cpe"], _CVE_MEM[app["cpe"]][0], st["version"])  # same product data + version = same answer
                if mk not in _CVE_SUMMARY:
                    if len(_CVE_SUMMARY) > 50000:
                        _CVE_SUMMARY.clear()
                    _CVE_SUMMARY[mk] = cve_summary(cves, st["version"])
                if _CVE_SUMMARY[mk]:
                    out[key] = _CVE_SUMMARY[mk]
    return out


def refresh_cves():
    """Download CVE lists for every product installed somewhere in the fleet, oldest first. Runs on the scheduler thread."""
    db = connect()
    try:
        if not cve_enabled(db) or _CVE_STATE["busy"]:
            return
        need = set()
        for a in db.execute("SELECT id FROM accounts").fetchall():
            catalog = full_catalog(db, a["id"])
            for r in db.execute("SELECT inventory, manager FROM devices WHERE account_id=?", (a["id"],)):
                for key, st in catalog_status(r["inventory"], r["manager"], catalog).items():
                    if st["installed"] and catalog[key].get("cpe"):
                        need.add(catalog[key]["cpe"])
        fetched = {r["product"]: r["fetched"] for r in db.execute("SELECT product, fetched FROM cve_products")}
        stale = sorted((p for p in need if time.time() - fetched.get(p, 0) > CVE_TTL), key=lambda p: fetched.get(p, 0))
        if not stale:
            return
        _CVE_STATE.update(busy=True, error="")
        for vp in stale:
            try:
                data = nvd_fetch(vp)
            except Exception as e:  # noqa: BLE001
                _CVE_STATE["error"] = f"Could not reach the vulnerability database (NVD): {e}"
                log(logging.WARNING, "CVE download failed", product=vp, error=str(e))
                break
            db.execute("INSERT OR REPLACE INTO cve_products VALUES(?,?,?)", (vp, time.time(), json.dumps(data)))
            db.commit()
            log(logging.INFO, f"CVE list updated for {vp}", cves=len(data))
        _CVE_STATE["last"] = time.time()
        for a in db.execute("SELECT id FROM accounts").fetchall():
            BROKER.notify(a["id"])
    finally:
        _CVE_STATE["busy"] = False
        db.close()


def h_vulns(ctx, body):
    """Fleet view: every vulnerable app version, worst first, with the devices that have it."""
    assigns, catalog = load_assignments(ctx.db, ctx.account), full_catalog(ctx.db, ctx.account)
    rows = {}
    for r in ctx.db.execute("SELECT * FROM devices WHERE account_id=?", (ctx.account,)):
        status = catalog_status(r["inventory"], r["manager"], catalog)
        for key, sm in device_vulns(ctx.db, r, catalog, status).items():
            if not sm["count"]:
                continue
            k = (key, sm["version"])
            row = rows.setdefault(k, {"key": key, "name": catalog[key]["name"], "version": sm["version"], "count": sm["count"], "max": sm["max"],
                                      "sev": sm["sev"], "kev": sm["kev"], "top": sm["top"], "devices": [], "fixed_by_update": 0})
            row["devices"].append({"id": r["id"], "name": r["name"], "upgradable": status[key]["upgradable"], "available": status[key]["available"]})
            row["fixed_by_update"] += int(status[key]["upgradable"])
    out = sorted(rows.values(), key=lambda x: (-x["kev"], -x["max"], -len(x["devices"])))
    return {"enabled": cve_enabled(ctx.db), "busy": _CVE_STATE["busy"], "error": _CVE_STATE["error"], "last": _CVE_STATE["last"], "items": out}


# ---------------------------------------------------------------- monitoring
RANGES = {"24h": (86400, 3600), "7d": (7 * 86400, 6 * 3600), "30d": (30 * 86400, 86400)}  # window, column width


def h_monitor(ctx, body):
    """Reachability per device: one cell per hour (24 h) / 6 h (7 d) / day (30 d) with the share of 5-minute slots the device
    checked in, plus overall uptime. A device only counts from the moment it enrolled."""
    span, step = RANGES.get(ctx.query.get("range") or "24h", RANGES["24h"])
    now = time.time()
    end = int(now // step + 1) * step
    start = end - span
    per_col = step // PRESENCE_BUCKET
    out = []
    for d in ctx.db.execute("SELECT * FROM devices WHERE account_id=? ORDER BY name", (ctx.account,)).fetchall():
        seen = {r["slot"] for r in ctx.db.execute("SELECT slot FROM presence WHERE device_id=? AND slot>=?", (d["id"], int(start // PRESENCE_BUCKET)))}
        born = d["created"] or start
        cols, have, want = [], 0, 0
        for c in range(start, end, step):
            first = int(max(c, born) // PRESENCE_BUCKET)
            last = int(min(c + step, now) // PRESENCE_BUCKET)
            total = max(0, last - first + (1 if c + step > now >= c else 0))
            if c + step <= born or c > now or total == 0:
                cols.append(None)
                continue
            n = sum(1 for sl in range(first, first + total) if sl in seen)
            cols.append(round(min(1.0, n / total), 3))
            have, want = have + n, want + total
        si = json.loads(d["sysinfo"] or "{}")
        out.append({"id": d["id"], "name": d["name"], "online": is_online(d), "last_seen": d["last_seen"], "cols": cols,
                    "uptime_pct": round(100 * have / want, 2) if want else None, "ips": si.get("ips") or [],
                    "meta": json.loads(d["meta"] or "{}"), "tags": json.loads(d["tags"] or "[]")})
    return {"range": ctx.query.get("range") or "24h", "start": start, "step": step, "per_col": per_col, "devices": out}


def h_events(ctx, body):
    q, args = "SELECT * FROM events WHERE account_id=?", [ctx.account]
    if ctx.query.get("level") in ("info", "warning", "error"):
        q += " AND level=?"
        args.append(ctx.query["level"])
    if (ctx.query.get("device_id") or "").isdigit():
        q += " AND device_id=?"
        args.append(int(ctx.query["device_id"]))
    if (ctx.query.get("before") or "").isdigit():
        q += " AND id<?"
        args.append(int(ctx.query["before"]))
    return [{"id": r["id"], "ts": r["ts"], "level": r["level"], "kind": r["kind"], "device_id": r["device_id"], "message": r["message"]}
            for r in ctx.db.execute(q + " ORDER BY id DESC LIMIT 200", args)]


def _esc(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def metrics_text(db):
    """Prometheus exposition format: one series per device, labelled with name, os, site and role."""
    lines, now = [], time.time()

    def metric(name, kind, help_, rows):
        lines.append(f"# HELP openite_{name} {help_}")
        lines.append(f"# TYPE openite_{name} {kind}")
        for labels, value in rows:
            lab = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
            lines.append(f"openite_{name}{{{lab}}} {value}")

    devs = db.execute("SELECT * FROM devices").fetchall()
    catalogs = {}
    base, up, last, pend, wu, disk, mem, upt, inst = [], [], [], [], [], [], [], [], []
    for d in devs:
        si, meta, inv = json.loads(d["sysinfo"] or "{}"), json.loads(d["meta"] or "{}"), json.loads(d["inventory"] or "{}")
        lab = {"device": d["name"], "id": d["id"], "os": si.get("os") or d["os"] or "", "site": meta.get("site", ""), "role": meta.get("role", "")}
        base.append((dict(lab, version=si.get("os_version") or "", agent=d["agent_version"] or "", status=meta.get("status", "active")), 1))
        up.append((lab, int(is_online(d))))
        last.append((lab, round(now - d["last_seen"]) if d["last_seen"] else -1))
        pend.append((lab, len(inv.get("upgradable") or {})))
        inst.append((lab, len(inv.get("installed") or {})))
        if "win_updates" in si:
            wu.append((lab, len(si.get("win_updates") or [])))
        if si.get("disk_total_gb"):
            disk.append((lab, si.get("disk_free_gb") or 0))
        if si.get("mem_total_mb"):
            mem.append((lab, round(1 - (si.get("mem_free_mb") or 0) / si["mem_total_mb"], 4)))
        if si.get("uptime_s") is not None:
            upt.append((lab, si.get("uptime_s") or 0))
    metric("device_info", "gauge", "Device inventory record (always 1).", base)
    metric("device_up", "gauge", "1 if the device checked in within the last 90 seconds.", up)
    metric("device_last_seen_seconds", "gauge", "Seconds since the device last checked in (-1 = never).", last)
    metric("device_package_updates", "gauge", "Package updates the device's package manager reports.", pend)
    metric("device_packages_installed", "gauge", "Packages installed.", inst)
    metric("device_windows_updates_pending", "gauge", "Windows updates waiting to be installed.", wu)
    metric("device_disk_free_gigabytes", "gauge", "Free space on the system drive.", disk)
    metric("device_memory_used_ratio", "gauge", "Share of memory in use at the last check-in.", mem)
    metric("device_uptime_seconds", "gauge", "Time since the device booted, at the last check-in.", upt)
    jobs = [({"status": r["status"]}, r["n"]) for r in db.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")]
    metric("jobs", "gauge", "Jobs in the history, by status.", jobs)
    return "\n".join(lines) + "\n"


def h_metrics_token(ctx, body):
    """Create (or replace) the bearer token Prometheus uses for /metrics. Administrator only; shown once."""
    if not is_admin(ctx.db, ctx.account):
        raise ApiError(403, "only the administrator can manage the metrics token")
    tok = "om_" + secrets.token_urlsafe(24)
    set_setting(ctx.db, "metrics_token_hash", hashlib.sha256(tok.encode()).hexdigest())
    audit(ctx.db, ctx.account, ctx.actor, "metrics.token", "created")
    event(ctx.db, ctx.account, "info", "metrics.token", "A new Prometheus metrics token was created; the old one stopped working")
    return {"token": tok}


# ---------------------------------------------------------------- agent-facing
def h_agent_enroll(ctx, body):
    (code,) = need(body, "code")
    row = ctx.db.execute("SELECT * FROM enroll_codes WHERE code=? AND expires>?", (code.strip().upper(), time.time())).fetchone()
    if not row:
        raise ApiError(403, "invalid or expired enrollment code")
    if not row["reusable"]:
        ctx.db.execute("DELETE FROM enroll_codes WHERE code=?", (row["code"],))
    tok = secrets.token_urlsafe(32)
    name = body.get("name") or "device"
    cur = ctx.db.execute(
        "INSERT INTO devices(account_id,name,os,manager,token,last_seen,created,tags) VALUES(?,?,?,?,?,?,?,?)",
        (row["account_id"], name, body.get("os"), body.get("manager"), tok, time.time(), time.time(), row["tags"] or "[]"))
    audit(ctx.db, row["account_id"], f"device:{name}", "device.enroll", f"id={cur.lastrowid}")
    event(ctx.db, row["account_id"], "info", "device.enrolled", f"{name} joined", cur.lastrowid)
    return {"device_id": cur.lastrowid, "token": tok}


def h_agent_checkin(ctx, body):
    inv = {k: body.get(k) or {} for k in ("installed", "upgradable", "installed_names", "upgradable_names", "pinned", "pinned_names")}
    sysinfo = body.get("sysinfo")
    sysinfo = json.dumps(sysinfo) if isinstance(sysinfo, dict) and len(json.dumps(sysinfo)) < 60000 else None
    mark_seen(ctx.db, ctx.device)
    ctx.db.execute("UPDATE devices SET last_seen=?, inventory=?, os=COALESCE(?,os), manager=COALESCE(?,manager), agent_version=?, "
                   "sysinfo=COALESCE(?,sysinfo) WHERE id=?",
                   (time.time(), json.dumps(inv), body.get("os"), body.get("manager"), body.get("agent_version"), sysinfo, ctx.device))
    maybe_reconcile(ctx.db, ctx.account, ctx.db.execute("SELECT * FROM devices WHERE id=?", (ctx.device,)).fetchone())
    return {"interval": poll_interval(ctx.db)}


def claim_job(ctx):
    """Hand the device its next runnable job (marking it running), or None. Respects maintenance windows and rollouts."""
    mark_seen(ctx.db, ctx.device)
    settings = json.loads(ctx.db.execute("SELECT settings FROM devices WHERE id=?", (ctx.device,)).fetchone()["settings"] or "{}")
    window_open = in_window(settings)
    for row in ctx.db.execute("SELECT * FROM jobs WHERE device_id=? AND status='queued' ORDER BY id", (ctx.device,)).fetchall():
        if row["source"] in ("reconcile", "schedule") and not window_open:
            continue  # automatic work waits for the device's maintenance window; jobs you start by hand run right away
        if row["rollout_id"] and ctx.db.execute(
                "SELECT 1 FROM jobs WHERE rollout_id=? AND batch<? AND status IN ('queued','running') LIMIT 1",
                (row["rollout_id"], row["batch"])).fetchone():
            continue  # earlier batch still in flight
        ctx.db.execute("UPDATE jobs SET status='running', started=?, progress='[]' WHERE id=?", (time.time(), row["id"]))
        ctx.dirty = True
        return {"id": row["id"], "title": row["title"], "steps": json.loads(row["steps"])}
    return None


MAX_LONG_POLL = 25


def h_agent_poll(ctx, body):
    """Next job for this device. With ?wait=N the answer is held (up to 25 s) until work arrives: devices start jobs the
    moment you press the button, and idle fleets cost one open request per device instead of one every few seconds."""
    interval = poll_interval(ctx.db)
    try:
        wait = max(0, min(int(ctx.query.get("wait") or 0), MAX_LONG_POLL))
    except ValueError:
        wait = 0
    key = ("d", ctx.device)
    seen = BROKER.version(key)
    job = claim_job(ctx)
    if job or not wait:
        return {"job": job, "interval": interval}
    deadline = time.time() + wait
    while time.time() < deadline:
        ctx.db.commit()  # never sit on SQLite's write lock while waiting
        v = BROKER.wait(key, seen, min(5, max(0.1, deadline - time.time())))
        if v != seen:
            seen = v
            job = claim_job(ctx)
            if job:
                return {"job": job, "interval": interval}
    return {"job": None, "interval": interval, "long": True}


def h_agent_progress(ctx, body, jid):
    """Live output and per-step status from a running job. Best effort: the final /result is what counts."""
    row = ctx.db.execute("SELECT status FROM jobs WHERE id=? AND device_id=?", (jid, ctx.device)).fetchone()
    if not row or row["status"] != "running":
        return {}
    steps = []
    for st in body.get("steps") or []:
        if isinstance(st, dict) and isinstance(st.get("i"), int) and st.get("status") in ("running", "done", "failed", "skipped"):
            steps.append({"i": st["i"], "status": st["status"], "hint": str(st.get("hint") or "")[:400]})
    ctx.db.execute("UPDATE jobs SET log=?, progress=? WHERE id=?", (str(body.get("log") or "")[-200_000:], json.dumps(steps), jid))
    ctx.dirty = True
    return {}


def h_agent_result(ctx, body, jid):
    status, log = need(body, "status", "log")
    if status not in ("done", "failed"):
        raise ApiError(400, "bad status")
    ctx.db.execute("UPDATE jobs SET status=?, log=?, finished=? WHERE id=? AND device_id=?",
                   (status, log[-200_000:], time.time(), jid, ctx.device))
    j = ctx.db.execute("SELECT j.title, d.name FROM jobs j JOIN devices d ON d.id=j.device_id WHERE j.id=?", (jid,)).fetchone()
    if j:
        event(ctx.db, ctx.account, "info" if status == "done" else "error", "job." + status,
              f"{j['title']} {'finished' if status == 'done' else 'failed'} on {j['name']}", ctx.device)
    row = ctx.db.execute("SELECT rollout_id, rollout_max_fail FROM jobs WHERE id=?", (jid,)).fetchone()
    if row and row["rollout_id"]:
        evaluate_rollout(ctx.db, row["rollout_id"], row["rollout_max_fail"], ctx.account)
    return {}


# method, regex, handler, auth ("none" | "user" | "device")
ROUTES = [
    ("GET", r"/api/info", h_info, "none"),
    ("POST", r"/api/register", h_register, "none"),
    ("POST", r"/api/login", h_login, "none"),
    ("GET", r"/api/catalog", h_catalog, "user"),
    ("GET", r"/api/packs", h_packs, "user"),
    ("GET", r"/api/icons", h_icons, "user"),
    ("POST", r"/api/apps", h_add_app, "user"),
    ("DELETE", r"/api/apps/([^/]+)", h_del_app, "user"),
    ("GET", r"/api/devices", h_devices, "user"),
    ("PUT", r"/api/devices/(\d+)", h_update_device, "user"),
    ("DELETE", r"/api/devices/(\d+)", h_del_device, "user"),
    ("POST", r"/api/enroll-code", h_enroll_code, "user"),
    ("GET", r"/api/scripts", h_list_scripts, "user"),
    ("POST", r"/api/scripts", h_add_script, "user"),
    ("DELETE", r"/api/scripts/(\d+)", h_del_script, "user"),
    ("GET", r"/api/profiles", h_list_profiles, "user"),
    ("POST", r"/api/profiles", h_add_profile, "user"),
    ("PUT", r"/api/profiles/(\d+)", h_update_profile, "user"),
    ("DELETE", r"/api/profiles/(\d+)", h_del_profile, "user"),
    ("GET", r"/api/assignments", h_list_assignments, "user"),
    ("POST", r"/api/assignments", h_add_assignment, "user"),
    ("DELETE", r"/api/assignments/(\d+)", h_del_assignment, "user"),
    ("GET", r"/api/schedules", h_list_schedules, "user"),
    ("POST", r"/api/schedules", h_add_schedule, "user"),
    ("DELETE", r"/api/schedules/(\d+)", h_del_schedule, "user"),
    ("GET", r"/api/audit", h_audit, "user"),
    ("GET", r"/api/overview", h_overview, "user"),
    ("GET", r"/api/monitor", h_monitor, "user"),
    ("GET", r"/api/vulns", h_vulns, "user"),
    ("GET", r"/api/event-log", h_events, "user"),
    ("GET", r"/api/setup", h_setup, "user"),
    ("POST", r"/api/metrics-token", h_metrics_token, "user"),
    ("GET", r"/api/settings", h_get_settings, "user"),
    ("PUT", r"/api/settings", h_put_settings, "user"),
    ("POST", r"/api/jobs", h_create_jobs, "user"),
    ("GET", r"/api/jobs", h_jobs, "user"),
    ("POST", r"/api/jobs/(\d+)/cancel", h_cancel_job, "user"),
    ("POST", r"/api/agent/enroll", h_agent_enroll, "none"),
    ("POST", r"/api/agent/checkin", h_agent_checkin, "device"),
    ("GET", r"/api/agent/poll", h_agent_poll, "device"),
    ("POST", r"/api/agent/jobs/(\d+)/progress", h_agent_progress, "device"),
    ("POST", r"/api/agent/jobs/(\d+)/result", h_agent_result, "device"),
]
ROUTES = [(m, re.compile(p + r"$"), f, a) for m, p, f, a in ROUTES]


class Ctx:
    db = account = device = handler = query = None
    dirty = False  # a GET that changed something (job started, progress) also wakes the event streams
    actor = "anonymous"


class Handler(BaseHTTPRequestHandler):
    server_version = "Openite/0.2"

    def log_message(self, fmt, *args):
        pass  # requests are logged by dispatch() at debug level, errors at warning; set OPENITE_LOG_LEVEL=debug to see all

    def send_json(self, status, obj):
        self.status_sent = status
        return self._send_json(status, obj)

    def _send_json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def bearer(self):
        a = self.headers.get("Authorization", "")
        return a[7:] if a.startswith("Bearer ") else ""

    def serve_events(self):
        """Server-sent events: one long-lived response per browser tab. HTTP/1.0 style (no chunking), ends on disconnect."""
        db = connect()
        try:
            r = db.execute("SELECT account_id FROM sessions WHERE token=? AND created>?", (self.bearer(), time.time() - SESSION_TTL)).fetchone()
        finally:
            db.close()
        if not r:
            self.send_json(401, {"error": "not signed in"})
            return
        account = r["account_id"]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        last = BROKER.version(account)
        try:
            self.wfile.write(b"retry: 2000\n\nevent: hello\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                v = BROKER.wait(account, last, 15)
                if v != last:
                    last = v
                    self.wfile.write(b"event: change\ndata: {}\n\n")
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except OSError:
            pass  # the tab closed

    def serve_metrics(self):
        db = connect()
        try:
            want = get_setting(db, "metrics_token_hash")
            got = hashlib.sha256(self.bearer().encode()).hexdigest()
            if not want or not hmac.compare_digest(want, got):
                self.send_json(401, {"error": "metrics need a bearer token: create one in Settings > Monitoring"})
                return
            data = metrics_text(db).encode()
        finally:
            db.close()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, method):
        path, _, qs = self.path.partition("?")
        if method == "GET" and re.fullmatch(r"/icons/[a-z0-9][a-z0-9._-]*\.svg", path):
            f = ROOT / "web" / "icons" / path.rsplit("/", 1)[1]
            if f.is_file():
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
                return
        if method == "GET" and path in ("/", "/index.html"):
            data = (ROOT / "web" / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        if method == "GET" and path == "/api/events":
            self.serve_events()
            return
        if method == "GET" and path == "/metrics":
            self.serve_metrics()
            return
        try:
            for m, rx, fn, auth in ROUTES:
                mt = rx.match(path)
                if m == method and mt:
                    break
            else:
                raise ApiError(404, "not found")
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ApiError(413, "body too large")
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                raise ApiError(400, "invalid JSON")
            if not isinstance(body, dict):
                raise ApiError(400, "body must be an object")
            db = connect()
            DB_LOCAL.db = db
            try:
                ctx = Ctx()
                ctx.db, ctx.handler = db, self
                ctx.query = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
                if auth == "user":
                    r = db.execute("SELECT s.account_id, a.email FROM sessions s JOIN accounts a ON a.id=s.account_id "
                                   "WHERE s.token=? AND s.created>?", (self.bearer(), time.time() - SESSION_TTL)).fetchone()
                    if not r:
                        raise ApiError(401, "not signed in")
                    ctx.account, ctx.actor = r["account_id"], r["email"]
                elif auth == "device":
                    r = db.execute("SELECT id, account_id FROM devices WHERE token=?", (self.bearer(),)).fetchone()
                    if not r:
                        raise ApiError(401, "unknown device")
                    ctx.device, ctx.account, ctx.actor = r["id"], r["account_id"], f"device:{r['id']}"
                args = [int(g) if g.isdigit() and fn is not h_del_app else g for g in mt.groups()]
                res = fn(ctx, body, *args)
                db.commit()
                flush_notify()
                if ctx.account and (method != "GET" or ctx.dirty):
                    BROKER.notify(ctx.account)  # after the commit, so a refetch sees the new state
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
            self.send_json(200, res)
        except ApiError as e:
            self.send_json(e.status, {"error": e.msg})
            if e.status >= 500 or e.status in (401, 403) and path in ("/api/login", "/api/agent/enroll"):
                log(logging.WARNING, f"{method} {path} refused: {e.msg}", status=e.status, client=self.client_address[0])
        except Exception as e:  # noqa: BLE001
            self.send_json(500, {"error": f"server error: {e}"})
            LOG.exception("%s %s failed", method, path)
        if LOG.isEnabledFor(logging.DEBUG) and not path.startswith("/api/agent/poll"):
            log(logging.DEBUG, f"{method} {path}", status=getattr(self, "status_sent", 0), client=self.client_address[0])

    def do_GET(self): self.dispatch("GET")
    def do_POST(self): self.dispatch("POST")
    def do_PUT(self): self.dispatch("PUT")
    def do_DELETE(self): self.dispatch("DELETE")


def make_server(host, port, db=None, allow_registration=True):
    if db:
        STATE["db"] = db
    STATE["allow_registration"] = allow_registration
    init_db()
    return ThreadingHTTPServer((host, port), Handler)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default=os.environ.get("OPENITE_DB"))
    ap.add_argument("--no-registration", action="store_true", help="disallow new accounts (after you've made yours)")
    a = ap.parse_args()
    setup_logging()
    srv = make_server(a.host, a.port, a.db, not (a.no_registration or os.environ.get("OPENITE_NO_REGISTRATION")))
    threading.Thread(target=scheduler_loop, daemon=True).start()
    log(logging.INFO, f"Openite server {VERSION} listening on http://{a.host}:{srv.server_address[1]}", data=STATE["db"])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
