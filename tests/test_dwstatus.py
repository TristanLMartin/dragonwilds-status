"""Run: python3 -m unittest discover -s tests

session.log is a server log excerpt in the real Dragonwilds format; player names, account ids, the join
password and addresses are synthetic or redacted.
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dwstatus as dw  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "session.log")
LINES = open(FIXTURE, encoding="utf-8").read().splitlines()


def ts(s):
    return dw.parse_ts(dw.LINE.match(s))


def line(t, msg):
    return f"[2025.03.06-{t}:000][  1]{msg}"


def acct(name):
    return "00" + name.encode().hex()


def join(t, name):
    return line(t, f"LogDominionPlayerControllerBase: PlayerChar entered world [Account[XP:{acct(name)}] Character Name[{name}] Guid[DCG:1] Type[0]]")


def leave(t, name, account=None):
    return line(t, f"LogDomMatcherSession: Player Removed from session [{acct(name)}]-[{account or name}]")


def clean_exit(t, name):
    return line(t, f"LogDominionPlayerController: RequestGameExit : Server saving World and Player state for Account[XP:abc] Character Name[{name}] Guid[DCG:1] Type[0]")


class FakeDocker:
    def __init__(self, running=True):
        self.info = None if running is None else {"running": running, "status": "running" if running else "exited",
                                                  "started": 0, "restarts": 0}
        self.stats, self.err = None, None


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.h = dw.History()
        self.t = dw.Tracker(self.h)

    def feed(self, lines):
        for x in lines:
            self.t.feed(x)

    def test_replay_fixture(self):
        self.feed(LINES)
        self.assertEqual(self.t.online, {})
        self.assertEqual([(s["name"], s["how"]) for s in self.h.sessions], [("Alice", "left"), ("Alice", "left")])
        first = self.h.sessions[0]
        self.assertAlmostEqual(first["end"] - first["start"], 42.026, places=2)   # 17.36.04.583 -> 17.36.46.609
        self.assertEqual(self.t.world, "#1 Example World")
        self.assertEqual(self.t.version, 251384)
        self.assertEqual(self.t.max_players, 6)
        self.assertTrue(self.t.paused)
        self.assertEqual(self.t.saves, 4)
        self.assertEqual(self.t.last_save, ts("[2025.03.06-17.47.12:436][234]x"))
        self.assertEqual(self.t.started, dw.open_ts(LINES[0].lstrip("﻿")))

    def test_online_mid_session(self):
        cut = next(i for i, x in enumerate(LINES) if "entered world" in x and "17.45.04" in x)
        self.feed(LINES[:cut + 1])
        self.assertEqual(list(self.t.online), ["Alice"])
        self.assertFalse(self.t.paused)

    def test_replaying_twice_does_not_double_count(self):
        self.feed(LINES)
        self.t.reset(None)
        self.feed(LINES)
        self.assertEqual(len(self.h.sessions), 2)

    def test_dropped_vs_left_and_peak(self):
        self.feed([join("18.00.00", "Ann"), join("18.00.05", "Bob"), clean_exit("18.10.00", "Ann"),
                   leave("18.10.01", "Ann"), leave("18.20.00", "Bob")])
        self.assertEqual({s["name"]: s["how"] for s in self.h.sessions}, {"Ann": "left", "Bob": "dropped"})
        self.assertEqual(self.h.peak["n"], 2)

    def test_duplicate_enter_world_is_one_session(self):
        self.feed([join("18.00.00", "Ann"), join("18.03.00", "Ann"), leave("18.10.00", "Ann")])
        self.assertEqual(len(self.h.sessions), 1)
        self.assertEqual(self.h.sessions[0]["end"] - self.h.sessions[0]["start"], 600)

    def test_server_restart_bumps_everyone(self):
        self.feed([join("18.00.00", "Ann"), line("18.05.00", "LogPersistence: Save completed SUCCESSFULLY (slot: x)")])
        self.t.end_run()
        self.assertEqual(self.t.online, {})
        self.assertEqual(self.h.sessions[0]["how"], "server restart")
        self.assertEqual(self.h.sessions[0]["end"], ts(line("18.05.00", "")))

    def test_leave_names_the_account_not_the_character(self):
        # a player joins under their character name and leaves under their account name
        self.feed([join("18.00.00", "Bob"), clean_exit("18.30.00", "Bob"), leave("18.30.05", "Bob", account="bob_account")])
        self.assertEqual(self.t.online, {})
        self.assertEqual([(s["name"], s["how"]) for s in self.h.sessions], [("Bob", "left")])

    def test_names_with_brackets(self):
        self.feed([join("18.00.00", "x]y"), leave("18.01.00", "x]y")])
        self.assertEqual(self.h.sessions[0]["name"], "x]y")


class FollowerTest(unittest.TestCase):
    def test_tail_rotation_and_backup_replay(self):
        with tempfile.TemporaryDirectory() as d:
            dw.LOG_DIR = d
            path = os.path.join(d, dw.LOG_NAME)
            # an older run that ended while Cy was online
            with open(os.path.join(d, "RSDragonwilds-backup-2025.03.05-20.00.00.log"), "w") as f:
                f.write("﻿Log file open, 03/05/25 19:00:00\n" + join("19.10.00", "Cy").replace("03.06", "03.05") + "\n")
            with open(path, "w") as f:
                f.write("﻿Log file open, 03/06/25 17:34:12\n" + join("18.00.00", "Ann") + "\n" + "[2025.03.06-18.00.01:000][  1]Partial")
            h = dw.History()
            t = dw.Tracker(h)
            fo = dw.Follower(t, h)
            fo.replay_backups()
            self.assertEqual([(s["name"], s["how"]) for s in h.sessions], [("Cy", "server restart")])
            fo.poll()
            self.assertEqual(list(t.online), ["Ann"])
            with open(path, "a") as f:
                f.write(" line\n" + join("18.01.00", "Bob") + "\n")
            fo.poll()
            self.assertEqual(sorted(t.online), ["Ann", "Bob"])
            # server restart: log rotated, new file
            os.rename(path, os.path.join(d, "RSDragonwilds-backup-2025.03.06-18.05.00.log"))
            with open(path, "w") as f:
                f.write("﻿Log file open, 03/06/25 18.05.30\n")
            fo.poll()
            self.assertEqual(t.online, {})
            self.assertEqual(sorted(s["name"] for s in h.sessions if s["how"] == "server restart"), ["Ann", "Bob", "Cy"])


class SnapshotTest(unittest.TestCase):
    def test_snapshot_shape_and_privacy(self):
        h = dw.History()
        t = dw.Tracker(h)
        for x in LINES:
            t.feed(x)
        t.feed(join("18.20.00", "Ann"))
        now = ts(line("18.30.00", ""))
        s = dw.snapshot(t, h, FakeDocker(True), {"build": "1234567", "updated": 1}, now=now)
        self.assertEqual(s["online_now"], 1)
        self.assertEqual(s["online"][0]["name"], "Ann")
        self.assertEqual(s["server"]["state"], "up")
        ann = next(p for p in s["players"] if p["name"] == "Ann")
        self.assertTrue(ann["online"])
        self.assertEqual(ann["total_s"], 600)
        alice = next(p for p in s["players"] if p["name"] == "Alice")
        self.assertEqual(alice["sessions"], 2)
        blob = json.dumps(s)
        for secret in ("203.0.113.7", "REDACTED", "aaaabbbb"):
            self.assertNotIn(secret, blob)

    def test_server_down_shows_nobody(self):
        h = dw.History()
        t = dw.Tracker(h)
        t.feed(join("18.20.00", "Ann"))
        s = dw.snapshot(t, h, FakeDocker(False), {}, now=ts(line("18.30.00", "")))
        self.assertEqual((s["server"]["state"], s["online_now"]), ("down", 0))


    def test_without_docker_state_shows_log_players(self):
        h = dw.History()
        t = dw.Tracker(h)
        t.feed(join("18.20.00", "Ann"))
        s = dw.snapshot(t, h, FakeDocker(None), {}, now=ts(line("18.30.00", "")))
        self.assertEqual((s["server"]["state"], s["online_now"], s["capacity"]), ("unknown", 1, 6))

    def test_docker_disabled_skips_requests(self):
        old, dw.DOCKER_API = dw.DOCKER_API, ""
        self.addCleanup(setattr, dw, "DOCKER_API", old)
        d = dw.Docker()
        d.refresh(with_stats=True)
        self.assertEqual((d.info, d.err), (None, None))

if __name__ == "__main__":
    unittest.main()
