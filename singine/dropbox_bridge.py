"""singine.dropbox_bridge - wire the Dropbox connector into singine.

The connector lives in its own project (default ~/ws/dropbox, override with
SINGINE_DROPBOX_CONNECTOR).  This module:

  * loads it lazily, so the rest of singine works when it is absent;
  * mounts its commands as `singine dropbox …`: pwd, cd, ls, stat, get, mv, cp, rm, mkdir, put
    over the whole Dropbox, plus login/whoami and the /00-RAW catalog (sync, stats, dupes, export);
  * gives other stages (photo raw-*, photo verify, inbox) a logged-in client / catalog.

The app key comes from DROPBOX_APP_KEY (or the connector's saved config). The login is
read-only unless made with `singine dropbox login --write`.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Dict

CONNECTOR_PATH = Path(os.environ.get("SINGINE_DROPBOX_CONNECTOR", Path.home() / "ws" / "dropbox"))


class ConnectorUnavailable(RuntimeError):
    """The connector is not installed, or there is no Dropbox login yet."""


def connector():
    """Import and return the `dropbox_connector` package."""
    try:
        return importlib.import_module("dropbox_connector")
    except ImportError:
        if (CONNECTOR_PATH / "dropbox_connector").is_dir() and str(CONNECTOR_PATH) not in sys.path:
            sys.path.insert(0, str(CONNECTOR_PATH))
            try:
                return importlib.import_module("dropbox_connector")
            except ImportError as exc:
                raise ConnectorUnavailable(f"cannot import dropbox_connector from {CONNECTOR_PATH}: {exc}")
        raise ConnectorUnavailable(
            f"dropbox_connector not found (looked in {CONNECTOR_PATH}; set SINGINE_DROPBOX_CONNECTOR)")


def _session():
    return importlib.import_module("dropbox_connector.session") if connector() else None


def open_client(root: str | None = None):
    """Logged-in RootClient for /00-RAW, or for another Dropbox folder such as '/Photos'."""
    s = _session()
    try:
        return s.open_client(root)
    except s.NotConnected as exc:
        raise ConnectorUnavailable(str(exc))


def open_catalog():
    """The local catalog of /00-RAW written by `singine dropbox sync`."""
    s = _session()
    try:
        return s.open_catalog()
    except s.NotConnected as exc:
        raise ConnectorUnavailable(str(exc))


def raw_root() -> str:
    """The intake folder the catalog mirrors (default /00-RAW)."""
    connector()
    return importlib.import_module("dropbox_connector.config").Config.load().root


def open_writer(sources: list, targets: list, profile: str = "silkpage"):
    """Guarded write client of a writer app (default: the silkpage review app)."""
    s = _session()
    try:
        return s.open_writer(sources, targets, profile=profile)
    except s.NotConnected as exc:
        raise ConnectorUnavailable(str(exc))


def dropbox_errors() -> tuple:
    """Exception types raised by Dropbox API calls (for callers that want to catch them)."""
    client = importlib.import_module("dropbox_connector.client")
    return (client.DropboxError,)


# ── verify support: server-side content hashes without rclone ───────────────

def remote_hashes_api(folder: str) -> Dict[str, str]:
    """{'<folder>/<sub/path>': dropbox content_hash} for every file under /<folder>,
    keyed exactly like idmap.tsv's dropbox_path (relative to the Dropbox root)."""
    client = open_client("/" + folder.strip("/"))
    errors = dropbox_errors()
    try:
        out: Dict[str, str] = {}
        for entries, _ in client.iter_folder("", recursive=True):
            for e in entries:
                if e[".tag"] == "file":
                    out[e["path_display"].lstrip("/")] = e.get("content_hash", "")
        return out
    except errors as exc:
        if "not_found" in getattr(exc, "summary", ""):
            return {}  # nothing archived yet: every idmap row will read "missing"
        raise


# ── `singine dropbox …` ──────────────────────────────────────────────────────

def register(sub) -> None:
    parser = sub.add_parser(
        "dropbox",
        help="Dropbox from the command line: ls, cd, mv, cp, rm, mkdir, put, get; /00-RAW catalog",
    )
    try:
        cli = importlib.import_module("dropbox_connector.cli") if connector() else None
    except ConnectorUnavailable as exc:
        reason = str(exc)

        def unavailable(_args) -> int:
            print(f"singine dropbox: {reason}", file=sys.stderr)
            return 2

        parser.set_defaults(func=unavailable)
        return

    dsub = parser.add_subparsers(dest="dropbox_command", metavar="COMMAND")
    cli.register(dsub)
    parser.set_defaults(func=lambda a: cli.run(a) if hasattr(a, "fn") else (parser.print_help(), 1)[1])
