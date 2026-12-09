#!/usr/bin/env python3
"""Adaptive CPU workload for a Linux VM. Requires Python 3.8+ (standard library)."""

import argparse
import fcntl
import logging
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime


WEEK = 7 * 24 * 60
MIN_HIGH = 706                 # 7% of a full week, rounded up
MIN_VALID = 9576               # 95% of a full week
INTERVAL = 5                   # seconds between host CPU samples
THRESHOLD = 22                 # count minutes with a margin over 20%
TARGET = 30                    # desired host CPU utilization during a window


def parse_time(value):
    try:
        clock = datetime.strptime(value, "%H:%M")
    except ValueError:
        raise argparse.ArgumentTypeError("expected HH:MM (24-hour clock)")
    return clock.hour * 60 + clock.minute


def scheduled(minute, starts, duration):
    return any((minute - start) % 1440 < duration for start in starts)


def host_ticks():
    with open("/proc/stat", encoding="ascii") as stat:
        # user..steal. guest and guest_nice are already included in user/nice.
        user, nice, system, idle, wait, irq, softirq, steal = map(
            int, stat.readline().split()[1:9])
    busy = user + nice + system + irq + softirq
    return busy, busy + idle + wait + steal


def process_ticks(pid):
    # Fields after the closing ')' start at field 3. utime/stime are 14/15.
    data = Path("/proc/{}/stat".format(pid)).read_text().rsplit(")", 1)[1].split()
    return int(data[11]) + int(data[12])


def worker():
    os.nice(10)
    duty = 0
    while True:
        start = time.monotonic()
        end = start + 0.2
        busy_end = start + 0.2 * duty / 100
        while time.monotonic() < busy_end:
            pass
        # The parent owns the only write end. EOF also stops us if it crashes.
        ready, _, _ = select.select([0], [], [], max(0, end - time.monotonic())
                                    if duty else None)
        if ready:
            msg = os.read(0, 4096)
            if not msg:
                return
            duty = msg[-1]


class Load:
    def __init__(self):
        self.children = []
        self.duty = 0

    def ticks(self):
        for child in self.children:
            if child.poll() is not None:
                raise RuntimeError("CPU worker exited unexpectedly")
        return sum(process_ticks(p.pid) for p in self.children)

    def set(self, duty):
        if duty == self.duty:
            return
        if not self.children and duty:
            for _ in os.sched_getaffinity(0):
                self.children.append(subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--worker"],
                    stdin=subprocess.PIPE, bufsize=0, close_fds=True))
        for child in self.children:
            child.stdin.write(bytes([duty]))
        self.duty = duty

    def stop(self):
        for child in self.children:
            child.stdin.close()
        for child in self.children:
            child.wait()
        self.children.clear()
        self.duty = 0


def next_duty(old, busy, total, own):
    external = 100 * max(0, busy - own) / total
    desired = max(0, min(TARGET, round(TARGET - external)))
    # Back off immediately. Increase by at most five points per sample.
    return min(desired, old + 5)


class History:
    def __init__(self, db):
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS minutes "
                   "(minute INTEGER PRIMARY KEY, cpu REAL NOT NULL)")
        self.minute = None
        self.clear()
        self.high = self.valid = 0

    def clear(self):
        self.busy = self.total = 0
        self.seconds = 0.0

    def advance(self, minute):
        if minute == self.minute:
            return
        with self.db:
            if self.minute is not None and self.seconds >= 55 and self.total > 0:
                self.db.execute("INSERT OR REPLACE INTO minutes VALUES (?, ?)",
                                (self.minute, 100 * self.busy / self.total))
            self.db.execute("DELETE FROM minutes WHERE minute < ?", (minute - WEEK,))
        self.valid, self.high = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(cpu >= ?), 0) FROM minutes "
            "WHERE minute >= ? AND minute < ?", (THRESHOLD, minute - WEEK, minute)
        ).fetchone()
        self.minute = minute
        self.clear()

    def sufficient(self):
        return self.valid >= MIN_VALID and self.high >= MIN_HIGH


def monitor(db, starts, duration, stop):
    history, load = History(db), Load()
    previous_mode = None
    try:
        last_time, last_mono = time.time(), time.monotonic()
        last_busy, last_total = host_ticks()
        last_own = 0
        while not stop.wait(max(0.05, INTERVAL - time.time() % INTERVAL)):
            now, mono = time.time(), time.monotonic()
            busy, total = host_ticks()
            own = load.ticks()
            delta_busy, delta_total = busy - last_busy, total - last_total
            elapsed = mono - last_mono
            usable = (0 < delta_total and 0 <= delta_busy <= delta_total
                      and 0 < elapsed <= INTERVAL + 2
                      and abs(now - last_time - elapsed) < 1)
            if usable:
                # Attribute the sample to its midpoint; a sample ending at :00
                # belongs to the minute that has just finished.
                history.advance(int((last_time + now) / 120))
                history.seconds += elapsed
                history.busy += delta_busy
                history.total += delta_total
            history.advance(int(now // 60))
            local = time.localtime(now)
            inside = scheduled(local.tm_hour * 60 + local.tm_min, starts, duration)
            mode = ("outside window" if not inside else
                    "weekly target met" if history.sufficient() else "active window")
            if mode != previous_mode:
                logging.info("%s | high minutes=%d, observed=%d/%d",
                             mode, history.high, history.valid, WEEK)
                previous_mode = mode
            if mode == "active window" and usable:
                load.set(next_duty(load.duty, delta_busy, delta_total, own - last_own))
            else:
                load.stop()
                own = 0
            last_time, last_mono = now, mono
            last_busy, last_total, last_own = busy, total, own
    finally:
        load.stop()


def main():
    if sys.argv[1:] == ["--worker"]:
        worker()
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", nargs=2, type=parse_time, metavar=("HH:MM", "HH:MM"),
                        default=[120, 300], help="two daily starts in server local time")
    parser.add_argument("--duration-minutes", type=int, choices=range(1, 61), metavar="1..60",
                        default=60, help="maximum minutes per window (default 60)")
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/oci-keepalive"))
    args = parser.parse_args()
    distance = abs(args.windows[0] - args.windows[1])
    if min(distance, 1440 - distance) < args.duration_minutes:
        parser.error("the two windows must not overlap")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((args.state_dir / "instance.lock").open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "another instance is already using this state directory\n")
        db = stack.enter_context(closing(sqlite3.connect(str(args.state_dir / "history.db"))))
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        monitor(db, args.windows, args.duration_minutes, stop)


if __name__ == "__main__":
    main()
