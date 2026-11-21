"""Regression tests for the collector's follow loop.

Uses a fake journalctl (first in PATH) so the paths a real journal cannot
reproduce on demand — a quiet journal, a journalctl that keeps dying, a
wedged journalctl, a line with an invalid UTF-8 byte — can be exercised.
Each case runs the collector in a subprocess against a temporary database
and never touches the live one.

Run: python3 test_collector_follow.py
"""
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

BACKEND = os.path.dirname(os.path.abspath(__file__))
COLLECTOR = os.path.join(BACKEND, "collector.py")

# Fake journalctl. Modes:
#   lines    — print FAKE_LINES unload events, then idle forever
#   badbyte  — same, but one line carries an invalid UTF-8 byte
#   dying    — exit immediately, over and over
#   wedged   — print nothing, stay alive (a wedged journalctl)
FAKE = r'''#!/usr/bin/env python3
import os, sys, time
mode = os.environ.get("FAKE_JOURNALCTL", "lines")
n = int(os.environ.get("FAKE_LINES", "300"))
args = sys.argv[1:]

def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())

def line(i, ts):
    return (f"{ts}+03:00 fakehost llama-swap[1]: [INFO] "
            f"<qwen3.8-27b-q6kl> Unloading model, TTL of {i + 1}s reached\n")

if "-f" not in args:
    # probe mode: journalctl -u UNIT -o short-iso -n 1
    sys.stdout.write(line(0, stamp()))
    sys.stdout.flush()
    sys.exit(0)
if mode == "dying":
    sys.exit(0)
if mode == "wedged":
    time.sleep(3600)
base = stamp()
data = "".join(line(i, base) for i in range(n)).encode()
if mode == "badbyte":
    data = data.replace(b"TTL of 150s reached", b"TTL of 150s reached\xff")
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
time.sleep(3600)
'''

ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")


def run_collector(tmp, name, mode, lines=300, seconds=12, stall_sec=10):
    """Run the collector against a fake journal; return (db_path, output)."""
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir, exist_ok=True)
    fake = os.path.join(bindir, "journalctl")
    with open(fake, "w") as f:
        f.write(FAKE)
    os.chmod(fake, 0o755)
    db = os.path.join(tmp, f"{name}.db")
    env = dict(os.environ)
    env["PATH"] = bindir + os.pathsep + env["PATH"]
    env.update(FAKE_JOURNALCTL=mode, FAKE_LINES=str(lines),
               LTM_DB=db, LTM_UNIT="fakeunit",
               LTM_STALL_SEC=str(stall_sec), LTM_HEARTBEAT_SEC="5",
               # these tests are about the journal path only: keep the Strata
               # thread out of the subprocess so it cannot touch the real
               # events file or add unrelated DB writes
               LTM_STRATA="0")
    proc = subprocess.Popen([sys.executable, COLLECTOR, "--no-backfill"],
                            cwd=BACKEND, env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        out, _ = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        # kill the whole group: the fake journalctl must not outlive us
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        out, _ = proc.communicate()
    return db, out


def meta(db):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        m = dict(c.execute("select key, value from meta"))
        m["model_events"] = c.execute(
            "select count(*) from model_events").fetchone()[0]
    finally:
        c.close()
    return m


def heartbeat_age_s(m):
    hb = int(m.get("collector_heartbeat", 0))
    return (time.time() * 1000 - hb) / 1000 if hb else None


def main():
    tmp = tempfile.mkdtemp(prefix="ltm-follow-")
    try:
        # 1. a normal stream: no line loss through the bounded queue
        db, out = run_collector(tmp, "lines", "lines")
        m = meta(db)
        check("follow.no_line_loss", m["model_events"] == 300,
              f"rows={m['model_events']}")
        check("follow.heartbeat_fresh", (heartbeat_age_s(m) or 1e9) < 30,
              f"age_s={heartbeat_age_s(m)}")

        # 2. an invalid UTF-8 byte must not kill the reader
        db, out = run_collector(tmp, "badbyte", "badbyte")
        m = meta(db)
        check("follow.bad_byte_survived", m["model_events"] == 300,
              f"rows={m['model_events']}")
        check("follow.bad_byte_no_reader_error",
              "journal reader stopped" not in out)

        # 3. a journalctl that keeps dying: the collector keeps looping and
        #    the liveness marker keeps ticking
        db, out = run_collector(tmp, "dying", "dying")
        m = meta(db)
        check("follow.dying_journalctl_keeps_heartbeat",
              (heartbeat_age_s(m) or 1e9) < 30, f"age_s={heartbeat_age_s(m)}")

        # 4. a wedged journalctl (alive but silent) is detected
        db, out = run_collector(tmp, "wedged", "wedged", seconds=30)
        check("follow.wedge_detected", "journal stalled" in out,
              "expected a stall-watchdog message")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
