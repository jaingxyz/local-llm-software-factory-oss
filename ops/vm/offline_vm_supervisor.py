#!/usr/bin/env python3
"""Discard-only ``tart run`` supervisor for the isolated factory VM (factory-101).

It opens one private ``AF_UNIX``/``SOCK_DGRAM`` socketpair, hands one end to
``tart run`` as ``--net-fd=<N>`` and drops every frame that arrives on the other
end. Nothing is ever forwarded, so the guest has a network interface with no
network behind it: no NAT, softnet, bridge, host or internet.

The ``tart run`` argv is fixed. Headless (the default)::

    tart run --net-fd=<N> --no-clipboard --no-audio --no-usb-accessories --no-graphics <vm>

These are exactly the arguments ``factory/autonomy_guest.py`` accepts. The VM
name is the last token so the launcher (``ops/vm/factory-vm-headless.sh``) can
match it exactly. ``--graphics`` (for Setup Assistant and other steps that need
a person at the VM window) only drops ``--no-graphics``; it adds nothing.

Options: ``--vm <name>`` (default ``factory-isolated-macos``), ``--graphics``,
and ``--internet-softnet``. The default mode (discard-only) stays unchanged.
The ``--internet-softnet`` flag runs Tart with ``--net-softnet`` (internet
only, no host or LAN access), refusing ``factory-isolated-macos`` and any name
starting with it, and requiring the upstream ``softnet`` binary on PATH (Tart
runs it from PATH), installed setuid-root on the host. There are deliberately no shares, disks, VNC,
clipboard, or extra tart flags in either mode.

Tart is found the same way as the guest gate: ``$FACTORY_TART``, then
``~/.hermes/vm-tools/tart/tart.app/Contents/MacOS/tart``, then ``tart`` on PATH.
Stdlib only.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
from typing import Callable, List, Optional

FACTORY_VM = "factory-isolated-macos"
DEFAULT_TART = "~/.hermes/vm-tools/tart/tart.app/Contents/MacOS/tart"
ISOLATION_FLAGS = ("--no-clipboard", "--no-audio", "--no-usb-accessories")
NO_GRAPHICS = "--no-graphics"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_FRAME = 65536


def validate_vm_name(vm: str) -> str:
    """Return ``vm`` if it is a safe Tart VM name, else raise ``ValueError``.

    A name that starts with ``factory-isolated-macos`` but is not exactly it is
    refused: such a name (a checkpoint or a test clone) is easy to mistake for
    the factory VM. Test clones must use another prefix.
    """
    if not _NAME_RE.fullmatch(vm or ""):
        raise ValueError(f"invalid VM name: {vm!r}")
    if vm != FACTORY_VM and vm.startswith(FACTORY_VM):
        raise ValueError(f"VM name {vm!r} starts with {FACTORY_VM!r}; "
                         f"name test clones with another prefix")
    return vm


def build_run_argv(tart: str, vm: str, net_fd: int, graphics: bool = False) -> List[str]:
    """The exact ``tart run`` argv. ``graphics`` only removes ``--no-graphics``."""
    validate_vm_name(vm)
    if not isinstance(net_fd, int) or isinstance(net_fd, bool) or net_fd < 0:
        raise ValueError(f"invalid net fd: {net_fd!r}")
    argv = [tart, "run", f"--net-fd={net_fd}", *ISOLATION_FLAGS]
    if not graphics:
        argv.append(NO_GRAPHICS)
    argv.append(vm)
    return argv


def build_run_argv_softnet(tart: str, vm: str) -> List[str]:
    """The exact ``tart run`` argv for internet-softnet mode (no --net-softnet-allow).

    Runs ``--net-softnet --no-clipboard --no-audio --no-usb-accessories --no-graphics
    <vm>``.  No shares, disks, VNC, clipboard, audio or extra flags.
    """
    validate_vm_name(vm)
    return [tart, "run", "--net-softnet", *ISOLATION_FLAGS, NO_GRAPHICS, vm]


def find_tart(env: Optional[dict] = None) -> Optional[str]:
    env = os.environ if env is None else env
    for cand in (env.get("FACTORY_TART"), os.path.expanduser(DEFAULT_TART), shutil.which("tart")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def find_softnet() -> Optional[str]:
    """Find the upstream ``softnet`` binary the way Tart does: ``softnet`` on PATH.

    Tart runs ``softnet`` from PATH and has no option for another path, so any
    other location would pass this check and still fail in ``tart run``.
    Returns the path if found and executable, else ``None``.
    """
    cand = shutil.which("softnet")
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return None


def softnet_is_setuid_root(path: str) -> bool:
    """True if ``path`` is owned by root with the setuid bit set."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    return st.st_uid == 0 and bool(st.st_mode & 0o4000)


def make_socketpair() -> "tuple[socket.socket, socket.socket]":
    """(ours, guest): a private datagram pair; ``guest`` is inheritable for tart."""
    ours, guest = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    # macOS defaults (2 KB send) are smaller than one jumbo Ethernet frame; size them like Tart's docs.
    for sock, opt, size in ((guest, socket.SO_SNDBUF, 1 << 20), (ours, socket.SO_RCVBUF, 4 << 20)):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, size)
        except OSError:
            pass
    guest.set_inheritable(True)
    ours.set_inheritable(False)
    return ours, guest


def discard_frames(sock: socket.socket, keep_going: Callable[[], bool],
                   timeout: float = 1.0) -> dict:
    """Read and drop every frame on ``sock`` while ``keep_going()`` is true.

    Never sends anything. Returns ``{"dropped": n, "forwarded": 0}``.
    """
    sock.settimeout(timeout)
    dropped = 0
    while keep_going():
        try:
            sock.recv(MAX_FRAME)
        except socket.timeout:
            continue
        except InterruptedError:
            continue
        except OSError:
            break
        dropped += 1
    return {"dropped": dropped, "forwarded": 0}


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Run a Tart VM with discard-only networking (no NAT, shares, clipboard, audio, USB).",
        allow_abbrev=False)
    p.add_argument("--vm", default=FACTORY_VM, help=f"Tart VM name (default {FACTORY_VM})")
    p.add_argument("--graphics", action="store_true",
                   help="show the VM window (Setup Assistant); only drops --no-graphics")
    p.add_argument("--internet-softnet", action="store_true",
                   help="run with Tart --net-softnet (internet only, no host/LAN); "
                        "refuses factory-isolated-macos and any prefix clone; requires "
                        "upstream 'softnet' binary installed (setuid-root on the host)")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        validate_vm_name(args.vm)
    except ValueError as exc:
        print(f"offline_vm_supervisor: {exc}", file=sys.stderr)
        return 2
    tart = find_tart()
    if not tart:
        print("offline_vm_supervisor: tart not found ($FACTORY_TART, ~/.hermes/vm-tools, PATH)",
              file=sys.stderr)
        return 127

    if args.internet_softnet:
        # Refuse factory-isolated-macos and any prefix clone in internet mode.
        if args.vm == FACTORY_VM or (FACTORY_VM != "" and args.vm.startswith(FACTORY_VM)):
            print(f"offline_vm_supervisor: internet-softnet mode refuses VM {args.vm!r} "
                  f"(starts with {FACTORY_VM!r}); use another name", file=sys.stderr)
            return 2
        softnet = find_softnet()
        if not softnet:
            print("offline_vm_supervisor: --internet-softnet requires the upstream 'softnet' "
                  "binary on PATH (Tart runs it from PATH; installed setuid-root by the "
                  "owner); not found", file=sys.stderr)
            return 127
        if not softnet_is_setuid_root(softnet):
            print(f"offline_vm_supervisor: warning: {softnet} is not setuid-root; "
                  "tart run --net-softnet will likely fail", file=sys.stderr)
        run_argv = build_run_argv_softnet(tart, args.vm)
        print("offline_vm_supervisor: " + " ".join(run_argv[1:]), file=sys.stderr, flush=True)
        print(f"offline_vm_supervisor: {args.vm} has internet (softnet: no host, no LAN)",
              file=sys.stderr, flush=True)
        child = subprocess.Popen(run_argv, stdin=subprocess.DEVNULL, close_fds=True)

        def _forward(signum, _frame):
            if child.poll() is None:
                child.send_signal(signum)

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, _forward)
        rc = child.wait()
        print(f"offline_vm_supervisor: tart exited rc={rc}", file=sys.stderr)
        return rc if rc >= 0 else 128 - rc

    ours, guest = make_socketpair()
    run_argv = build_run_argv(tart, args.vm, guest.fileno(), graphics=args.graphics)
    print("offline_vm_supervisor: " + " ".join(run_argv[1:]), file=sys.stderr, flush=True)
    child = subprocess.Popen(run_argv, pass_fds=(guest.fileno(),), stdin=subprocess.DEVNULL,
                             close_fds=True)
    guest.close()

    def _forward(signum, _frame):
        if child.poll() is None:
            child.send_signal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _forward)
    stats = discard_frames(ours, lambda: child.poll() is None)
    ours.close()
    rc = child.wait()
    print(f"offline_vm_supervisor: tart exited rc={rc}; dropped={stats['dropped']} forwarded=0",
          file=sys.stderr)
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    sys.exit(main())
