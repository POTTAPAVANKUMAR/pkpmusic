#!/usr/bin/env bash
set -euo pipefail

# Sets up AltServer-Linux-NG + netmuxd on a Raspberry Pi (or Debian/Ubuntu host)
# for wireless AltStore refreshes over local Wi-Fi.
#
# Uses jaakkopalvaila/AltServer-Linux (ng branch, includes iOS 26.4+/27 ldid fix
# and Anisette v3 support with https://new.ani.sidestore.io) plus jkcoxson/netmuxd.

ALTSERVER_TAG="${ALTSERVER_TAG:-ng-2026-11-05}"
NETMUXD_TAG="${NETMUXD_TAG:-v0.4.4}"
ANISETTE_SERVER="${ALTSERVER_ANISETTE_SERVER:-https://new.ani.sidestore.io}"
ALTSERVER_DIR="${ALTSERVER_DIR:-$HOME/AltServer}"

if [ "$(id -u)" -eq 0 ]; then
  echo "Please run this script as your normal user (e.g. pavankumarpotta), not root."
  echo "It will call sudo only for system packages and systemd unit installation."
  exit 1
fi

MACHINE="$(uname -m)"
case "$MACHINE" in
  aarch64|arm64)
    ALTSERVER_BIN="AltServer-aarch64"
    NETMUXD_ASSET="netmuxd-aarch64-unknown-linux-gnu.tar.gz"
    ;;
  x86_64|amd64)
    ALTSERVER_BIN="AltServer-x86_64"
    NETMUXD_ASSET="netmuxd-x86_64-unknown-linux-gnu.tar.gz"
    ;;
  armv7l|armv7)
    ALTSERVER_BIN="AltServer-armv7"
    NETMUXD_ASSET=""
    ;;
  *)
    echo "Unsupported architecture: $MACHINE"
    exit 1
    ;;
esac

echo "==> Detected architecture: $MACHINE ($ALTSERVER_BIN)"

echo "==> Installing system dependencies..."
sudo apt-get update -y
sudo apt-get install -y \
  avahi-daemon \
  avahi-utils \
  libavahi-compat-libdnssd1 \
  usbmuxd \
  libimobiledevice-utils \
  python3 \
  curl \
  tar \
  ca-certificates

sudo systemctl enable --now avahi-daemon

echo "==> Downloading AltServer-Linux-NG (${ALTSERVER_TAG})..."
mkdir -p "$ALTSERVER_DIR"
ALTSERVER_URL="https://github.com/jaakkopalvaila/AltServer-Linux/releases/download/${ALTSERVER_TAG}/${ALTSERVER_BIN}"
curl -fsSL "$ALTSERVER_URL" -o "${ALTSERVER_DIR}/${ALTSERVER_BIN}.tmp"
chmod 755 "${ALTSERVER_DIR}/${ALTSERVER_BIN}.tmp"
mv "${ALTSERVER_DIR}/${ALTSERVER_BIN}.tmp" "${ALTSERVER_DIR}/${ALTSERVER_BIN}"

echo "==> Downloading altserver_monitor.py (optional health check)..."
curl -fsSL \
  "https://raw.githubusercontent.com/jaakkopalvaila/AltServer-Linux/ng/deploy/altserver_monitor.py" \
  -o "${ALTSERVER_DIR}/altserver_monitor.py" || echo "Warning: could not download altserver_monitor.py (continuing)."

if [ -n "$NETMUXD_ASSET" ]; then
  echo "==> Downloading netmuxd (${NETMUXD_TAG})..."
  TMP_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_DIR"' EXIT
  NETMUXD_URL="https://github.com/jkcoxson/netmuxd/releases/download/${NETMUXD_TAG}/${NETMUXD_ASSET}"
  curl -fsSL "$NETMUXD_URL" | tar -xz -C "$TMP_DIR"
  NETMUXD_PATH="$(find "$TMP_DIR" -type f -name netmuxd | head -n 1)"
  if [ -z "$NETMUXD_PATH" ]; then
    echo "Error: netmuxd binary not found inside ${NETMUXD_ASSET}"
    exit 1
  fi
  sudo install -m 755 "$NETMUXD_PATH" /usr/local/bin/netmuxd
  rm -rf "$TMP_DIR"
  trap - EXIT
else
  echo "WARNING: jkcoxson/netmuxd has no prebuilt 32-bit armv7 release."
  echo "Consider upgrading to 64-bit Raspberry Pi OS, or build netmuxd from source with 'cargo build --release' and install it to /usr/local/bin/netmuxd."
fi

echo "==> Configuring journald size cap (protects SD card)..."
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/altserver.conf >/dev/null <<'EOF'
[Journal]
SystemMaxUse=500M
RateLimitIntervalSec=30s
RateLimitBurst=1000
EOF
sudo systemctl restart systemd-journald

echo "==> Installing /etc/systemd/system/netmuxd.service..."
sudo tee /etc/systemd/system/netmuxd.service >/dev/null <<'EOF'
[Unit]
Description=netmuxd - network multiplexer for iOS devices
After=network-online.target avahi-daemon.service
Wants=network-online.target avahi-daemon.service

[Service]
Type=simple
Environment=RUST_LOG=info
# --disable-unix keeps /var/run/usbmuxd free for the host usbmuxd used during USB pairing.
ExecStart=/usr/local/bin/netmuxd --disable-unix --host 127.0.0.1 -p 27015 --plist-storage /var/lib/lockdown
Restart=always
RestartSec=10
User=root

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
if [ -x /usr/local/bin/netmuxd ]; then
  sudo systemctl enable --now netmuxd
else
  echo "Skipping netmuxd start until /usr/local/bin/netmuxd is installed."
fi

echo "==> Installing user unit ~/.config/systemd/user/altserver.service..."
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/altserver.service" <<EOF
[Unit]
Description=AltServer for AltStore (AltServer-Linux-NG)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
LogRateLimitIntervalSec=30
LogRateLimitBurst=500
Environment=USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015
Environment=ALTSERVER_ANISETTE_SERVER=${ANISETTE_SERVER}
ExecStartPre=/bin/bash -c 'for i in \$\$(seq 1 30); do (echo > /dev/tcp/127.0.0.1/27015) 2>/dev/null && exit 0; sleep 2; done; echo "warning: netmuxd did not answer on 127.0.0.1:27015, starting anyway"'
ExecStart=${ALTSERVER_DIR}/${ALTSERVER_BIN}
Restart=always
RestartSec=5
TimeoutStartSec=90

[Install]
WantedBy=default.target
EOF

echo "==> Enabling systemd linger for ${USER} so AltServer runs at boot without SSH..."
sudo loginctl enable-linger "$USER"

export XDG_RUNTIME_DIR="/run/user/$(id -u)"
if [ -d "$XDG_RUNTIME_DIR" ]; then
  systemctl --user daemon-reload
fi

cat <<EOF

Setup complete! Next steps (see altstore/README.md for full details):

1. Pair your iPhone ONCE over USB while plugged into the Pi:
     idevicepair pair
     idevicepair validate
     idevice_id -l

2. Enable Wi-Fi connections on your iPhone (if not already enabled):
     avahi-browse -rt _apple-mobdev2._tcp
   If nothing shows up, run while still plugged in:
     sudo apt-get install -y pipx
     pipx run pymobiledevice3 lockdown wifi-connections on
   (Or enable "Show this iPhone when on Wi-Fi" in Finder on your Mac.)

3. Unplug USB, restart netmuxd, and verify Wi-Fi reachability:
     sudo systemctl restart netmuxd
     USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 idevice_id -n
     USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 idevicepair -n validate

4. Do the ONE-TIME CLI sign-in to provision Anisette v3 and install AltStore.ipa:
     cd ${ALTSERVER_DIR}
     # Download AltStore Classic .ipa (from https://altstore.io or official release) as AltStore.ipa
     read -rp "Apple ID: " AID; read -rsp "Password: " APW; echo
     USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 ./${ALTSERVER_BIN} -u <UDID> -a "\$AID" -p "\$APW" AltStore.ipa
     unset APW

5. Start AltServer as a background service:
     XDG_RUNTIME_DIR="/run/user/\$(id -u)" systemctl --user enable --now altserver
     avahi-browse -rt _altserver._tcp

6. On your iPhone, open AltStore -> Sources -> '+' and add:
     https://raw.githubusercontent.com/POTTAPAVANKUMAR/pkpmusic/main/altstore/source.json

Optional health check anytime:
     python3 ${ALTSERVER_DIR}/altserver_monitor.py
EOF
