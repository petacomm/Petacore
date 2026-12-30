#!/usr/bin/env bash
# Petacore installer — the GNOME (GTK4/libadwaita) interface, which runs on
# any desktop, KDE Plasma included.
set -euo pipefail

# Resolve the tools this script uses from the system directories rather than
# from whatever happens to be first on the caller's PATH.
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

cd "$(dirname "$0")"

# --------------------------------------------------------------------------
# 0. This installs into your own account, so it must not run as root.
#
# Running it with sudo would put the application, and the configuration file
# that holds your GitHub sign-in, into /root instead of your home directory:
# the program would not appear in your own session and the credential would
# end up somewhere you did not intend. The script asks for sudo itself, only
# for the package installation that genuinely needs it.
# --------------------------------------------------------------------------
if [ "$(id -u)" -eq 0 ]; then
  echo "Do not run this installer with sudo or as root."
  echo
  echo "It installs Petacore into your own home directory and will ask for"
  echo "your password when it needs administrator rights."
  echo
  echo "Run it again as yourself:   ./install.sh"
  exit 1
fi

# --------------------------------------------------------------------------
# 1. Dependencies
# --------------------------------------------------------------------------
echo "==> Installing dependencies (needs sudo)…"
sudo apt update || echo "   (apt update reported errors — continuing anyway)"

COMMON="python3 python3-gi git dpkg dpkg-dev rpm gnupg gh rclone bubblewrap librsvg2-bin python3-cairo fonts-ubuntu apt-utils rsync libsecret-tools openssh-client python3-cryptography"
GNOME_PKGS="gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91 gir1.2-gtksource-5 gir1.2-webkit-6.0"
PKGS="$COMMON $GNOME_PKGS"

if ! sudo apt install -y $PKGS; then
  echo "   (bulk install failed — trying packages one by one)"
  MISSING=""
  for p in $PKGS; do
    sudo apt install -y "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"
  done
  if [ -n "$MISSING" ]; then
    echo "   Could not install:$MISSING"
  fi
fi

# --------------------------------------------------------------------------
# 2. Install the application
# --------------------------------------------------------------------------
APP_DIR="$HOME/.local/share/petacore-app"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$HOME/.local/share/applications"

echo "==> Installing Petacore to $APP_DIR…"
mkdir -p "$APP_DIR" "$BIN_DIR" "$DESKTOP_DIR"
rm -rf "$APP_DIR/petacore"
cp -r petacore "$APP_DIR/"

cat > "$BIN_DIR/petacore" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="$APP_DIR"
exec python3 -m petacore.launcher "\$@"
EOF
chmod +x "$BIN_DIR/petacore"

echo "==> Installing icons…"
ICON_BASE="$HOME/.local/share/icons/hicolor"
for size in 512x512 256x256 128x128 64x64 48x48 32x32 24x24 16x16; do
  if [ -f "data/icons/$size/io.petacore.Petacore.png" ]; then
    mkdir -p "$ICON_BASE/$size/apps"
    cp "data/icons/$size/io.petacore.Petacore.png" "$ICON_BASE/$size/apps/"
  fi
done
rm -f "$ICON_BASE/scalable/apps/io.petacore.Petacore.svg"
gtk-update-icon-cache -f -t "$ICON_BASE" 2>/dev/null || true

sed "s|Exec=petacore|Exec=$BIN_DIR/petacore|" \
    data/io.petacore.Petacore.desktop > "$DESKTOP_DIR/io.petacore.Petacore.desktop"
update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

echo
echo "Petacore installed. Launch it from your app grid, or run: petacore"
echo "(Make sure $BIN_DIR is on your PATH.)"
