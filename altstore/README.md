# PKPMusic Wireless AltStore Refresh (Raspberry Pi)

This setup replaces manually pressing Run in Xcode every 7 days with an **always-on AltServer running on your Raspberry Pi** (`192.168.1.151`) plus an **automated GitHub Actions `.ipa` build** and **AltStore Source**.

```
GitHub push (frontend/**)
   └─> GitHub Actions (macOS) builds unsigned PKPMusic.ipa
          └─> GitHub Release + updates altstore/source.json

iPhone (AltStore Classic)
   ├─> Adds altstore/source.json for automatic PKPMusic updates
   └─> Refreshes PKPMusic every < 7 days over home Wi-Fi via Pi AltServer
          └─> netmuxd (127.0.0.1:27015) + AltServer-Linux-NG + Anisette v3
```

> **Note:** Apple still enforces a 7-day signing window on free Apple IDs. You cannot disable it, but AltStore + your Pi refreshes the app automatically in the background whenever your iPhone is on your home Wi-Fi.

---

## Why `jaakkopalvaila/AltServer-Linux` (`ng`) instead of older `NyaMisty/AltServer-Linux`?

The original 2022 `NyaMisty/AltServer-Linux` v0.0.5 binary breaks on modern iOS (26.4+/27 apps crash on launch due to an outdated `ldid`) and fails Apple sign-in after Apple's late-2026 GSA/Anisette changes (`-80045` / `-80046` / `-80043`).

[`setup-pi.sh`](./setup-pi.sh) installs:
- **`jaakkopalvaila/AltServer-Linux`** (`ng-2026-11-05`) with the updated `ldid` and Anisette v3 (`https://new.ani.sidestore.io`, identity persisted at `~/.config/AltServer/anisette-v3/`).
- **`jkcoxson/netmuxd`** (`v0.4.4`) listening on TCP `127.0.0.1:27015` with `--disable-unix` so host `usbmuxd` stays intact for USB pairing.

---

## 1. Copy & Run Setup on the Raspberry Pi

```bash
# From your laptop:
scp altstore/setup-pi.sh pavankumarpotta@192.168.1.151:~/

# SSH into the Pi and run it:
ssh pavankumarpotta@192.168.1.151 "chmod +x ~/setup-pi.sh && ~/setup-pi.sh"
```

If `ufw` is enabled on the Pi, allow your LAN subnet so mDNS (UDP 5353) and AltServer's TCP listener are reachable:

```bash
sudo ufw allow from 192.168.1.0/24
```

*(Note: `netmuxd` ships prebuilt Linux binaries for 64-bit `aarch64` and `x86_64`. If your Pi runs 32-bit `armv7l`, upgrading to 64-bit Raspberry Pi OS is recommended; otherwise you will need to compile `netmuxd` from source with Rust.)*

---

## 2. One-Time USB Pairing

Plug your iPhone into the Raspberry Pi with a USB cable, unlock it, and run:

```bash
idevicepair pair       # Tap "Trust" and enter passcode; re-run if prompted
idevicepair validate   # Expect: SUCCESS: Validated pairing with device <UDID>
idevice_id -l          # Copy this UDID for Step 3
```

Make sure the phone advertises itself over Wi-Fi:

```bash
avahi-browse -rt _apple-mobdev2._tcp
```

If nothing appears, enable Wi-Fi sync once while still plugged in:
- **From Linux (Pi):**
  ```bash
  sudo apt-get install -y pipx
  pipx run pymobiledevice3 lockdown wifi-connections on
  ```
- **Or from your Mac (Finder):** plug the iPhone in and check **"Show this iPhone when on Wi-Fi"**.

Unplug the USB cable, restart `netmuxd`, and verify Wi-Fi detection:

```bash
sudo systemctl restart netmuxd
USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 idevice_id -n
USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 idevicepair -n validate
```

---

## 3. One-Time CLI Sign-In & Install AltStore

> **Tip:** Consider using a secondary Apple ID for sideloading. Repeated failed sign-ins can temporarily lock an Apple ID.

Download AltStore Classic's `.ipa` (from [altstore.io](https://altstore.io)) into `~/AltServer/AltStore.ipa`, then sign in once from the terminal (`read` avoids saving your password in shell history):

```bash
cd ~/AltServer
read -rp "Apple ID: " AID; read -rsp "Password: " APW; echo
USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 ./AltServer-aarch64 -u <UDID> -a "$AID" -p "$APW" AltStore.ipa
unset APW
```

Complete the 2FA prompt when asked (or type `resend` once for SMS). When it prints `Installation Succeeded`, back up the generated Anisette v3 identity file privately (do **not** commit it to git):

```bash
ls -la ~/.config/AltServer/anisette-v3/
```

Doing this CLI sign-in *before* opening AltStore avoids AltStore's SMS 2FA prompt bug and lets AltStore reuse the trusted identity automatically.

---

## 4. Start the Background AltServer Service

```bash
XDG_RUNTIME_DIR="/run/user/$(id -u)" systemctl --user enable --now altserver
journalctl --user -u altserver -n 50
avahi-browse -rt _altserver._tcp
```

Trust the developer certificate on your iPhone under **Settings → General → VPN & Device Management**, then open AltStore and sign in with the same Apple ID.

---

## 5. Add the PKPMusic AltStore Source on Your iPhone

First, make sure the GitHub Actions workflow **Build Unsigned iOS IPA & Update AltStore Source** ([`build-ios-ipa.yml`](../.github/workflows/build-ios-ipa.yml)) has run at least once on `main` (it runs on every push touching `frontend/**`, or manually from the GitHub **Actions** tab).

Then in AltStore on your iPhone:
1. Go to **Sources → `+`**
2. Paste:
   ```
   https://raw.githubusercontent.com/POTTAPAVANKUMAR/pkpmusic/main/altstore/source.json
   ```
3. Install **PKPMusic**.

### PKPMusic Free Apple ID Limits
- Free Apple IDs allow **3 active sideloaded apps** (AltStore = 1, PKPMusic = 1, leaving 1 spare slot) and **10 App IDs per 7 days**.
- `PKPMusicWidgets` is embedded in `PKPMusic.app/PlugIns/`. Keeping extensions when AltStore asks uses 1 extra App ID (still well within 10/week); removing extensions saves an App ID if you sideload other apps.
- CarPlay entitlements (`CarPlaySceneDelegate`) and paid-team App Groups cannot be provisioned with a free Apple ID; `AppGroupStore` falls back to `UserDefaults.standard` when the App Group isn't provisioned.

---

## Troubleshooting

Run the bundled health check on the Pi anytime:

```bash
python3 ~/AltServer/altserver_monitor.py
```

- **Phone advertises `_apple-mobdev2._tcp`, but `netmuxd` stops seeing it after sleep:**
  Restart `netmuxd` (`sudo systemctl restart netmuxd`). Optionally install `deploy/netmuxd_watchdog.py` from `jaakkopalvaila/AltServer-Linux` (`ng` branch) to automate that restart.
- **Different Wi-Fi VLAN / subnet:**
  The Pi and iPhone must be on the same subnet (iOS drops network lockdown connections across subnets without router SNAT).
- **Widget / repo note:**
  `frontend/project.yml` does not include `PKPMusicWidgets` or `DEVELOPMENT_TEAM`, while `frontend/PKPMusic.xcodeproj/project.pbxproj` does. The GitHub Actions workflow builds directly from `PKPMusic.xcodeproj` (`-target PKPMusic`), so don't regenerate with `xcodegen` without updating `project.yml` first.
- **Check logs:**
  ```bash
  sudo journalctl -u netmuxd -n 50
  journalctl --user -u altserver -n 50
  ```
