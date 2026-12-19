"""Machine-readable ensure/attach boundary. Only ``attach`` prints a credential: its one ticket."""
from dataclasses import asdict
import json
import math
import sys
from contextlib import redirect_stdout

INVALID_INVOCATION = {"state": "inaccessible", "reason_code": "invalid_invocation", "endpoint": None}


def ensure_exit_code(result) -> int:
    if result.reason_code == "deadline":
        return 5
    if result.reason_code in {"authorization", "profile_mismatch", "gateway_elevated", "gateway_other_session"}:
        return 4
    return {"ready": 0, "incompatible": 3, "draining": 6,
            "inaccessible": 7, "conflict": 7, "starting": 5, "absent": 5}[result.state]


# Files whose change means a RUNNING gateway must restart to see them (local fold, see
# cmd_gateway_ensure). Frontend/packaging/docs/test-only commits move HEAD without changing any
# runtime behaviour, so they must not force a gateway restart (the desktop would restart it on
# every such commit, and a restart cannot load new TS anyway). Python sources outside the
# frontend/tooling trees and the dependency manifests are the runtime surface.
_RUNTIME_SUFFIX = (".py",)
_RUNTIME_MANIFESTS = ("pyproject.toml", "uv.lock", "requirements.txt", "setup.py", "setup.cfg")
_RUNTIME_EXCLUDE_PREFIXES = (
    "apps/", "ui-tui/", "web/", "website/", "docs/", "scripts/", "tests/", "plugin-catalog/",
    "assets/", "skills/", "optional-skills/", "examples/", ".github/",
)


def _runtime_files_changed(repo_dir, old_sha: str, new_sha: str) -> bool:
    """True when the ``old_sha..new_sha`` rev range touches files a running gateway imports.

    ``repo_dir`` is the resolved checkout (from :func:`hermes_cli.version_info._resolve_repo_dir`);
    None (non-git install) means the caller treats the drift as unknown and keeps the owner running.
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


def _verdict_payload(result) -> dict:
    payload = asdict(result)
    if result.endpoint:
        from hermes_cli.gateway_runtime import endpoint_payload
        payload["endpoint"] = endpoint_payload(result.endpoint)
    # The code THIS client (and any gateway it starts) runs, resolved exactly like the owner's
    # ``endpoint.code_sha``: a client that sees them differ is attached to a gateway that
    # outlived ``hermes update`` and must restart it rather than re-attach.
    from hermes_cli.version_info import get_code_identity
    payload["client_code_sha"] = get_code_identity().get("sha")
    return payload


def _emit(payload, code) -> None:
    print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    raise SystemExit(code)


def cmd_gateway_ensure(args) -> None:
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_runtime import ensure_gateway_runtime

    try:
        # Legacy imported utilities can print; protocol stdout belongs only to us.
        with redirect_stdout(sys.stderr):
            result = ensure_gateway_runtime(get_hermes_home(), timeout=float(args.timeout),
                                            replace_existing=not getattr(args, "no_replace", False))
        payload, code = _verdict_payload(result), ensure_exit_code(result)
        # LOCAL: fold the stale-owner check down to RUNTIME changes only. Desktop restarts the
        # gateway whenever ``client_code_sha`` != ``endpoint.code_sha`` (staleGatewayCode +
        # createStaleGatewayRestarter, apps/desktop/electron/local-gateway.ts). On a dev checkout
        # that other agent sessions commit to, every commit — including frontend-only ones that a
        # gateway restart cannot even load — moved HEAD and forced a restart, tearing down every
        # in-flight WebSocket ("request timed out after 30s: session.resume / session.create").
        # So we resolve the fingerprint only when the diff between the owner's sha and this
        # checkout's touches files the gateway actually runs (Python + dependency manifests);
        # a frontend/packaging/docs/test-only drift is reported as equal, which the desktop's
        # documented "not stale" path accepts without any rebuild.
        from hermes_cli.version_info import _resolve_repo_dir
        client_sha = payload.get("client_code_sha")
        gateway_sha = (payload.get("endpoint") or {}).get("code_sha")
        if (isinstance(client_sha, str) and client_sha and isinstance(gateway_sha, str) and gateway_sha
                and client_sha != gateway_sha):
            repo = _resolve_repo_dir()
            changed = _runtime_files_changed(repo, gateway_sha, client_sha) if repo is not None else None
            if changed is False or (changed is None and repo is not None):
                # Frontend-only drift, or a diff we cannot read (sha not in history): keep the owner
                # running. A gateway restart would not load new TS anyway; only a rebuild would.
                client_sha = gateway_sha
        payload["client_code_sha"] = client_sha
    except (ValueError, TypeError):
        payload, code = INVALID_INVOCATION, 2
    _emit(payload, code)


def cmd_gateway_attach(args) -> None:
    """``ensure``'s verdict plus, once attachable, the owner's WebSocket ``url``, its ``protocol``,
    the dial ``protocols`` and one single-use ``ticket`` for this profile. A refusal adds the
    ``message`` Ink's bootstrap shows (``gateway <state>: <reason>`` lines) and exits like ensure.
    Every reply carries ``start_context.windows_service_session``."""
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_client import GATEWAY_WS_PROTOCOL, gateway_ws_target
    from hermes_cli.gateway_runtime import GatewayDiscovery
    from hermes_cli.gateway_runtime_attach import (SERVICE_SESSION_START_WARNING, GatewayAttach, TicketUnavailable,
                                                   attach_gateway, failure_message, scrub_client_launch_env,
                                                   windows_service_session)

    # Where a gateway THIS call starts would run, so a remote client can decide not to ask for one.
    service_session = windows_service_session()
    start_context = {"start_context": {"windows_service_session": service_session}}
    try:
        timeout = float(args.timeout)
    except ValueError:
        timeout = math.nan
    if not math.isfinite(timeout) or timeout <= 0:
        _emit({**INVALID_INVOCATION, **start_context}, 2)
    if args.start and service_session:
        print(SERVICE_SESSION_START_WARNING, file=sys.stderr)
    scrub_client_launch_env()
    with redirect_stdout(sys.stderr):
        try:
            attached = attach_gateway(get_hermes_home(), start=args.start, recover=args.recover, timeout=timeout)
        except TicketUnavailable as exc:
            # Attachable at discovery, then no ticket (the owner went away or refused the grant).
            attached = GatewayAttach(GatewayDiscovery("inaccessible", reason_code="ticket_unavailable",
                                                      detail=exc.detail or exc.reason))
        payload = {**_verdict_payload(attached.receipt), **start_context}
    if attached.ticket is None:
        message = failure_message(attached.receipt)
        print(message, file=sys.stderr)
        _emit({**payload, "message": message}, ensure_exit_code(attached.receipt))
    url, protocols = gateway_ws_target(attached.receipt.endpoint, attached.ticket)
    _emit({**payload, "url": url, "protocol": GATEWAY_WS_PROTOCOL, "protocols": protocols,
           "ticket": attached.ticket}, 0)


def cmd_gateway_service_status(args) -> None:
    """``gateway service-status --json``: one read-only JSON line; never starts or installs."""
    from hermes_cli.gateway_setup_service import service_status

    try:
        with redirect_stdout(sys.stderr):
            payload, code = service_status(), 0
    except Exception as exc:  # health: allow BLE001 -- machine boundary: any probe failure is one JSON line
        print(f"gateway service-status: {exc}", file=sys.stderr)
        payload = {"available": False, "backend": None, "installed": False, "enabled": False, "choice": None,
                   "managed": False, "reason": "error"}
        code = 1
    _emit(payload, code)


def answer_service_status_early(argv: list[str]) -> None:
    """``hermes gateway service-status [--json]`` answers from ``hermes_cli.main`` right after profile
    resolution, before startup logging and boot maintenance create anything under HERMES_HOME."""
    if argv[:2] == ["gateway", "service-status"] and set(argv[2:]) <= {"--json"}:
        cmd_gateway_service_status(None)
