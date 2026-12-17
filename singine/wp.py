"""WordPress workflows for Singine.

Runs the latest official WordPress image (plus MariaDB) in Docker, driven by
docker/docker-compose.wordpress.yml, and publishes static content (for example
a SilkPage build) into the running site.

    singine wp up                       # pull latest images, start, wait until healthy
    singine wp status [--json]
    singine wp version
    singine wp logs [-f]
    singine wp publish <dir> [--path silkpage]
    singine wp plugin <dir> [--activate]   # install a plugin from a source folder
    singine wp theme <dir> [--activate]    # install a theme from a source folder
    singine wp cli <wp-cli args...>        # e.g. singine wp cli plugin list
    singine wp down [--volumes]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "docker" / "docker-compose.wordpress.yml"
WP_CONTAINER = "singine-wordpress"
CLI_SERVICE = "singine-wordpress-cli"
WEBROOT = "/var/www/html"
DEFAULT_PORT = 8088


def _run(cmd: Sequence[str], *, capture: bool = False, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=capture, text=True, env=env)


def _compose_env(args: argparse.Namespace) -> Dict[str, str]:
    env = dict(os.environ)
    port = getattr(args, "port", None)
    if port:
        env["WP_PORT"] = str(port)
    return env


def _port(args: argparse.Namespace) -> int:
    return getattr(args, "port", None) or int(os.environ.get("WP_PORT", DEFAULT_PORT))


def _compose(args: argparse.Namespace, *extra: str, capture: bool = False) -> Optional[subprocess.CompletedProcess]:
    if shutil.which("docker") is None:
        print("[wp] docker not found on PATH (is /opt/local/bin on PATH?)")
        return None
    probe = _run(["docker", "compose", "version"], capture=True)
    if probe.returncode != 0:
        print("[wp] 'docker compose' is not available. Install the Compose v2 plugin:")
        print("       sudo port install docker-compose-plugin")
        return None
    return _run(["docker", "compose", "-f", str(COMPOSE_FILE), *extra], capture=capture, env=_compose_env(args))


def _wp_version() -> Optional[str]:
    result = _run(
        ["docker", "exec", WP_CONTAINER, "php", "-r",
         f'include "{WEBROOT}/wp-includes/version.php"; echo $wp_version;'],
        capture=True,
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _containers() -> List[Dict[str, str]]:
    result = _run(
        ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=singine-wordpress",
         "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
        capture=True,
    )
    rows = []
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        name, image, status = (line.split("\t") + ["", ""])[:3]
        rows.append({"name": name, "image": image, "status": status})
    return rows


# ── commands ──────────────────────────────────────────────────────────────────

def cmd_wp_up(args: argparse.Namespace) -> int:
    pull = [] if args.no_pull else ["--pull", "always"]
    result = _compose(args, "up", "-d", *pull, "--wait")
    if result is None:
        return 1
    if result.returncode != 0:
        print("[wp up] failed; see: singine wp logs")
        return 1
    version = _wp_version() or "unknown"
    print(f"[wp up] WordPress {version} running at http://localhost:{_port(args)}")
    return 0


def cmd_wp_down(args: argparse.Namespace) -> int:
    extra = ["-v"] if args.volumes else []
    result = _compose(args, "down", *extra)
    return 1 if result is None else result.returncode


def cmd_wp_status(args: argparse.Namespace) -> int:
    rows = _containers()
    payload = {
        "compose_file": str(COMPOSE_FILE),
        "url": f"http://localhost:{_port(args)}",
        "wordpress_version": _wp_version() if rows else None,
        "containers": rows,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    if not rows:
        print("[wp status] not created — run: singine wp up")
        return 0
    for row in rows:
        print(f"  {row['name']:<22} {row['image']:<20} {row['status']}")
    print(f"  WordPress {payload['wordpress_version'] or '?'} at {payload['url']}")
    return 0


def cmd_wp_version(args: argparse.Namespace) -> int:
    version = _wp_version()
    if not version:
        print("[wp version] WordPress container is not running — run: singine wp up")
        return 1
    print(version)
    return 0


def cmd_wp_logs(args: argparse.Namespace) -> int:
    extra = ["-f"] if args.follow else ["--tail", "100"]
    result = _compose(args, "logs", *extra)
    return 1 if result is None else result.returncode


def _replace_dir(src: Path, target: str, label: str) -> bool:
    """Make <target> inside the container an exact copy of <src>, owned by www-data."""
    steps = [
        ["docker", "exec", WP_CONTAINER, "rm", "-rf", target],
        ["docker", "exec", WP_CONTAINER, "mkdir", "-p", target],
        ["docker", "cp", f"{src}/.", f"{WP_CONTAINER}:{target}/"],
        ["docker", "exec", WP_CONTAINER, "chown", "-R", "www-data:www-data", target],
    ]
    for step in steps:
        result = _run(step, capture=True)
        if result.returncode != 0:
            print(f"[{label}] {' '.join(step[:3])} failed: {result.stderr.strip()}")
            return False
    return True


def _wp_cli(args: argparse.Namespace, wp_args: Sequence[str], *, capture: bool = False) -> Optional[subprocess.CompletedProcess]:
    """Run WP-CLI in a throwaway container that shares the site volume and DB."""
    tty = [] if sys.stdin.isatty() and sys.stdout.isatty() and not capture else ["-T"]
    return _compose(args, "--profile", "cli", "run", "--rm", *tty, CLI_SERVICE, "wp", *wp_args, capture=capture)


def _plugin_header(src: Path) -> Optional[Path]:
    """The top-level PHP file carrying a 'Plugin Name:' header, as WordPress looks for it."""
    for php in sorted(src.glob("*.php")):
        with php.open(encoding="utf-8", errors="replace") as handle:
            if "Plugin Name:" in handle.read(8192):
                return php
    return None


def _theme_header(src: Path) -> Optional[Path]:
    """style.css with a 'Theme Name:' header, as WordPress requires of a theme."""
    css = src / "style.css"
    if css.is_file() and "Theme Name:" in css.read_text(encoding="utf-8", errors="replace")[:8192]:
        return css
    return None


# kind → (finder, wp-content folder, header named in errors, WP-CLI activation)
_EXTENSIONS = {
    "plugin": (_plugin_header, "plugins", "a top-level .php file with a 'Plugin Name:' header", ["plugin", "activate"]),
    "theme": (_theme_header, "themes", "a style.css with a 'Theme Name:' header", ["theme", "activate"]),
}


def cmd_wp_publish(args: argparse.Namespace) -> int:
    src = Path(args.source).expanduser().resolve()
    if not src.is_dir():
        print(f"[wp publish] not a directory: {src}")
        return 1
    sub = args.path.strip("/")
    if not sub or ".." in sub.split("/"):
        print("[wp publish] --path must be a sub-path of the site, e.g. silkpage")
        return 1
    if _wp_version() is None:
        print("[wp publish] WordPress container is not running — run: singine wp up")
        return 1
    if not _replace_dir(src, f"{WEBROOT}/{sub}", "wp publish"):
        return 1
    print(f"[wp publish] {src} → http://localhost:{_port(args)}/{sub}/")
    return 0


def _install_extension(args: argparse.Namespace, kind: str) -> int:
    finder, folder, header, activate = _EXTENSIONS[kind]
    label = f"wp {kind}"
    src = Path(args.source).expanduser().resolve()
    if not src.is_dir():
        print(f"[{label}] not a directory: {src}")
        return 1
    if finder(src) is None:
        print(f"[{label}] no {header} in {src}")
        return 1
    if _wp_version() is None:
        print(f"[{label}] WordPress container is not running — run: singine wp up")
        return 1
    slug = src.name
    if not _replace_dir(src, f"{WEBROOT}/wp-content/{folder}/{slug}", label):
        return 1
    print(f"[{label}] {src} → wp-content/{folder}/{slug}/")
    if not args.activate:
        return 0
    result = _wp_cli(args, [*activate, slug])
    if result is None or result.returncode != 0:
        print(f"[{label}] activation failed; is the site installed? try: singine wp cli core is-installed")
        return 1
    return 0


def cmd_wp_plugin(args: argparse.Namespace) -> int:
    return _install_extension(args, "plugin")


def cmd_wp_theme(args: argparse.Namespace) -> int:
    return _install_extension(args, "theme")


def cmd_wp_cli(args: argparse.Namespace) -> int:
    wp_args = list(args.wp_args)
    if wp_args[:1] == ["--"]:
        wp_args = wp_args[1:]
    if not wp_args:
        print("[wp cli] usage: singine wp cli <wp-cli args>   e.g. singine wp cli plugin list")
        return 2
    result = _wp_cli(args, wp_args)
    return 1 if result is None else result.returncode


# ── parser ────────────────────────────────────────────────────────────────────

def add_wp_parser(sub: argparse._SubParsersAction) -> None:
    wp_parser = sub.add_parser("wp", help="Run the latest WordPress in Docker and publish content into it")
    wp_parser.set_defaults(func=lambda a: (wp_parser.print_help(), 1)[1])
    wp_sub = wp_parser.add_subparsers(dest="wp_command")

    def _with_port(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--port", type=int, help=f"Host port for the site (default: $WP_PORT or {DEFAULT_PORT})")
        return p

    up = _with_port(wp_sub.add_parser("up", help="Pull the latest WordPress + MariaDB images and start the stack"))
    up.add_argument("--no-pull", action="store_true", help="Start with the images already present")
    up.set_defaults(func=cmd_wp_up)

    down = wp_sub.add_parser("down", help="Stop the stack (data is kept unless --volumes)")
    down.add_argument("--volumes", action="store_true", help="Also delete the database and site volumes")
    down.set_defaults(func=cmd_wp_down)

    status = _with_port(wp_sub.add_parser("status", help="Show containers, URL, and WordPress version"))
    status.add_argument("--json", action="store_true", help="Emit JSON")
    status.set_defaults(func=cmd_wp_status)

    version = wp_sub.add_parser("version", help="Print the running WordPress version")
    version.set_defaults(func=cmd_wp_version)

    logs = wp_sub.add_parser("logs", help="Show stack logs")
    logs.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    logs.set_defaults(func=cmd_wp_logs)

    publish = _with_port(wp_sub.add_parser("publish", help="Copy a directory of static content into the site"))
    publish.add_argument("source", help="Directory to publish, e.g. a SilkPage dist/website build")
    publish.add_argument("--path", default="silkpage", help="Site sub-path to publish under (default: silkpage)")
    publish.set_defaults(func=cmd_wp_publish)

    plugin = wp_sub.add_parser("plugin", help="Install (or refresh) a plugin from a source folder into the site")
    plugin.add_argument("source", help="Plugin folder; its name becomes the plugin slug, e.g. .../dociito-core")
    plugin.add_argument("--activate", action="store_true", help="Activate it with WP-CLI after copying")
    plugin.set_defaults(func=cmd_wp_plugin)

    theme = wp_sub.add_parser("theme", help="Install (or refresh) a theme from a source folder into the site")
    theme.add_argument("source", help="Theme folder (with style.css); its name becomes the theme slug")
    theme.add_argument("--activate", action="store_true", help="Activate it with WP-CLI after copying")
    theme.set_defaults(func=cmd_wp_theme)

    cli = wp_sub.add_parser("cli", help="Run any WP-CLI command against the site",
                            description="Everything after 'cli' is passed to wp. Use '--' before wp's own --options.")
    cli.add_argument("wp_args", nargs=argparse.REMAINDER, help="WP-CLI arguments, e.g. plugin list")
    cli.set_defaults(func=cmd_wp_cli)
