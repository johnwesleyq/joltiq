# JoltIQ desktop companion (cross-platform) — protocol + local policy

This Python package is a **non-production protocol/reference client** for macOS and Windows:

* `protocol.py`: device key (ECDSA P-256, user-only file permissions), enrollment, signed requests (timestamp, nonce, counter), and signed-envelope verification against the server key pinned at enrollment.
* `policy.py`: the **local** allowlist the companion applies to every command, even though commands are signed. It refuses unknown actions, refuses to type anything that looks like a secret, refuses lock/log-out/shutdown key combos, and only opens http(s) URLs.

## Platform status

* **Windows:** production driver in `apps/windows-agent` (native capture, UI Automation guards, bounded `SendInput`, Guide overlay, STOP).
* **macOS (new, needs on-device acceptance testing):** `joltiq_agent/mac.py` + `joltiq_agent/companion.py`.
  - `companion.py` holds every safety rule (consent to session and to the exact goal + Guide/Fix mode, local policy, frame
    generation + layout-hash binding, journal-before-upload, STOP) and is unit-tested on any OS (`tests/test_companion.py`).
  - `mac.py` is the thin native layer: `screencapture` per display stitched into one scaled frame, Quartz `CGEvent` mouse and
    keyboard input, `osascript` consent dialogs (default button = Decline, auto-declines after 2 minutes), a menu-bar
    indicator with **Stop** and the global STOP hotkey **ctrl+option+cmd+S**, and a click-through Guide highlight window.
  - Install on a Mac: double-click `scripts/install-mac-agent.command`, then `joltiq-agent permissions`, `selftest`,
    `enroll`, `run`.
  - Not yet done for macOS: signed/notarized `.app` bundle and installer, auto-update, Keychain storage of the device key
    (it uses a user-only 0600 file today), and the acceptance matrix on real macOS versions.

Any additional platform adapter must:
* require both support-session consent and the exact signed per-run `computer_use.begin` Guide/Fix grant;
* show a persistent "JoltIQ is controlling this computer" indicator and a stop control (`POST /agent/v1/sessions/{id}/stop`);
* run every command through `policy.check()` first;
* durably journal an executed action and protected screenshot before uploading the screenshot, then upload the result without repeating input after restart;
* surface approvals, questions and "your turn to type" pauses from `GET /agent/v1/computer-use/active` and answer via `POST /agent/v1/computer-use/{id}/respond`.

Command ids and parameters are defined in `apps/api/joltiq/services/actions/registry.py`. Mutating input is Fix-only and bound to the last accepted frame generation and display-layout hash. Guide uses only `guide.highlight` / `guide.clear` and must have no input path.
