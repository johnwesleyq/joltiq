"""joltiq-agent — the JoltIQ desktop companion.

  joltiq-agent enroll --server https://your-joltiq --code ABCD-1234   # once, with a code from Devices > Add device
  joltiq-agent permissions                                            # check/request macOS permissions
  joltiq-agent run                                                    # menu-bar app; polls for support sessions
  joltiq-agent selftest                                               # capture one screenshot locally (no server)
"""
from __future__ import annotations

import argparse
import json
import logging
import platform as pyplatform
import socket
import sys
from pathlib import Path

from . import __version__
from .policy import COMPUTER_USE
from .protocol import DeviceClient

CAPABILITIES = sorted(COMPUTER_USE | {"guide.highlight", "guide.clear"})


def _mac():
    if sys.platform != "darwin":
        sys.exit("This driver is for macOS. On Windows, install the JoltIQ Windows companion (MSI).")
    from .mac import MacPlatform
    return MacPlatform()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="joltiq-agent")
    ap.add_argument("--state-dir", default=None, help="default ~/.joltiq-agent")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--server", required=True)
    e.add_argument("--code", required=True)
    sub.add_parser("permissions")
    sub.add_parser("run")
    st = sub.add_parser("selftest")
    st.add_argument("--out", default="joltiq-selftest.png")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.cmd == "enroll":
        c = DeviceClient(a.server, a.state_dir)
        mac_ver = pyplatform.mac_ver()[0]
        j = c.enroll(a.code, hostname=socket.gethostname(), os_name="macOS" if mac_ver else pyplatform.system(),
                     os_version=mac_ver or pyplatform.release(), agent_version=__version__, capabilities=CAPABILITIES)
        print(f"Enrolled. Device id {j['device_id']}. Now run: joltiq-agent permissions, then joltiq-agent run")
        return 0

    if a.cmd == "permissions":
        _mac()
        from .mac import request_permissions
        p = request_permissions()
        print(json.dumps(p, indent=2))
        if not all(p.values()):
            print("Turn JoltIQ (or your Terminal/Python) on in System Settings > Privacy & Security > Screen Recording and "
                  "Accessibility, then quit and reopen it.")
            return 1
        print("All permissions granted.")
        return 0

    if a.cmd == "selftest":
        p = _mac()
        f = p.capture(1280, 1)
        Path(a.out).write_bytes(f.png)
        print(json.dumps({k: v for k, v in f.result().items()}, indent=2))
        print(f"Saved {a.out}. Nothing was clicked or typed.")
        return 0

    if a.cmd == "run":
        p = _mac()
        c = DeviceClient("http://placeholder", a.state_dir)
        if not c.enrolled:
            sys.exit("Not enrolled yet. Run: joltiq-agent enroll --server URL --code CODE")
        c = DeviceClient(c.state["server"], a.state_dir)
        from .companion import Companion
        comp = Companion(c, p)
        c.request("POST", "/heartbeat", json_body={"agent_version": __version__, "capabilities": CAPABILITIES,
                                                   "facts": {"os": f"macOS {pyplatform.mac_ver()[0]}", "arch": pyplatform.machine()}})
        p.run_app(comp.run_forever)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
