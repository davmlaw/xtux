#!/usr/bin/env python3
"""
Regression test for CVE-2002-0431 and related malformed-input bugs.

CVE-2002-0431: the XTux server could be made to hang (100% CPU) / become
unusable by a remote client sending garbage during the initial connection.

This test starts tux_serv, throws a set of malicious payloads at it, and after
each one checks that the server:
  * is still running (didn't crash or exit),
  * still answers a well-behaved client (NETMSG_QUERY_VERSION -> NETMSG_VERSION),
  * isn't burning CPU.

Usage:  python3 tests/test_cve_2002_0431.py [path/to/tux_serv]
Exit status 0 = all pass.
"""
import os
import random
import socket
import struct
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "tux_serv")
PORT = 18390 + os.getpid() % 1000
FPS = 40

# Message types (src/common/net_msg.h)
NETMSG_NOOP, NETMSG_QUERY_VERSION, NETMSG_VERSION = 1, 2, 3
NETMSG_TEXTMESSAGE, NETMSG_QUIT = 4, 5
NETMSG_JOIN, NETMSG_READY, NETMSG_CL_UPDATE = 15, 16, 18
NETMSG_KILLME, NETMSG_QUERY_FRAGS, NETMSG_AWAY = 22, 23, 25
NETMSG_START_FRAME, NETMSG_END_FRAME, NETMSG_MYENTITY = 9, 10, 12
PROTOCOL = 3
HOLYWAR = 1

# sizeof() each message struct, as in net.c's netmsg_table (x86-64 gcc)
MSG_SIZES = [1, 1, 1, 4, 161, 1, 33, 68, 33, 6, 1, 10, 10, 12, 8, 67, 10, 1,
             3, 129, 6, 129, 1, 1, 38, 1]


def join(name=b"tester", map_name=b"test.map", protocol=PROTOCOL, mode=HOLYWAR):
    return struct.pack("BBB32s32s", NETMSG_JOIN, mode, protocol, name, map_name)


def ready(ent_type=0, w=320, h=240):
    # type, entity_type, color1, color2, movemode, <pad>, view_w, view_h
    return struct.pack("!BBBBBxHH", NETMSG_READY, ent_type, 1, 2, 0, w, h)


def textmessage(sender, string):
    return struct.pack("B32s128s", NETMSG_TEXTMESSAGE, sender, string)


def connect():
    s = socket.create_connection(("127.0.0.1", PORT), timeout=3)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


def proc_cpu_seconds(pid):
    with open("/proc/%d/stat" % pid) as f:
        fields = f.read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def server_answers_version(timeout=3.0):
    """A well-behaved client must still get a version reply."""
    s = connect()
    try:
        s.sendall(bytes([NETMSG_QUERY_VERSION]))
        deadline = time.time() + timeout
        data = b""
        while time.time() < deadline:
            s.settimeout(max(0.05, deadline - time.time()))
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            if NETMSG_VERSION in data[:1] or len(data) >= 4:
                break
        return len(data) >= 4 and data[0] == NETMSG_VERSION
    finally:
        s.close()


def legit_session_works():
    """Join + ready like the real client (with the JOIN split over several
    writes), then check the server sends a well formed stream of frames that
    include our own entity."""
    s = connect()
    try:
        msg = join(b"legit")
        for i in range(0, len(msg), 10):
            s.sendall(msg[i:i + 10])
            time.sleep(0.02)
        s.sendall(ready())
        data = b""
        deadline = time.time() + 1.5
        while time.time() < deadline:
            s.settimeout(max(0.05, deadline - time.time()))
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        s.sendall(bytes([NETMSG_QUIT]))
    finally:
        s.close()

    p, frames, myentity = 0, 0, 0
    while p < len(data):
        t = data[p]
        if t == 0 or t >= len(MSG_SIZES):
            print("  bad message type %d at offset %d" % (t, p))
            return False
        frames += t == NETMSG_END_FRAME
        myentity += t == NETMSG_MYENTITY
        p += MSG_SIZES[t]
    if frames < 5 or myentity < 5:
        print("  frames=%d myentity=%d" % (frames, myentity))
        return False
    return True


# ---------------------------------------------------------------- payloads
def p_random_garbage(seed):
    def run():
        rnd = random.Random(seed)
        s = connect()
        for _ in range(20):
            try:
                s.sendall(bytes(rnd.getrandbits(8) for _ in range(rnd.randint(1, 4096))))
            except OSError:
                break
        time.sleep(0.3)
        s.close()
    return run


def p_send(payload, hold=0.3, close=True):
    def run():
        s = connect()
        try:
            s.sendall(payload)
        except OSError:
            pass
        time.sleep(hold)
        if close:
            s.close()
    return run


def p_unknown_type_then_flood():
    # Unknown type byte stuck at the front of the buffer, then keep sending.
    def run():
        s = connect()
        try:
            s.sendall(b"\xff")
            for _ in range(50):
                s.sendall(bytes([NETMSG_QUERY_VERSION]) * 200)
                time.sleep(0.01)
        except OSError:
            pass
        time.sleep(0.3)
        s.close()
    return run


def p_many_garbage_clients():
    def run():
        socks = []
        for i in range(6):
            try:
                s = connect()
                s.sendall(os.urandom(2000))
                socks.append(s)
            except OSError:
                pass
        time.sleep(0.5)
        for s in socks:
            s.close()
    return run


def p_partial_messages():
    # A JOIN split across several writes must still be parsed correctly
    # and must not desync the stream.
    def run():
        s = connect()
        msg = join(b"slow")
        for i in range(0, len(msg), 7):
            s.sendall(msg[i:i + 7])
            time.sleep(0.06)
        s.sendall(ready())
        time.sleep(0.3)
        s.close()
    return run


PAYLOADS = [
    ("killme before join (NULL ent)", p_send(bytes([NETMSG_KILLME]))),
    ("textmessage before join", p_send(textmessage(b"x", b"hello"))),
    ("textmessage unterminated", p_send(textmessage(b"A" * 32, b"B" * 128))),
    ("cl_update before join", p_send(bytes([NETMSG_CL_UPDATE, 0, 0xff]))),
    ("away before join", p_send(bytes([NETMSG_AWAY]))),
    ("ready before join", p_send(ready())),
    ("join wrong protocol", p_send(join(protocol=99))),
    ("join name SERVER", p_send(join(name=b"SERVER"))),
    ("join unterminated name/map", p_send(join(name=b"N" * 32, map_name=b"M" * 32))),
    ("join nonexistent map", p_send(join(map_name=b"no_such_map.map"))),
    ("join path traversal map", p_send(join(map_name=b"../../../../etc/passwd"))),
    ("join twice", p_send(join() + join())),
    ("join + ready bad entity type", p_send(join() + ready(ent_type=255))),
    ("join + ready huge viewport", p_send(join() + ready(w=65535, h=65535))),
    ("join + ready + killme + quit", p_send(join() + ready() + bytes([NETMSG_KILLME, NETMSG_QUIT]))),
    ("join + ready + quit + more", p_send(join() + ready() + bytes([NETMSG_QUIT]) + join())),
    ("quit then garbage", p_send(bytes([NETMSG_QUIT]) + os.urandom(500))),
    ("unknown type 0xff", p_send(b"\xff" * 10)),
    ("NETMSG_NONE bytes", p_send(b"\x00" * 8192)),
    ("server-only message types", p_send(bytes(range(6, 15)) * 50)),
    ("unknown type then flood", p_unknown_type_then_flood()),
    ("truncated join then hold", p_send(join()[:20], hold=0.5)),
    ("partial messages", p_partial_messages()),
    ("many garbage clients", p_many_garbage_clients()),
] + [("random garbage seed %d" % i, p_random_garbage(i)) for i in range(25)]


def main():
    if not os.path.exists(SERVER):
        print("Server binary not found: %s (run make)" % SERVER)
        return 2

    log = open(os.path.join(os.environ.get("TMPDIR", "/tmp"),
                            "tux_serv_test_%d.log" % os.getpid()), "w")

    def start_server():
        global PORT
        PORT += 1  # fresh port, in case the old one is in TIME_WAIT
        p = subprocess.Popen([SERVER, "-m", "test.map", "-p", str(PORT),
                              "-f", str(FPS), "-c", "8"],
                             cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", PORT), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        return p

    srv = start_server()
    failures = []
    try:
        if not server_answers_version():
            print("FAIL: server not answering before any attack")
            return 1
        if not legit_session_works():
            print("%-36s FAIL: legitimate session broken" % "baseline (no attack)")
            failures.append("baseline")
            srv.kill()
            srv.wait()
            srv = start_server()

        for name, attack in PAYLOADS:
            try:
                attack()
            except OSError as e:
                pass  # server dropping us is fine
            time.sleep(0.2)

            problems = []
            if srv.poll() is not None:
                problems.append("server died (exit %s)" % srv.returncode)
            else:
                c0, t0 = proc_cpu_seconds(srv.pid), time.time()
                ok = False
                try:
                    ok = server_answers_version()
                except OSError as e:
                    problems.append("connect failed: %s" % e)
                if not ok and not problems:
                    problems.append("no version reply")
                time.sleep(0.5)
                cpu = (proc_cpu_seconds(srv.pid) - c0) / (time.time() - t0)
                if cpu > 0.6:
                    problems.append("CPU usage %.0f%%" % (cpu * 100))

            if not problems and not legit_session_works():
                problems.append("legitimate session broken")

            status = "ok" if not problems else "FAIL: " + ", ".join(problems)
            print("%-36s %s" % (name, status))
            if problems:
                failures.append(name)
                # Restart so the remaining payloads still get tested
                if srv.poll() is None:
                    srv.kill()
                    srv.wait()
                srv = start_server()
    finally:
        if srv.poll() is None:
            srv.terminate()
            try:
                srv.wait(5)
            except subprocess.TimeoutExpired:
                srv.kill()
        log.close()

    print("\nserver log: %s" % log.name)
    if failures:
        print("%d FAILED: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
