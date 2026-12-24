#!/usr/bin/env bash
set -euo pipefail

# One-click macOS installer for wx-cli-vault:
# 1. Installs Python optional dep (`zstandard`) for compressed WeChat 4.x messages
# 2. Clones & builds latest pandorafuture/wx-cli (Rust) to ~/.local/bin/wx-cli
# 3. Links/copies this skill into ~/.agents/skills/wx-cli (and Claude/Gemini skill dirs if present)
# 4. Runs unit tests and prints key setup instructions
#
# Usage:
#   bash install.sh              # Full install (build wx-cli from latest main)
#   bash install.sh --skip-build # Skip Rust build (if wx-cli is already installed)
#   bash install.sh --dry-run    # Print what would be done without modifying anything

SKIP_BUILD=0
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --skip-build) SKIP_BUILD=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      sed -n '3,13p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_TARGET="$HOME/.agents/skills/wx-cli"
WX_CLI_SRC="${WX_CLI_SRC:-$HOME/repos/wx-cli-upstream}"
WX_CLI_BIN="$HOME/.local/bin/wx-cli"

echo "=== wx-cli-vault Installer ==="
echo "Repo: $REPO_DIR"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ERROR: wx-cli currently supports macOS only." >&2
  exit 1
fi

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "WARN: Upstream wx-cli primarily targets Apple Silicon (arm64). Current arch: $(uname -m)" >&2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found. Please install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

echo "Python: $(python3 --version)"

# 1. Optional Python dependency: zstandard
if python3 -c "import zstandard" >/dev/null 2>&1; then
  echo "OK: zstandard already installed"
else
  echo "Installing Python dependency: zstandard (for compressed WeChat messages)..."
  run python3 -m pip install --user -q -r "$REPO_DIR/requirements.txt" || {
    echo "WARN: pip install zstandard failed (likely PEP 668 externally-managed env)."
    echo "      You can install via: pip3 install --break-system-packages zstandard  (or brew install python-zstandard)"
  }
fi

# 2. Build latest pandorafuture/wx-cli from main (supports WeChat 4.1.7+ / 4.2.x)
if [[ "$SKIP_BUILD" -eq 0 ]]; then
  if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git not found. Run: xcode-select --install" >&2
    exit 1
  fi
  if ! command -v cargo >/dev/null 2>&1; then
    echo "ERROR: Rust (cargo) not found." >&2
    echo "Install Rust first:" >&2
    echo "  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh" >&2
    echo "Or via Homebrew:" >&2
    echo "  brew install rust" >&2
    echo "Then re-run: bash install.sh" >&2
    exit 1
  fi

  run mkdir -p "$(dirname "$WX_CLI_SRC")"
  if [[ -d "$WX_CLI_SRC/.git" ]]; then
    echo "Updating wx-cli upstream source: $WX_CLI_SRC"
    run git -C "$WX_CLI_SRC" fetch origin main --depth 1
    run git -C "$WX_CLI_SRC" reset --hard origin/main
  else
    echo "Cloning pandorafuture/wx-cli into $WX_CLI_SRC..."
    run git clone --depth 1 https://github.com/pandorafuture/wx-cli.git "$WX_CLI_SRC"
  fi

  echo "Building wx-cli (release, ~1 min on Apple Silicon)..."
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] (cd $WX_CLI_SRC && cargo build --release)"
  else
    (cd "$WX_CLI_SRC" && cargo build --release)
  fi

  run mkdir -p "$HOME/.local/bin"
  run cp "$WX_CLI_SRC/target/release/wx-cli" "$WX_CLI_BIN.new"
  run chmod +x "$WX_CLI_BIN.new"
  run mv "$WX_CLI_BIN.new" "$WX_CLI_BIN"
  echo "OK: Installed $WX_CLI_BIN"
else
  echo "Skipping wx-cli build (--skip-build)."
fi

# Check PATH
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo "WARN: ~/.local/bin is not in your PATH. Add this to ~/.zshrc:"
  echo '  export PATH="$HOME/.local/bin:$PATH"'
fi

# 3. Install skill into ~/.agents/skills/wx-cli
run mkdir -p "$HOME/.agents/skills"
if [[ "$REPO_DIR" != "$SKILL_TARGET" ]]; then
  if [[ -e "$SKILL_TARGET" && ! -L "$SKILL_TARGET" ]]; then
    BACKUP="$SKILL_TARGET.bak.$(date +%Y%m%d_%H%M%S)"
    echo "Backing up existing $SKILL_TARGET -> $BACKUP"
    run mv "$SKILL_TARGET" "$BACKUP"
  fi
  run ln -sfn "$REPO_DIR" "$SKILL_TARGET"
  echo "OK: Linked $SKILL_TARGET -> $REPO_DIR"
else
  echo "OK: Already running inside $SKILL_TARGET"
fi

# Optional convenience symlinks for Claude Code / Gemini CLI
for dir in "$HOME/.claude/skills" "$HOME/.gemini/skills"; do
  if [[ -d "$dir" && ! -e "$dir/wx-cli" ]]; then
    run ln -sfn "$SKILL_TARGET" "$dir/wx-cli"
    echo "OK: Linked $dir/wx-cli -> $SKILL_TARGET"
  fi
done

# 4. Run unit tests
echo "Running unit tests..."
run python3 -m unittest discover -s "$REPO_DIR/tests" -v

echo ""
echo "=== Install Complete ==="
if [[ "$DRY_RUN" -eq 0 && -x "$WX_CLI_BIN" ]]; then
  echo "wx-cli version: $("$WX_CLI_BIN" --version)"
fi
echo ""
echo "Next steps (first-time key setup — only needed once per Mac/account):"
echo "  1. Check SIP & key status (safe, never prints secrets):"
echo "       python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py doctor-keys"
echo "  2. If your account has NO key yet:"
echo "       - Option A (recommended): disable SIP in Recovery Mode (csrutil disable),"
echo "         run: wx-cli doctor --fix && wx-cli key extract --timeout 120"
echo "         (After key is saved, you may re-enable SIP via Recovery Mode: csrutil enable)"
echo "       - Option B (no SIP change): if you already have your 32-byte hex key,"
echo "         run: wx-cli key set <account_id> <hex_key>"
echo "  3. Lock key file permissions & verify:"
echo "       chmod 600 \"\$HOME/Library/Application Support/wx-cli/config/keys.toml\" 2>/dev/null || true"
echo "       wx-cli status"
echo "       python3 ~/.agents/skills/wx-cli/scripts/wx_vault.py unread --limit 5"
echo ""
echo "Full guide: $REPO_DIR/docs/FRIEND_SETUP.md"
