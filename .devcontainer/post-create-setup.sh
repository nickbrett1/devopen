#!/bin/bash
# This file is executed once per session to set up the devcontainer.
# devopen is a pure-stdlib Python CLI: the only install step that matters is a
# .venv with pytest + ruff. Everything else is the house convention (stable SSH
# host keys, zsh/tmux dotfiles, GitHub over SSH, tailscale, goose config) that
# makes the container reachable and usable from mosh/Blink and from VS Code.

CURRENT_USER=$(whoami)
USER_HOME_DIR="$HOME"
# postCreate runs with the workspace as CWD, but derive it explicitly:
# a clone checked out under a different directory name (devopen-verify,
# a worktree, a PR checkout) then still sets up the right .venv instead of
# writing one into $HOME.
WORKSPACE="$(pwd)"
if [ ! -f "$WORKSPACE/pyproject.toml" ]; then
    WORKSPACE="/workspaces/devopen"
fi

echo "INFO: Restoring or backing up SSH host keys..."
sudo mkdir -p /var/lib/tailscale/ssh
if [ -n "$(ls -A /var/lib/tailscale/ssh/ssh_host_* 2>/dev/null)" ]; then
    echo "INFO: Restoring SSH host keys from /var/lib/tailscale/ssh..."
    sudo cp -f /var/lib/tailscale/ssh/ssh_host_* /etc/ssh/
    sudo chmod 600 /etc/ssh/ssh_host_*_key
    sudo chmod 644 /etc/ssh/ssh_host_*_key.pub 2>/dev/null || true
else
    echo "INFO: Backing up SSH host keys to /var/lib/tailscale/ssh..."
    sudo ssh-keygen -A || true
    sudo cp -f /etc/ssh/ssh_host_* /var/lib/tailscale/ssh/
fi

echo "INFO: Ensuring SSH service is running..."
sudo service ssh restart

echo "INFO: Ensuring gemini directory permissions..."
mkdir -p "$USER_HOME_DIR/.gemini"
sudo chown -R "$CURRENT_USER:$CURRENT_USER" "$USER_HOME_DIR/.gemini"

echo "INFO: Creating Oh My Zsh custom directories..."
mkdir -p "$USER_HOME_DIR/.oh-my-zsh/custom/themes" "$USER_HOME_DIR/.oh-my-zsh/custom/plugins"

for DOTFILE in .zshrc .p10k.zsh .tmux.conf; do
    if [ -f "$WORKSPACE/.devcontainer/$DOTFILE" ]; then
        echo "INFO: Copying $DOTFILE to $USER_HOME_DIR/$DOTFILE"
        cp "$WORKSPACE/.devcontainer/$DOTFILE" "$USER_HOME_DIR/$DOTFILE"
        sudo chown "$CURRENT_USER:$CURRENT_USER" "$USER_HOME_DIR/$DOTFILE"
    else
        echo "INFO: $WORKSPACE/.devcontainer/$DOTFILE not found, skipping copy."
    fi
done

echo "INFO: Ensuring doppler directory permissions..."
mkdir -p "$USER_HOME_DIR/.doppler"
sudo chown -R "$CURRENT_USER:$CURRENT_USER" "$USER_HOME_DIR/.doppler"
if ! command -v doppler &> /dev/null; then
    echo "INFO: Installing Doppler CLI (fallback)..."
    (curl -Ls --tlsv1.2 --proto "=https" --retry 3 https://cli.doppler.com/install.sh || wget -t 3 -qO- https://cli.doppler.com/install.sh) | sudo sh
fi

# --- Python: a .venv with the test/lint toolchain ---------------------------
# pyproject.toml declares no dependencies and no [dev] extra, so `pip install
# -e .` alone would leave `pytest` missing. Install both explicitly; the
# project's own tests are the thing to run inside this container.
# postCreate runs with the workspace as CWD, but cd explicitly so this also
# works when invoked from elsewhere (e.g. a manual re-run after a restart).
cd "$WORKSPACE" 2>/dev/null || true

if [ ! -d ".venv" ]; then
    echo "INFO: Creating Python virtual environment (.venv)..."
    python3 -m venv .venv
fi

echo "INFO: Installing devopen (editable) plus pytest and ruff..."
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -e .
.venv/bin/pip install --quiet pytest ruff
.venv/bin/python -m pytest --version

# genproj-python-venv-path: expose .venv/bin on PATH for shells that do NOT
# inherit devcontainer.json remoteEnv (VS Code terminals get PATH from
# remoteEnv; ssh / 'bash -lc' / tmux panes started outside VS Code do not).
# The marker comment keeps this idempotent across post-create re-runs.
VENV_RC_MARKER='# devopen-python-venv-path'
if ! grep -qF "$VENV_RC_MARKER" "$HOME/.bashrc" 2>/dev/null; then
    cat >> "$HOME/.bashrc" <<'EOF'
# devopen-python-venv-path: prefer project .venv
if [ -d "/workspaces/devopen/.venv/bin" ]; then
    export PATH="/workspaces/devopen/.venv/bin:$PATH"
fi
EOF
    echo "INFO: Added .venv PATH hook to ~/.bashrc"
fi
if ! grep -qF "$VENV_RC_MARKER" "$HOME/.zshrc" 2>/dev/null; then
    cat >> "$HOME/.zshrc" <<'EOF'
# devopen-python-venv-path: prefer project .venv
if [ -d "/workspaces/devopen/.venv/bin" ]; then
    export PATH="/workspaces/devopen/.venv/bin:$PATH"
fi
EOF
    echo "INFO: Added .venv PATH hook to ~/.zshrc"
fi

echo "INFO: Configuring git safe directory..."
git config --global --add safe.directory "$WORKSPACE"

echo "INFO: Configuring GitHub auth over SSH (no PAT)..."
# SSH-first: GitHub remotes authenticate via a key supplied by the host
# bind-mount (~/.ssh) or the forwarded SSH agent. No PAT is written to
# ~/.gitconfig or remote URLs. Idempotent: re-runs must not duplicate or
# clobber the existing rewrite.

# --- 1. Make a usable key for the container user ---------------------------
# The host ~/.ssh is bind-mounted at $HOME/.ssh. Those files keep the host uid
# (macOS 501), which OpenSSH (running as the container uid, typically 1000)
# refuses to use. We never chown the mount (that mutates the host file).
# Preferred: forward the SSH agent (zero keys on disk). Fallback: copy the
# mounted key into a container-owned dir with mode 600.
KEY_COPIED=""
if [ -n "${SSH_AUTH_SOCK:-}" ] && command -v ssh-add &> /dev/null && ssh-add -l >/dev/null 2>&1; then
    echo "INFO: GitHub auth via forwarded SSH agent (${SSH_AUTH_SOCK})."
else
    mkdir -p "$HOME/.devopen-ssh" && chmod 700 "$HOME/.devopen-ssh"
    for KEY in "$HOME/.ssh/id_ed25519" "$HOME/.ssh/id_rsa"; do
        if [ -r "$KEY" ]; then
            DEST="$HOME/.devopen-ssh/$(basename "$KEY")"
            cp "$KEY" "$DEST"
            chmod 600 "$DEST"
            KEY_COPIED="$DEST"
            echo "INFO: Copied host-mounted key $KEY into $DEST."
            break
        fi
    done
fi

# --- 2. Point git's ssh at the copied key (if any) -------------------------
# Persisted in ~/.gitconfig (no secret involved), so it survives re-runs.
if [ -n "$KEY_COPIED" ]; then
    git config --global core.sshCommand "ssh -i $KEY_COPIED -o IdentitiesOnly=yes"
fi

# --- 3. Idempotent SSH insteadOf rewrite for github.com ---------------------
if git config --global --get-regexp '^url\.git@github\.com:.*\.insteadof' >/dev/null 2>&1; then
    echo "INFO: GitHub SSH rewrite already configured; leaving in place."
elif ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=8 -T git@github.com 2>&1 | grep -qi "successfully authenticated"; then
    git config --global url."git@github.com:".insteadOf "https://github.com/"
    echo "INFO: GitHub remotes now use SSH (git@github.com:)."
else
    echo "WARN: No working SSH key/agent found for github.com."
    echo "      Add an SSH public key at https://github.com/settings/keys,"
    echo "      load it on the host (ssh-add --apple-use-keychain), and"
    echo "      rebuild/re-run this setup. HTTPS push/pull will use the"
    echo "      default credential helper until then."
fi

echo "INFO: Setting up goose configuration and MCP servers..."

CONFIG="$HOME/.config/goose/config.yaml"
mkdir -p "$HOME/.config/goose"

# The managed fragments, written once into a scratch file. The merge below
# picks the subset the config is missing. A fragment starts at '  <key>:' —
# exactly two spaces, the child indent under a top-level `extensions:`.
MANAGED_BODY="$(mktemp)"
cat > "$MANAGED_BODY" <<'GOOSECFGBODYEOF'
  mcphub-dev:
    type: streamable_http
    name: mcphub-dev
    enabled: true
    uri: http://ryzen:8781/mcp/dev
    timeout: 300
GOOSECFGBODYEOF

if [ ! -f "$CONFIG" ]; then
    echo "INFO: No goose config found - writing project goose config (extensions only; provider resolves from Doppler env at runtime)."
    cat > "$CONFIG" <<'GOOSECFGEOF'
extensions:
  mcphub-dev:
    type: streamable_http
    name: mcphub-dev
    enabled: true
    uri: http://ryzen:8781/mcp/dev
    timeout: 300
GOOSECFGEOF
    echo "INFO: Wrote project goose config (MCPHub dev group + local/remote exceptions)."
else
    MISSING=""
    for KEY in mcphub-dev; do
        grep -q "^[[:space:]]*$KEY:" "$CONFIG" || MISSING="$MISSING $KEY"
    done

    MISSING_BODY="$(mktemp)"
    awk -v missing=" $MISSING " '
        /^  [A-Za-z0-9_-]+:[[:space:]]*$/ {
            k = $0
            sub(/^ +/, "", k)
            sub(/:.*/, "", k)
            keep = (index(missing, " " k " ") > 0)
        }
        keep { print }
    ' "$MANAGED_BODY" > "$MISSING_BODY"

    if [ -z "$MISSING" ] || [ ! -s "$MISSING_BODY" ]; then
        echo "INFO: Project goose extensions already present in $CONFIG - leaving it untouched."
    elif grep -q '^extensions:' "$CONFIG" && ! grep -q '^extensions:[[:space:]]*$' "$CONFIG"; then
        echo "WARN: $CONFIG declares 'extensions:' inline; will not merge into that form."
        echo "WARN: add the entry below by hand:"
        sed 's/^/WARN:   /' "$MISSING_BODY"
    elif ! grep -q '^extensions:[[:space:]]*$' "$CONFIG"; then
        echo "INFO: $CONFIG exists without an extensions section (goose's own default) - adding the project extensions."
        # Nothing to merge with, so a fresh section is safe and idempotent:
        # the next run finds every managed key already present and stops here.
        printf '\n' >> "$CONFIG"
        {
            printf 'extensions:\n'
            cat "$MISSING_BODY"
        } >> "$CONFIG"
        echo "INFO: Added project goose extensions to $CONFIG."
    else
        # Merge under the existing top-level extensions: key. The indentation
        # of its first child tells us whether a 2-space block can be spliced in.
        # No child (empty/EOF) or 0 spaces (null section) are fine — our block
        # becomes the section's content; 4+ spaces would need re-indenting, so
        # that (and only that) is left to the user.
        CHILD_INDENT="$(awk '
            /^extensions:[[:space:]]*$/ { found = 1; next }
            found && (/^[[:space:]]*$/ || /^[[:space:]]*#/) { next }
            found { match($0, /^ */); print RLENGTH; exit }
        ' "$CONFIG")"
        if [ -n "$CHILD_INDENT" ] && [ "$CHILD_INDENT" != "2" ]; then
            echo "WARN: $CONFIG has an extensions: section indented by $CHILD_INDENT spaces (not 2)."
            echo "WARN: add the entry below by hand so the YAML stays valid:"
            sed 's/^/WARN:   /' "$MISSING_BODY"
        else
            MERGED="$(mktemp)"
            awk -v body="$MISSING_BODY" '
                /^extensions:[[:space:]]*$/ && !done {
                    print
                    while ((getline line < body) > 0) print line
                    close(body)
                    done = 1
                    next
                }
                { print }
            ' "$CONFIG" > "$MERGED"
            cat "$MERGED" > "$CONFIG"
            rm -f "$MERGED"
            echo "INFO: Merged project goose extensions into the existing extensions: section of $CONFIG (added:$MISSING)."
        fi
    fi
    rm -f "$MISSING_BODY"
fi
rm -f "$MANAGED_BODY"

echo "INFO: Ensuring goose recipes are available (spec-first development process)..."
RECIPES_DIR="$HOME/.config/goose/recipes"
if [ -d "$RECIPES_DIR/.git" ]; then
    (cd "$RECIPES_DIR" && git pull --ff-only --quiet)         || echo "WARN: Could not update goose-recipes (offline or conflict); keeping existing copy."
else
    mkdir -p "$HOME/.config/goose"
    git clone --quiet https://github.com/nickbrett1/goose-recipes.git "$RECIPES_DIR"         || echo "WARN: Could not clone goose-recipes; recipes will be unavailable."
fi

echo "INFO: goose configuration complete."

echo "INFO: Checking Tailscale status..."
if ! command -v tailscale &> /dev/null; then
    echo "INFO: Installing Tailscale..."
    curl -fsSL https://tailscale.com/install.sh | sh
fi

if ! pgrep -x tailscaled > /dev/null; then
    echo "INFO: Starting Tailscale daemon..."
    sudo start-stop-daemon --start --background --oknodo --pidfile /var/run/tailscaled.pid --make-pidfile --exec /usr/sbin/tailscaled -- --state=/var/lib/tailscale/tailscaled.state
fi

echo ""
echo "INFO: Custom container setup script finished."
echo "      Run the test suite with:  cd $WORKSPACE && pytest -q"
exit 0
