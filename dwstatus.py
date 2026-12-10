"""dragonwilds-status — who's online on a RuneScape: Dragonwilds dedicated server.

The server has no query API, so this follows its log file (mounted read-only) and keeps:
online players, join/leave times, session history, last save, paused/awake, game version.
Container up/down + CPU/RAM come from a read-only Docker socket proxy (optional).

  GET /status   JSON for a dashboard card or web page
  GET /healthz  "ok"

Raw log lines are never exposed: they contain the join password and player IPs.
"""
import calendar
import glob
import json
import os
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG_DIR = os.environ.get("LOG_DIR", "/logs")
LOG_NAME = "RSDragonwilds.log"
STEAM_DIR = os.environ.get("STEAM_DIR", "/steam")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DOCKER_API = os.environ.get("DOCKER_API", "http://dockerproxy:2375").rstrip("/")   # "" = no Docker data
CONTAINER = os.environ.get("GAME_CONTAINER", "rsdw")
HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8087"))
DEFAULT_MAX_PLAYERS = int(os.environ.get("DEFAULT_MAX_PLAYERS", "6"))   # until the log reports the build's limit
CORS_ORIGIN = os.environ.get("CORS_ORIGIN", "")   # origin allowed to read /status from a browser; empty = no CORS header
KEEP_SESSIONS = int(os.environ.get("KEEP_SESSIONS", "3000"))

# ------------------------------------------------------------------ log format
LINE = re.compile(r"^\[(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d):(\d{3})\]\[\s*\d+\](.*)$")
OPEN = re.compile(r"Log file open, (\d\d)/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d)")
# Joins name the *character*; leaves name the *account* (e.g. character "Bob", account "bob_account"),
# so the two are matched on the EOS account id they both carry.
JOIN = re.compile(r"LogDominionPlayerControllerBase: PlayerChar entered world \[Account\[(?:XP:)?([^\]]*)\] Character Name\[(.*?)\] Guid\[")
LEAVE = re.compile(r"LogDomMatcherSession: Player Removed from session \[([^\]]*)\]-\[(.*)\]\s*$")
CLEAN_EXIT = re.compile(r"RequestGameExit : Server saving World and Player state for Account\[[^\]]*\] Character Name\[(.*?)\] Guid\[")
WORLD = re.compile(r"LogDomServerGameMode: Loading configured world \[(.*?)\]")
VERSION = re.compile(r"IsNetworkCompatibleOverride: LocalVersion = (\d+)")
MAXP = re.compile(r"Maximum allowed player number by this build is (\d+)")
SAVED = "Save completed SUCCESSFULLY"
PAUSED = "LogDomGameMode: Requested pausing"
UNPAUSED = "LogDomGameMode: Requested unpausing"


def parse_ts(m):
    y, mo, d, h, mi, s, ms = (int(x) for x in m.groups()[:7])
    return calendar.timegm((y, mo, d, h, mi, s)) + ms / 1000   # log times are UTC


def open_ts(line):
    m = OPEN.search(line)
    if not m:
        return None
    mo, d, y, h, mi, s = (int(x) for x in m.groups())
    return float(calendar.timegm((2000 + y, mo, d, h, mi, s)))


def local_midnight(now):
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


# ------------------------------------------------------------------ history (persisted)
class History:
    """Finished sessions, deduped by (name, start) so replaying a log never double-counts."""

    def __init__(self, path=None):
        self.path = path
        self.sessions, self.peak = [], {"n": 0, "at": None}
        if path:
            try:
                with open(path) as f:
                    d = json.load(f)
                self.sessions, self.peak = d.get("sessions", []), d.get("peak") or self.peak
            except (OSError, ValueError):
                pass
        self.keys = {(s["name"], s["start"]) for s in self.sessions}
        self.dirty = False

    def add(self, name, start, end, how):
        if (name, start) in self.keys:
            return False
        self.keys.add((name, start))
        self.sessions.append({"name": name, "start": start, "end": end, "how": how})
        self.sessions.sort(key=lambda s: s["start"])
        del self.sessions[:-KEEP_SESSIONS]
        self.dirty = True
        return True

    def note_peak(self, n, at):
        if n > self.peak["n"]:
            self.peak = {"n": n, "at": at}
            self.dirty = True

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"sessions": self.sessions, "peak": self.peak}, f)
        os.replace(tmp, self.path)
        self.dirty = False


# ------------------------------------------------------------------ state from log lines
class Tracker:
    """Feeds on log lines of one server run at a time."""

    def __init__(self, history):
        self.history = history
        self.reset(None)

    def reset(self, started):
        self.started = started
        self.online = {}          # character name -> join ts
        self.ids = {}             # EOS account id -> character name, for whoever is online
        self.clean = set()        # names that logged out from the menu (vs dropped)
        self.world = self.version = self.max_players = None
        self.last_save, self.saves, self.paused, self.last_ts = None, 0, None, started

    def feed(self, line):
        line = line.rstrip("\r\n").lstrip("﻿")
        m = LINE.match(line)
        if not m:
            t = open_ts(line)
            if t is not None:
                self.reset(t)
            return
        ts, msg = parse_ts(m), m.group(8)
        self.last_ts = ts
        if self.started is None:
            self.started = ts
        if (j := JOIN.search(msg)):
            acct, name = j.groups()
            self.ids[acct] = name
            if name not in self.online:
                self.online[name] = ts
                self.clean.discard(name)
                self.history.note_peak(len(self.online), ts)
        elif (lv := LEAVE.search(msg)):
            name = self.ids.pop(lv.group(1), lv.group(2))
            start = self.online.pop(name, None)
            if start is not None:
                how = "left" if name in self.clean else "dropped"
                self.clean.discard(name)
                self.history.add(name, start, ts, how)
        elif (c := CLEAN_EXIT.search(msg)):
            self.clean.add(c.group(1))
        elif SAVED in msg:
            self.last_save, self.saves = ts, self.saves + 1
        elif msg.startswith(PAUSED):
            self.paused = True
        elif msg.startswith(UNPAUSED):
            self.paused = False
        elif (w := WORLD.search(msg)):
            self.world = w.group(1)
        elif (v := VERSION.search(msg)):
            self.version = int(v.group(1))
        elif (mp := MAXP.search(msg)):
            self.max_players = int(mp.group(1))

    def end_run(self):
        """The server restarted (new log file): whoever was online got bumped at the last log line."""
        for name, start in self.online.items():
            self.history.add(name, start, max(self.last_ts or start, start), "server restart")
        self.online.clear()
        self.ids.clear()


# ------------------------------------------------------------------ log follower
class Follower:
    """Tails RSDragonwilds.log; a new file (inode change / shrink) means the server restarted."""

    def __init__(self, tracker, history):
        self.t, self.h = tracker, history
        self.f, self.ino, self.buf = None, None, b""

    def replay_backups(self):
        """Fold sessions from rotated logs into history (first run, or runs missed while we were down)."""
        for p in sorted(glob.glob(os.path.join(LOG_DIR, "RSDragonwilds-backup-*.log"))):
            with open(p, "rb") as f:
                for line in f:
                    self.t.feed(line.decode("utf-8", "replace"))
            self.t.end_run()
        self.t.reset(None)
        self.h.save()

    def _open(self):
        try:
            f = open(os.path.join(LOG_DIR, LOG_NAME), "rb")
        except OSError:
            return False
        self.f, self.ino, self.buf = f, os.fstat(f.fileno()).st_ino, b""
        return True

    def _drain(self):
        chunk = self.f.read()
        if not chunk:
            return
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            self.t.feed(line.decode("utf-8", "replace"))

    def poll(self):
        if self.f is None:
            if not self._open():
                return
            self.t.reset(None)
        self._drain()
        try:
            st = os.stat(os.path.join(LOG_DIR, LOG_NAME))
        except OSError:
            return   # mid-rotation; try again next poll
        if st.st_ino != self.ino or st.st_size < self.f.tell():
            self._drain()   # whatever the old file still had
            self.t.end_run()
            self.h.save()
            self.f.close()
            self.f = None
            if self._open():
                self.t.reset(None)
                self._drain()


# ------------------------------------------------------------------ docker + steam
class Docker:
    def __init__(self):
        self.info, self.stats, self.err = None, None, None
        self._prev = None

    def get(self, path, timeout=8):
        with urllib.request.urlopen(f"{DOCKER_API}{path}", timeout=timeout) as r:
            return json.load(r)

    def refresh(self, with_stats):
        if not DOCKER_API:
            return
        try:
            c = self.get(f"/containers/{CONTAINER}/json")
            st = c.get("State") or {}
            self.info = {"running": bool(st.get("Running")), "status": st.get("Status"),
                         "started": iso(st.get("StartedAt")), "restarts": c.get("RestartCount", 0)}
            self.err = None
            if with_stats and st.get("Running"):
                s = self.get(f"/containers/{CONTAINER}/stats?stream=false", timeout=15)
                cpu, pre = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
                dc = cpu.get("cpu_usage", {}).get("total_usage", 0) - pre.get("cpu_usage", {}).get("total_usage", 0)
                ds = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
                ncpu = cpu.get("online_cpus") or 1
                mem = s.get("memory_stats") or {}
                used = mem.get("usage", 0) - (mem.get("stats") or {}).get("inactive_file", 0)
                self.stats = {"cpu_pct": round(dc / ds * ncpu * 100, 1) if ds > 0 else None,
                              "mem": used, "mem_limit": mem.get("limit")}
            elif not st.get("Running"):
                self.stats = None
        except Exception as ex:   # noqa: BLE001
            self.err = f"{type(ex).__name__}: {str(ex)[:100]}"
            self.info = None


def iso(s):
    if not s or s.startswith("0001"):
        return None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", s)
    return float(calendar.timegm(tuple(int(x) for x in m.groups()))) if m else None


def steam_build():
    for p in glob.glob(os.path.join(STEAM_DIR, "appmanifest_*.acf")):
        try:
            txt = open(p).read()
        except OSError:
            continue
        b = re.search(r'"buildid"\s+"(\d+)"', txt)
        u = re.search(r'"LastUpdated"\s+"(\d+)"', txt)
        return {"build": b and b.group(1), "updated": u and int(u.group(1))}
    return {}


# ------------------------------------------------------------------ snapshot
def snapshot(t, h, docker, steam, now=None):
    now = now or time.time()
    info = docker.info
    up = None if info is None else info["running"]
    online = t.online if up is not False else {}
    midnight, week = local_midnight(now), now - 7 * 86400
    players = {}
    sessions = h.sessions + [{"name": n, "start": s, "end": now, "how": "online"} for n, s in online.items()]
    for s in sessions:
        p = players.setdefault(s["name"], {"name": s["name"], "total_s": 0, "week_s": 0, "today_s": 0,
                                           "sessions": 0, "last_seen": None, "online": False})
        p["sessions"] += 1
        p["total_s"] += s["end"] - s["start"]
        p["week_s"] += max(0, s["end"] - max(s["start"], week))
        p["today_s"] += max(0, s["end"] - max(s["start"], midnight))
        p["last_seen"] = max(p["last_seen"] or 0, s["end"])
    for n, since in online.items():
        players[n].update(online=True, since=since)
    plist = sorted(players.values(), key=lambda p: (not p["online"], -(p["last_seen"] or 0)))
    for p in plist:
        for k in ("total_s", "week_s", "today_s"):
            p[k] = round(p[k])
    stats = docker.stats or {}
    return {
        "generated": now,
        "server": {"state": "unknown" if up is None else "up" if up else "down",
                   "status": info and info["status"], "started": info and info["started"],
                   "restarts": info and info["restarts"], "docker_error": docker.err,
                   "log_started": t.started, "world": t.world, "version": t.version,
                   "paused": t.paused if up else None, "last_save": t.last_save, "saves": t.saves,
                   "cpu_pct": stats.get("cpu_pct"), "mem": stats.get("mem"), "mem_limit": stats.get("mem_limit"),
                   "build": steam.get("build"), "build_updated": steam.get("updated")},
        "capacity": t.max_players or DEFAULT_MAX_PLAYERS,
        "online_now": len(online),
        "online": [{"name": n, "since": s} for n, s in sorted(online.items(), key=lambda x: x[1])],
        "players": plist,
        "today": {"play_s": sum(p["today_s"] for p in plist), "players": sum(p["today_s"] > 0 for p in plist)},
        "peak": h.peak,
        "recent": list(reversed(h.sessions[-8:])),
    }


# ------------------------------------------------------------------ main
def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    lock = threading.Lock()
    history = History(os.path.join(DATA_DIR, "history.json"))
    tracker = Tracker(history)
    follower = Follower(tracker, history)
    docker, steam = Docker(), {}

    follower.replay_backups()
    follower.poll()
    history.save()
    print(f"replayed: {len(history.sessions)} sessions, online now: {sorted(tracker.online)}", flush=True)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/healthz":
                body, ctype = b"ok", "text/plain"
            elif self.path.split("?")[0] == "/status":
                with lock:
                    body = json.dumps(snapshot(tracker, history, docker, steam)).encode()
                ctype = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            if CORS_ORIGIN:
                self.send_header("Access-Control-Allow-Origin", CORS_ORIGIN)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    threading.Thread(target=ThreadingHTTPServer((HOST, PORT), H).serve_forever, daemon=True).start()

    def docker_loop():
        n = 0
        while True:
            docker.refresh(with_stats=n % 2 == 0)
            if n % 20 == 0:
                steam.clear()
                steam.update(steam_build())
            n += 1
            time.sleep(15)
    threading.Thread(target=docker_loop, daemon=True).start()

    while True:
        with lock:
            follower.poll()
            if history.dirty:
                history.save()
        time.sleep(1)


if __name__ == "__main__":
    main()
