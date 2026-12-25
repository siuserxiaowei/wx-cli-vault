#!/usr/bin/env bash
set -euo pipefail

# One-click macOS installer for the unified WeChat local data stack (`wxv` 0.2.0 + `wx-cli` + Skill):
# 1. Clones & builds latest `pandorafuture/wx-cli` (Rust) -> ~/.local/bin/wx-cli
# 2. Clones & installs unified `siuserxiaowei/wx-cli-vault-v2` (`wxv` 0.2.0) in isolated .venv -> ~/.local/bin/wxv
# 3. Installs/links this Skill into ~/.agents/skills/wx-cli (and ~/.claude/skills, ~/.gemini/skills if present)
# 4. Runs unit tests for both `wx-cli-vault-v2` and legacy compatibility helpers, then prints first-time key setup guide
#
# Usage:
#   bash install.sh              # Full install (wx-cli + wxv 0.2.0 + Skill)
#   bash install.sh --skip-build # Skip Rust build of wx-cli (if ~/.local/bin/wx-cli is already up to date)
#   bash install.sh --skip-wxv   # Skip installing/updating wx-cli-vault-v2 (`wxv`)
#   bash install.sh --dry-run    # Print what would be done without modifying anything

SKIP_BUILD=0
SKIP_WXV=0
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --skip-build) SKIP_BUILD=1 ;;
    --skip-wxv) SKIP_WXV=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      sed -n '3,14p' "$0" | sed 's/^# \{0,1\}//'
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
WXV_SRC="${WXV_SRC:-$HOME/Projects/wx-cli-vault-v2}"
WXV_BIN="$HOME/.local/bin/wxv"
WXV_REPO_URL="${WXV_REPO_URL:-https://github.com/siuserxiaowei/wx-cli-vault-v2.git}"

echo "=== wx-cli-vault Unified Installer (wx-cli + wxv 0.2.0 + Skill) ==="
echo "Skill Repo: $REPO_DIR"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ERROR: wx-cli / wxv currently supports macOS only." >&2
  exit 1
fi

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "WARN: Upstream wx-cli primarily targets Apple Silicon (arm64). Current arch: $(uname -m)" >&2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found. Please install Xcode Command Line Tools: xcode-select --install" >&2
  exit 1
fi

PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
echo "Python: $(python3 --version)"
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "ERROR: wxv 0.2.0 requires Python >= 3.11 (found $PY_VER). Install via: brew install python@3.14" >&2
  exit 1
fi

run mkdir -p "$HOME/.local/bin"

# 1. Build latest pandorafuture/wx-cli from main (supports WeChat 4.1.7+ / 4.2.x)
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

  run cp "$WX_CLI_SRC/target/release/wx-cli" "$WX_CLI_BIN.new"
  run chmod +x "$WX_CLI_BIN.new"
  run mv "$WX_CLI_BIN.new" "$WX_CLI_BIN"
  echo "OK: Installed $WX_CLI_BIN"
else
  echo "Skipping wx-cli Rust build (--skip-build)."
fi

# 2. Clone & install unified wx-cli-vault-v2 (`wxv` 0.2.0) into isolated .venv -> ~/.local/bin/wxv
if [[ "$SKIP_WXV" -eq 0 ]]; then
  run mkdir -p "$(dirname "$WXV_SRC")"
  if [[ -d "$WXV_SRC/.git" ]]; then
    echo "Updating wx-cli-vault-v2 source: $WXV_SRC"
    if [[ -n "$(git -C "$WXV_SRC" status --porcelain)" ]]; then
      echo "WARN: $WXV_SRC has local uncommitted changes; skipping git pull and reinstalling current tree."
    else
      run git -C "$WXV_SRC" fetch origin main
      run git -C "$WXV_SRC" pull --ff-only origin main
    fi
  else
    echo "Cloning wx-cli-vault-v2 into $WXV_SRC..."
    run git clone "$WXV_REPO_URL" "$WXV_SRC"
  fi

  if [[ ! -d "$WXV_SRC/.venv" ]]; then
    echo "Creating isolated Python venv at $WXV_SRC/.venv..."
    run python3 -m venv "$WXV_SRC/.venv"
  fi

  # Python 3.14+ includes stdlib compression.zstd; install optional [zstd] extra on 3.11-3.13
  if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)'; then
    echo "Installing wxv 0.2.0 (Python 3.14+ native zstd, zero external deps)..."
    run "$WXV_SRC/.venv/bin/python" -m pip install -q --no-build-isolation --no-deps -e "$WXV_SRC" 2>/dev/null || \
      run "$WXV_SRC/.venv/bin/python" -m pip install -q -e "$WXV_SRC"
  else
    echo "Installing wxv 0.2.0 with optional [zstd] extra for Python $PY_VER..."
    run "$WXV_SRC/.venv/bin/python" -m pip install -q -e "$WXV_SRC[zstd]" || \
      run "$WXV_SRC/.venv/bin/python" -m pip install -q -e "$WXV_SRC"
  fi

  run ln -sfn "$WXV_SRC/.venv/bin/wxv" "$WXV_BIN"
  echo "OK: Linked $WXV_BIN -> $WXV_SRC/.venv/bin/wxv"
else
  echo "Skipping wx-cli-vault-v2 (wxv) install (--skip-wxv)."
fi

# Check PATH
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo "WARN: ~/.local/bin is not in your PATH. Add this to ~/.zshrc:"
  echo '  export PATH="$HOME/.local/bin:$PATH"'
fi

# 3. Install Skill into ~/.agents/skills/wx-cli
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

# Convenience symlinks for Claude Code / Gemini CLI
for dir in "$HOME/.claude/skills" "$HOME/.gemini/skills"; do
  if [[ -d "$dir" && ! -e "$dir/wx-cli" ]]; then
    run ln -sfn "$SKILL_TARGET" "$dir/wx-cli"
    echo "OK: Linked $dir/wx-cli -> $SKILL_TARGET"
  fi
done

# 4. Run unit tests
if [[ "$SKIP_WXV" -eq 0 && -d "$WXV_SRC/tests" ]]; then
  echo "Running wx-cli-vault-v2 (wxv) unit tests..."
  run "$WXV_SRC/.venv/bin/python" -m unittest discover -s "$WXV_SRC/tests" -v
fi

if [[ -d "$REPO_DIR/tests" ]]; then
  echo "Running skill compatibility unit tests..."
  run python3 -m unittest discover -s "$REPO_DIR/tests" -v
fi

echo ""
echo "=== Install Complete ==="
if [[ "$DRY_RUN" -eq 0 ]]; then
  [[ -x "$WX_CLI_BIN" ]] && echo "wx-cli version: $("$WX_CLI_BIN" --version)"
  [[ -x "$WXV_BIN" ]] && echo "wxv version:    $("$WXV_BIN" --version)"
fi
echo ""
echo "Next steps (first-time key setup — only needed once per Mac/account):"
echo "  1. Check environment & cache status (safe, never prints secrets):"
echo "       wxv doctor --json"
echo "       wx-cli status"
echo "  2. If your account has NO key yet:"
echo "       - Option A (recommended): disable SIP in Recovery Mode (csrutil disable),"
echo "         run: wx-cli doctor --fix && wx-cli key extract --timeout 120"
echo "         (After key is saved, you may re-enable SIP via Recovery Mode: csrutil enable)"
echo "       - Option B (no SIP change): if you already have your 32-byte hex key,"
echo "         run: wx-cli key set <account_id> <hex_key>"
echo "  3. Lock key file permissions & verify:"
echo "       chmod 600 \"\$HOME/Library/Application Support/wx-cli/config/keys.toml\" 2>/dev/null || true"
echo "       wxv unread --json"
echo "       wxv followup --since 14d --json"
echo ""
echo "Full guide: $REPO_DIR/docs/FRIEND_SETUP.md"
