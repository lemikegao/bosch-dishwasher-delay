#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Turn the dishwasher on, close the door, walk away: it starts at midnight.

Bosch dishwashers in the US can only set a delayed start from the Home Connect phone app. This
script watches the dishwasher through the Home Connect cloud API. When it is turned on with the
door closed and nobody presses Start, it sets a delayed start to the start time (default 12:00 AM).
Between the start time and the run-now cutoff (default 6:00 AM) it starts right away instead.

  setup              first-time setup: Home Connect sign-in, pick the dishwasher, start time,
                     optional phone notifications (ntfy). Run this first.
  run [--dry-run]    keep watching the dishwasher (what `install` starts at login)
  status             signed in?, which dishwasher, last action, requests used today, live status
  test [--dry-run]   one-shot: do the same checks and send the delayed start right now
  install            start `run` automatically at login (macOS, Windows, Linux)
  uninstall          undo `install`
  replay FILE        replay a recorded event stream with a fake clock (dry run, for tests)

Settings, sign-in and the log live in the data folder (override with BOSCH_DELAY_HOME):
  macOS ~/Library/Application Support/bosch-dishwasher-delay, Windows %APPDATA%\\bosch-dishwasher-delay,
  Linux ~/.config/bosch-dishwasher-delay. Tokens and the client secret are never printed or logged.
"""
import argparse
import getpass
import json
import math
import os
import plistlib
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, time as dtime
from xml.sax.saxutils import escape as xml_escape

APP = "bosch-dishwasher-delay"
SETUP_CMD = "uv run dishwasher_delay.py setup"
DEFAULTS = {"start_time": "00:00", "run_now_until": "06:00", "settle_seconds": 30, "ntfy": None}
MAX_NOTIFY_PER_DAY = 5

HOST = "https://api.home-connect.com"
SCOPES = ["IdentifyAppliance Dishwasher-Monitor Dishwasher-Control", "IdentifyAppliance Monitor Control"]
VENDOR_JSON = "application/vnd.bsh.sdk.v1+json"
REFRESH_BEFORE_S = 3600        # refresh the access token when under an hour is left
TOKEN_CHECK_EVERY_S = 300
READ_TIMEOUT_S = 300           # no bytes for this long (keep-alives included) = dead stream
BACKOFF_MIN_S, BACKOFF_MAX_S, STABLE_S = 30, 900, 3600
# Home Connect limits: 1000 requests/day, 50/minute, 100 token refreshes/day, and 10 errors in a row
# block the client for 10 minutes. The block (and any other rate limit) comes back as HTTP 429 with
# Retry-After, which the watcher honors. Normal use is a handful of requests per connect or load.
DAILY_BUDGET = 1000
BUDGET_SOFT_LIMIT = 900        # past this, reconnect only at the max backoff
MAX_REFRESHES_PER_DAY = 90
LOG_MAX_BYTES = 1_000_000      # then rotate to dishwasher-delay.log.1 (one old file kept)
RESTART_WAIT_S = 60
FIXTURE_START = "2026-11-27 21:00:00"

K_DOOR = "BSH.Common.Status.DoorState"
K_OP = "BSH.Common.Status.OperationState"
K_POWER = "BSH.Common.Setting.PowerState"
K_RSA = "BSH.Common.Status.RemoteControlStartAllowed"
K_RCA = "BSH.Common.Status.RemoteControlActive"
K_PROG = "BSH.Common.Root.SelectedProgram"
K_DELAY = "BSH.Common.Option.StartInRelative"
WATCHED = {K_DOOR: "door", K_OP: "op", K_POWER: "power", K_RSA: "remote_start",
           K_RCA: "remote_active", K_PROG: "program"}
OFF_POWER = ("Off", "Standby")
RESET_OPS = ("Inactive", "Finished")
AUTO_KEY = "Dishcare.Dishwasher.Program.Auto2"
# Fallback display names when the API gives no program name (guesses; unknown keys show their last part).
PROGRAM_NAMES = {"Auto1": "Auto", "Auto2": "Auto", "Auto3": "Auto", "Eco50": "Eco", "Quick45": "Quick 45",
                 "Quick65": "Quick 65", "Intensiv70": "Heavy", "Glas40": "Delicate", "NightWash": "Night",
                 "Normal65": "Normal", "PreRinse": "Pre-rinse", "Kurz60": "Short"}


class NotLoggedIn(Exception):
    pass


class NeedsLogin(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, retry_after):
        Exception.__init__(self, "rate limited (429), retry after %ss" % retry_after)
        self.retry_after = retry_after


class NetError(Exception):
    pass


# ---------- files ----------

def data_dir():
    if os.environ.get("BOSCH_DELAY_HOME"):
        return os.path.abspath(os.path.expanduser(os.environ["BOSCH_DELAY_HOME"]))
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/" + APP)
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming"), APP)
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), APP)


def path(name):
    return os.path.join(data_dir(), name)


def ensure_dir():
    os.makedirs(data_dir(), mode=0o700, exist_ok=True)
    try:
        os.chmod(data_dir(), 0o700)  # no-op on Windows
    except OSError:
        pass


def load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def save_json(p, obj):
    """Atomic write, owner-only (0600) where the OS supports it."""
    ensure_dir()
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def load_config():
    return load_json(path("config.json"), None)


def load_tokens():
    return load_json(path("tokens.json"), None)


@contextmanager
def file_lock(p):
    """Exclusive lock so two processes (run + test/status) don't refresh the token at the same time."""
    ensure_dir()
    with open(p, "a+") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)  # retries for ~10 s, then raises OSError
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def write_log_line(line):
    ensure_dir()
    p = path("dishwasher-delay.log")
    try:
        if os.path.getsize(p) > LOG_MAX_BYTES:
            os.replace(p, p + ".1")
    except OSError:
        pass
    with open(p, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------- small helpers ----------

def clean(s):
    """One line of plain text (log lines and notifications)."""
    s = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]+", " ", str(s or ""))
    s = s.replace("\u2014", "-").replace("\u2013", "-")
    return re.sub(r"\s+", " ", s).strip()


def short(v):
    """'BSH.Common.EnumType.DoorState.Closed' -> 'Closed'; bools/numbers unchanged."""
    if isinstance(v, str) and v.startswith("BSH.Common.EnumType."):
        return v.rsplit(".", 1)[-1]
    return v


def hhmm(s):
    h, m = str(s).split(":")
    return dtime(int(h), int(m))


def parse_clock(text):
    """'12:00 AM', '11:30pm', '23:30', 'midnight' -> 'HH:MM'; None if not understood."""
    t = text.strip().lower().replace(".", "")
    if t in ("midnight", "12am"):
        return "00:00"
    if t == "noon":
        return "12:00"
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*([ap])m?$", t)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if not (1 <= h <= 12 and mi < 60):
            return None
        h = h % 12 + (12 if m.group(3) == "p" else 0)
        return "%02d:%02d" % (h, mi)
    m = re.match(r"^(\d{1,2}):(\d{2})$", t)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return "%02d:%02d" % (int(m.group(1)), int(m.group(2)))
    return None


def clock_label(dt):
    # Why: truncate, not round: the delay is rounded UP to the stepsize, so the start sits at or just
    # after the start time and should read "12:00 AM".
    return dt.strftime("%I:%M %p").lstrip("0")


def settings(cfg):
    c = dict(DEFAULTS)
    c.update({k: v for k, v in (cfg or {}).items() if v is not None})
    return hhmm(c["start_time"]), hhmm(c["run_now_until"]), int(c["settle_seconds"])


def run_now(now, cfg):
    """Inside [start time, run-now cutoff) a delay to the NEXT start time would wait ~a day: start now."""
    start, until, _ = settings(cfg)
    t = now.time()
    if start <= until:
        return start <= t < until
    return t >= start or t < until  # window wraps past midnight, e.g. 22:00-06:00


def seconds_to_start(now, cfg):
    start = settings(cfg)[0]
    target = datetime.combine(now.date(), start)
    if target <= now:
        target += timedelta(days=1)
    # Why: compare epoch timestamps (local time), so a DST change tonight is counted.
    return int(math.ceil(target.timestamp() - now.timestamp()))


def fit_delay(secs, c):
    """Round UP to the stepsize (so the start lands on/after the start time), clamp to min/max."""
    if not c:
        return secs
    step = c.get("stepsize") or 0
    lo, hi = c.get("min"), c.get("max")
    if step:
        secs = int(math.ceil(secs / float(step)) * step)
    if hi is not None and secs > hi:
        secs = int((hi // step) * step) if step else int(hi)
    if lo is not None and secs < lo:
        secs = int(lo)
    return secs


def program_name(key, name=None):
    if name:
        return clean(name)
    last = str(key or "?").rsplit(".", 1)[-1]
    return PROGRAM_NAMES.get(last, last)


def api_error(obj, status):
    """Short error text from a Home Connect error body; never includes tokens."""
    err = (obj or {}).get("error") if isinstance(obj, dict) else None
    if isinstance(err, dict):
        txt = "%s %s" % (err.get("key", ""), err.get("description", ""))
    elif isinstance(err, str):
        txt = "%s %s" % (err, (obj or {}).get("error_description", ""))
    else:
        txt = ""
    txt = clean(txt) or "HTTP %s" % status
    return (txt if txt.startswith("HTTP") else "HTTP %s %s" % (status, txt))[:140]


def http(method, url, data=None, headers=None, timeout=30):
    """Returns (status, headers, body_bytes). HTTP errors are returned, network errors raise NetError."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, e.headers, body
    except Exception as e:
        raise NetError("%s: %s" % (type(e).__name__, e))


def parse_body(body):
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def post_form(api_path, form):
    st, hd, body = http("POST", HOST + api_path, urllib.parse.urlencode(form).encode(),
                        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    return st, parse_body(body) or {}


def retry_after(headers):
    try:
        return max(1, int((headers or {}).get("Retry-After") or 60))
    except (TypeError, ValueError):
        return 60


def items_to_state(items):
    out = {}
    for it in items:
        name = WATCHED.get(it.get("key"))
        if name:
            out[name] = short(it.get("value"))
    return out


def save_tokens(obj, old=None):
    save_json(path("tokens.json"), {
        "access_token": obj["access_token"],
        "refresh_token": obj.get("refresh_token") or (old or {}).get("refresh_token"),
        "expires_at": int(time.time()) + int(obj.get("expires_in") or 86400),
        "scope": obj.get("scope") or (old or {}).get("scope")})


# ---------- clock, state store, output ----------

class RealClock:
    def now(self):
        return datetime.now()  # local time from the OS


class FakeClock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t


class Store:
    """state.json (counters, session, last action), re-read on every update so a second process
    (status/test) doesn't lose counts. persist=False keeps it in memory (replay)."""

    def __init__(self, persist=True):
        self.persist = persist
        self.mem = {}

    def get(self):
        return load_json(path("state.json"), {}) if self.persist else self.mem

    def update(self, fn):
        s = self.get()
        fn(s)
        if self.persist:
            save_json(path("state.json"), s)
        else:
            self.mem = s
        return s

    def set(self, **kw):
        return self.update(lambda s: s.update(kw))

    def bump(self, field, today, n=1):
        def f(s):
            c = s.get(field) or {}
            if c.get("date") != today:
                c = {"date": today, "count": 0}
            c["count"] = c.get("count", 0) + n
            c["last"] = time.time()
            s[field] = c
        return self.update(f)[field]["count"]

    def count(self, field, today):
        c = self.get().get(field) or {}
        return c.get("count", 0) if c.get("date") == today else 0


class Out:
    """Log lines and phone notifications. In replay mode lines are kept in .lines and nothing is sent."""

    def __init__(self, clock, store, fixture=False, dry=False, echo=None):
        self.clock, self.store, self.fixture, self.dry = clock, store, fixture, dry
        # Why: as a login service stdout goes nowhere useful (or is None under pythonw), so only echo to
        # a terminal; the log file always gets the line.
        self.echo = echo if echo is not None else bool(sys.stdout and sys.stdout.isatty())
        self.lines = []

    def log(self, msg):
        line = "%s %s" % (self.clock.now().strftime("%Y-%m-%d %H:%M:%S"), clean(msg))
        if self.echo:
            print(line, flush=True)
        if self.fixture:
            self.lines.append(line)
        else:
            try:
                write_log_line(line)
            except OSError as e:
                if self.echo:
                    print("(couldn't write the log file: %s)" % e)

    def notify(self, msg):
        """Phone notification via ntfy if configured, at most MAX_NOTIFY_PER_DAY a day; else just logged."""
        msg = clean(msg)
        today = self.clock.now().strftime("%F")
        if self.store.count("notifications", today) >= MAX_NOTIFY_PER_DAY:
            self.log("notification cap (%d today) reached, not sending: %s" % (MAX_NOTIFY_PER_DAY, msg))
            return False
        topic = None if self.fixture else (load_config() or {}).get("ntfy")
        if self.dry or self.fixture or not topic:
            self.store.bump("notifications", today)
            self.log("%s: %s" % ("would notify" if (self.dry or self.fixture) else "notice", msg))
            return True
        url = topic if re.match(r"^https?://", topic) else "https://ntfy.sh/" + urllib.parse.quote(topic)
        try:
            st, _, _ = http("POST", url, msg.encode("utf-8"), {"Title": "Dishwasher"}, timeout=15)
        except NetError as e:
            st = str(e)
        if st != 200:
            self.log("notification FAILED (%s): %s" % (st, msg))
            return False
        self.store.bump("notifications", today)
        self.log("notified: %s" % msg)
        return True


# ---------- Home Connect API ----------

class Api:
    def __init__(self, store, out, clock):
        self.store, self.out, self.clock = store, out, clock
        self.accept = store.get().get("accept") or VENDOR_JSON
        self._avail = None

    def today(self):
        return self.clock.now().strftime("%F")

    def count_request(self):
        n = self.store.bump("requests", self.today())
        if n in (500, BUDGET_SOFT_LIMIT, DAILY_BUDGET):
            self.out.log("request budget: %d of %d used today" % (n, DAILY_BUDGET))
        return n

    def mark_needs_login(self, why):
        self.store.set(needs_login=True)
        self.out.log("sign-in lost (%s); run: %s" % (why, SETUP_CMD))
        self.notify_relogin()

    def notify_relogin(self):
        s = self.store.get()
        if s.get("needs_login") and not s.get("needs_login_notified"):
            if self.out.notify("The dishwasher helper lost its Home Connect sign-in. To fix it, run: "
                               + SETUP_CMD):
                self.store.set(needs_login_notified=True)

    def refresh(self, force=False):
        """Refresh the access token if under an hour is left (or force). Raises NeedsLogin on invalid_grant."""
        cfg = load_config()
        if not cfg:
            raise NotLoggedIn()
        with file_lock(path(".tokens.lock")):
            t = load_tokens()
            if not t or not t.get("refresh_token"):
                raise NotLoggedIn()
            left = t.get("expires_at", 0) - time.time()
            if not force and left > REFRESH_BEFORE_S:
                return True
            r = self.store.get().get("refreshes") or {}
            if r.get("date") == self.today():
                if r.get("count", 0) >= MAX_REFRESHES_PER_DAY:
                    self.out.log("token refresh skipped: %d refreshes today already" % r["count"])
                    return False
                if time.time() - r.get("last", 0) < 10:
                    return False
            self.store.bump("refreshes", self.today())
            form = {"grant_type": "refresh_token", "refresh_token": t["refresh_token"]}
            if cfg.get("client_secret"):
                form["client_secret"] = cfg["client_secret"]
            else:
                form["client_id"] = cfg["client_id"]
            try:
                st, obj = post_form("/security/oauth/token", form)
            except NetError as e:
                self.out.log("token refresh failed: %s" % e)
                return False
            if st == 200 and obj.get("access_token"):
                save_tokens(obj, t)
                self.out.log("token refreshed (expires %s)" % datetime.fromtimestamp(
                    load_tokens()["expires_at"]).strftime("%b %d %H:%M"))
                return True
            if obj.get("error") == "invalid_grant":
                self.mark_needs_login("refresh token rejected")
                raise NeedsLogin()
            self.out.log("token refresh failed: %s" % api_error(obj, st))
            return False

    def bearer(self):
        t = load_tokens()
        if not t or not t.get("access_token"):
            raise NotLoggedIn()
        if t.get("expires_at", 0) - time.time() < REFRESH_BEFORE_S:
            self.refresh()
            t = load_tokens()
        return t["access_token"]

    def call(self, method, api_path, body=None, _auth_retry=True, _accept_retry=True):
        """Returns (status, parsed_json_or_None). Raises RateLimited, NetError, NeedsLogin, NotLoggedIn."""
        headers = {"Authorization": "Bearer " + self.bearer(), "Accept": self.accept,
                   "Accept-Language": "en-US"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = self.accept
        self.count_request()
        st, hd, raw = http(method, HOST + api_path, data, headers)
        obj = parse_body(raw)
        if st in (406, 415) and self.accept != "application/json" and _accept_retry:
            self.out.log("HTTP %s with %s, switching to application/json" % (st, self.accept))
            self.accept = "application/json"
            self.store.set(accept=self.accept)
            return self.call(method, api_path, body, _auth_retry, False)
        if st == 401 and _auth_retry:
            if self.refresh(force=True):
                return self.call(method, api_path, body, False, _accept_retry)
        if st == 429:
            raise RateLimited(retry_after(hd))
        return st, obj

    def get_status(self, ha):
        st, obj = self.call("GET", "/api/homeappliances/%s/status" % ha)
        if st != 200:
            raise NetError("GET status: " + api_error(obj, st))
        return items_to_state(((obj or {}).get("data") or {}).get("status") or [])

    def get_settings(self, ha):
        st, obj = self.call("GET", "/api/homeappliances/%s/settings" % ha)
        if st != 200:
            return {}
        return items_to_state(((obj or {}).get("data") or {}).get("settings") or [])

    def get_selected(self, ha):
        """Returns (program_key, name, options list) or raises NetError."""
        st, obj = self.call("GET", "/api/homeappliances/%s/programs/selected" % ha)
        d = (obj or {}).get("data") or {}
        if st != 200 or not d.get("key"):
            raise NetError("GET programs/selected: " + api_error(obj, st))
        return d["key"], d.get("name"), d.get("options") or []

    def available_programs(self, ha, refresh=False):
        """{program key: name} from GET programs/available (the remote-startable ones), cached for this
        run; None if unknown."""
        if refresh or self._avail is None:
            try:
                st, obj = self.call("GET", "/api/homeappliances/%s/programs/available" % ha)
            except NetError as e:
                self.out.log("GET programs/available failed: %s" % e)
                return self._avail
            if st != 200:
                self.out.log("GET programs/available: %s" % api_error(obj, st))
                return self._avail
            progs = ((obj or {}).get("data") or {}).get("programs") or []
            self._avail = {p["key"]: p.get("name") for p in progs if p.get("key")}
            self.out.log("available programs: %s" % ", ".join(sorted(self._avail)))
        return self._avail

    def program_options(self, ha, key):
        """{option key: {"type", "constraints"}} from GET programs/available/{key}; cached in state;
        None if unknown (then nothing is filtered and the 4xx retry is the safety net)."""
        cache = self.store.get().get("program_options") or {}
        if key in cache:
            return cache[key]
        try:
            st, obj = self.call("GET", "/api/homeappliances/%s/programs/available/%s"
                                % (ha, urllib.parse.quote(key)))
        except NetError as e:
            self.out.log("GET programs/available/%s failed: %s" % (key, e))
            return None
        if st != 200:
            self.out.log("GET programs/available/%s: %s" % (key, api_error(obj, st)))
            return None
        spec = {o["key"]: {"type": o.get("type"), "constraints": o.get("constraints") or {}}
                for o in ((obj or {}).get("data") or {}).get("options") or [] if o.get("key")}
        cache[key] = spec
        self.store.set(program_options=cache)
        self.out.log("options %s accepts: %s" % (key, json.dumps(spec, sort_keys=True)))
        return spec

    def delay_constraints(self, ha, key):
        """min/max/stepsize for StartInRelative on this program; None if unknown."""
        spec = self.program_options(ha, key)
        if not spec or K_DELAY not in spec:
            return None
        return {k: v for k, v in spec[K_DELAY]["constraints"].items() if k in ("min", "max", "stepsize")}

    def put_active(self, ha, body):
        return self.call("PUT", "/api/homeappliances/%s/programs/active" % ha, body)

    def open_stream(self, ha, _auth_retry=True):
        headers = {"Authorization": "Bearer " + self.bearer(), "Accept": "text/event-stream"}
        self.count_request()
        req = urllib.request.Request(HOST + "/api/homeappliances/%s/events" % ha, headers=headers)
        try:
            return urllib.request.urlopen(req, timeout=READ_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            if e.code == 401 and _auth_retry and self.refresh(force=True):
                return self.open_stream(ha, False)
            if e.code == 429:
                raise RateLimited(retry_after(e.headers))
            try:
                obj = parse_body(e.read())
            except Exception:
                obj = None
            raise NetError("events: " + api_error(obj, e.code))
        except Exception as e:
            raise NetError("events: %s: %s" % (type(e).__name__, e))


class FixtureApi:
    """Stands in for Api in replay mode: every GET answers from the replayed state, nothing hits the network."""

    # GET programs/available as reported by an SHP65DC5N, 2026-11.
    AVAILABLE = {"Dishcare.Dishwasher.Program.Auto2": "Auto", "Dishcare.Dishwasher.Program.Eco50": "Normal",
                 "Dishcare.Dishwasher.Program.Quick45": "Express",
                 "Dishcare.Dishwasher.Program.MachineCare": "Machine Care",
                 "Dishcare.Dishwasher.Program.PreRinse": "Rinse", "Dishcare.Dishwasher.Program.Glas40": "Delicate"}

    def __init__(self, watcher):
        self.w = watcher
        self.selected_options = []    # fixture directive ": selected-options [json]"
        self.options_spec = None      # fixture directive ": program-options {json}"

    def get_status(self, ha):
        return {k: v for k, v in self.w.s.items() if k in ("door", "op", "remote_start", "remote_active")}

    def get_selected(self, ha):
        return self.w.s.get("program") or AUTO_KEY, None, self.selected_options

    def available_programs(self, ha, refresh=False):
        return self.AVAILABLE

    def program_options(self, ha, key):
        return self.options_spec

    def delay_constraints(self, ha, key):
        return None

    def put_active(self, ha, body):
        raise AssertionError("replay never PUTs")


# ---------- the delayed start (shared by run and test) ----------

def send_delay(api, ha, out, clock, dry, cfg, fallback_program=None):
    """Fresh status check, then PUT programs/active with StartInRelative = seconds to the start time
    (0 = start now inside the run-now window). Returns (result, detail): ok | not_ready | remote_off | failed."""
    st = api.get_status(ha)
    if st.get("door") != "Closed" or st.get("op") != "Ready":
        return "not_ready", "door %s, state %s" % (st.get("door"), st.get("op"))
    if st.get("remote_start") is not True:
        return "remote_off", "RemoteControlStartAllowed is %s" % st.get("remote_start")
    try:
        key, name, opts = api.get_selected(ha)
    except NetError as e:
        if not fallback_program:
            return "failed", "no program selected (%s)" % e
        out.log("%s; using program %s from the event stream" % (e, fallback_program))
        key, name, opts = fallback_program, None, []
    carried = [{k: o[k] for k in ("key", "value", "unit") if k in o} for o in opts
               if str(o.get("key", "")).startswith("Dishcare.Dishwasher.Option.") and "value" in o]
    key, pname = resolve_program(api, ha, out, key, name, opts)
    carried = filter_options(carried, api.program_options(ha, key), key, out)
    now = clock.now()
    immediate = run_now(now, cfg)
    raw = 0 if immediate else seconds_to_start(now, cfg)

    def build(k, opts_, with_delay=True):
        secs_ = fit_delay(raw, api.delay_constraints(ha, k))
        delay_ = [{"key": K_DELAY, "value": secs_, "unit": "seconds"}] if with_delay else []
        return secs_, {"data": {"key": k, "options": opts_ + delay_}}

    def describe(secs_, label):
        when = "now" if secs_ == 0 else clock_label(datetime.fromtimestamp(now.timestamp() + secs_))
        return "starts %s (%s), %d s%s" % (when, label, secs_, "" if secs_ == raw else " (raw %d s)" % raw)

    secs, body = build(key, carried)
    detail = describe(secs, pname)
    if dry:
        out.log("would PUT programs/active %s" % json.dumps(body))
        return "ok", detail
    out.log("PUT programs/active %s" % json.dumps(body))
    code, obj = api.put_active(ha, body)
    if 200 <= code < 300:
        return "ok", detail
    err = api_error(obj, code)
    out.log("PUT programs/active failed: %s" % err)
    if 400 <= code < 500:
        suffix = " (panel options dropped)" if carried else ""
        retry_key = key
        if code in (404, 409):
            avail = api.available_programs(ha, refresh=True)
            if avail is not None and key not in avail and key != AUTO_KEY:
                out.log("%s not in programs/available after refresh; falling back to %s" % (key, AUTO_KEY))
                pname = "%s, used instead of %s" % (program_name(AUTO_KEY, avail.get(AUTO_KEY)),
                                                    pname.split(", used instead of ")[0])
                key, suffix = AUTO_KEY, ""
        if not carried and key == retry_key and not immediate:
            return "failed", err  # the first PUT already had only StartInRelative; a repeat can't help
        # Run-now with nothing else left to drop: last resort is a plain start without StartInRelative.
        plain = immediate and not carried and key == retry_key
        secs, body = build(key, [], with_delay=not plain)
        detail = describe(0 if plain else secs, pname)
        out.log("retrying with %s: %s" % ("no options (plain start)" if plain else "only StartInRelative",
                                          json.dumps(body)))
        code, obj = api.put_active(ha, body)
        if 200 <= code < 300:
            return "ok", detail + suffix
        err = api_error(obj, code)
        out.log("PUT programs/active retry failed: %s" % err)
    return "failed", err


def value_allowed(v, spec):
    c = spec.get("constraints") or {}
    allowed = c.get("allowedvalues")
    if allowed is not None and v not in allowed:
        return False
    t = str(spec.get("type") or "").lower()
    if t == "boolean" and not isinstance(v, bool):
        return False
    if t in ("int", "double", "float"):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
        if (c.get("min") is not None and v < c["min"]) or (c.get("max") is not None and v > c["max"]):
            return False
    return True


def filter_options(carried, spec, key, out):
    """Keep only options programs/available/{key} offers, with allowed values. spec None = unknown: keep all.
    Why: Auto2 rejects EnergySafe/FixedZone with 409 UnsupportedOption (SHP65DC5N, 2026-11)."""
    if spec is None:
        return carried
    keep, dropped = [], []
    for o in carried:
        s = spec.get(o["key"])
        if s is None:
            dropped.append("%s (not offered)" % o["key"].rsplit(".", 1)[-1])
        elif not value_allowed(o.get("value"), s):
            dropped.append("%s=%s (value not allowed)" % (o["key"].rsplit(".", 1)[-1], json.dumps(o.get("value"))))
        else:
            keep.append(o)
    if dropped:
        out.log("options dropped for %s: %s" % (key, ", ".join(dropped)))
    return keep


def resolve_program(api, ha, out, key, name, opts):
    """Favorites can't be started over the API (409 UnsupportedProgram; confirmed on an SHP65DC5N, 2026-11):
    use their BaseProgram. Anything not in programs/available falls back to Auto.
    Returns (program_key, label for messages)."""
    label, named = program_name(key, name), bool(name)
    if str(key).startswith("BSH.Common.Program.Favorite."):
        base = next((o for o in opts if o.get("key") == "BSH.Common.Option.BaseProgram"), None)
        if base and base.get("value"):
            out.log("selected %s is a favorite; using its base program %s" % (key, base["value"]))
            key, label = base["value"], program_name(base["value"], base.get("displayvalue"))
            named = bool(base.get("displayvalue"))
        else:
            out.log("selected %s is a favorite with no BaseProgram; falling back to %s" % (key, AUTO_KEY))
            avail = api.available_programs(ha) or {}
            return AUTO_KEY, "%s, used instead of %s" % (program_name(AUTO_KEY, avail.get(AUTO_KEY)), label)
    avail = api.available_programs(ha)
    if avail is not None and key not in avail:
        out.log("%s is not in programs/available; falling back to %s" % (key, AUTO_KEY))
        return AUTO_KEY, "%s, used instead of %s" % (program_name(AUTO_KEY, avail.get(AUTO_KEY)), label)
    if avail and avail.get(key) and not named:
        label = clean(avail[key])  # the unit's own name beats the PROGRAM_NAMES guess
    return key, label


# ---------- watcher state machine ----------

class Watcher:
    """A "session" starts when the dishwasher is turned on or its door is closed, and ends when the door
    opens, it powers off, or a program finishes. Once per session, after the dishwasher has been on +
    door closed + Ready for settle_seconds (so a pressed Start reaches Run first), send the delay."""

    def __init__(self, api, ha, out, store, clock, dry, cfg):
        self.api, self.ha, self.out, self.store, self.clock, self.dry, self.cfg = \
            api, ha, out, store, clock, dry, cfg
        self.settle = settings(cfg)[2]
        self.s = {}
        sess = store.get().get("session") or {}
        self.active = bool(sess.get("active"))
        self.done = bool(sess.get("done"))
        self.cond_since = None
        self.want_seed = False

    def save_session(self):
        self.store.set(session={"active": self.active, "done": self.done})

    def start(self, why):
        self.active, self.done, self.cond_since = True, False, None
        self.out.log("session start: %s" % why)
        self.save_session()

    def reset(self, why):
        if self.active or self.done or self.cond_since:
            self.out.log("session reset: %s" % why)
        self.active, self.done, self.cond_since = False, False, None
        self.save_session()

    def apply(self, name, v):
        old = self.s.get(name)
        if old == v:
            return
        self.s[name] = v
        self.out.log("%s: %s -> %s" % (name, old, v))
        if name == "door":
            if v == "Open":
                self.reset("door opened")
            elif v == "Closed" and old == "Open":
                self.start("door closed")
        elif name == "power":
            if v == "On" and old != "On":
                self.start("power on")
            elif v in OFF_POWER:
                self.reset("power %s" % v)
        elif name == "op" and v in RESET_OPS:
            self.reset("state %s" % v)

    def seed(self, st):
        """State from a GET right after (re)connecting: no transitions, then reconcile the session."""
        for name, v in st.items():
            if self.s.get(name) != v:
                self.out.log("seed %s: %s" % (name, v))
                self.s[name] = v
        if (self.s.get("door") == "Open" or self.s.get("power") in OFF_POWER
                or self.s.get("op") in RESET_OPS):
            self.reset("seeded idle state")
        elif not self.active and self.s.get("door") == "Closed" and self.s.get("op") == "Ready" \
                and self.s.get("power") not in OFF_POWER:
            self.start("found on with the door closed at connect")

    def on_event(self, etype, data):
        etype = (etype or "message").upper()
        if etype == "KEEP-ALIVE":
            return
        obj = None
        if data:
            try:
                obj = json.loads(data)
            except ValueError:
                self.out.log("event %s: unparsed data %r" % (etype, data[:200]))
        items = (obj or {}).get("items") or [] if isinstance(obj, dict) else []
        if etype in ("CONNECTED", "DISCONNECTED", "PAIRED", "DEPAIRED"):
            self.out.log("event %s" % etype)
            if etype == "CONNECTED":
                self.want_seed = True
            else:
                self.cond_since = None
        for it in items:
            name = WATCHED.get(it.get("key"))
            if name:
                self.apply(name, short(it.get("value")))

    def blockers(self):
        s, b = self.s, []
        if s.get("door") != "Closed":
            b.append("door %s" % s.get("door"))
        if s.get("op") != "Ready":
            b.append("state %s" % s.get("op"))
        if s.get("power") in OFF_POWER:
            b.append("power %s" % s.get("power"))
        if self.store.get().get("needs_login"):
            b.append("needs sign-in")
        return b

    def tick(self):
        if not self.active or self.done:
            self.cond_since = None
            return
        now = self.clock.now()
        b = self.blockers()
        if b:
            if self.cond_since is not None:
                self.out.log("waiting: %s" % ", ".join(b))
            self.cond_since = None
            return
        if self.cond_since is None:
            self.cond_since = now
            self.out.log("on, door closed, Ready: settling %d s before acting" % self.settle)
            return
        if (now - self.cond_since).total_seconds() >= self.settle:
            self.act()

    def act(self):
        self.done, self.cond_since = True, None
        self.save_session()
        try:
            result, detail = send_delay(self.api, self.ha, self.out, self.clock, self.dry, self.cfg,
                                        self.s.get("program"))
        except (NetError, RateLimited) as e:
            result, detail = "failed", str(e)[:140]
        except (NeedsLogin, NotLoggedIn):
            result, detail = "failed", "Home Connect sign-in lost"
        tag = " (dry-run)" if self.dry else ""
        self.out.log("decision: %s - %s%s" % (result, detail, tag))
        now_window = run_now(self.clock.now(), self.cfg)
        goal = "start remotely" if now_window else "get the delayed start"
        if result == "ok":
            m = re.match(r"starts (.+?) \((.+?)\)", detail)
            if m.group(1) == "now":
                self.out.notify("Dishwasher started now (%s)." % m.group(2))
            else:
                self.out.notify("Dishwasher set to start at %s (%s)." % (m.group(1), m.group(2)))
        elif result == "remote_off":
            self.out.notify("Dishwasher is on with the door closed, but Remote Start is off, so it couldn't %s. "
                            "Start it from the app or press Start." % goal)
        elif result == "failed":
            self.out.notify("Dishwasher didn't %s: %s. Start it from the app or press Start." % (goal, detail))
        self.store.set(last_action="%s %s: %s%s" % (self.clock.now().strftime("%Y-%m-%d %H:%M"),
                                                    result, detail, tag))


class SSE:
    def __init__(self):
        self.event, self.data = None, []

    def feed(self, line):
        """Returns (event, data) when a blank line ends an event, else None."""
        if line == "":
            if self.event is None and not self.data:
                return None
            ev = (self.event, "\n".join(self.data))
            self.event, self.data = None, []
            return ev
        if line.startswith(":"):
            return None
        field, _, val = line.partition(":")
        if val.startswith(" "):
            val = val[1:]
        if field == "event":
            self.event = val.strip()
        elif field == "data":
            self.data.append(val)
        return None


# ---------- run: the long-running watcher ----------

def cmd_run(dry):
    """The watcher plus its own restart loop: an unexpected error is logged and it starts again in 60 s."""
    clock = RealClock()
    while True:
        store = Store()
        out = Out(clock, store, dry=dry)
        try:
            watch(clock, store, out, dry)
        except KeyboardInterrupt:
            return 130
        except Exception as e:
            out.log("watcher stopped unexpectedly (%s: %s); restarting in %d s"
                    % (type(e).__name__, e, RESTART_WAIT_S))
            try:
                time.sleep(RESTART_WAIT_S)
            except KeyboardInterrupt:
                return 130


def watch(clock, store, out, dry):
    api = Api(store, out, clock)
    out.log("watcher starting%s" % (" (dry-run)" if dry else ""))
    backoff = BACKOFF_MIN_S
    waiting_logged = False
    w = None
    while True:
        cfg, s = load_config() or {}, store.get()
        if not cfg.get("ha_id") or not load_tokens():
            if not waiting_logged:
                out.log("not set up yet; checking again every 5 min. Run: %s" % SETUP_CMD)
                waiting_logged = True
            time.sleep(300)
            continue
        if s.get("needs_login"):
            if not waiting_logged:
                out.log("needs sign-in; checking again every 5 min. Run: %s" % SETUP_CMD)
                waiting_logged = True
            api.notify_relogin()
            time.sleep(300)
            continue
        waiting_logged = False
        if w is None or w.ha != cfg["ha_id"]:
            w = Watcher(api, cfg["ha_id"], out, store, clock, dry, cfg)
        started = time.time()
        wait = None
        try:
            reason = run_connection(api, w, out, store)
        except RateLimited as e:
            reason, wait = str(e), e.retry_after
        except (NeedsLogin, NotLoggedIn):
            backoff = BACKOFF_MIN_S
            continue
        except Exception as e:
            reason = "%s: %s" % (type(e).__name__, e)
        w.cond_since = None
        if time.time() - started >= STABLE_S:
            backoff = BACKOFF_MIN_S
        used = store.count("requests", clock.now().strftime("%F"))
        if used >= BUDGET_SOFT_LIMIT:
            backoff = BACKOFF_MAX_S
        wait = max(wait or 0, backoff)
        out.log("disconnected: %s; reconnecting in %d s (requests today %d)" % (clean(reason)[:200], wait, used))
        time.sleep(wait)
        backoff = min(backoff * 2, BACKOFF_MAX_S)


def run_connection(api, w, out, store):
    resp = api.open_stream(w.ha)
    store.set(last_seen=time.time())
    out.log("connected to event stream (requests today %d)" % store.count("requests", api.today()))
    q = queue.Queue()

    def reader():
        try:
            while True:
                line = resp.readline()
                if not line:
                    q.put(("eof", None))
                    return
                q.put(("line", line.decode("utf-8", "replace").rstrip("\r\n")))
        except Exception as e:
            q.put(("error", e))

    threading.Thread(target=reader, daemon=True).start()
    w.want_seed = True
    parser = SSE()
    last_save = last_token_check = time.time()
    try:
        while True:
            if w.want_seed:
                w.want_seed = False
                st = api.get_status(w.ha)
                st.update({k: v for k, v in api.get_settings(w.ha).items() if k == "power"})
                w.seed(st)
            try:
                kind, val = q.get(timeout=1)
            except queue.Empty:
                kind, val = None, None
            if kind == "eof":
                return "stream closed by server"
            if kind == "error":
                return "read error: %s: %s" % (type(val).__name__, val)
            if kind == "line":
                if time.time() - last_save >= 60:
                    store.set(last_seen=time.time())
                    last_save = time.time()
                ev = parser.feed(val)
                if ev:
                    w.on_event(*ev)
            w.tick()
            if time.time() - last_token_check >= TOKEN_CHECK_EVERY_S:
                last_token_check = time.time()
                api.refresh()
                if store.get().get("needs_login"):
                    return "needs sign-in"
    finally:
        try:
            resp.close()
        except Exception:
            pass


# ---------- replay (tests) ----------

def replay(fixture, cfg=None, echo=True):
    """Replay SSE text with a fake clock (dry run, GETs answered from the replayed state).
    Directives: ": clock YYYY-MM-DD HH:MM:SS", ": sleep N", ": selected-options [json]" (options of
    programs/selected), ": program-options {json}" (what programs/available/{key} returns).
    Returns the Out (its .lines hold every log line) and the in-memory Store."""
    clock = FakeClock(datetime.strptime(FIXTURE_START, "%Y-%m-%d %H:%M:%S"))
    store = Store(persist=False)
    out = Out(clock, store, fixture=True, dry=True, echo=echo)
    w = Watcher(None, "FIXTURE-HAID", out, store, clock, True, cfg or {})
    w.api = api = FixtureApi(w)
    out.log("replay: %s (dry-run)" % fixture)

    def advance(secs):
        end = clock.t + timedelta(seconds=secs)
        while clock.t < end:
            clock.t = min(end, clock.t + timedelta(seconds=1))
            w.tick()

    parser = SSE()
    with open(fixture, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            m = re.match(r"^:\s*clock\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s*$", line)
            if m:
                clock.t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                continue
            m = re.match(r"^:\s*selected-options\s+(\[.*\])\s*$", line)
            if m:
                api.selected_options = json.loads(m.group(1))
                continue
            m = re.match(r"^:\s*program-options\s+(\{.*\})\s*$", line)
            if m:
                api.options_spec = json.loads(m.group(1))
                continue
            m = re.match(r"^:\s*sleep\s+(\d+)\s*$", line)
            if m:
                advance(int(m.group(1)))
                continue
            ev = parser.feed(line)
            if ev:
                w.on_event(*ev)
                w.tick()
    ev = parser.feed("")
    if ev:
        w.on_event(*ev)
    advance(120)
    out.log("replay done; last action: %s" % store.get().get("last_action", "none"))
    return out, store


# ---------- setup, status, test ----------

def ask(prompt, default=""):
    try:
        ans = input(prompt).strip()
    except EOFError:
        ans = ""
    return ans or default


def device_sign_in(cid, secret):
    """OAuth device flow. Returns True when tokens are saved."""
    dev = None
    for scope in SCOPES:
        try:
            st, obj = post_form("/security/oauth/device_authorization", {"client_id": cid, "scope": scope})
        except NetError as e:
            print("Couldn't reach Home Connect: %s" % e)
            return False
        if st == 200 and obj.get("device_code"):
            dev = obj
            break
        if "invalid_scope" in json.dumps(obj):
            continue
        print("Home Connect didn't accept the sign-in request: %s" % api_error(obj, st))
        print("Check the Client ID, and that the app uses the Device Flow.")
        return False
    if not dev:
        print("Home Connect refused every permission set this script asks for.")
        return False
    print("\nStep 2: sign in to Home Connect")
    print("  Open this link on your phone or computer, sign in with your Home Connect account and approve:")
    print("    %s" % (dev.get("verification_uri_complete") or dev.get("verification_uri")))
    if dev.get("user_code"):
        print("  If it asks for a code, enter: %s" % dev["user_code"])
    print("  Waiting for you to approve (Ctrl-C to cancel)...")
    interval = int(dev.get("interval") or 5)
    deadline = time.time() + int(dev.get("expires_in") or 600)
    form = {"grant_type": "device_code", "device_code": dev["device_code"], "client_id": cid}
    if secret:
        form["client_secret"] = secret
    while True:
        if time.time() > deadline:
            print("The sign-in link expired. Run setup again.")
            return False
        time.sleep(interval)
        try:
            st, obj = post_form("/security/oauth/token", form)
        except NetError as e:
            print("  (network hiccup: %s, still waiting)" % e)
            continue
        if st == 200 and obj.get("access_token"):
            save_tokens(obj)
            return True
        err = obj.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        if err == "access_denied":
            print("Access was denied in Home Connect. Nothing changed.")
        elif err == "expired_token":
            print("The sign-in link expired. Run setup again.")
        else:
            print("Sign-in failed: %s" % api_error(obj, st))
        return False


def cmd_setup():
    ensure_dir()
    clock, store = RealClock(), Store()
    out = Out(clock, store, echo=False)
    cfg = dict(DEFAULTS, **(load_config() or {}))
    print("Bosch dishwasher delayed start: setup\n")
    print("Step 1: your Home Connect developer app")
    print("  You need the Client ID and Client Secret of the app you registered at")
    print("  https://developer.home-connect.com (see the README).")
    keep = " (press Enter to keep the saved one)" if cfg.get("client_id") else ""
    cid = ask("  Client ID%s: " % keep, cfg.get("client_id") or "")
    if not cid:
        print("No Client ID entered, nothing saved.")
        return 1
    secret = getpass.getpass("  Client Secret (hidden as you type)%s: " % (
        " (press Enter to keep the saved one)" if cfg.get("client_secret") and cid == cfg.get("client_id")
        else "")).strip()
    if not secret and cid == cfg.get("client_id"):
        secret = cfg.get("client_secret") or ""
    cfg.update(client_id=cid, client_secret=secret)
    save_json(path("config.json"), cfg)

    if not device_sign_in(cid, secret):
        return 1
    store.set(needs_login=False, needs_login_notified=False)
    print("  Signed in.\n")

    try:
        st, obj = Api(store, out, clock).call("GET", "/api/homeappliances")
    except Exception as e:
        print("Couldn't list your appliances: %s" % e)
        return 1
    apps = ((obj or {}).get("data") or {}).get("homeappliances") or []
    dws = [a for a in apps if str(a.get("type", "")).lower() == "dishwasher"]
    if not dws:
        print("No dishwasher found on this Home Connect account (found: %s)." %
              (", ".join("%s %s" % (a.get("brand", ""), a.get("type", "")) for a in apps) or "nothing"))
        return 1
    pick = dws[0]
    if len(dws) > 1:
        print("Step 3: which dishwasher?")
        for i, a in enumerate(dws, 1):
            print("  %d) %s %s %s (%s)" % (i, a.get("brand", ""), a.get("name", ""), a.get("vib", ""),
                                         "online" if a.get("connected") else "offline"))
        while True:
            c = ask("  Number [1-%d]: " % len(dws))
            if c.isdigit() and 1 <= int(c) <= len(dws):
                pick = dws[int(c) - 1]
                break
    name = clean("%s %s" % (pick.get("brand", ""), pick.get("name", "") or "Dishwasher"))
    if pick.get("vib"):
        name += " (%s)" % pick["vib"]
    if pick["haId"] != cfg.get("ha_id"):
        store.set(program_options={}, session={})
    cfg.update(ha_id=pick["haId"], appliance_name=name)
    print("  Using: %s\n" % name)

    current = clock_label(datetime.combine(datetime.now().date(), hhmm(cfg["start_time"])))
    while True:
        t = parse_clock(ask("When should the dishwasher start? [%s]: " % current, current))
        if t:
            break
        print("  Please type a time like 12:00 AM, 11:30 PM or 23:30.")
    cfg["start_time"] = t

    print("\nPhone notifications (optional): install the free ntfy app, subscribe to a topic name only you")
    print("know, and type that topic here. Or type a full ntfy URL. Press Enter to skip.")
    keep = " (Enter keeps the current one, type 'none' to turn off)" if cfg.get("ntfy") else ""
    n = ask("  ntfy topic%s: " % keep, cfg.get("ntfy") or "")
    cfg["ntfy"] = None if n.lower() in ("", "none", "off") else n
    save_json(path("config.json"), cfg)
    out.log("setup done: %s, start %s, notifications %s"
            % (name, cfg["start_time"], "on" if cfg["ntfy"] else "off"))

    start_lbl = clock_label(datetime.combine(datetime.now().date(), hhmm(cfg["start_time"])))
    until_lbl = clock_label(datetime.combine(datetime.now().date(), hhmm(cfg["run_now_until"])))
    print("\nAll set. When someone turns the dishwasher on and closes the door without pressing Start,")
    print("it will be set to start at %s (between %s and %s it starts right away)." % (
        start_lbl, start_lbl, until_lbl))
    print("Remote Start has to be allowed on the dishwasher; if it isn't, the script says so and does nothing.")
    if ask("\nStart the watcher automatically whenever you log in? [Y/n]: ", "y").lower().startswith("y"):
        return cmd_install()
    print("OK. To run it yourself: uv run dishwasher_delay.py run")
    return 0


def not_set_up():
    sys.stderr.write("Not set up yet. Run:\n  %s\n" % SETUP_CMD)
    return 1


def ago(ts):
    mins = int((time.time() - ts) // 60)
    return "%s (%s)" % (datetime.fromtimestamp(ts).strftime("%b %d %I:%M %p"),
                        "just now" if mins < 1 else "%d min ago" % mins)


def cmd_status():
    cfg, tok = load_config(), load_tokens()
    if not cfg or not tok or not cfg.get("ha_id"):
        return not_set_up()
    clock, store = RealClock(), Store()
    s, today = store.get(), clock.now().strftime("%F")
    start, until, settle = settings(cfg)
    lbl = lambda t: clock_label(datetime.combine(datetime.now().date(), t))
    print("Signed in to Home Connect: %s" % ("NO, run: " + SETUP_CMD if s.get("needs_login") else "yes"))
    print("Dishwasher: %s" % cfg.get("appliance_name", "?"))
    print("Delayed start: %s (starts right away between %s and %s; acts %d s after the door closes)"
          % (lbl(start), lbl(start), lbl(until), settle))
    print("Phone notifications: %s (%d sent today, max %d)" % (
        "on (ntfy)" if cfg.get("ntfy") else "off, messages go to the log only",
        store.count("notifications", today), MAX_NOTIFY_PER_DAY))
    print("Watcher last heard from Home Connect: %s" % (ago(s["last_seen"]) if s.get("last_seen") else "never"))
    print("Last action: %s" % s.get("last_action", "none yet"))
    print("Log file: %s" % path("dishwasher-delay.log"))
    api = Api(store, Out(clock, store, echo=False), clock)
    try:
        st, obj = api.call("GET", "/api/homeappliances/%s/status" % cfg["ha_id"])
        if st == 200:
            print("Dishwasher right now:")
            for it in ((obj or {}).get("data") or {}).get("status") or []:
                print("  %s = %s" % (str(it.get("key")).rsplit(".", 1)[-1], short(it.get("value"))))
        else:
            print("Dishwasher right now: couldn't ask (%s)" % api_error(obj, st))
    except Exception as e:
        print("Dishwasher right now: couldn't ask (%s)" % (str(e) or type(e).__name__))
    print("Requests to Home Connect today: %d of %d" % (store.count("requests", today), DAILY_BUDGET))
    return 0


def cmd_test(dry):
    cfg = load_config()
    if not cfg or not load_tokens() or not cfg.get("ha_id"):
        return not_set_up()
    clock, store = RealClock(), Store()
    if store.get().get("needs_login"):
        return not_set_up()
    out = Out(clock, store, dry=dry, echo=True)
    api = Api(store, out, clock)
    out.log("test%s" % (" --dry-run" if dry else ""))
    try:
        result, detail = send_delay(api, cfg["ha_id"], out, clock, dry, cfg)
    except (NetError, RateLimited, NeedsLogin, NotLoggedIn) as e:
        result, detail = "failed", str(e) or type(e).__name__
    out.log("test result: %s - %s" % (result, detail))
    if not dry:
        store.set(last_action="%s test %s: %s" % (clock.now().strftime("%Y-%m-%d %H:%M"), result, detail))
    print({"ok": "Done: %s." % detail,
           "not_ready": "Not sent: the dishwasher has to be on, door closed, not started (%s)." % detail,
           "remote_off": "Not sent: Remote Start is off on the dishwasher (%s)." % detail,
           "failed": "Failed: %s." % detail}[result])
    return 0 if result == "ok" else 1


# ---------- install / uninstall (start `run` at login) ----------

LAUNCHD_LABEL = "local." + APP
WIN_TASK = "BoschDishwasherDelay"


def run_command(windowless=False):
    """Absolute command line for `run`, resolved now so the login service doesn't depend on PATH."""
    script = os.path.abspath(__file__)
    uv = shutil.which("uv")
    if uv:
        uv = os.path.abspath(uv)
        if windowless:
            # uvw.exe is uv's no-console launcher on Windows (newer uv releases).
            uvw = os.path.join(os.path.dirname(uv), "uvw.exe")
            uv = uvw if os.path.exists(uvw) else uv
        return [uv, "run", "--quiet", "--script", script, "run"]
    py = sys.executable
    if windowless:
        pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
        py = pyw if os.path.exists(pyw) else py
    return [py, script, "run"]


def sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def extra_env():
    return {"BOSCH_DELAY_HOME": os.environ["BOSCH_DELAY_HOME"]} if os.environ.get("BOSCH_DELAY_HOME") else {}


def macos_plist_path():
    return os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LAUNCHD_LABEL)


def install_macos():
    p = macos_plist_path()
    plist = {"Label": LAUNCHD_LABEL, "ProgramArguments": run_command(), "RunAtLoad": True,
             "KeepAlive": True, "ThrottleInterval": RESTART_WAIT_S,
             "StandardOutPath": path("service.log"), "StandardErrorPath": path("service.log")}
    if extra_env():
        plist["EnvironmentVariables"] = extra_env()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        plistlib.dump(plist, f)
    domain = "gui/%d" % os.getuid()
    sh(["launchctl", "bootout", "%s/%s" % (domain, LAUNCHD_LABEL)])  # restart if already loaded
    rc, msg = sh(["launchctl", "bootstrap", domain, p])
    if rc != 0:
        print("Wrote %s but launchctl couldn't start it: %s" % (p, msg))
        return 1
    print("Installed a LaunchAgent: %s\nIt runs now and every time you log in." % p)
    print("To undo: uv run dishwasher_delay.py uninstall")
    return 0


def uninstall_macos():
    p = macos_plist_path()
    sh(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LAUNCHD_LABEL)])
    if os.path.exists(p):
        os.remove(p)
        print("Stopped and removed %s" % p)
    else:
        print("Nothing to remove (%s not found)." % p)
    return 0


def systemd_unit_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", APP + ".service")


def install_linux():
    p = systemd_unit_path()
    q = lambda a: '"%s"' % a.replace("\\", "\\\\").replace('"', '\\"')
    env = "".join('Environment=%s=%s\n' % (k, q(v)) for k, v in extra_env().items())
    unit = ("[Unit]\nDescription=Bosch dishwasher delayed start\n"
            "After=network-online.target\nWants=network-online.target\n\n"
            "[Service]\nExecStart=%s\n%sRestart=always\nRestartSec=%d\n\n"
            "[Install]\nWantedBy=default.target\n" % (" ".join(q(a) for a in run_command()), env, RESTART_WAIT_S))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(unit)
    for cmd in (["daemon-reload"], ["enable", APP], ["restart", APP]):
        rc, msg = sh(["systemctl", "--user"] + cmd)
        if rc != 0:
            print("Wrote %s but `systemctl --user %s` failed: %s" % (p, " ".join(cmd), msg))
            return 1
    print("Installed a systemd user service: %s\nIt runs now and every time you log in." % p)
    print("On a machine nobody logs in to (like a Raspberry Pi), also run once:  sudo loginctl enable-linger $USER")
    print("Logs: journalctl --user -u %s, and %s" % (APP, path("dishwasher-delay.log")))
    print("To undo: uv run dishwasher_delay.py uninstall")
    return 0


def uninstall_linux():
    p = systemd_unit_path()
    sh(["systemctl", "--user", "disable", "--now", APP])
    if os.path.exists(p):
        os.remove(p)
        sh(["systemctl", "--user", "daemon-reload"])
        print("Stopped and removed %s" % p)
    else:
        print("Nothing to remove (%s not found)." % p)
    return 0


def install_windows():
    # Why: a task XML, not `schtasks /SC ONLOGON /TR`, so the task has no 3-day run limit and keeps
    # running on battery. With uvw.exe/pythonw.exe it runs without a console window; if neither exists
    # it falls back to uv.exe/python.exe and a console window stays open while it runs.
    cmd = run_command(windowless=True)
    user = "%s\\%s" % (os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", ""))
    env_note = ""
    if extra_env():
        env_note = " (BOSCH_DELAY_HOME is not passed to the task; set it as a user environment variable)"
    xml = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>{cmd}</Command><Arguments>{args}</Arguments></Exec></Actions>
</Task>
""".format(user=xml_escape(user), cmd=xml_escape(cmd[0]), args=xml_escape(subprocess.list2cmdline(cmd[1:])))
    ensure_dir()
    xml_path = path("task.xml")
    with open(xml_path, "w", encoding="utf-16") as f:
        f.write(xml)
    sh(["schtasks", "/End", "/TN", WIN_TASK])
    rc, msg = sh(["schtasks", "/Create", "/TN", WIN_TASK, "/XML", xml_path, "/F"])
    if rc != 0:
        print("Couldn't create the scheduled task: %s" % msg)
        return 1
    sh(["schtasks", "/Run", "/TN", WIN_TASK])
    print("Installed a Task Scheduler task '%s' that starts at logon%s." % (WIN_TASK, env_note))
    if os.path.basename(cmd[0]).lower() not in ("uvw.exe", "pythonw.exe"):
        print("Note: no windowless launcher found, so a console window stays open while it runs.")
    print("To undo: uv run dishwasher_delay.py uninstall")
    return 0


def uninstall_windows():
    sh(["schtasks", "/End", "/TN", WIN_TASK])
    rc, msg = sh(["schtasks", "/Delete", "/TN", WIN_TASK, "/F"])
    print("Removed the scheduled task '%s'." % WIN_TASK if rc == 0 else "Nothing removed: %s" % msg)
    return 0


def platform_name():
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return None


def cmd_install():
    fn = {"macos": install_macos, "windows": install_windows, "linux": install_linux}.get(platform_name())
    if not fn:
        print("Automatic start isn't supported on %s; run `uv run dishwasher_delay.py run` yourself." % sys.platform)
        return 1
    if not (load_config() or {}).get("ha_id"):
        print("Note: setup isn't finished; the watcher will wait until you run: %s" % SETUP_CMD)
    return fn()


def cmd_uninstall():
    fn = {"macos": uninstall_macos, "windows": uninstall_windows, "linux": uninstall_linux}.get(platform_name())
    if not fn:
        print("Nothing to uninstall on %s." % sys.platform)
        return 1
    return fn()


def main(argv=None):
    p = argparse.ArgumentParser(prog="dishwasher_delay.py", description=__doc__.split("\n\n")[1],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", metavar="command")
    sub.add_parser("setup", help="first-time setup (sign in, pick the dishwasher, start time)")
    sp = sub.add_parser("run", help="keep watching the dishwasher")
    sp.add_argument("--dry-run", action="store_true", help="log what it would send, send nothing")
    sub.add_parser("status", help="show what it's doing")
    sp = sub.add_parser("test", help="send the delayed start now (same checks as run)")
    sp.add_argument("--dry-run", action="store_true", help="show the request, send nothing")
    sub.add_parser("install", help="start automatically at login")
    sub.add_parser("uninstall", help="undo install")
    sp = sub.add_parser("replay", help="replay a recorded event stream (dry run, for tests)")
    sp.add_argument("file")
    a = p.parse_args(argv)
    if a.cmd == "setup":
        try:
            return cmd_setup()
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130
    if a.cmd == "run":
        return cmd_run(a.dry_run)
    if a.cmd == "status":
        return cmd_status()
    if a.cmd == "test":
        return cmd_test(a.dry_run)
    if a.cmd == "install":
        return cmd_install()
    if a.cmd == "uninstall":
        return cmd_uninstall()
    if a.cmd == "replay":
        replay(a.file)
        return 0
    p.print_help()
    return 64


if __name__ == "__main__":
    sys.exit(main())
