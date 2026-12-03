#!/usr/bin/env bash
# Install the RWKV build of Anki (JSchoreels/anki) on macOS.
#
#   ./install-macos.sh                     # the tested release (pinned SHA-256)
#   ./install-macos.sh latest              # the newest release
#   ./install-macos.sh '<release tag>'     # a release you choose
#   ./install-macos.sh --allow-unverified  # allow a release with no GitHub digest
#
# What it does:
#   1. Downloads the .dmg for your Mac (Apple Silicon or Intel) from
#      github.com/JSchoreels/anki/releases.
#   2. Checks the file's SHA-256 against the pinned hash (for the tested
#      release) or the hash GitHub reports, refusing unverified downloads
#      unless --allow-unverified is passed.
#   3. Stages the new Anki.app from the mounted image, verifies it exists,
#      moves any existing /Applications/Anki.app to the Trash, and swaps in
#      the staged copy.
#
# Your Anki data in ~/Library/Application Support/Anki2 is not touched.
# Needs: curl, python3, shasum, hdiutil (all on macOS by default).
set -euo pipefail

REPO="JSchoreels/anki"
TESTED_TAG="26.09.4+fsrs7.build.115"
PINNED_MAC_APPLE="e971fa163508cea0166e37b2f60fb01b52a40f1d1d321c84e48c37592254ff5d"
PINNED_MAC_INTEL="a65575db87e4999256c5bca4af2d1d8e22612ae6875df51624f863d9509134ae"
APP_DIR="${ANKI_APP_DIR:-/Applications}"

ALLOW_UNVERIFIED=0
TAG=""
for arg in "$@"; do
  case "$arg" in
    --allow-unverified) ALLOW_UNVERIFIED=1 ;;
    -*) echo "Unknown option: $arg" >&2; exit 2 ;;
    *)
      if [ -n "$TAG" ]; then
        echo "Unexpected extra argument: $arg" >&2
        exit 2
      fi
      TAG="$arg"
      ;;
  esac
done
TAG="${TAG:-$TESTED_TAG}"

case "$(uname -m)" in
  arm64) ARCH="mac-apple" ;;
  x86_64) ARCH="mac-intel" ;;
  *) echo "Unsupported CPU: $(uname -m)" >&2; exit 1 ;;
esac

PINNED=""
if [ "$TAG" = "$TESTED_TAG" ]; then
  case "$ARCH" in
    mac-apple) PINNED="$PINNED_MAC_APPLE" ;;
    mac-intel) PINNED="$PINNED_MAC_INTEL" ;;
  esac
fi

if [ "$TAG" = "latest" ]; then
  API="https://api.github.com/repos/$REPO/releases/latest"
else
  API="https://api.github.com/repos/$REPO/releases/tags/$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1]))' "$TAG")"
fi

stop_if_anki_running() {
  if pgrep -xq anki || pgrep -xq Anki; then
    echo "Anki is running. Quit it, then run this script again." >&2
    exit 1
  fi
}

# Check before the download, so you do not wait for it in vain. The check
# runs again just before the swap, in case Anki was opened meanwhile.
stop_if_anki_running

WORK="$(mktemp -d)"
STAGE=""
trap 'hdiutil detach "$WORK/mnt" -quiet 2>/dev/null || true; rm -rf "$WORK" ${STAGE:+"$STAGE"}' EXIT

echo "Reading release information..."
curl -fsSL "$API" -o "$WORK/release.json"
read -r NAME URL DIGEST < <(python3 - "$WORK/release.json" "$ARCH" <<'PY'
import json, sys
rel = json.load(open(sys.argv[1]))
want = f"-{sys.argv[2]}.dmg"
for a in rel["assets"]:
    if a["name"].endswith(want) and "portable" not in a["name"]:
        print(a["name"], a["browser_download_url"], (a.get("digest") or "none").removeprefix("sha256:"))
        break
else:
    sys.exit(f"No {want} file in release {rel.get('tag_name')}")
PY
)

echo "Downloading $NAME..."
curl -fL --progress-bar "$URL" -o "$WORK/anki.dmg"

ACTUAL="$(shasum -a 256 "$WORK/anki.dmg" | cut -d' ' -f1)"
EXPECTED="$DIGEST"
if [ -n "$PINNED" ]; then
  if [ "$DIGEST" != "none" ] && [ "$DIGEST" != "$PINNED" ]; then
    echo "Release hash ($DIGEST) does not match pinned hash ($PINNED). Stopping." >&2
    exit 1
  fi
  EXPECTED="$PINNED"
fi

if [ "$EXPECTED" = "none" ]; then
  if [ "$ALLOW_UNVERIFIED" -eq 1 ]; then
    echo "Warning: installing unverified file (--allow-unverified; SHA-256: $ACTUAL)." >&2
  else
    echo "Refusing to install: GitHub reports no SHA-256 digest for $NAME (got $ACTUAL). Pass --allow-unverified to override." >&2
    exit 1
  fi
elif [ "$ACTUAL" != "$EXPECTED" ]; then
  echo "Hash mismatch: expected $EXPECTED, got $ACTUAL. Stopping." >&2
  exit 1
else
  echo "Hash OK: $ACTUAL"
fi

stop_if_anki_running

mkdir "$WORK/mnt"
hdiutil attach -nobrowse -readonly -mountpoint "$WORK/mnt" "$WORK/anki.dmg" -quiet

if [ ! -d "$WORK/mnt/Anki.app" ]; then
  echo "Mounted image does not contain Anki.app. Leaving existing install untouched." >&2
  exit 1
fi

STAGE="$APP_DIR/.Anki.app.new.$$"
ditto "$WORK/mnt/Anki.app" "$STAGE"

if [ -d "$APP_DIR/Anki.app" ]; then
  echo "Moving the current Anki to the Trash..."
  if command -v trash >/dev/null 2>&1; then
    trash "$APP_DIR/Anki.app"
  else
    mv "$APP_DIR/Anki.app" "$HOME/.Trash/Anki-$(date +%s).app"
  fi
fi

mv "$STAGE" "$APP_DIR/Anki.app"
STAGE=""
echo "Installed: $(defaults read "$APP_DIR/Anki.app/Contents/Info" CFBundleShortVersionString)"
echo
echo "Note: this build is not notarized by Apple. A file downloaded with curl"
echo "is not quarantined, so it opens normally. If you downloaded the .dmg in a"
echo "browser instead, macOS may block it; see the README."
