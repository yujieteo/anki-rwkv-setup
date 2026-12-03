#!/usr/bin/env bash
# Run every check of this repository. It needs shellcheck, and a python3
# that has genanki:
#
#   uv run --no-project --with genanki bash .github/check.sh
#
# It builds the example deck into a temporary copy and stops at the first failure.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
cd "$(dirname "$0")/.."

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "== Shellcheck the shell scripts"
shellcheck install-macos.sh .github/check.sh

echo "== Test the card checks in build.py"
python3 -I .github/test-build.py

echo "== Test install-macos.sh safety (fail-closed digest & missing Anki.app)"
MOCK="$WORK/mock-bin"
APPS="$WORK/apps"
mkdir -p "$MOCK" "$APPS/Anki.app/Contents"
printf 'existing-anki\n' > "$APPS/Anki.app/Contents/sentinel"
cat > "$MOCK/uname" <<'SH'
#!/usr/bin/env bash
echo arm64
SH
cat > "$MOCK/pgrep" <<'SH'
#!/usr/bin/env bash
exit 1
SH
cat > "$MOCK/curl" <<'SH'
#!/usr/bin/env bash
out=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
if [[ "$url" == *api.github.com* ]]; then
  printf '%s\n' "$MOCK_RELEASE_JSON" > "$out"
else
  printf 'fake-dmg-bytes' > "$out"
fi
SH
cat > "$MOCK/shasum" <<'SH'
#!/usr/bin/env bash
python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest(), sys.argv[1])' "$3"
SH
cat > "$MOCK/hdiutil" <<'SH'
#!/usr/bin/env bash
if [ "$1" = attach ]; then
  mnt=""
  while [ $# -gt 0 ]; do
    case "$1" in
      -mountpoint) mnt="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
  if [ "${MOCK_WITH_APP:-0}" = 1 ]; then
    mkdir -p "$mnt/Anki.app/Contents"
    printf 'new-anki\n' > "$mnt/Anki.app/Contents/sentinel"
  fi
fi
SH
cat > "$MOCK/ditto" <<'SH'
#!/usr/bin/env bash
cp -R "$1" "$2"
SH
cat > "$MOCK/defaults" <<'SH'
#!/usr/bin/env bash
echo 26.09.4
SH
cat > "$MOCK/trash" <<'SH'
#!/usr/bin/env bash
rm -rf "$1"
SH
chmod +x "$MOCK"/*

# 1. Fail closed when GitHub reports no digest (DIGEST=none) on a non-pinned tag
if PATH="$MOCK:$PATH" ANKI_APP_DIR="$APPS" \
   MOCK_RELEASE_JSON='{"tag_name":"custom","assets":[{"name":"anki-custom-mac-apple.dmg","browser_download_url":"https://example.invalid/anki.dmg","digest":null}]}' \
   bash install-macos.sh custom >/dev/null 2>&1; then
  echo "BAD: install-macos.sh succeeded when DIGEST=none" >&2
  exit 1
fi
grep -qx existing-anki "$APPS/Anki.app/Contents/sentinel"

# 2. Missing Anki.app inside mounted DMG must fail without trashing existing Anki.app
DMG_SHA=$(printf 'fake-dmg-bytes' | python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')
if PATH="$MOCK:$PATH" ANKI_APP_DIR="$APPS" MOCK_WITH_APP=0 \
   MOCK_RELEASE_JSON="{\"tag_name\":\"custom\",\"assets\":[{\"name\":\"anki-custom-mac-apple.dmg\",\"browser_download_url\":\"https://example.invalid/anki.dmg\",\"digest\":\"sha256:$DMG_SHA\"}]}" \
   bash install-macos.sh custom >/dev/null 2>&1; then
  echo "BAD: install-macos.sh succeeded when Anki.app was missing in DMG" >&2
  exit 1
fi
grep -qx existing-anki "$APPS/Anki.app/Contents/sentinel"

# 3. Valid DMG with Anki.app replaces the existing install cleanly
PATH="$MOCK:$PATH" ANKI_APP_DIR="$APPS" MOCK_WITH_APP=1 \
  MOCK_RELEASE_JSON="{\"tag_name\":\"custom\",\"assets\":[{\"name\":\"anki-custom-mac-apple.dmg\",\"browser_download_url\":\"https://example.invalid/anki.dmg\",\"digest\":\"sha256:$DMG_SHA\"}]}" \
  bash install-macos.sh custom >/dev/null
grep -qx new-anki "$APPS/Anki.app/Contents/sentinel"

echo "== Build the example deck into a temporary copy"
cp -R examples/joe-hudson "$WORK/"
python3 -I build.py --check "$WORK/joe-hudson"
python3 -I build.py "$WORK/joe-hudson"
