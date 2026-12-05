"""The no-window mode: start the container, leave the display alone.

`open_repo(open_window=False)` is what a server (devdash) or a headless open
uses. Everything up to and including tailscale/sshd must still happen — the
container is meant to be reachable over mosh/ssh — and only the VS Code launch
is skipped. The return value is None because there is no window URI.
"""

import pytest

from devopen import __main__ as cli
from devopen import config, opener


@pytest.fixture
def wired(monkeypatch):
    """Every step open_repo takes, stubbed except the window decision."""
    seen = {"vscode": [], "log": []}

    monkeypatch.setattr(opener, "ensure_docker", lambda on_log=opener.log_stdout: None)
    monkeypatch.setattr(opener, "ensure_devcontainer_cli",
                        lambda on_log=opener.log_stdout: None)
    monkeypatch.setattr(opener, "clone_or_update",
                        lambda workspaces_dir, repo_url, branch, on_log:
                        "/w/acme")
    monkeypatch.setattr(opener, "_find_existing_containers",
                        lambda folder, repo_url=None: [])
    monkeypatch.setattr(opener, "_devcontainer_up",
                        lambda folder, on_log=opener.log_stdout, no_cache=False:
                        "abc123def4567890")
    # 'absent' means tailscale is not in the container: no prompt, no work.
    monkeypatch.setattr(opener, "tailscale_state", lambda cid: "absent")
    monkeypatch.setattr(opener, "open_in_vscode",
                        lambda cid, folder, on_log=opener.log_stdout:
                        seen["vscode"].append(folder) or "vscode-remote://x/y")
    monkeypatch.setattr(config, "load",
                        lambda: {"workspaces_dir": "/w",
                                 "github_username": "acme",
                                 "tailscale_authkey": ""})
    return seen


def test_no_window_starts_the_container_and_skips_vscode(wired):
    uri = opener.open_repo("acme/widget", open_window=False,
                           on_log=wired["log"].append)
    assert uri is None
    assert wired["vscode"] == []
    assert any("no VS Code window" in line for line in wired["log"])


def test_window_is_still_the_default(wired):
    uri = opener.open_repo("acme/widget", on_log=wired["log"].append)
    assert uri == "vscode-remote://x/y"
    assert wired["vscode"] == ["/w/acme"]


def test_if_missing_leaves_an_existing_window_alone(wired, monkeypatch):
    """The caller's window_open flag can be a 30s-old snapshot; the decision is
    re-made here, against the windows that exist now. Skipping still returns
    the URI a window would have — the caller opened *this* workspace, and it
    is attached either way."""
    monkeypatch.setattr(opener, "_window_open_for", lambda folder: True)
    monkeypatch.setattr(opener, "_container_workspace_path",
                        lambda cid, folder: "/workspaces/acme")
    monkeypatch.setattr(opener, "_vscode_devcontainer_uri",
                        lambda folder, path: "vscode-remote://kept")
    uri = opener.open_repo("acme/widget", open_window="if_missing",
                           on_log=wired["log"].append)
    assert uri == "vscode-remote://kept"
    assert wired["vscode"] == []
    assert any("already open" in line for line in wired["log"])


def test_if_missing_opens_when_there_is_no_window(wired, monkeypatch):
    monkeypatch.setattr(opener, "_window_open_for", lambda folder: False)
    uri = opener.open_repo("acme/widget", open_window="if_missing",
                           on_log=wired["log"].append)
    assert uri == "vscode-remote://x/y"
    assert wired["vscode"] == ["/w/acme"]


def test_an_unknown_window_mode_is_refused(wired):
    with pytest.raises(opener.DevopenError):
        opener.open_repo("acme/widget", open_window="sometimes")


def test_window_probe_matches_titles_by_whole_token(monkeypatch):
    """The sibling trap devreap documents: opening 'galactic-unicorn' must not
    be satisfied by the window for 'galactic-unicorn-remote'."""
    import subprocess

    monkeypatch.setattr(opener.sys, "platform", "darwin")
    monkeypatch.setattr(opener.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess(
                            args=a, returncode=0,
                            stdout="galactic-unicorn-remote — Dev Container: x, "
                                   "other — README.md",
                            stderr=""))
    assert opener._window_open_for("/w/galactic-unicorn-remote") is True
    assert opener._window_open_for("/w/galactic-unicorn") is False


def test_window_probe_treats_a_failure_as_no_window(monkeypatch):
    import subprocess

    monkeypatch.setattr(opener.sys, "platform", "darwin")
    monkeypatch.setattr(opener.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess(
                            args=a, returncode=1, stdout="", stderr="not authorised"))
    assert opener._window_open_for("/w/acme") is False


def test_cli_no_window_flag_reaches_open_repo(monkeypatch, wired):
    seen = {}
    monkeypatch.setattr(cli, "open_repo",
                        lambda repo, **kw: seen.update(kw) or None)
    assert cli.main(["--no-window", "acme/widget"]) == 0
    assert seen["open_window"] is False

    assert cli.main(["--window-if-missing", "acme/widget"]) == 0
    assert seen["open_window"] == "if_missing"

    assert cli.main(["acme/widget"]) == 0
    assert seen["open_window"] is True
