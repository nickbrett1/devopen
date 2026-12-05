"""Core devopen logic: clone -> devcontainer up -> open VS Code window."""

import json
import os
import re
import shutil
import subprocess
import sys
import time


class DevopenError(RuntimeError):
    """A user-facing failure in the open flow."""


def log_stdout(line):
    print(line, flush=True)


def _run(cmd, on_log=log_stdout):
    on_log("$ " + " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    for line in (result.stdout or "").splitlines():
        on_log(line)
    if result.stderr:
        for line in (result.stderr or "").splitlines():
            on_log(line)
    if result.returncode != 0:
        raise DevopenError(f"command failed ({result.returncode}): {' '.join(cmd)}")
    return result


# --------------------------------------------------------------------------
# Prerequisites
# --------------------------------------------------------------------------

def docker_ready():
    if shutil.which("docker") is None:
        return False
    try:
        r = subprocess.run(["docker", "info"], capture_output=True, text=True)
        return r.returncode == 0
    except OSError:
        return False


# macOS engine bundles, in preference order. Detection is by app bundle or a
# vendor-specific CLI — never by the `docker` shim, which every engine installs
# at the same path (/usr/local/bin/docker), so it cannot tell them apart.
_ORBSTACK = ("OrbStack", "OrbStack.app", "orbctl")
_DOCKER_DESKTOP = ("Docker Desktop", "Docker.app", None)


def _app_path(bundle):
    """Locate an .app bundle in the usual macOS locations, or return None."""
    for root in ("/Applications", os.path.expanduser("~/Applications")):
        path = os.path.join(root, bundle)
        if os.path.exists(path):
            return path
    return None


def _macos_engine():
    """Work out which container engine is installed on this Mac.

    Returns (label, app_path_or_None, cli_or_None), or None if neither OrbStack
    nor Docker Desktop is present. Hard-coding an engine is what made devopen
    run `open -a Docker` on a machine that only has OrbStack, so probe instead.
    """
    for label, bundle, cli in (_ORBSTACK, _DOCKER_DESKTOP):
        app = _app_path(bundle)
        found_cli = shutil.which(cli) if cli else None
        if app or found_cli:
            return label, app, found_cli
    return None


def _start_engine(label, app, cli, on_log):
    """Best-effort launch of a stopped macOS container engine."""
    if app:
        on_log(f"$ open {app}")
        # `open <bundle>` is the reliable form; `open -a <name>` needs the
        # bundle registered with LaunchServices at that exact name.
        r = subprocess.run(["open", app], capture_output=True, text=True)
        if r.returncode != 0:
            on_log((r.stderr or "").strip() or f"open exited {r.returncode}")
    elif shutil.which("open"):
        on_log(f"$ open -a {label}")
        subprocess.run(["open", "-a", label], capture_output=True, text=True)
    if cli:
        # `open` only raises the GUI. OrbStack leaves the engine stopped after a
        # VM kernel panic and does not restart it by itself, so drive the CLI
        # too — it is idempotent when the engine is already up.
        on_log(f"$ {cli} start")
        r = subprocess.run([cli, "start"], capture_output=True, text=True)
        for line in (r.stdout or "").splitlines():
            on_log(line)
        if r.returncode != 0:
            on_log((r.stderr or "").strip() or f"{cli} start exited {r.returncode}")


def ensure_docker(on_log=log_stdout, timeout=180):
    """Make sure Docker is running, auto-launching the container engine."""
    if docker_ready():
        return
    if sys.platform == "darwin":
        engine = _macos_engine()
        if engine is None:
            raise DevopenError(
                "Docker is not running and no container engine (OrbStack or Docker "
                "Desktop) was found in /Applications or ~/Applications."
            )
        label = engine[0]
        on_log(f"Docker not running — starting {label}…")
        _start_engine(*engine, on_log)
    elif shutil.which("systemctl"):
        on_log("Docker not running — starting the docker service…")
        r = subprocess.run(["systemctl", "start", "docker"], capture_output=True, text=True)
        if r.returncode != 0:
            on_log((r.stderr or "").strip() or "systemctl start docker failed")
    else:
        raise DevopenError("Docker is not running (and cannot be auto-launched on this OS).")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if docker_ready():
            on_log("Docker is ready.")
            return
        time.sleep(3)
    raise DevopenError(
        f"Docker did not become ready within {timeout}s. Is the container engine "
        "installed and healthy? (Try `orbctl status` or `docker info`.)"
    )


def ensure_devcontainer_cli(on_log=log_stdout):
    """Ensure the devcontainer CLI is available, installing it via npm if needed."""
    found = shutil.which("devcontainer")
    if found:
        on_log(f"devcontainer CLI found: {found}")
        return found
    if shutil.which("npm") is None:
        raise DevopenError("devcontainer CLI is missing and npm is not available to install it.")
    on_log("devcontainer CLI not found — installing @devcontainers/cli via npm…")
    result = subprocess.run(
        ["npm", "install", "-g", "@devcontainers/cli"],
        capture_output=True, text=True,
    )
    for line in (result.stdout or "").splitlines():
        on_log(line)
    if result.stderr:
        for line in (result.stderr or "").splitlines():
            on_log(line)
    if result.returncode != 0:
        raise DevopenError("npm install @devcontainers/cli failed.")
    on_log("devcontainer CLI installed.")
    return shutil.which("devcontainer")


# --------------------------------------------------------------------------
# Repo handling
# --------------------------------------------------------------------------

def normalize_repo(repo):
    """Expand 'owner/repo' → 'https://github.com/owner/repo.git'; pass URLs through."""
    repo = (repo or "").strip()
    if not repo:
        return repo
    if repo.startswith(("http://", "https://", "git@", "ssh://", "git://")):
        return repo
    if "/" in repo and not repo.startswith("/"):
        return f"https://github.com/{repo}" if repo.endswith(".git") else f"https://github.com/{repo}.git"
    return repo


def repo_dir_name(repo_url):
    """Derive a directory name from a repo URL."""
    name = repo_url.rstrip("/").split("/")[-1] or "workspace"
    return name[:-4] if name.endswith(".git") else name


def _prompt_rebase(local_count=""):
    """Ask whether to rebase local commits onto origin (interactive only).

    Default is N — devopen must never rewrite history without consent.
    Non-interactive runs (plain ssh, scripts, HTTP server) skip the prompt
    and continue with the local state.
    """
    try:
        if not sys.stdin.isatty():
            return False
        suffix = ""
        if local_count:
            noun = "commit" if local_count == "1" else "commits"
            suffix = f" ({local_count} local {noun} not on origin)"
        answer = input(f"[devopen] local branch diverged{suffix} — rebase onto origin? [y/N] ").strip().lower()
        return answer in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _untracked_overwrites(dest, upstream="@{upstream}"):
    """Untracked files in the working tree that would be clobbered by
    bringing in `upstream` (tracked there but not locally) — e.g. a
    locally generated package-lock.json that origin now tracks."""
    try:
        changed = subprocess.run(
            ["git", "-C", dest, "diff", "--name-only", "HEAD", upstream],
            capture_output=True, text=True, timeout=15,
        )
        if changed.returncode != 0:
            return []
        incoming = set(changed.stdout.splitlines())
    except Exception:
        return []
    try:
        untracked = subprocess.run(
            ["git", "-C", dest, "ls-files", "--others", "--exclude-standard"],
            capture_output=True, text=True, timeout=15,
        )
        if untracked.returncode != 0:
            return []
        return sorted(set(untracked.stdout.splitlines()) & incoming)
    except Exception:
        return []


def _prompt_remove_untracked(files):
    """Ask whether to delete untracked files that origin now tracks.

    Default is N — devopen never deletes untracked work without consent.
    """
    try:
        if not sys.stdin.isatty():
            return False
        print("[devopen] untracked file(s) would be overwritten by origin:")
        for f in files:
            print(f"        {f}")
        answer = input("Remove them and continue? [y/N] ").strip().lower()
        return answer in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _ff_pull_or_rebase(dest, on_log=log_stdout):
    """Update the workspace without hard-failing on divergence or collisions.

    Tries `git pull --ff-only` first. If the local branch has diverged
    (local commits not on origin), offer an interactive rebase (preserves
    the local commits, autostash protects uncommitted changes). If the pull
    failed because untracked files would be overwritten by origin (e.g. a
    locally generated package-lock.json that origin now tracks), offer to
    remove them and retry. Otherwise warn and continue with the local state
    so the container still opens.
    Returns True if the workspace is up to date with origin, False if it
    is running on diverged local state.
    """
    r = subprocess.run(["git", "-C", dest, "pull", "--ff-only"], capture_output=True, text=True)
    for line in (r.stdout or "").splitlines():
        on_log(line)
    if r.returncode != 0:
        for line in (r.stderr or "").splitlines():
            on_log(line)
        if not (r.stdout or "").strip() and not (r.stderr or "").strip():
            on_log(f"[devopen] git pull --ff-only failed (exit {r.returncode}).")
    if r.returncode == 0:
        return True

    # Untracked files that origin now tracks would block the pull (autostash
    # does NOT stash untracked files). Offer to remove them and retry.
    conflicts = _untracked_overwrites(dest)
    if conflicts:
        if _prompt_remove_untracked(conflicts):
            ok = True
            for f in conflicts:
                path = os.path.join(dest, f)
                on_log(f"[devopen] removing untracked {f}")
                try:
                    os.remove(path)
                except OSError as e:
                    on_log(f"[devopen] could not remove {f}: {e}")
                    ok = False
            if ok:
                r2 = subprocess.run(["git", "-C", dest, "pull", "--ff-only"], capture_output=True, text=True)
                for line in (r2.stdout or "").splitlines():
                    on_log(line)
                if r2.returncode != 0:
                    for line in (r2.stderr or "").splitlines():
                        on_log(line)
                if r2.returncode == 0:
                    on_log("[devopen] synced after removing untracked files.")
                    return True
        else:
            on_log("[devopen] untracked files would be overwritten by origin — continuing with local state. "
                   "Remove them (or run 'git pull --ff-only') to sync.")
            return False

    count = ""
    try:
        c = subprocess.run(
            ["git", "-C", dest, "rev-list", "--count", "@{upstream}..HEAD"],
            capture_output=True, text=True, timeout=15,
        )
        if c.returncode == 0:
            count = c.stdout.strip()
    except Exception:
        pass

    if _prompt_rebase(count):
        on_log(f"[devopen] rebasing {count or 'local'} commit(s) onto origin (autostash)…")
        r2 = subprocess.run(
            ["git", "-C", dest, "pull", "--rebase", "--autostash"],
            capture_output=True, text=True,
        )
        for line in (r2.stdout or "").splitlines():
            on_log(line)
        if r2.returncode != 0:
            for line in (r2.stderr or "").splitlines():
                on_log(line)
        if r2.returncode == 0:
            on_log("[devopen] rebase complete.")
            return True
        subprocess.run(["git", "-C", dest, "rebase", "--abort"], capture_output=True, text=True)
        on_log("[devopen] rebase failed (conflicts?) — aborted; continuing with local state.")
    else:
        on_log("[devopen] local branch has diverged from origin — continuing with local state "
               "(run 'git pull --rebase' in the workspace to sync).")
    return False


def _fetch_remotes(dest, on_log=log_stdout):
    """Fetch every remote, but never let one failure block the open.

    `git fetch --all` stops at the first remote it cannot reach and — because
    it ran through _run — aborted the whole open. A secondary remote with an
    SSH host key that this non-interactive process cannot prompt to accept (or
    an offline mirror) therefore made the workspace unopenable even though
    origin had fetched fine. The pull that follows (_ff_pull_or_rebase) already
    degrades to "continue with local state" when the network is unavailable, so
    fetching does the same: log the failure and carry on.
    """
    listed = subprocess.run(["git", "-C", dest, "remote"], capture_output=True, text=True)
    remotes = (listed.stdout or "").split()
    failed = []
    for remote in remotes:
        cmd = ["git", "-C", dest, "fetch", "--prune", remote]
        on_log("$ " + " ".join(cmd))
        r = subprocess.run(cmd, capture_output=True, text=True)
        for line in (r.stdout or "").splitlines():
            on_log(line)
        for line in (r.stderr or "").splitlines():
            on_log(line)
        if r.returncode != 0:
            failed.append(remote)
            on_log(f"[devopen] warning: could not fetch remote '{remote}' "
                   f"(exit {r.returncode}) — continuing.")
    if failed:
        on_log("[devopen] fetch incomplete for: " + ", ".join(failed) +
               " — the pull below reports if the branch itself is behind.")


def clone_or_update(workspaces_dir, repo_url, branch, on_log=log_stdout):
    """Clone the repo into workspaces_dir, or fetch/checkout if it exists."""
    os.makedirs(workspaces_dir, exist_ok=True)
    dest = os.path.join(workspaces_dir, repo_dir_name(repo_url))
    if not os.path.isdir(dest):
        on_log(f"Cloning {repo_url} → {dest}")
        cmd = ["git", "clone"]
        if branch:
            cmd += ["--branch", branch, "--single-branch"]
        cmd += [repo_url, dest]
        _run(cmd, on_log=on_log)
    else:
        on_log(f"Workspace exists: {dest} — fetching latest…")
        _fetch_remotes(dest, on_log=on_log)
        if branch:
            _run(["git", "-C", dest, "checkout", branch], on_log=on_log)
        _ff_pull_or_rebase(dest, on_log=on_log)
    return dest


# --------------------------------------------------------------------------
# Devcontainer + VS Code
# --------------------------------------------------------------------------

def _devcontainer_up(workspace_folder, on_log=log_stdout, no_cache=False):
    cmd = [
        "devcontainer", "up",
        "--workspace-folder", workspace_folder,
        "--remove-existing-container",
    ]
    if no_cache:
        cmd.append("--build-no-cache")
    on_log("$ " + " ".join(cmd))
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    container_id = None
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            on_log(line)
        m = re.search(r"Container ID:\s*(\S+)", line)
        if m:
            container_id = m.group(1)
    rc = proc.wait()
    if rc != 0:
        raise DevopenError(f"devcontainer up failed (exit {rc}).")
    if not container_id:
        r = subprocess.run(["docker", "ps", "-q", "--latest"], capture_output=True, text=True)
        container_id = r.stdout.strip()
    if not container_id:
        raise DevopenError("Could not determine the container ID after devcontainer up.")
    return container_id


def _devcontainer_workspace_folder(local_folder):
    """workspaceFolder from the repo's devcontainer config, if declared.

    This is the path of the workspace *inside* the container. Using the
    image's WorkingDir instead is wrong for images like node (WORKDIR is
    /home/node, but the repo lives at /workspaces/<name>), and a bogus
    in-container path makes VS Code's Dev Containers extension fail to
    resolve the folder (it can even surface as "docker: command not found"
    because the extension spawns docker with the bad path as its cwd).
    """
    candidates = [
        os.path.join(local_folder, ".devcontainer", "devcontainer.json"),
        os.path.join(local_folder, ".devcontainer.json"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            wf = cfg.get("workspaceFolder")
            if wf:
                return wf
        except (OSError, ValueError):
            pass
    return None


def _container_workspace_path(container_id, local_folder):
    fallback_name = os.path.basename(local_folder)
    wf = _devcontainer_workspace_folder(local_folder)
    if wf:
        return wf
    # Fallback: the container's WorkingDir, then the devcontainer CLI default.
    try:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.Config.WorkingDir}}", container_id],
            capture_output=True, text=True,
        )
        wd = r.stdout.strip()
        if wd:
            return wd
    except OSError:
        pass
    return f"/workspaces/{fallback_name}"


def _find_existing_containers(local_folder, repo_url=None):
    """Ids of every existing container for this workspace folder (created by
    devopen / the devcontainer CLI / the Dev Containers extension), newest
    first. Multiple can match at once — e.g. a devopen-created container AND
    an older VS Code-extension-created one — so a rebuild must close ALL of
    them, not just the newest.

    Matches in order:
      1. the devcontainer.local_folder label (devopen / devcontainer CLI),
      2. a container whose bind-mount source equals local_folder (covers
         label/path mismatches, e.g. resolved symlinks),
      3. a VS Code-extension-created container via its vsch.local.repository /
         vsch.local.repository.folder labels. The extension stores the
         workspace in a NAMED VOLUME and does NOT set devcontainer.local_folder,
         so the first two checks miss it."""
    def _norm_repo_url(url):
        """A repo URL reduced to comparable form: no /tree/<branch>, no .git,
        no trailing slash."""
        url = (url or "").strip().split("/tree/")[0]
        if url.endswith(".git"):
            url = url[:-4]
        return url.rstrip("/")

    def _same_path(a, b):
        """True when two workspace paths denote the same directory.

        Equality after normpath, then after realpath — so a symlinked workspace
        still matches its resolved container mount — but a *sibling* whose name
        merely shares a prefix (galactic-unicorn vs galactic-unicorn-remote)
        does not. The old substring test matched both, which is how opening
        galactic-unicorn silently reused galactic-unicorn-remote's container.
        """
        if not a or not b:
            return False
        a, b = os.path.normpath(a), os.path.normpath(b)
        return a == b or os.path.realpath(a) == os.path.realpath(b)

    base = os.path.basename(local_folder.rstrip("/")) if local_folder else ""
    norm_repo = _norm_repo_url(repo_url) or None

    def by_vsch(cid):
        # VS Code extension labels: vsch.local.repository=https://github.com/<owner>/<repo>.git/tree/<branch>,
        # vsch.local.repository.folder=<repo>. Match on the repo URL when we have it,
        # else fall back to the folder basename.
        try:
            r = subprocess.run(
                ["docker", "inspect", "-f", "{{json .Config.Labels}}", cid],
                capture_output=True, text=True, timeout=15,
            )
            labels = json.loads(r.stdout or "{}")
        except Exception:
            return False
        repo = labels.get("vsch.local.repository", "") or ""
        folder = labels.get("vsch.local.repository.folder", "") or ""
        if norm_repo:
            # Exact repo match, not a prefix: galactic-unicorn must not match
            # galactic-unicorn-remote's extension label either.
            return _norm_repo_url(repo) == norm_repo
        return bool(folder) and folder == base

    found = []

    def add(cid):
        if cid and cid not in found:
            found.append(cid)

    try:
        r = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=devcontainer.local_folder={local_folder}"],
            capture_output=True, text=True, timeout=15,
        )
        for cid in r.stdout.split():
            add(cid)
    except Exception:
        pass

    try:
        r = subprocess.run(["docker", "ps", "-aq"], capture_output=True, text=True, timeout=15)
        for cid in r.stdout.split():
            if cid in found:
                continue
            try:
                out = subprocess.run(
                    ["docker", "inspect", "-f",
                     '{{range .Mounts}}{{.Source}}{{"\\n"}}{{end}}', cid],
                    capture_output=True, text=True, timeout=15,
                )
                # One source per line, compared whole: a substring test here is
                # what let /…/galactic-unicorn match /…/galactic-unicorn-remote.
                sources = [s for s in (out.stdout or "").splitlines() if s]
                if any(_same_path(local_folder, s) for s in sources):
                    add(cid)
                    continue
            except Exception:
                pass
            if by_vsch(cid):
                add(cid)
    except Exception:
        pass

    # docker ps -a lists newest first, so preserve that ordering.
    return found


def _find_existing_container(local_folder, repo_url=None):
    """Full id of the newest existing container for this workspace folder, or
    None. Thin wrapper over _find_existing_containers for the reuse decision;
    a rebuild closes ALL of them."""
    containers = _find_existing_containers(local_folder, repo_url)
    return containers[0] if containers else None


def _container_running(container_id):
    try:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_id],
            capture_output=True, text=True, timeout=15,
        )
        return r.stdout.strip() == "true"
    except Exception:
        return False


def _stop_and_remove_container(container_id, on_log=log_stdout):
    """Cleanly stop + remove an existing container before a rebuild.

    A running container can hold the workspace's forwarded ports, named
    volumes, or stale ssh/tailscale sessions, so a rebuild while it is open
    can fail (devcontainer up --remove-existing-container removes it late and
    the freshly-built container then conflicts on ports/name). Stop + remove
    it first — this "closes" the old container before the new one opens. The
    bind-mounted workspace and named volumes survive a container removal."""
    if not container_id:
        return
    try:
        if _container_running(container_id):
            on_log(f"[devopen] stopping existing container {container_id[:12]}…")
            subprocess.run(
                ["docker", "stop", "-t", "10", container_id],
                capture_output=True, text=True, timeout=60,
            )
        on_log(f"[devopen] removing existing container {container_id[:12]}…")
        subprocess.run(
            ["docker", "rm", container_id],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as e:
        on_log(f"[devopen] could not stop/remove existing container {container_id[:12]}: {e}")


def _docker_context_name():
    try:
        r = subprocess.run(["docker", "context", "show"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except OSError:
        pass
    return None


def _vscode_devcontainer_uri(local_folder, workspace_path):
    """Build the vscode-remote URI the way VS Code's Dev Containers extension does.

    The container-id form (`dev-container+<id>/<path>`) resolves to a garbage
    workspace folder on some setups — observed on OrbStack + VS Code 1.132 —
    which makes the extension spawn docker with a corrupted cwd and surface as
    "docker: command not found". The extension's own host-path form —
    `dev-container+<hex-json of {hostPath, settings, configFile}>/<in-container
    workspaceFolder>` — resolves cleanly (this is the URI the extension stores
    for bind-mounted workspaces).
    """
    cfg_file = os.path.join(local_folder, ".devcontainer", "devcontainer.json")
    if not os.path.isfile(cfg_file):
        cfg_file = os.path.join(local_folder, ".devcontainer.json")
    obj = {
        "hostPath": local_folder,
        "localDocker": False,
        "settings": {"context": _docker_context_name() or "orbstack"},
    }
    if os.path.isfile(cfg_file):
        obj["configFile"] = {
            "$mid": 1,
            "fsPath": cfg_file,
            "external": "file://" + cfg_file,
            "path": cfg_file,
            "scheme": "file",
        }
    authority = "dev-container+" + json.dumps(obj, separators=(",", ":")).encode("utf-8").hex()
    return f"vscode-remote://{authority}{workspace_path}"


def _window_open_for(local_folder):
    """Best-effort: is a VS Code window already showing `local_folder`?

    This is the same UI-script probe devreap uses (System Events, window-title
    token match), because VS Code implements no AppleScript suite and cannot be
    asked directly. Two honest limits, both inherited from that probe: it needs
    Accessibility permission for whatever runs devopen, and it sees no windows
    at all while the Mac's screen is locked or asleep. Either way the answer is
    "no window found", and `if_missing` opens one — never worse than the plain
    open it replaces, only quieter when a window really is there.
    """
    if sys.platform != "darwin":
        return False
    base = os.path.basename(local_folder.rstrip("/"))
    if not base:
        return False
    script = ('tell application "System Events" to tell process "Code" '
              'to return name of every window')
    try:
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    # osascript prints an AppleScript list comma-separated. A title can contain
    # a comma, but the token match below is what decides, so a split title only
    # ever loses a match (→ open), never invents one.
    titles = [t.strip() for t in (r.stdout or "").split(",") if t.strip()]
    token = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(base) + r"(?![A-Za-z0-9_.-])")
    return any(token.search(t) for t in titles)


def open_in_vscode(container_id, workspace_folder, on_log=log_stdout):
    workspace_path = _container_workspace_path(container_id, workspace_folder)
    uri = _vscode_devcontainer_uri(workspace_folder, workspace_path)
    on_log(f"Opening VS Code window: {uri}")
    subprocess.Popen(["code", "--new-window", "--folder-uri", uri])
    return uri


def tailscale_state(container_id):
    """Best-effort probe: 'connected' | 'logged_out' | 'absent'."""
    def exec_in(cmd):
        try:
            return subprocess.run(
                ["docker", "exec", "-u", "root", container_id] + cmd,
                capture_output=True, text=True, timeout=15,
            )
        except Exception:
            return None

    # tailscale binary present at all?
    r = exec_in(["sh", "-c", "command -v tailscale >/dev/null 2>&1"])
    if not r or r.returncode != 0:
        return "absent"

    # Ensure the daemon is up — plain `docker start` doesn't run postStart,
    # which is what normally starts tailscaled.
    exec_in(["sh", "-c",
             "pgrep -x tailscaled >/dev/null 2>&1 || "
             "(sudo start-stop-daemon --start --background --oknodo "
             "--pidfile /var/run/tailscaled.pid --make-pidfile "
             "--exec /usr/sbin/tailscaled -- --state=/var/lib/tailscale/tailscaled.state)"])
    for _ in range(5):  # daemon may take a second to come up
        r = exec_in(["tailscale", "status"])
        if r is None:
            break
        out = (r.stdout or "") + (r.stderr or "")
        if "failed to connect to local tailscaled" in out:
            time.sleep(1)
            continue
        if r.returncode == 0 and "Logged out" not in out and r.stdout.strip():
            return "connected"
        return "logged_out"
    return "logged_out"


def _prompt_tailscale():
    """Ask the user (only when stdin is interactive). Y is the default —
    the prompt only appears when the container has tailscale and is logged
    out, i.e. registering is almost always the intent. Ctrl-C still skips.
    """
    try:
        if not sys.stdin.isatty():
            return False
        answer = input("Register this container on Tailscale? [Y/n] ").strip().lower()
        return answer not in ("n", "no")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _prompt_rebuild(container_id):
    """Ask whether to shut down + replace an existing container (rebuild).

    Shown only on an interactive terminal (sys.stdin is a tty). Default is N
    — reuse — so scripted / ssh-without-tty runs are never blocked; --fresh
    forces a rebuild with no prompt. A rebuild recreates the container from
    the Dockerfile; the bind-mounted workspace and named volumes survive, so
    tailscale registration + SSH host keys persist. If you run devopen as a
    plain `ssh host devopen <repo>` (no -t) the prompt won't show and the
    running container is reused — use `ssh -t` (or --fresh) to rebuild.
    """
    try:
        if not sys.stdin.isatty():
            return False
        answer = input(
            f"[devopen] a container ({container_id[:12]}) already exists for this project. "
            "Shut it down and replace it (rebuild)? [y/N] "
        ).strip().lower()
        return answer in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _ensure_ssh_hostkeys_and_sshd(container_id, on_log=log_stdout):
    """Idempotent re-run of the postCreate SSH host-key restore/backup step
    (mirrors post-create-setup.sh), plus sshd — guarantees mosh/ssh into the
    container uses stable host keys (persisted in the tailscale volume).
    """
    script = r"""
set -e
sudo mkdir -p /var/lib/tailscale/ssh
if [ -n "$(ls -A /var/lib/tailscale/ssh/ssh_host_* 2>/dev/null)" ]; then
  sudo cp -f /var/lib/tailscale/ssh/ssh_host_* /etc/ssh/
  sudo chmod 600 /etc/ssh/ssh_host_*_key
  sudo chmod 644 /etc/ssh/ssh_host_*_key.pub 2>/dev/null || true
  echo "HOSTKEYS: restored from volume"
else
  sudo ssh-keygen -A || true
  sudo cp -f /etc/ssh/ssh_host_* /var/lib/tailscale/ssh/
  echo "HOSTKEYS: generated + backed up to volume"
fi
sudo service ssh restart >/dev/null 2>&1 || sudo /usr/sbin/sshd || true
echo "SSHD: $(pgrep -x sshd >/dev/null && echo running || echo NOT-running)"
"""
    try:
        r = subprocess.run(
            ["docker", "exec", "-u", "root", container_id, "sh", "-c", script],
            capture_output=True, text=True, timeout=60,
        )
        for line in (r.stdout or "").splitlines():
            if line.strip():
                on_log("[devopen] " + line.strip())
        return r.returncode == 0
    except Exception:
        return False


def _devcontainer_config(local_folder):
    """The workspace's devcontainer config as a dict, or {}. Same two paths the
    devcontainer CLI reads."""
    for path in (os.path.join(local_folder, ".devcontainer", "devcontainer.json"),
                 os.path.join(local_folder, ".devcontainer.json")):
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    cfg = json.load(f)
            except (OSError, ValueError):
                return {}
            return cfg if isinstance(cfg, dict) else {}
    return {}


def _post_start_argv(config):
    """`postStartCommand` as argv, or None.

    The string form runs through a shell (it is one line of script in every
    config we generate); the array form is already argv. Anything else means
    "no command" — guessing would run the wrong thing in someone's container.
    """
    command = config.get("postStartCommand")
    if isinstance(command, str) and command.strip():
        return ["sh", "-lc", command]
    if isinstance(command, list) and command and all(isinstance(a, str) for a in command):
        return command
    return None


def _exec_root(container_id, script, timeout=30):
    """stdout of a root `docker exec` of `sh -c script`, or '' on any failure."""
    try:
        r = subprocess.run(
            ["docker", "exec", "-u", "root", container_id, "sh", "-c", script],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def run_post_start(container_id, local_folder, on_log=log_stdout):
    """Re-run the repo's postStartCommand after a plain `docker start`.

    `docker start` does not run lifecycle commands, so a container devopen only
    *started* (rather than built) has none of what postStart sets up: sshd,
    socat, tailscaled, the container agent. That is why a reopened workspace
    could not be ssh'd into even though the window attached. devdash re-runs the
    same hook for the same reason.

    Best-effort: a hook that fails, or is still running after the timeout, is a
    warning — the workspace still opens. The hook is expected to be idempotent
    (postStartCommand runs on every start by design).
    """
    config = _devcontainer_config(local_folder)
    argv = _post_start_argv(config)
    if not argv:
        return False
    user = config.get("remoteUser")
    user = user if isinstance(user, str) and user else None
    cmd = ["docker", "exec"]
    if user:
        cmd += ["-u", user]
        home = _exec_root(container_id, f"getent passwd {user} 2>/dev/null | cut -d: -f6")
        if not home and user != "root":
            home = f"/home/{user}"
        if home:
            cmd += ["-e", f"HOME={home}"]
    workdir = config.get("workspaceFolder")
    if isinstance(workdir, str) and workdir:
        cmd += ["-w", workdir]
    cmd += [container_id] + argv
    on_log("[devopen] container was only started — re-running postStartCommand…")
    on_log("$ " + " ".join(cmd))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    except subprocess.TimeoutExpired:
        on_log("[devopen] warning: postStartCommand did not finish within 300s — continuing.")
        return False
    for line in (r.stdout or "").splitlines():
        on_log(line)
    for line in (r.stderr or "").splitlines():
        on_log(line)
    if r.returncode != 0:
        on_log(f"[devopen] warning: postStartCommand exited {r.returncode} — continuing "
               "(sshd/tailscale/the agent may not be up).")
        return False
    on_log("[devopen] postStartCommand complete.")
    return True


def _tailnet_ip(container_id):
    try:
        r = subprocess.run(
            ["docker", "exec", "-u", "root", container_id, "tailscale", "ip", "-4"],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return None


def _remote_user(local_folder):
    """remoteUser from the repo's devcontainer config (default 'vscode')."""
    import json as _json
    for path in (os.path.join(local_folder, ".devcontainer", "devcontainer.json"),
                 os.path.join(local_folder, ".devcontainer.json")):
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return _json.load(f).get("remoteUser") or "vscode"
            except (OSError, ValueError):
                break
    return "vscode"


def blink_url(host, username, key=None, port=22):
    """Build a Blink Shell deep-link that adds/opens a host.

    Format: blink://host/?host=HOST&username=USER&key=KEY&port=PORT
    (param names verified against Blink 3.x; older versions may differ.)
    If key is omitted, Blink uses its default key.
    """
    from urllib.parse import quote
    params = {"host": host, "username": username}
    if key:
        params["key"] = key
    params["port"] = port
    return "blink://host/?" + "&".join(f"{k}={quote(str(v))}" for k, v in params.items())


def tailscale_up(container_id, hostname, authkey=None, on_log=log_stdout):
    """Best-effort registration of the container on Tailscale (optional).

    Runs `tailscale up` inside the container. With an authkey this is
    non-interactive; without one, tailscale prints a login URL that you open
    in a browser (state then persists in the container's tailscale volume, so
    future container recreations — e.g. devopen's --remove-existing-container —
    stay registered automatically).

    Returns True if connected/skipped-already, False if it failed.
    """
    def exec_in(cmd):
        return subprocess.run(
            ["docker", "exec", "-u", "root", container_id] + cmd,
            capture_output=True, text=True, timeout=30,
        )

    # Wait briefly for the tailscale binary + daemon (postCreate starts it).
    # If the container was stopped (e.g. its VS Code window closed), start it
    # and bring the daemon up ourselves (plain `docker start` doesn't run
    # postStart, which is what normally starts tailscaled).
    deadline = time.monotonic() + 30
    ready = False
    while time.monotonic() < deadline:
        r = exec_in(["sh", "-c", "command -v tailscale >/dev/null 2>&1 && pgrep -x tailscaled >/dev/null 2>&1"])
        if r.returncode == 0:
            ready = True
            break
        subprocess.run(["docker", "start", container_id], capture_output=True, text=True, timeout=30)
        exec_in(["sh", "-c",
                 "command -v tailscaled >/dev/null 2>&1 && "
                 "(pgrep -x tailscaled >/dev/null 2>&1 || "
                 "sudo start-stop-daemon --start --background --oknodo "
                 "--pidfile /var/run/tailscaled.pid --make-pidfile "
                 "--exec /usr/sbin/tailscaled -- --state=/var/lib/tailscale/tailscaled.state)"])
        time.sleep(2)
    if not ready:
        on_log("[devopen] tailscale: not available in this container — skipping.")
        return False

    r = exec_in(["tailscale", "status"])
    if r.returncode == 0 and "Logged out" not in r.stdout and r.stdout.strip():
        on_log(f"[devopen] tailscale: already connected ({r.stdout.strip().splitlines()[0]}).")
        return True

    on_log(f"[devopen] tailscale: registering on the tailnet as '{hostname}'…")
    cmd = ["tailscale", "up", "--hostname=" + hostname]
    if authkey:
        cmd.append("--authkey=" + authkey)
        on_log("[devopen] tailscale: using authkey (non-interactive).")
    else:
        on_log("[devopen] tailscale: no authkey — a login URL will appear below; open it in a browser.")

    proc = subprocess.Popen(
        ["docker", "exec", "-u", "root", container_id] + cmd,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            on_log(line)
    rc = proc.wait()
    if rc != 0:
        on_log(f"[devopen] tailscale: 'tailscale up' failed (exit {rc}).")
        return False
    on_log("[devopen] tailscale: registered ✓")
    return True


def open_repo(repo_url, branch=None, workspaces_dir=None, on_log=log_stdout,
              tailscale=None, tailscale_authkey=None, tailscale_hostname=None,
              blink_key=None, fresh=False, clean=False, open_window=True):
    """Full open flow. Returns the vscode-remote URI on success.

    tailscale: True = always register; False = never; None = ask on the CLI
    (only when the container has tailscale and is logged out).

    blink_key: optional name of the SSH key in Blink Shell for this host.
    When omitted, devopen prints a `blink://host/?…` link without a key param
    so Blink uses its default key.

    open_window: True (default) always opens a new window; False starts/reuses
    the container without one (the container then stays up for mosh/ssh/
    agents, and the return value is None); "if_missing" opens a window only
    when this workspace does not already have one, so repeated opens do not
    stack windows. The check is best-effort (see `_window_open_for`).
    """
    if open_window not in (True, False, "if_missing"):
        raise DevopenError(
            f"open_window must be True, False or 'if_missing' (got {open_window!r})")
    repo_url = normalize_repo(repo_url)
    if not repo_url:
        raise DevopenError("repo URL is required.")
    from . import config
    cfg = config.load()
    if not workspaces_dir:
        workspaces_dir = cfg["workspaces_dir"]
    # A bare repo name (e.g. `devopen pshelf`, no scheme and no "owner/" prefix)
    # resolves to the configured GitHub account, mirroring how the interactive
    # picker expands its entries to full URLs. Pass an explicit `owner/repo` or
    # full URL if the repo isn't under the default account.
    if "/" not in repo_url and not repo_url.startswith(
            ("http://", "https://", "git@", "ssh://", "git://")):
        username = cfg.get("github_username") or "nickbrett1"
        repo_url = f"https://github.com/{username}/{repo_url}.git"

    ensure_docker(on_log=on_log)
    ensure_devcontainer_cli(on_log=on_log)
    folder = clone_or_update(workspaces_dir, repo_url, branch, on_log=on_log)
    # Smart reuse: if a container already exists for this workspace, ask whether
    # to rebuild (interactive only; default N = reuse) unless --fresh was passed,
    # then start/reuse it instead of rebuilding (fast reopen, keeps tailscale
    # state + host keys).
    existing_containers = _find_existing_containers(folder, repo_url)
    existing = existing_containers[0] if existing_containers else None
    # Reuse only when NOT forcing a rebuild (--fresh/--clean) and the user
    # doesn't opt into a rebuild on an interactive terminal. Otherwise we
    # rebuild — stopping + removing ANY existing container for this workspace
    # (devopen- and/or VS Code-extension-created) first so the freshly-built
    # one doesn't conflict with an open one (ports/name/sessions).
    if existing and not (fresh or clean) and not _prompt_rebuild(existing):
        if _container_running(existing):
            on_log(f"[devopen] reusing running container {existing[:12]} (no rebuild).")
            on_log("[devopen] to shut it down and rebuild, run: devopen --fresh <repo>  (or `ssh -t` to be asked)")
        else:
            on_log(f"[devopen] existing container {existing[:12]} is stopped — starting it.")
            subprocess.run(["docker", "start", existing], capture_output=True, text=True, timeout=60)
            # `docker start` runs no lifecycle commands, so postStart (sshd,
            # socat, tailscaled, the agent) has to be re-run or the container is
            # half-up: the window attaches, but nothing can reach it.
            run_post_start(existing, folder, on_log=on_log)
        container_id = existing
    else:
        if existing_containers:
            on_log(f"[devopen] rebuilding container for {folder} — closing {len(existing_containers)} existing container(s)…")
            for cid in existing_containers:
                _stop_and_remove_container(cid, on_log=on_log)
        if clean:
            on_log("[devopen] clean rebuild: building image with --no-cache (Docker layer cache skipped).")
        on_log(f"Running devcontainer up on {folder} (first build can take minutes)…")
        container_id = _devcontainer_up(folder, on_log=on_log, no_cache=clean)
        on_log(f"Container ready: {container_id}")
    hostname = tailscale_hostname or repo_dir_name(repo_url)
    # Register BEFORE opening the window: the Dev Containers extension stops
    # the container when its window closes, which would make the registration
    # unreachable (docker exec fails on a stopped container).
    registered = False
    if tailscale is True:
        registered = tailscale_up(container_id, hostname, authkey=tailscale_authkey, on_log=on_log)
    elif tailscale is None:
        state = tailscale_state(container_id)
        if state == "connected":
            on_log(f"[devopen] tailscale: already connected as '{hostname}'.")
            registered = True
        elif state == "logged_out":
            on_log("[devopen] tailscale: container has tailscale but is not registered.")
            if _prompt_tailscale():
                registered = tailscale_up(container_id, hostname, authkey=tailscale_authkey, on_log=on_log)
            else:
                on_log("[devopen] tailscale: skipped (use --tailscale to register, --no-tailscale to silence).")
        # 'absent' → silently skip
    if registered:
        # ssh/mosh prep: stable host keys (restore/backup) + sshd, then show
        # the exact mosh command with the container's tailnet IP, and a
        # blink://host deep link using the MagicDNS name we registered the
        # container under (durable across container recreations, unlike the
        # raw IP). If no Blink key is configured, the key param is omitted so
        # Blink uses its default key.
        _ensure_ssh_hostkeys_and_sshd(container_id, on_log=on_log)
        ip = _tailnet_ip(container_id)
        if ip:
            user = _remote_user(folder)
            on_log(f"[devopen] mosh-ready: mosh {user}@{ip}   (ssh {user}@{ip})")
        user = _remote_user(folder)
        on_log(f"[devopen] blink-host: {blink_url(hostname, user, key=blink_key or None)}")
    if open_window == "if_missing":
        # Idempotent attach: the caller's idea of "a window is open" is a
        # snapshot that can be seconds stale, so ask at the moment of opening.
        if _window_open_for(folder):
            uri = _vscode_devcontainer_uri(
                folder, _container_workspace_path(container_id, folder))
            on_log("[devopen] a VS Code window is already open for this workspace "
                   "— leaving it alone.")
        else:
            on_log("[devopen] if-missing: no window found — opening one.")
            uri = open_in_vscode(container_id, folder, on_log=on_log)
    elif open_window:
        uri = open_in_vscode(container_id, folder, on_log=on_log)
    else:
        # No window means nothing stops the container when a UI closes: the
        # Dev Containers extension's shutdown behaviour never applies. That is
        # the point of this mode (mosh/ssh/agents), but it also means the
        # container lives until something explicitly stops it.
        uri = None
        on_log(f"[devopen] container {container_id[:12]} is up — no VS Code window opened.")
    on_log("Done.")
    return uri


