"""Detect when the gateway is running stale code after a hot ``git pull``.

The gateway's ``sys.modules`` is frozen at boot.  If the checkout is updated
underneath it, a first-time lazy import can resolve a freshly-pulled module
against a stale cached dependency -> ImportError.  We snapshot the revision at
startup so risky callers (e.g. ``/model`` switching) can refuse with a clear
"restart the gateway" message.  If the revision can't be read (non-git install,
IO error) the boot snapshot stays ``None`` and detection no-ops — never a false positive.

One move is not skew: a commit that changes ``gateway/listener/accept.py`` alone, once this gateway
has replaced its listener (``accept_listener_only_move``).
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

from hermes_cli._early_recovery import is_object_id
from hermes_cli._startup_fast import project_root_str
from hermes_cli._subprocess_compat import NO_LAZY_FETCH_ENV, noninteractive_git_env

_PROJECT_ROOT = Path(project_root_str())
# The whole ``git diff-tree -r -z`` answer when one regular file, the acceptor script, was edited;
# ``%d`` is the length of this checkout's object ids.
_ACCEPTOR_EDIT = rb":100(?:644|755) 100(?:644|755) [0-9a-f]{%d} [0-9a-f]{%d} M\0gateway/listener/accept\.py\0"
_GIT_TIMEOUT_S = 5.0
_boot_fingerprint: str | None = None
_listener_only_fingerprint: str | None = None


def _fingerprint() -> str | None:
    """Current checkout fingerprint via the CLI's worktree-aware git-rev reader
    (``hermes_cli.main`` is always already imported in a gateway process)."""
    try:
        from hermes_cli.main import _read_git_revision_fingerprint

        return _read_git_revision_fingerprint(_PROJECT_ROOT)
    except Exception:
        return None


def record_boot_fingerprint() -> None:
    """Snapshot the checkout revision at gateway startup (idempotent)."""
    global _boot_fingerprint
    if _boot_fingerprint is None:
        _boot_fingerprint = _fingerprint()


def _only_acceptor_changed(boot: str, disk: str) -> bool:
    """Whether git shows an edit of the acceptor script as the whole difference between two fingerprints."""
    boot_ref, _, boot_sha = boot.rpartition(":")
    disk_ref, _, disk_sha = disk.rpartition(":")
    if boot_ref != disk_ref or not is_object_id(boot_sha) or not is_object_id(disk_sha):
        return False
    try:
        diff = subprocess.run(
            ["git", "diff-tree", "-r", "-z", "--no-renames", boot_sha, disk_sha], cwd=_PROJECT_ROOT,
            env={**noninteractive_git_env(), **NO_LAZY_FETCH_ENV}, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=_GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    width = len(disk_sha)
    return diff.returncode == 0 and re.fullmatch(_ACCEPTOR_EDIT % (width, width), diff.stdout) is not None


def moved_fingerprint() -> str | None:
    """The checkout's fingerprint once it differs from the one recorded at boot, else ``None``."""
    current = _fingerprint() if _boot_fingerprint is not None else None
    return None if current == _boot_fingerprint else current


def accept_listener_only_move(moved: str | None) -> None:
    """After this gateway replaced its listener on the checkout at *moved*: stop reporting that move when
    the acceptor script is all it changed. The acceptor child runs that file by path and this process never
    imports it, so every module still to be imported here is the one it booted with. Holds for *moved* only,
    never for a later commit; anything git cannot confirm stays skew."""
    global _listener_only_fingerprint
    if moved is not None and _boot_fingerprint is not None and _only_acceptor_changed(_boot_fingerprint, moved):
        _listener_only_fingerprint = moved


def _short(fingerprint: str) -> str:
    """Render a ``git:<ref>:<sha>`` fingerprint as a compact label."""
    sha = fingerprint.rsplit(":", 1)[-1]
    return sha[:10] if sha and sha != "unresolved" and len(sha) > 10 else (sha or fingerprint)


def current_code_sha() -> str | None:
    """Full SHA for the checkout currently on disk, or None when unresolved."""
    fingerprint = _fingerprint()
    if fingerprint is None:
        return None
    sha = fingerprint.rsplit(":", 1)[-1]
    return sha if sha and sha != "unresolved" else None


def detect_code_skew() -> tuple[str, str] | None:
    """``(boot_rev, disk_rev)`` short labels if the checkout drifted since boot, else ``None``."""
    moved = moved_fingerprint()
    if moved is None or _boot_fingerprint is None or moved == _listener_only_fingerprint:
        return None
    return _short(_boot_fingerprint), _short(moved)


# Files whose change means a RUNNING backend must restart to see them (local fold, mirrored by
# ``hermes_cli/gateway_runtime_cli.py::_runtime_files_changed`` — keep the two in sync). A commit
# that only touches frontend/packaging/docs/tests moves HEAD without changing any runtime
# behaviour, and a restart cannot load new TS anyway: it must not retire a live backend. Python
# sources outside the frontend/tooling trees and the dependency manifests are the runtime surface.
_RUNTIME_SUFFIX = (".py",)
_RUNTIME_MANIFESTS = ("pyproject.toml", "uv.lock", "requirements.txt", "setup.py", "setup.cfg")
_RUNTIME_EXCLUDE_PREFIXES = (
    "apps/", "ui-tui/", "web/", "website/", "docs/", "scripts/", "tests/", "plugin-catalog/",
    "assets/", "skills/", "optional-skills/", "examples/", ".github/",
)


def runtime_files_changed(repo_dir, old_sha: str, new_sha: str) -> bool:
    """True when the ``old_sha..new_sha`` rev range touches files a running backend imports.

    ``repo_dir`` is the checkout root; None (non-git install) means the caller treats the
    drift as unknown and keeps the backend running (never a false retirement).
    """
    if repo_dir is None:
        return False
    import subprocess

    try:
        out = subprocess.run(
            ["git", "-C", str(repo_dir), "diff", "--name-only", "--no-renames", f"{old_sha}..{new_sha}"],
            capture_output=True, text=True, timeout=15, check=False)
    except Exception:
        return False
    if out.returncode != 0:
        return False
    for line in out.stdout.splitlines():
        name = line.strip().replace("\\", "/")
        if not name:
            continue
        if name in _RUNTIME_MANIFESTS:
            return True
        if name.endswith(_RUNTIME_SUFFIX) and not name.startswith(_RUNTIME_EXCLUDE_PREFIXES):
            return True
    return False


def detect_runtime_skew() -> tuple[str, str] | None:
    """``detect_code_skew()`` folded to runtime-only drift (local: serve retirement watchdog).

    The desktop-owned serve backend retires itself when this reports drift, so a commit that
    only moves frontend files must read as "no skew" — otherwise every agent commit kills the
    live WebSocket ("request timed out after 30s: session.control.read"). Only drifts whose
    diff touches worker-imported files (Python + manifests) justify a retirement.
    """
    drift = detect_code_skew()
    if drift is None:
        return None
    boot_full = _fingerprint_sha(_boot_fingerprint)
    disk_full = _fingerprint_sha(_fingerprint())
    if not (boot_full and disk_full and boot_full != disk_full):
        return None
    if not runtime_files_changed(_PROJECT_ROOT, boot_full, disk_full):
        return None
    return drift


def _fingerprint_sha(fingerprint: str | None) -> str | None:
    """The full sha segment of a ``git:<ref>:<sha>`` fingerprint, or None when unresolved."""
    if not fingerprint:
        return None
    sha = fingerprint.rsplit(":", 1)[-1]
    return sha if sha and sha != "unresolved" else None
