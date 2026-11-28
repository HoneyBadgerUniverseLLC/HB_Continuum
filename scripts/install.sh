#!/bin/sh
# HB Continuum installer. Idempotent, POSIX shell, no sudo, no system Python.
#
#   scripts/install.sh --from-release [VERSION]   verify a published CLI archive
#   scripts/install.sh --from-source              build from a checkout
#   scripts/install.sh --uninstall                remove what this script installed
#
# Everything lands under ${HB_PREFIX:-$HOME/.local} (bin/) and
# ${HB_DATA:-$HOME/.local/share/hb-continuum} (the app-private Python
# environment). No archive, preference file or user data is touched.
set -eu

REPO="James-HoneyBadger/HB_Continuum"
PREFIX="${HB_PREFIX:-$HOME/.local}"
BIN_DIR="$PREFIX/bin"
DATA_DIR="${HB_DATA:-$HOME/.local/share/hb-continuum}"
VENV="$DATA_DIR/venv"
MODE=""
VERSION=""

usage() {
    sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --from-release) MODE=release; shift ;;
        --from-source) MODE=source; shift ;;
        --uninstall) MODE=uninstall; shift ;;
        -h|--help) usage 0 ;;
        v*) VERSION="$1"; shift ;;
        *) echo "unknown argument: $1" >&2; usage 1 ;;
    esac
done

[ -n "$MODE" ] || usage 1

require() {
    command -v "$1" >/dev/null 2>&1 || {
        echo "hb-continuum: $1 is required for this mode" >&2
        exit 1
    }
}

platform_archive() {
    os="$(uname -s)"
    arch="$(uname -m)"
    case "$os:$arch" in
        Darwin:arm64) echo "hb-continuum-cli-macos-arm64" ;;
        Linux:x86_64) echo "hb-continuum-cli-linux-x86_64" ;;
        Linux:aarch64|Linux:arm64) echo "hb-continuum-cli-linux-arm64" ;;
        *) echo "" ;;
    esac
}

uninstall() {
    removed=0
    for candidate in "$BIN_DIR/hb-continuum" "$BIN_DIR/hb-engine"; do
        if [ -e "$candidate" ]; then rm -f "$candidate"; removed=1; fi
    done
    if [ -d "$VENV" ]; then rm -rf "$VENV"; removed=1; fi
    if [ "$removed" = 0 ]; then
        echo "hb-continuum: nothing to remove in $PREFIX"
    else
        echo "hb-continuum: removed the CLI and its private environment."
        echo "Your archives and preferences were not touched."
    fi
}

install_from_source() {
    [ -f dispatch.py ] && [ -d hb_engine ] || {
        echo "hb-continuum: run --from-source from the repository root" >&2
        exit 1
    }
    require "${PYTHON:-python3}"
    mkdir -p "$BIN_DIR" "$DATA_DIR"
    if [ ! -x "$VENV/bin/python" ]; then
        "${PYTHON:-python3}" -m venv "$VENV"
    fi
    "$VENV/bin/python" -m pip install --upgrade pip >/dev/null
    root="$(pwd)"
    cat > "$BIN_DIR/hb-continuum" <<LAUNCHER
#!/bin/sh
exec "$VENV/bin/python" "$root/dispatch.py" "\$@"
LAUNCHER
    chmod 0755 "$BIN_DIR/hb-continuum"
    echo "hb-continuum: installed $BIN_DIR/hb-continuum (source checkout: $root)"
    echo "Optional capabilities: $VENV/bin/python -m pip install -r requirements-bundled.txt"
}

install_from_release() {
    require curl
    require sha256sum || require shasum
    name="$(platform_archive)"
    [ -n "$name" ] || {
        echo "hb-continuum: no prebuilt CLI archive for this platform." >&2
        echo "Use --from-source, or download a desktop bundle from the releases page." >&2
        exit 1
    }
    tag="${VERSION:-$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" \
        | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -1)}"
    [ -n "$tag" ] || { echo "hb-continuum: could not determine the latest release" >&2; exit 1; }
    base="https://github.com/$REPO/releases/download/$tag"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    echo "hb-continuum: fetching $tag for $name"
    curl -fsSL "$base/SHA256SUMS.txt" -o "$tmp/SHA256SUMS.txt"
    curl -fsSL "$base/$name-$tag.tar.gz" -o "$tmp/archive.tar.gz"
    expected="$(grep " $name-$tag.tar.gz\$" "$tmp/SHA256SUMS.txt" | awk '{print $1}')"
    [ -n "$expected" ] || { echo "hb-continuum: no checksum for $name" >&2; exit 1; }
    if command -v sha256sum >/dev/null 2>&1; then
        actual="$(sha256sum "$tmp/archive.tar.gz" | awk '{print $1}')"
    else
        actual="$(shasum -a 256 "$tmp/archive.tar.gz" | awk '{print $1}')"
    fi
    [ "$expected" = "$actual" ] || {
        echo "hb-continuum: checksum mismatch for $name-$tag.tar.gz" >&2
        exit 1
    }
    tar -xzf "$tmp/archive.tar.gz" -C "$tmp"
    binary="$(find "$tmp" -type f -name 'hb-engine*' | head -1)"
    [ -n "$binary" ] || { echo "hb-continuum: the archive contained no engine binary" >&2; exit 1; }
    mkdir -p "$BIN_DIR"
    cp "$binary" "$BIN_DIR/hb-engine"
    chmod 0755 "$BIN_DIR/hb-engine"
    cat > "$BIN_DIR/hb-continuum" <<LAUNCHER
#!/bin/sh
exec "$BIN_DIR/hb-engine" "\$@"
LAUNCHER
    chmod 0755 "$BIN_DIR/hb-continuum"
    echo "hb-continuum: installed $tag into $BIN_DIR"
    echo "Add $BIN_DIR to PATH if it is not already there."
}

case "$MODE" in
    uninstall) uninstall ;;
    source) install_from_source ;;
    release) install_from_release ;;
esac
