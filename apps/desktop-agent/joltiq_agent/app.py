"""Double-click entry point for the packaged "JoltIQ Companion.app" (no Terminal needed).

First launch: asks for the JoltIQ server address and an enrollment code (Devices > Add device), enrolls, then asks
macOS for Screen Recording and Accessibility. Every launch after that goes straight to the menu-bar app.
"""
from __future__ import annotations

import logging
import platform as pyplatform
import socket
import subprocess
import sys
from pathlib import Path

from . import __version__
from .__main__ import CAPABILITIES
from .protocol import DeviceClient

LOG = Path.home() / "Library" / "Logs" / "JoltIQ Companion.log"


def _osa(script: str) -> tuple[int, str]:
    r = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, check=False)
    return r.returncode, r.stdout.strip()


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _prompt(text: str, default: str = "") -> str | None:
    code, out = _osa(f"text returned of (display dialog {_q(text)} default answer {_q(default)} with title \"JoltIQ Companion\" "
                     f"buttons {{\"Cancel\", \"Continue\"}} default button \"Continue\")")
    return out if code == 0 else None


def _alert(text: str) -> None:
    _osa(f"display alert \"JoltIQ Companion\" message {_q(text)}")


def _enroll(state_dir: str | None) -> bool:
    server = _prompt("JoltIQ server address:", "http://localhost:8000")
    if not server:
        return False
    code = _prompt("Enrollment code (in JoltIQ: Devices > Add device):")
    if not code:
        return False
    try:
        DeviceClient(server.strip(), state_dir).enroll(
            code.strip(), hostname=socket.gethostname(), os_name="macOS", os_version=pyplatform.mac_ver()[0],
            agent_version=__version__, capabilities=CAPABILITIES)
    except Exception as e:  # noqa: BLE001 - shown to the person
        _alert(f"Enrollment failed: {e}")
        return False
    return True


def main() -> int:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOG, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from .companion import Companion
    from .mac import MacPlatform, permissions, request_permissions

    state_dir = None
    client = DeviceClient("http://placeholder", state_dir)
    if not client.enrolled:
        if not _enroll(state_dir):
            return 1
        client = DeviceClient("http://placeholder", state_dir)
    perms = permissions()
    if not all(perms.values()):
        _alert("JoltIQ needs two permissions to help you:\n\n• Screen Recording: to see the screen\n• Accessibility: to click and "
               "type when you allow it\n\nmacOS will now ask. Turn JoltIQ Companion on in System Settings, then reopen the app.")
        perms = request_permissions()
        if not perms["screen_recording"]:
            subprocess.run(["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"], check=False)
    client = DeviceClient(client.state["server"], state_dir)
    p = MacPlatform()
    comp = Companion(client, p)
    try:
        client.request("POST", "/heartbeat", json_body={"agent_version": __version__, "capabilities": CAPABILITIES,
                                                        "facts": {"os": f"macOS {pyplatform.mac_ver()[0]}", "arch": pyplatform.machine(),
                                                                  "permissions": perms}})
    except Exception as e:  # noqa: BLE001 - keep running; the poll loop retries
        logging.getLogger("joltiq.app").warning("heartbeat failed: %s", e)
    p.run_app(comp.run_forever)
    return 0


if __name__ == "__main__":
    sys.exit(main())
