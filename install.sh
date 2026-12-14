#!/bin/sh
# Install the `vengefly` launcher onto your PATH.
#
# Writes one file, $BIN_DIR/vengefly (default ~/.local/bin). If that folder
# isn't on your PATH - it never is on a fresh Mac - one line is added to your
# shell's startup file so `vengefly` works in new terminals. Set
# VENGEFLY_NO_MODIFY_PATH=1 to skip that and do it yourself.
set -e

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
# Which Python the launcher runs: get.sh passes its private copy here when the
# system has none. Otherwise whatever `python3` is on PATH at the time.
PYTHON="${VENGEFLY_PYTHON:-python3}"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
TARGET="$BIN_DIR/vengefly"

if [ ! -d "$SRC_DIR/vengefly" ]; then
  echo "install.sh: run this from the Vengefly source folder." >&2
  exit 1
fi

# macOS ships a python3 stub that only offers to install the developer tools,
# so "command exists" isn't enough - it has to actually run.
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
  echo "vengefly needs Python 3.8 or newer." >&2
  if [ "$(uname -s)" = "Darwin" ]; then
    echo "  The easy way: curl -fsSL https://raw.githubusercontent.com/faarisaahmed/Vengefly/main/get.sh | sh" >&2
    echo "  sets up a private Python for Vengefly. Or install Python from" >&2
    echo "  https://www.python.org/downloads/ and run ./install.sh again." >&2
  else
    echo "  Install it with your package manager (e.g. sudo apt install python3)." >&2
  fi
  exit 1
fi

mkdir -p "$BIN_DIR"
cat > "$TARGET" <<EOF
#!/bin/sh
# vengefly - Hollow Knight mod manager
VENGEFLY_DIR="\${VENGEFLY_DIR:-$SRC_DIR}"
if [ ! -d "\$VENGEFLY_DIR/vengefly" ]; then
  echo "vengefly: source not found at \$VENGEFLY_DIR" >&2
  echo "          re-run install.sh from wherever Vengefly lives now." >&2
  exit 1
fi
PYTHONPATH="\$VENGEFLY_DIR\${PYTHONPATH:+:\$PYTHONPATH}" exec "$PYTHON" -m vengefly "\$@"
EOF
chmod +x "$TARGET"
echo "Installed $TARGET"

case ":$PATH:" in
  *":$BIN_DIR:"*)
    echo "Run: vengefly"
    exit 0
    ;;
esac

if [ -n "$VENGEFLY_NO_MODIFY_PATH" ]; then
  echo "Add $BIN_DIR to your PATH, then run: vengefly"
  exit 0
fi

# The startup file the user's login shell actually reads.
case "$(basename "${SHELL:-sh}")" in
  zsh)  PROFILE="$HOME/.zshrc" ;;
  bash) if [ "$(uname -s)" = "Darwin" ]; then PROFILE="$HOME/.bash_profile"; else PROFILE="$HOME/.bashrc"; fi ;;
  fish) PROFILE="" ;;
  *)    PROFILE="$HOME/.profile" ;;
esac

if [ -z "$PROFILE" ]; then
  echo "Add it to fish with:  fish_add_path $BIN_DIR"
  echo "Then run: vengefly"
  exit 0
fi

LINE="export PATH=\"$BIN_DIR:\$PATH\"  # added by Vengefly"
if [ -f "$PROFILE" ] && grep -q "added by Vengefly" "$PROFILE"; then
  :
else
  printf '\n%s\n' "$LINE" >> "$PROFILE"
  echo "Added $BIN_DIR to your PATH in $PROFILE"
fi
echo ""
echo "Open a new terminal window, then run: vengefly"
echo "(or right now:  $TARGET)"
