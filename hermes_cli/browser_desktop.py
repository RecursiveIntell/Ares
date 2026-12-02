"""Admission for the opt-in browser-hosted Desktop, before starting a server."""

from pathlib import Path
from urllib.parse import urlsplit


def browser_desktop_paths(
    project: Path, *, host: str, public_url: str, files_root: str, home: Path, agent_home: Path
) -> tuple[Path, Path]:
    """Select only the release's browser bundle and require a scoped file root."""
    if host not in {"127.0.0.1", "::1"}:
        raise ValueError("Browser Desktop must bind to 127.0.0.1 or ::1; use a private HTTPS proxy for remote access.")

    if public_url:
        origin = urlsplit(public_url)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.path not in {"", "/"}
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Browser Desktop requires a root-path HTTPS origin for dashboard.public_url.")

    root = Path(files_root).expanduser() if files_root else None
    if root is None or not root.is_absolute() or not root.is_dir():
        raise ValueError("Set HERMES_DASHBOARD_FILES_ROOT to an existing, absolute workspace directory.")
    root = root.resolve()
    agent_home = agent_home.resolve()
    for protected in {home.resolve(), agent_home}:
        if protected.is_relative_to(root):
            raise ValueError("Browser Desktop's file root must not contain the home or agent directory.")
    if root.is_relative_to(agent_home):
        raise ValueError("Browser Desktop's file root must be outside the agent directory.")

    dist = project / "apps" / "desktop" / "dist-webapp"
    if not (dist / "index.html").is_file():
        raise ValueError("Browser Desktop bundle is missing; install a Desktop-enabled Ares release or run build:browser-preview in a development checkout.")
    return dist, root