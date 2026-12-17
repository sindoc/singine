"""singine py — take control of Python interpreters, virtual environments and pip.

Principles
──────────
- Nothing implicit. Interpreters are referenced by absolute path; singine
  never relies on whatever ``python3`` happens to be first on PATH.
- Never pip into a system or Homebrew interpreter. Packages live in named
  virtual environments under ``$SINGINE_PY_HOME/venvs`` (default
  ``~/.singine/py/venvs``); ``singine py guard on`` makes pip itself refuse
  to install outside a virtualenv.
- Every venv records where it came from (``singine-venv.json``), so a venv
  whose base interpreter was removed or upgraded is reported, not discovered
  the hard way.
- Read-only commands (list, which, doctor) are safe to run anytime and
  support ``--json``.

Commands
────────
  singine py list                     every interpreter on this machine
  singine py which                    what python3 / pip3 / singine resolve to now
  singine py doctor                   find problems; exit 1 if any
  singine py use <spec>               set singine's default interpreter
  singine py guard on|off|status      pip require-virtualenv (user pip.conf)
  singine py launcher [--python S | --venv N]
                                      pin the interpreter ~/.local/bin/singine runs on
  singine py venv create NAME [--python S] [-r FILE] [-e PATH]
  singine py venv list
  singine py venv rm NAME --yes
  singine py venv activate NAME       prints a line for: eval "$(singine py venv activate NAME)"
  singine py venv run NAME -- CMD...
  singine py venv pip NAME -- ARGS... pip, always inside the venv
  singine py venv freeze NAME [-o FILE]

<spec> is a version ("3.12"), an absolute path, or "venv:NAME".
"""

from __future__ import annotations

import argparse
import configparser
import datetime as _dt
import glob
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

# ── Locations ────────────────────────────────────────────────────────────────

PY_HOME = Path(os.environ.get("SINGINE_PY_HOME", Path.home() / ".singine" / "py"))
VENV_ROOT = PY_HOME / "venvs"
CONFIG_PATH = PY_HOME / "config.json"
VENV_META = "singine-venv.json"
LAUNCHER_PATH = Path.home() / ".local" / "bin" / "singine"
PIP_CONF = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "pip" / "pip.conf"

# CPython end-of-life dates (PEP 602 cadence). Older than the first key = EOL.
EOL = {
    (3, 9): _dt.date(2025, 10, 31),
    (3, 10): _dt.date(2026, 10, 31),
    (3, 11): _dt.date(2027, 10, 31),
    (3, 12): _dt.date(2028, 10, 31),
    (3, 13): _dt.date(2029, 10, 31),
    (3, 14): _dt.date(2030, 10, 31),
    (3, 15): _dt.date(2031, 10, 31),
}

MIN_SINGINE = (3, 11)

# ── Config ───────────────────────────────────────────────────────────────────


def load_config() -> Dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: Dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def pinned_launcher_python() -> Optional[str]:
    """Interpreter the singine launcher should exec (used by `singine install`)."""
    p = load_config().get("launcher")
    return p if p and os.access(p, os.X_OK) else None

# ── Probing ──────────────────────────────────────────────────────────────────

_PROBE = r"""
import sys, json, os, platform, sysconfig, importlib.util
std = sysconfig.get_paths().get("stdlib", "")
print(json.dumps({
  "version": "%d.%d.%d" % sys.version_info[:3],
  "major_minor": list(sys.version_info[:2]),
  "implementation": platform.python_implementation(),
  "machine": platform.machine(),
  "executable": sys.executable,
  "prefix": sys.prefix,
  "base_prefix": getattr(sys, "base_prefix", sys.prefix),
  "externally_managed": os.path.exists(os.path.join(std, "EXTERNALLY-MANAGED")),
  "has_pip": importlib.util.find_spec("pip") is not None,
}))
"""


def probe(path: str) -> Dict:
    """Run an interpreter in isolated mode and describe it. Never raises."""
    info: Dict = {"path": path, "realpath": os.path.realpath(path)}
    try:
        proc = subprocess.run([path, "-I", "-c", _PROBE], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        info.update(ok=False, error=str(exc))
        return info
    if proc.returncode != 0:
        lines = [l.strip() for l in proc.stderr.splitlines() if l.strip()]
        key = ([l for l in lines if "Library not loaded" in l]
               or [l for l in lines if "Error" in l])
        msg = (key[0] if key else lines[-1]) if lines else f"exit {proc.returncode}"
        info.update(ok=False, error=msg[:200])
        return info
    try:
        info.update(json.loads(proc.stdout.strip().splitlines()[-1]), ok=True)
    except (ValueError, IndexError):
        info.update(ok=False, error="unreadable probe output")
        return info
    info["eol"] = eol_status(tuple(info["major_minor"]))
    return info


def eol_status(mm: tuple) -> Dict:
    today = _dt.date.today()
    end = EOL.get(mm)
    if end is None:
        return {"eol": mm < min(EOL), "until": None}
    return {"eol": today > end, "until": end.isoformat()}


def source_of(path: str) -> str:
    rp = os.path.realpath(path)
    if path.startswith("/usr/bin/") or "/CommandLineTools/" in rp or "/Xcode" in rp:
        return "apple"
    if "/Cellar/" in rp or "/opt/homebrew/" in rp or path.startswith("/usr/local/opt/"):
        return "homebrew"
    if "/Library/Frameworks/Python.framework/" in rp:
        return "python.org"
    if "/.pyenv/" in rp:
        return "pyenv"
    if "/uv/python/" in rp:
        return "uv"
    if "/.singine/py/venvs/" in path or str(VENV_ROOT) in path:
        return "singine-venv"
    return "other"


def _candidates() -> List[str]:
    pats = [
        "/usr/bin/python3",
        "/usr/local/opt/python@3.*/bin/python3.*",
        "/opt/homebrew/opt/python@3.*/bin/python3.*",
        "/Library/Frameworks/Python.framework/Versions/*/bin/python3",
        str(Path.home() / ".pyenv/versions/*/bin/python3"),
        str(Path.home() / ".local/share/uv/python/*/bin/python3"),
    ]
    found: List[str] = []
    for pat in pats:
        found.extend(sorted(glob.glob(pat)))
    for d in os.environ.get("PATH", "").split(os.pathsep):
        for name in ("python3", "python"):
            p = os.path.join(os.path.expanduser(d), name)
            if os.path.isfile(p):
                found.append(p)
    # keep real interpreters only (drop python3.12-config etc.)
    return [p for p in found
            if os.access(p, os.X_OK)
            and not p.endswith(("-config", "-intel64", "-32"))]


def _prefer(a: str, b: str) -> str:
    """Of two paths to the same binary, keep the most stable one to reference."""
    rank = lambda p: (0 if "/opt/python@" in p else 1 if p.startswith("/usr/bin") else 2, len(p))
    return min(a, b, key=rank)


def discover() -> List[Dict]:
    by_real: Dict[str, str] = {}
    for p in _candidates():
        rp = os.path.realpath(p)
        by_real[rp] = _prefer(by_real[rp], p) if rp in by_real else p
    out = []
    for p in sorted(set(by_real.values())):
        info = probe(p)
        info["source"] = source_of(p)
        out.append(info)
    out.sort(key=lambda i: (not i.get("ok"), [-x for x in i.get("major_minor", [0, 0])], i["path"]))
    return out


def resolve_spec(spec: str) -> Dict:
    """Turn '3.12', '/abs/path' or 'venv:NAME' into a probed, working interpreter."""
    if spec.startswith("venv:"):
        spec = str(venv_python(VENV_ROOT / spec[5:]))
    if os.sep in spec:
        info = probe(os.path.expanduser(spec))
        if not info.get("ok"):
            raise SystemExit(f"singine py: {spec} is not a working interpreter: {info.get('error')}")
        info["source"] = source_of(info["path"])
        return info
    want = spec.split(".")
    matches = [i for i in discover()
               if i.get("ok") and i["source"] not in ("singine-venv",)
               and i["version"].split(".")[:len(want)] == want]
    if not matches:
        raise SystemExit(f"singine py: no working Python {spec} found (see: singine py list)")
    order = {"homebrew": 0, "python.org": 1, "uv": 2, "pyenv": 3, "apple": 4, "other": 5}
    matches.sort(key=lambda i: (order.get(i["source"], 9), [-x for x in i["major_minor"]]))
    return matches[0]


def default_python() -> Optional[str]:
    p = load_config().get("default")
    return p if p and os.access(p, os.X_OK) else None

# ── Venvs ────────────────────────────────────────────────────────────────────


def venv_python(d: Path) -> Path:
    return d / "bin" / "python"


def _read_pyvenv_cfg(d: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for line in (d / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def venv_info(d: Path) -> Dict:
    cfg = _read_pyvenv_cfg(d)
    meta = {}
    try:
        meta = json.loads((d / VENV_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    py = venv_python(d)
    alive = py.exists() and probe(str(py)).get("ok", False)
    home = cfg.get("home", "")
    return {
        "name": d.name,
        "path": str(d),
        "version": cfg.get("version") or cfg.get("version_info", "?"),
        "base": meta.get("base_python") or home,
        "base_exists": bool(home) and os.path.isdir(home),
        "ok": alive,
        "created": meta.get("created"),
        "editable": meta.get("editable", []),
    }


def list_venvs() -> List[Dict]:
    if not VENV_ROOT.is_dir():
        return []
    return [venv_info(d) for d in sorted(VENV_ROOT.iterdir())
            if (d / "pyvenv.cfg").exists()]


def _need_venv(name: str) -> Path:
    d = VENV_ROOT / name
    if not (d / "pyvenv.cfg").exists():
        raise SystemExit(f"singine py: no venv named {name!r} (see: singine py venv list)")
    return d


def _run(cmd: List[str], **kw) -> int:
    print("+ " + " ".join(cmd), file=sys.stderr)
    return subprocess.run(cmd, **kw).returncode

# ── Output helpers ───────────────────────────────────────────────────────────


def _emit(data, as_json: bool, render) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))
    else:
        render(data)


def _flag(info: Dict) -> str:
    if not info.get("ok"):
        return "BROKEN"
    tags = []
    if info["eol"]["eol"]:
        tags.append("EOL")
    if tuple(info["major_minor"]) < MIN_SINGINE:
        tags.append(f"<{MIN_SINGINE[0]}.{MIN_SINGINE[1]}")
    if info.get("externally_managed"):
        tags.append("pep668")
    return ",".join(tags) or "ok"

# ── Commands ─────────────────────────────────────────────────────────────────


def cmd_list(args) -> int:
    rows = discover()
    cfg = load_config()
    path_py = shutil.which("python3")
    for r in rows:
        roles = []
        if path_py and os.path.realpath(path_py) == r["realpath"]:
            roles.append("PATH")
        if cfg.get("default") and os.path.realpath(cfg["default"]) == r["realpath"]:
            roles.append("default")
        if _launcher_python() and os.path.realpath(_launcher_python()) == r["realpath"]:
            roles.append("launcher")
        r["roles"] = roles

    def render(rows):
        print(f"{'VERSION':<9} {'SOURCE':<11} {'STATUS':<16} {'ROLES':<22} PATH")
        for r in rows:
            v = r.get("version", "-")
            print(f"{v:<9} {r['source']:<11} {_flag(r):<16} {','.join(r['roles']) or '-':<22} {r['path']}")
            if not r.get("ok"):
                print(f"{'':<9} {'':<11} └ {r.get('error')}")
        print("\nstatus: EOL = no more security fixes · pep668 = pip refuses global installs (good)")
    _emit(rows, args.json, render)
    return 0


def _launcher_python() -> Optional[str]:
    try:
        for line in LAUNCHER_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("exec "):
                tok = line.split()[1]
                return tok if os.sep in tok else shutil.which(tok)
    except OSError:
        pass
    return None


def _which_report() -> Dict:
    py = shutil.which("python3")
    pip = shutil.which("pip3") or shutil.which("pip")
    pip_owner = None
    if pip:
        try:
            first = Path(pip).read_text(encoding="utf-8", errors="replace").splitlines()[0]
            pip_owner = first[2:].strip().split()[0] if first.startswith("#!") else None
        except (OSError, IndexError):
            pass
    return {
        "python3": probe(py) if py else None,
        "pip3": pip,
        "pip3_interpreter": pip_owner,
        "pip3_matches_python3": bool(py and pip_owner
                                     and os.path.realpath(pip_owner) == os.path.realpath(py)),
        "virtual_env": os.environ.get("VIRTUAL_ENV"),
        "launcher": {"path": str(LAUNCHER_PATH), "python": _launcher_python()},
        "default": load_config().get("default"),
        "guard": _guard_state(),
        "python_env_vars": {k: v for k, v in os.environ.items()
                            if k.startswith(("PYTHON", "PIP_")) and k != "PYTHONSTARTUP"},
    }


def cmd_which(args) -> int:
    rep = _which_report()

    def render(r):
        p = r["python3"]
        print(f"python3        {p['path'] if p else '(none on PATH)'}"
              + (f"  → {p.get('version', 'BROKEN')}" if p else ""))
        print(f"pip3           {r['pip3'] or '(none)'}")
        print(f"  runs on      {r['pip3_interpreter'] or '?'}"
              + ("" if r["pip3_matches_python3"] else "   ⚠ not the same as python3"))
        print(f"active venv    {r['virtual_env'] or '(none)'}")
        print(f"singine runs   {r['launcher']['python'] or '?'}   ({r['launcher']['path']})")
        print(f"default        {r['default'] or '(unset — singine py use 3.12)'}")
        print(f"pip guard      {'on' if r['guard']['on'] else 'off'}")
        for k, v in r["python_env_vars"].items():
            print(f"env            {k}={v}")
    _emit(rep, args.json, render)
    return 0


def cmd_doctor(args) -> int:
    issues: List[Dict] = []

    def issue(level, what, fix):
        issues.append({"level": level, "issue": what, "fix": fix})

    rep = _which_report()
    p = rep["python3"]
    if not p:
        issue("error", "no python3 on PATH", "brew install python@3.12")
    elif not p.get("ok"):
        issue("error", f"python3 on PATH is broken: {p['path']} ({p.get('error')})",
              "remove its PATH entry from your shell profile (already done? open a new shell)")
    else:
        if p["eol"]["eol"]:
            issue("warn", f"python3 on PATH is end-of-life ({p['version']}, {p['path']})",
                  "put a supported Python first on PATH, or always use venvs")
        if tuple(p["major_minor"]) < MIN_SINGINE:
            issue("warn", f"python3 on PATH is {p['version']}; singine needs ≥ 3.11",
                  "singine py launcher --python 3.12   (singine then ignores PATH)")
    if rep["pip3"] and not rep["pip3_matches_python3"]:
        issue("warn", f"pip3 ({rep['pip3']}) installs for {rep['pip3_interpreter']}, not python3",
              "use `python3 -m pip` or `singine py venv pip NAME -- ...`, never bare pip3")
    if not rep["guard"]["on"]:
        issue("warn", "pip may install into global interpreters", "singine py guard on")
    lp = rep["launcher"]["python"]
    if LAUNCHER_PATH.exists():
        if not lp:
            issue("error", f"cannot tell which Python {LAUNCHER_PATH} runs on",
                  "singine py launcher --python 3.12")
        else:
            li = probe(lp)
            if not li.get("ok"):
                issue("error", f"singine launcher Python is broken: {lp}",
                      "singine py launcher --python 3.12")
            elif tuple(li["major_minor"]) < MIN_SINGINE:
                issue("warn", f"singine runs on {li['version']}", "singine py launcher --python 3.12")
            tok = _launcher_exec_token()
            if lp and os.sep not in tok:
                issue("warn", "singine launcher uses bare `python3` (whatever PATH says)",
                      "singine py launcher --python 3.12")
            elif "/opt/python@3/" in tok:
                issue("warn", f"singine launcher uses Homebrew's floating python@3 alias ({tok}); "
                              "it changes minor version on every brew upgrade",
                      "singine py launcher --python 3.12   (or --venv singine)")
    path_real = os.path.realpath(p["path"]) if p else None
    for i in discover():
        if i["realpath"] == path_real:
            continue  # already reported above
        if not i.get("ok"):
            issue("warn", f"broken interpreter: {i['path']} ({i.get('error')})",
                  "uninstall it, or remove the stale links pointing at it")
        elif i["eol"]["eol"] and i["source"] not in ("apple",):
            issue("info", f"end-of-life interpreter installed: {i['version']} {i['path']}",
                  "remove it unless something still depends on it")
    for v in list_venvs():
        if not v["ok"]:
            issue("error", f"venv {v['name']} is broken (base {v['base']} gone?)",
                  f"singine py venv create {v['name']} --force --python 3.12")
    if not default_python():
        issue("info", "no default interpreter set", "singine py use 3.12")

    def render(items):
        if not items:
            print("✓ python environment is under control")
            return
        for it in items:
            mark = {"error": "✗", "warn": "!", "info": "·"}[it["level"]]
            print(f"{mark} {it['issue']}\n    fix: {it['fix']}")
    _emit(issues, args.json, render)
    return 1 if any(i["level"] in ("error", "warn") for i in issues) else 0


def _launcher_exec_token() -> str:
    try:
        for line in LAUNCHER_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("exec "):
                return line.split()[1]
    except OSError:
        pass
    return ""


def cmd_use(args) -> int:
    info = resolve_spec(args.spec)
    cfg = load_config()
    cfg["default"] = info["path"]
    save_config(cfg)
    print(f"default interpreter → {info['path']} ({info['version']}, {info['source']})")
    print("used by: singine py venv create (when --python is omitted)")
    return 0

# ── pip guard ────────────────────────────────────────────────────────────────


def _guard_state() -> Dict:
    cp = configparser.ConfigParser()
    try:
        cp.read(PIP_CONF, encoding="utf-8")
    except configparser.Error:
        pass
    file_on = cp.get("global", "require-virtualenv", fallback="false").lower() in ("true", "1", "yes")
    env_on = os.environ.get("PIP_REQUIRE_VIRTUALENV", "").lower() in ("true", "1", "yes")
    return {"on": file_on or env_on, "file": str(PIP_CONF), "file_on": file_on, "env_on": env_on}


def cmd_guard(args) -> int:
    if args.state == "status":
        s = _guard_state()
        print(f"pip require-virtualenv: {'on' if s['on'] else 'off'}"
              f"  (file {s['file']}: {s['file_on']}, env PIP_REQUIRE_VIRTUALENV: {s['env_on']})")
        return 0
    cp = configparser.ConfigParser()
    if PIP_CONF.exists():
        cp.read(PIP_CONF, encoding="utf-8")
    if not cp.has_section("global"):
        cp.add_section("global")
    if args.state == "on":
        cp.set("global", "require-virtualenv", "true")
    else:
        cp.remove_option("global", "require-virtualenv")
    PIP_CONF.parent.mkdir(parents=True, exist_ok=True)
    with PIP_CONF.open("w", encoding="utf-8") as fh:
        cp.write(fh)
    print(f"pip require-virtualenv {args.state} ({PIP_CONF})")
    if args.state == "on":
        print("pip now refuses to install unless a virtualenv is active.\n"
              "One-off override: PIP_REQUIRE_VIRTUALENV=false pip install ...")
    return 0

# ── launcher ─────────────────────────────────────────────────────────────────


def cmd_launcher(args) -> int:
    if not (args.python or args.venv):
        print(f"{LAUNCHER_PATH} runs: {_launcher_exec_token() or '?'}")
        pinned = load_config().get("launcher")
        print(f"pinned in {CONFIG_PATH}: {pinned or '(nothing — singine install would write bare python3)'}")
        return 0
    spec = f"venv:{args.venv}" if args.venv else args.python
    info = resolve_spec(spec)
    if tuple(info["major_minor"]) < MIN_SINGINE and not args.force:
        raise SystemExit(f"singine py: {info['version']} < 3.11; pass --force to pin it anyway")
    # check singine actually imports on it before switching
    repo_root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(repo_root))
    chk = subprocess.run([info["path"], "-c", "import singine.command"],
                         capture_output=True, text=True, env=env, timeout=60)
    if chk.returncode != 0:
        last = (chk.stderr.strip().splitlines() or ["?"])[-1]
        msg = f"singine does not import on {info['path']}: {last}"
        if not args.force:
            hint = (f"\n  install its deps into a venv first:\n"
                    f"    singine py venv create singine --python {info['version'].rsplit('.', 1)[0]} -e {repo_root}\n"
                    f"    singine py launcher --venv singine")
            raise SystemExit("singine py: " + msg + hint)
        print("warning: " + msg, file=sys.stderr)
    if args.dry_run:
        print(f"would pin {LAUNCHER_PATH} → {info['path']}")
        return 0
    cfg = load_config()
    cfg["launcher"] = info["path"]
    save_config(cfg)
    from .command import install_launcher  # regenerates from the canonical template
    target = install_launcher(LAUNCHER_PATH.parent.parent)
    print(f"{target} now runs {info['path']} ({info['version']})")
    print(f"pinned in {CONFIG_PATH}; `make install` keeps this pin")
    return 0

# ── venv commands ────────────────────────────────────────────────────────────


def cmd_venv_create(args) -> int:
    d = VENV_ROOT / args.name
    if d.exists():
        if not args.force:
            raise SystemExit(f"singine py: venv {args.name!r} exists ({d}); use --force to rebuild")
        shutil.rmtree(d)
    if args.python:
        base = resolve_spec(args.python)
    elif default_python():
        base = resolve_spec(default_python())
    else:
        raise SystemExit("singine py: say which Python: --python 3.12 (or set one: singine py use 3.12)")
    if base["eol"]["eol"] and not args.force:
        raise SystemExit(f"singine py: {base['version']} is end-of-life; pass --force to use it anyway")
    VENV_ROOT.mkdir(parents=True, exist_ok=True)
    rc = _run([base["path"], "-m", "venv", "--upgrade-deps", str(d)])
    if rc != 0:
        return rc
    meta = {
        "created": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "base_python": base["path"],
        "base_version": base["version"],
        "requirements": [str(Path(r).resolve()) for r in args.requirement],
        "editable": [str(Path(e).resolve()) for e in args.editable],
    }
    (d / VENV_META).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    py = str(venv_python(d))
    for r in args.requirement:
        rc = _run([py, "-m", "pip", "install", "-r", r])
        if rc != 0:
            return rc
    for e in args.editable:
        rc = _run([py, "-m", "pip", "install", "-e", e])
        if rc != 0:
            return rc
    print(f"\nvenv {args.name} ready: {d} (Python {base['version']})")
    print(f"  activate: eval \"$(singine py venv activate {args.name})\"")
    return 0


def cmd_venv_list(args) -> int:
    rows = list_venvs()

    def render(rows):
        if not rows:
            print(f"no venvs in {VENV_ROOT}  (create one: singine py venv create NAME --python 3.12)")
            return
        print(f"{'NAME':<18} {'PYTHON':<9} {'STATUS':<8} BASE")
        for r in rows:
            st = "ok" if r["ok"] else "BROKEN"
            print(f"{r['name']:<18} {r['version']:<9} {st:<8} {r['base']}")
    _emit(rows, args.json, render)
    return 0


def cmd_venv_rm(args) -> int:
    d = _need_venv(args.name)
    if not args.yes:
        raise SystemExit(f"singine py: this deletes {d}; re-run with --yes")
    if os.environ.get("VIRTUAL_ENV") == str(d):
        raise SystemExit("singine py: that venv is active in this shell; run `deactivate` first")
    shutil.rmtree(d)
    print(f"removed {d}")
    return 0


def cmd_venv_activate(args) -> int:
    d = _need_venv(args.name)
    # stdout is meant for eval; keep it to the one line
    print(f"source {d / 'bin' / 'activate'}")
    return 0


def _strip_dashdash(argv: List[str]) -> List[str]:
    return argv[1:] if argv and argv[0] == "--" else argv


def cmd_venv_run(args) -> int:
    d = _need_venv(args.name)
    cmd = _strip_dashdash(args.cmd)
    if not cmd:
        raise SystemExit("singine py: nothing to run (singine py venv run NAME -- CMD ...)")
    env = dict(os.environ, VIRTUAL_ENV=str(d),
               PATH=f"{d / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    env.pop("PYTHONHOME", None)
    return subprocess.run(cmd, env=env).returncode


def cmd_venv_pip(args) -> int:
    d = _need_venv(args.name)
    return _run([str(venv_python(d)), "-m", "pip", *_strip_dashdash(args.pip_args)])


def cmd_venv_freeze(args) -> int:
    d = _need_venv(args.name)
    out = subprocess.run([str(venv_python(d)), "-m", "pip", "freeze", "--exclude-editable"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.stderr.write(out.stderr)
        return out.returncode
    if args.output:
        Path(args.output).write_text(out.stdout, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        sys.stdout.write(out.stdout)
    return 0

# ── Parser ───────────────────────────────────────────────────────────────────


def add_py_parser(sub: argparse._SubParsersAction) -> None:
    """Register `singine py`."""
    py = sub.add_parser("py", help="Manage Python interpreters, virtual environments and pip",
                        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    py.set_defaults(func=lambda a: (py.print_help(), 1)[1])
    ps = py.add_subparsers(dest="py_command")

    p = ps.add_parser("list", help="List every Python interpreter on this machine")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = ps.add_parser("which", help="Show what python3, pip3 and singine resolve to")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_which)

    p = ps.add_parser("doctor", help="Find problems; exit 1 if any warnings/errors")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = ps.add_parser("use", help="Set singine's default interpreter (version or path)")
    p.add_argument("spec", help='e.g. 3.12, /usr/local/opt/python@3.12/bin/python3.12')
    p.set_defaults(func=cmd_use)

    p = ps.add_parser("guard", help="Make pip refuse installs outside a virtualenv")
    p.add_argument("state", choices=["on", "off", "status"], nargs="?", default="status")
    p.set_defaults(func=cmd_guard)

    p = ps.add_parser("launcher", help="Show or pin the interpreter ~/.local/bin/singine runs on")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--python", metavar="SPEC")
    g.add_argument("--venv", metavar="NAME")
    p.add_argument("--force", action="store_true", help="pin even if old or singine fails to import")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_launcher)

    v = ps.add_parser("venv", help="Create and use named virtual environments")
    v.set_defaults(func=lambda a: (v.print_help(), 1)[1])
    vs = v.add_subparsers(dest="venv_command")

    p = vs.add_parser("create", help="Create a venv (pip/setuptools upgraded)")
    p.add_argument("name")
    p.add_argument("--python", metavar="SPEC", help="version or path (default: singine py use)")
    p.add_argument("-r", "--requirement", action="append", default=[], metavar="FILE")
    p.add_argument("-e", "--editable", action="append", default=[], metavar="PATH")
    p.add_argument("--force", action="store_true", help="rebuild if it exists; allow EOL Python")
    p.set_defaults(func=cmd_venv_create)

    p = vs.add_parser("list", help="List venvs and whether their base Python still exists")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_venv_list)

    p = vs.add_parser("rm", help="Delete a venv")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_venv_rm)

    p = vs.add_parser("activate", help='Print activation line: eval "$(singine py venv activate NAME)"')
    p.add_argument("name")
    p.set_defaults(func=cmd_venv_activate)

    p = vs.add_parser("run", help="Run a command inside a venv without activating it")
    p.add_argument("name")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_venv_run)

    p = vs.add_parser("pip", help="Run pip inside a venv (never global)")
    p.add_argument("name")
    p.add_argument("pip_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_venv_pip)

    p = vs.add_parser("freeze", help="pip freeze a venv (optionally to a file)")
    p.add_argument("name")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_venv_freeze)
