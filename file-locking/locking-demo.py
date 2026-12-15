#!/usr/bin/env python3
"""
quobyte_lock_demo.py - Distributed file locking demo for Quobyte (Linux clients)

Run the same script on two (or more) machines that mount the same Quobyte
volume.  Every demo mode works on its own file name, so a Quobyte policy with a
NAME filter can give each file a different FileLockPolicy:

  Mode / option            File                                   Quobyte FileLockPolicy
  -----------------------  -------------------------------------  -------------------------------------
  advisory --scope global  lockdemo_advisory_global.dat           lock_scope=GLOBAL, implicit=NO_LOCKING
  advisory --scope client  lockdemo_advisory_client.dat           lock_scope=CLIENT, implicit=NO_LOCKING
  range                    lockdemo_range.dat                     lock_scope=GLOBAL, implicit=NO_LOCKING
  nolock --policy none     lockdemo_nolock.dat                    (none) - unsafe baseline
  nolock --policy open     lockdemo_implicit_file_blocking.dat    implicit=FILE_BLOCKING
                           lockdemo_implicit_file_nonblocking.dat implicit=FILE_NON_BLOCKING
  nolock --policy io       lockdemo_implicit_io_blocking.dat      implicit=IO_BLOCKING
                           lockdemo_implicit_io_nonblocking.dat   implicit=IO_NON_BLOCKING

  advisory : coordinated locking.  The script asks for POSIX fcntl() locks itself
             (whole file).  GLOBAL scope = cluster-wide, CLIENT scope = only
             visible on the node that took it.
  range    : coordinated byte-range locking (fcntl on a range).  Overlapping
             ranges conflict, disjoint ranges run in parallel.
  nolock   : the script makes NO lock calls - identical code for every --policy,
             only the file name (and therefore the Quobyte policy) changes.
             --policy none: nobody coordinates -> lost updates (the problem).
             --policy open|io: Quobyte takes an implicit lock itself on open()
             (FILE_*) or on first I/O (IO_*) and either blocks the caller
             (*_BLOCKING) or returns an I/O error (*_NON_BLOCKING) -> no lost
             updates although the application never asked for a lock.

Workload while a lock is held: increment a shared counter (read, think, write)
and append "<host> pid=<pid> value=<n>" lines to <file>.log.  Use `show` to
compare the counter against the log and detect lost updates.

Wait policy (--wait):
  block     wait until the lock is granted
  timeout   wait at most --timeout seconds, then exit (code 3)
  nonblock  try once, exit immediately if the lock is held (code 2)
With nolock --policy open|io the *storage* decides whether a caller blocks, so
--wait picks the matching file: block/timeout -> *_blocking, nonblock -> *_nonblocking.

Exit codes: 0 ok, 1 error, 2 lock busy, 3 timed out waiting, 4 lock lost, 130 Ctrl-C

Requires Python 3.8+, Linux, stdlib only.
"""

import argparse
import contextlib
import errno
import fcntl
import multiprocessing as mp
import os
import signal
import socket
import struct
import sys
import threading
import time
from datetime import datetime

EXIT_OK, EXIT_ERROR, EXIT_BUSY, EXIT_TIMEOUT, EXIT_LOST, EXIT_INTERRUPTED = 0, 1, 2, 3, 4, 130

HOST = socket.gethostname().split(".")[0]

FILES = {
    "advisory_global": "lockdemo_advisory_global.dat",
    "advisory_client": "lockdemo_advisory_client.dat",
    "range": "lockdemo_range.dat",
    "nolock": "lockdemo_nolock.dat",
    "implicit_open_block": "lockdemo_implicit_file_blocking.dat",
    "implicit_open_nonblock": "lockdemo_implicit_file_nonblocking.dat",
    "implicit_io_block": "lockdemo_implicit_io_blocking.dat",
    "implicit_io_nonblock": "lockdemo_implicit_io_nonblocking.dat",
}

# file -> (lock_scope, implicit_locking_mode, purpose)
POLICIES = [
    (FILES["advisory_global"], "GLOBAL", "NO_LOCKING", "coordinated whole-file locks, cluster-wide"),
    (FILES["advisory_client"], "CLIENT", "NO_LOCKING", "coordinated whole-file locks, node-local only"),
    (FILES["range"], "GLOBAL", "NO_LOCKING", "coordinated byte-range locks, cluster-wide"),
    (FILES["implicit_open_block"], "GLOBAL", "FILE_BLOCKING", "storage locks on open(), 2nd opener blocks"),
    (FILES["implicit_open_nonblock"], "GLOBAL", "FILE_NON_BLOCKING", "storage locks on open(), 2nd opener gets error"),
    (FILES["implicit_io_block"], "GLOBAL", "IO_BLOCKING", "storage locks on first I/O, 2nd client's I/O blocks"),
    (FILES["implicit_io_nonblock"], "GLOBAL", "IO_NON_BLOCKING", "storage locks on first I/O, 2nd client's I/O errors"),
    (FILES["nolock"], "(any)", "NO_LOCKING", "unsafe baseline, no locks used"),
]

# errno values that a storage-enforced (implicit) lock conflict may surface as
IMPLICIT_CONFLICT_ERRNOS = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EBUSY,
                            errno.EIO, errno.ETXTBSY, errno.ENOLCK, errno.EPERM}

REC = 32  # bytes per counter record: 20-digit number, padded, newline


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class LockBusy(Exception):
    """Lock is held by someone else and we were not allowed to wait."""


class LockTimeout(Exception):
    """Waited --timeout seconds without getting the lock."""


class LockLost(Exception):
    """We held the lock but the storage revoked it (I/O failed)."""


# --------------------------------------------------------------------------- #
# Status display
# --------------------------------------------------------------------------- #
COLORS = {
    "WAITING": "\033[33;1m", "HOLDING": "\033[32;1m", "RELEASED": "\033[36m",
    "UNLOCKED": "\033[35;1m", "OPENED": "\033[36m", "EXIT": "\033[31;1m",
    "DONE": "\033[32m", "INFO": "\033[37m", "WORK": "\033[32m",
}
RESET = "\033[0m"


class Status:
    """Prints every state change immediately, plus a heartbeat line every
    --heartbeat seconds while WAITING or HOLDING, so you can always see what a
    client is doing.  A PENDING state (a syscall that *may* block on an implicit
    lock) is promoted to WAITING if it has not returned after `grace` seconds."""

    def __init__(self, heartbeat=1.0, color=True, grace=0.5):
        self.tag = f"{HOST}:{os.getpid()}"
        self.heartbeat = heartbeat
        self.color = color
        self.grace = grace
        self._mx = threading.Lock()
        self.state, self.detail, self.since = "IDLE", "", time.monotonic()
        self._stop = threading.Event()
        self._thr = threading.Thread(target=self._run, daemon=True)
        self._thr.start()

    def emit(self, state, msg):
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        label = f"{state:<8}"
        if self.color:
            label = f"{COLORS.get(state, '')}{label}{RESET}"
        print(f"{ts} {self.tag:<18} {label} {msg}", flush=True)

    def set(self, state, detail=""):
        with self._mx:
            self.state, self.detail, self.since = state, detail, time.monotonic()
        self.emit(state, detail)

    def pending(self, detail):
        """Enter a state that becomes WAITING only if it lasts > grace seconds."""
        with self._mx:
            self.state, self.detail, self.since = "PENDING", detail, time.monotonic()

    def info(self, msg):
        self.emit("INFO", msg)

    def work(self, msg):
        self.emit("WORK", msg)

    def stop(self):
        self._stop.set()

    def _run(self):
        last_beat = time.monotonic()
        while not self._stop.wait(0.1):
            with self._mx:
                state, detail, since = self.state, self.detail, self.since
                now = time.monotonic()
                if state == "PENDING" and now - since >= self.grace:
                    self.state = state = "WAITING"
                    promote = True
                else:
                    promote = False
            if promote:
                self.emit("WAITING", f"{detail} (blocked {now - since:.1f}s)")
                last_beat = now
                continue
            if state in ("WAITING", "HOLDING") and now - last_beat >= self.heartbeat:
                verb = "waiting" if state == "WAITING" else "held"
                self.emit(state, f"{detail} ({verb} {now - since:.1f}s)")
                last_beat = now


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def deadline(seconds):
    """Interrupt a blocking syscall after `seconds` (SIGALRM -> LockTimeout).
    FUSE forwards the interrupt to the Quobyte client; if a request cannot be
    interrupted, the timeout fires as soon as the syscall returns."""
    if not seconds:
        yield
        return

    def _handler(signum, frame):
        raise LockTimeout()

    old = signal.signal(signal.SIGALRM, _handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def errname(e):
    return errno.errorcode.get(e.errno, str(e.errno)) if isinstance(e, OSError) else type(e).__name__


def describe_range(start, length):
    return "whole file" if length == 0 else f"bytes [{start}, {start + length})"


def query_holder(fd, start, length):
    """F_GETLK: ask who holds a conflicting lock.  On a distributed FS the
    reported pid may be 0 or a pid on another machine."""
    fmt = "hhqqi"  # struct flock on 64-bit Linux
    try:
        req = struct.pack(fmt, fcntl.F_WRLCK, os.SEEK_SET, start, length, 0)
        req += b"\0" * (32 - len(req))
        res = fcntl.fcntl(fd, fcntl.F_GETLK, req)
        l_type, _, l_start, l_len, l_pid = struct.unpack(fmt, res[:struct.calcsize(fmt)])
        if l_type == fcntl.F_UNLCK:
            return ""
        return f"; F_GETLK reports holder pid={l_pid} {describe_range(l_start, l_len)}"
    except (OSError, struct.error, ValueError):
        return ""


def read_counter(fd, off=0):
    raw = os.pread(fd, REC, off).strip(b"\0 \n")
    try:
        return int(raw) if raw else 0
    except ValueError:
        return 0


def write_counter(fd, value, off=0):
    os.pwrite(fd, f"{value:020d}".ljust(REC - 1).encode() + b"\n", off)
    os.fsync(fd)


def increment(fd, off, think):
    """Deliberately slow read-modify-write: easy to lose updates without a lock."""
    v = read_counter(fd, off)
    time.sleep(think)
    write_counter(fd, v + 1, off)
    return v + 1


def append_log(logfd, mode, rnd, value, extra=""):
    line = f"{datetime.now().isoformat(timespec='milliseconds')} {HOST} pid={os.getpid()} " \
           f"mode={mode} round={rnd} value={value}{extra}\n"
    os.write(logfd, line.encode())


def log_path(path):
    return os.path.splitext(path)[0] + ".log"


# --------------------------------------------------------------------------- #
# Coordinated (advisory) locking: whole file or byte range
# --------------------------------------------------------------------------- #
def acquire_posix(fd, start, length, wait, timeout, st, what):
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, length, start, os.SEEK_SET)
        return
    except OSError as e:
        if e.errno not in (errno.EAGAIN, errno.EACCES):
            raise
    st.set("WAITING", f"{what} is locked by another process/client{query_holder(fd, start, length)}")
    if wait == "nonblock":
        raise LockBusy(f"{what} is held by another process/client (non-blocking request refused)")
    with deadline(timeout if wait == "timeout" else None):
        fcntl.lockf(fd, fcntl.LOCK_EX, length, start, os.SEEK_SET)


def run_coordinated(a, st, path, mode, start=0, length=0):
    name = os.path.basename(path)
    what = f"{describe_range(start, length)} of {name}"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    logfd = None if mode == "range" else os.open(log_path(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o664)
    holding = False
    try:
        for rnd in range(1, a.rounds + 1):
            acquire_posix(fd, start, length, a.wait, a.timeout, st, what)
            holding = True
            st.set("HOLDING", f"exclusive fcntl lock on {what} (round {rnd}/{a.rounds})")
            t_end = time.monotonic() + a.hold
            for _ in range(a.increments):
                v = increment(fd, start, a.think)
                if logfd is not None:
                    append_log(logfd, mode, rnd, v)
                else:  # range mode: stamp our region instead of a shared log
                    os.pwrite(fd, f"{HOST}:{os.getpid()} r{rnd}".ljust(63).encode() + b"\n", start + REC)
                st.work(f"counter@{start} -> {v}")
            rest = t_end - time.monotonic()
            if rest > 0:
                time.sleep(rest)
            fcntl.lockf(fd, fcntl.LOCK_UN, length, start, os.SEEK_SET)
            holding = False
            st.set("RELEASED", f"unlocked {what}")
            if rnd < a.rounds:
                time.sleep(a.pause)
        return f"completed {a.rounds} round(s) on {what}"
    finally:
        if holding:
            with contextlib.suppress(OSError):
                fcntl.lockf(fd, fcntl.LOCK_UN, length, start, os.SEEK_SET)
        os.close(fd)  # closing the fd also drops any POSIX lock
        if logfd is not None:
            os.close(logfd)


# --------------------------------------------------------------------------- #
# No lock calls: unsafe baseline (--policy none) or storage-enforced implicit
# locking (--policy open|io).  The I/O sequence is identical in both cases;
# only the file name - and therefore the Quobyte policy - differs.
# --------------------------------------------------------------------------- #
def storage_call(st, fn, desc, a):
    """Run a syscall that Quobyte may block or fail because of an implicit lock.
    Without an implicit policy it simply returns at once."""
    st.pending(f"{desc} - Quobyte appears to hold an implicit lock for another client")
    try:
        with deadline(a.timeout if a.wait == "timeout" else None):
            return fn()
    except LockTimeout:
        raise
    except OSError as e:
        if e.errno in IMPLICIT_CONFLICT_ERRNOS:
            st.set("WAITING", f"{desc} refused by storage: {errname(e)} ({e.strerror})")
            raise LockBusy(f"{desc} failed with {errname(e)} - file is implicitly locked by another client")
        raise


def run_nolock(a, st, path, policy):
    """policy: None for the baseline, else the expected implicit_locking_mode."""
    name = os.path.basename(path)
    on_io = bool(policy) and policy.startswith("IO_")
    logmode = "implicit" if policy else "nolock"
    logfd = os.open(log_path(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o664)
    try:
        for rnd in range(1, a.rounds + 1):
            st.info(f"round {rnd}/{a.rounds}: open({name}) - this script makes no lock calls")
            fd = storage_call(st, lambda: os.open(path, os.O_RDWR | os.O_CREAT, 0o664), f"open({name})", a)
            try:
                if on_io:
                    st.set("OPENED", f"{name} opened; Quobyte takes the implicit lock on first I/O")
                v = storage_call(st, lambda: read_counter(fd), f"first read() on {name}", a)
                if policy:
                    st.set("HOLDING", f"implicit lock on {name} granted by Quobyte "
                                      f"({'first I/O' if on_io else 'open()'}, round {rnd}/{a.rounds})")
                else:
                    st.set("UNLOCKED", f"no lock held by anyone on {name} - unsafe baseline "
                                       f"(round {rnd}/{a.rounds})")
                t_end = time.monotonic() + a.hold
                for _ in range(a.increments):
                    try:
                        v = increment(fd, 0, a.think)
                    except OSError as e:
                        if not policy:
                            raise
                        raise LockLost(f"I/O on {name} failed with {errname(e)} while holding the "
                                       f"implicit lock - lock lost/revoked (see lost_lock_behavior)")
                    append_log(logfd, logmode, rnd, v)
                    st.work(f"counter -> {v}")
                rest = t_end - time.monotonic()
                if rest > 0:
                    time.sleep(rest)
            finally:
                os.close(fd)
            st.set("RELEASED", f"closed {name}" + (" - implicit lock released by Quobyte" if policy else ""))
            if rnd < a.rounds:
                time.sleep(a.pause)
        return f"completed {a.rounds} round(s) on {name}"
    finally:
        os.close(logfd)


# --------------------------------------------------------------------------- #
# Worker entry point / exit messages
# --------------------------------------------------------------------------- #
def worker(a, plan):
    signal.signal(signal.SIGINT, signal.default_int_handler)
    st = Status(a.heartbeat, not a.no_color)
    path = plan["path"]
    st.info(f"mode={plan['mode']} file={path} wait={a.wait}"
            + (f" timeout={a.timeout}s" if a.wait == "timeout" else "") + f" {plan.get('note', '')}")
    code, msg = EXIT_OK, ""
    try:
        if plan["mode"] == "nolock":
            msg = run_nolock(a, st, path, plan.get("policy"))
        else:
            msg = run_coordinated(a, st, path, plan["mode"], plan.get("start", 0), plan.get("length", 0))
        st.set("DONE", msg)
    except LockBusy as e:
        code, msg = EXIT_BUSY, f"could not get the lock, exiting without waiting: {e}"
    except LockTimeout:
        code, msg = EXIT_TIMEOUT, f"could not get the lock within {a.timeout}s, gave up waiting"
    except LockLost as e:
        code, msg = EXIT_LOST, str(e)
    except KeyboardInterrupt:
        code, msg = EXIT_INTERRUPTED, "interrupted by user (any held lock released on exit)"
    except OSError as e:
        code, msg = EXIT_ERROR, f"I/O error {errname(e)}: {e}"
    if code != EXIT_OK:
        st.set("EXIT", f"[code {code}] {msg}")
    st.stop()
    return code


def _child(a, plan):
    sys.exit(worker(a, plan))


def launch(a, plan):
    if a.procs <= 1:
        return worker(a, plan)
    ctx = mp.get_context("fork")
    procs = [ctx.Process(target=_child, args=(a, plan)) for _ in range(a.procs)]
    for p in procs:
        p.start()
        time.sleep(0.05)
    codes = []
    for p in procs:
        while True:
            try:
                p.join()
                break
            except KeyboardInterrupt:
                continue
        codes.append(p.exitcode if p.exitcode is not None else EXIT_ERROR)
    print(f"--- {HOST}: {a.procs} local processes finished, exit codes {codes}", flush=True)
    return max(codes)


# --------------------------------------------------------------------------- #
# Sub-commands
# --------------------------------------------------------------------------- #
def resolve(a, key):
    return a.file if a.file else os.path.join(a.dir, FILES[key])


def cmd_advisory(a):
    key = f"advisory_{a.scope}"
    note = ("(GLOBAL scope: lock is visible on every client)" if a.scope == "global" else
            "(CLIENT scope: lock is only visible to processes on THIS node)")
    return launch(a, {"mode": "advisory", "path": resolve(a, key), "note": note})


def cmd_range(a):
    try:
        s, l = a.range.split(":")
        start, length = int(s), int(l)
    except ValueError:
        sys.exit("--range must be START:LENGTH, e.g. 0:4096")
    if length < REC + 64:
        sys.exit(f"--range length must be >= {REC + 64} bytes")
    return launch(a, {"mode": "range", "path": resolve(a, "range"), "start": start, "length": length})


def cmd_nolock(a):
    if a.policy == "none":
        return launch(a, {"mode": "nolock", "path": resolve(a, "nolock"), "policy": None,
                          "note": "(no implicit policy expected - shows lost updates)"})
    kind = "nonblock" if a.wait == "nonblock" else "block"
    key = f"implicit_{a.policy}_{kind}"
    policy = {"open_block": "FILE_BLOCKING", "open_nonblock": "FILE_NON_BLOCKING",
              "io_block": "IO_BLOCKING", "io_nonblock": "IO_NON_BLOCKING"}[f"{a.policy}_{kind}"]
    return launch(a, {"mode": "nolock", "path": resolve(a, key), "policy": policy,
                      "note": f"(expects Quobyte implicit_locking_mode={policy})"})


def cmd_init(a):
    os.makedirs(a.dir, exist_ok=True)
    for key, fname in FILES.items():
        p = os.path.join(a.dir, fname)
        fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o664)
        if key != "range":
            write_counter(fd, 0)
        os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(log_path(p))
        print(f"reset {p}")
    print("Run init only while no demo client is running.")
    return EXIT_OK


def cmd_show(a):
    print(f"{'file':<42} {'counter':>8} {'log lines':>10}  verdict")
    for key, fname in FILES.items():
        p = os.path.join(a.dir, fname)
        if not os.path.exists(p) or key == "range":
            continue
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
        try:
            c = read_counter(fd)
        except OSError as e:
            print(f"{fname:<42} {'?':>8} {'':>10}  cannot read ({errname(e)}) - implicitly locked?")
            continue
        finally:
            os.close(fd)
        n = 0
        with contextlib.suppress(FileNotFoundError), open(log_path(p)) as f:
            n = sum(1 for _ in f)
        verdict = "consistent" if c == n else f"LOST {n - c} UPDATE(S)"
        print(f"{fname:<42} {c:>8} {n:>10}  {verdict}")
    rp = os.path.join(a.dir, FILES["range"])
    if os.path.exists(rp) and a.range_starts:
        print(f"\nrange file {FILES['range']}:")
        with open(rp, "rb") as f:
            for s in a.range_starts:
                f.seek(s)
                rec = f.read(REC + 64)
                cnt = rec[:REC].strip(b"\0 \n").decode(errors="replace") or "0"
                who = rec[REC:].strip(b"\0 \n").decode(errors="replace")
                print(f"  offset {s:>8}: counter={int(cnt) if cnt.isdigit() else cnt} last={who}")
    return EXIT_OK


def cmd_policies(a):
    print("Suggested Quobyte policies (FileLockPolicy), one per file.  Create them in the")
    print("web console or with qmgmt, using a NAME file filter that matches each file exactly")
    print("(e.g. regex ^lockdemo_implicit_io_blocking\\.dat$) so the .log files stay unaffected.\n")
    print(f"{'file name':<40} {'lock_scope':<10} {'implicit_locking_mode':<22} purpose")
    for f, scope, mode, purpose in POLICIES:
        print(f"{f:<40} {scope:<10} {mode:<22} {purpose}")
    print("\nlost_lock_behavior (LOST_LOCK_BLOCK_IO / LOST_LOCK_IO_ERROR / LOST_LOCK_KILL_APPLICATION)")
    print("decides what a holder experiences if its lock is lost; this script reports I/O errors")
    print("while HOLDING as 'lock lost' (exit code 4).")
    return EXIT_OK


# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(description="Distributed file locking demo for Quobyte.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__.split("Wait policy")[0].split("\n", 2)[2])
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", required=True, help="demo directory on the shared Quobyte volume")

    run = argparse.ArgumentParser(add_help=False, parents=[common])
    g = run.add_argument_group("lock wait policy")
    g.add_argument("--wait", choices=["block", "timeout", "nonblock"], default="block",
                   help="what to do if the lock is held (default: block)")
    g.add_argument("--timeout", type=float, default=10.0, help="seconds to wait with --wait timeout")
    w = run.add_argument_group("workload")
    w.add_argument("--rounds", type=int, default=3, help="lock/work/unlock cycles (default 3)")
    w.add_argument("--increments", type=int, default=3, help="counter increments per round (default 3)")
    w.add_argument("--think", type=float, default=0.3,
                   help="delay between read and write of the counter (default 0.3s)")
    w.add_argument("--hold", type=float, default=3.0, help="min seconds to hold the lock per round")
    w.add_argument("--pause", type=float, default=1.0, help="seconds between rounds (lock released)")
    o = run.add_argument_group("other")
    o.add_argument("--procs", type=int, default=1, help="local processes to start (shows node-local scope)")
    o.add_argument("--file", help="override the file path (e.g. to test your own policy)")
    o.add_argument("--heartbeat", type=float, default=1.0, help="status line interval while waiting/holding")
    o.add_argument("--no-color", action="store_true")

    s = sub.add_parser("advisory", parents=[run], help="coordinated whole-file fcntl locking")
    s.add_argument("--scope", choices=["global", "client"], default="global",
                   help="selects the file whose policy has lock_scope GLOBAL or CLIENT")
    s.set_defaults(fn=cmd_advisory)

    s = sub.add_parser("range", parents=[run], help="coordinated byte-range fcntl locking")
    s.add_argument("--range", required=True, help="START:LENGTH in bytes, e.g. 0:4096")
    s.set_defaults(fn=cmd_range)

    s = sub.add_parser("nolock", parents=[run],
                       help="no lock calls: baseline (--policy none) or Quobyte implicit locking")
    s.add_argument("--policy", choices=["none", "open", "io"], default="none",
                   help="none -> lockdemo_nolock.dat (lost updates); open -> FILE_* policy file; "
                        "io -> IO_* policy file (default: none)")
    s.set_defaults(fn=cmd_nolock)

    s = sub.add_parser("init", parents=[common], help="create/reset all demo files")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("show", parents=[common], help="counters vs log lines (lost update check)")
    s.add_argument("--range-starts", type=int, nargs="*", default=[],
                   help="offsets of byte ranges to display, e.g. 0 4096")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("policies", help="print the Quobyte policies this demo expects")
    s.set_defaults(fn=cmd_policies)
    return p


def main():
    a = build_parser().parse_args()
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
