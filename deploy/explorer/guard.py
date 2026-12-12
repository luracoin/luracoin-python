#!/usr/bin/env python3
"""Narrow a systemd unit's IPv4 allowlist to one outbound TCP port."""

import ctypes as c
import errno
import os
from pathlib import Path
import runpy
import socket
import sys

PORTS = {"collector": 8000, "uploader": 443}

# Linux aarch64 UAPI. Both Landlock structures below contain two u64s.
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
CREATE_RULESET_VERSION = 1
RULE_NET_PORT = 2
BIND_TCP, CONNECT_TCP = 1, 2
PR_SET_NO_NEW_PRIVS = 38
SCMP_ACT_ALLOW = 0x7FFF0000
SCMP_DENY = 0x00050000 | errno.EACCES
NE, EQ, GT, MASKED_EQ = 1, 4, 6, 7


class Comparison(c.Structure):
    _fields_ = [
        ("arg", c.c_uint),
        ("op", c.c_int),
        ("a", c.c_uint64),
        ("b", c.c_uint64),
    ]


def check(result):
    if result < 0:
        raise RuntimeError("Kernel policy installation failed")
    return result


def landlock(libc, port):
    syscall = libc.syscall
    syscall.restype = c.c_long
    abi = check(syscall(CREATE_RULESET, None, 0, CREATE_RULESET_VERSION))
    if abi < 4:
        raise RuntimeError("Landlock network ABI 4 required")
    check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
    # Handle both bind and connect, granting only connect on the chosen port.
    ruleset = (c.c_uint64 * 2)(0, BIND_TCP | CONNECT_TCP)
    rule = (c.c_uint64 * 2)(CONNECT_TCP, port)
    fd = check(syscall(CREATE_RULESET, c.byref(ruleset), c.sizeof(ruleset), 0))
    try:
        check(syscall(ADD_RULE, fd, RULE_NET_PORT, c.byref(rule), 0))
        check(syscall(RESTRICT_SELF, fd, 0))
    finally:
        os.close(fd)


def stream_only(lib):
    lib.seccomp_init.argtypes = [c.c_uint32]
    lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_release.argtypes = [c.c_void_p]
    lib.seccomp_release.restype = None
    lib.seccomp_load.argtypes = [c.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [
        c.c_void_p,
        c.c_uint32,
        c.c_int,
        c.c_uint,
        c.POINTER(Comparison),
    ]
    ctx = lib.seccomp_init(SCMP_ACT_ALLOW)
    if not ctx:
        raise RuntimeError("Cannot initialize the socket filter")

    def deny(name, condition=None):
        nr = check(lib.seccomp_syscall_resolve_name(name))
        args = c.byref(condition) if condition is not None else None
        count = int(condition is not None)
        check(lib.seccomp_rule_add_array(ctx, SCMP_DENY, nr, count, args))

    try:
        # io_uring can create sockets without invoking socket(2).
        for name in (b"io_uring_setup", b"io_uring_enter", b"socketpair"):
            deny(name)
        deny(b"socket", Comparison(0, NE, socket.AF_INET))
        # Mask off SOCK_NONBLOCK and SOCK_CLOEXEC. The Linux socket type
        # occupies the low nibble. Only SOCK_STREAM (0001) may pass.
        for bit in (1, 2, 4, 8):
            deny(
                b"socket",
                Comparison(1, MASKED_EQ, bit, 0 if bit == 1 else bit),
            )
        # Only protocol 0 (TCP by default) or explicit IPPROTO_TCP.
        for protocol in range(1, socket.IPPROTO_TCP):
            deny(b"socket", Comparison(2, EQ, protocol))
        deny(b"socket", Comparison(2, GT, socket.IPPROTO_TCP))
        check(lib.seccomp_load(ctx))
    finally:
        lib.seccomp_release(ctx)


def install(port):
    if (
        sys.platform != "linux"
        or os.uname().machine != "aarch64"
        or c.sizeof(c.c_void_p) != 8
    ):
        raise RuntimeError("This guard requires Linux aarch64")
    seccomp = c.CDLL("libseccomp.so.2")
    landlock(c.CDLL(None), port)
    stream_only(seccomp)


def self_check(port):
    for family, kind in (
        (socket.AF_INET6, socket.SOCK_STREAM),
        (socket.AF_UNIX, socket.SOCK_STREAM),
        (socket.AF_INET, socket.SOCK_DGRAM),
        (socket.AF_INET, socket.SOCK_RAW),
    ):
        try:
            sock = socket.socket(family, kind)
        except OSError as exc:
            if exc.errno not in (
                errno.EACCES,
                errno.EPERM,
                errno.EAFNOSUPPORT,
            ):
                raise
        else:
            sock.close()
            raise RuntimeError("Unexpected socket permission")

    # Landlock rejects the wrong port immediately. On the allowed port
    # systemd's cgroup IP filter must silently drop the other loopback IP.
    for address, expected in (
        (("127.0.0.1", 1), errno.EACCES),
        (("127.0.0.2", port), errno.EAGAIN),
    ):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(address) != expected:
                raise RuntimeError("Unexpected connection policy")


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in PORTS:
        raise SystemExit("Expected collector or uploader")
    role = sys.argv[1]
    port = PORTS[role]
    install(port)
    if sys.argv[2:] == ["--self-check"]:
        self_check(port)
        print(f"{role} guard OK")
        return
    script = Path(__file__).resolve().with_name(f"{role}.py")
    sys.argv = [str(script), *sys.argv[2:]]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
