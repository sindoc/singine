"""singine tools langlearning: the CEFR planner, with its students in students.db.

DIR holds the planner: site/ is served, and students.db lies next to it, so it is
never served as a file. The page reads and writes students through /api/students.

    singine tools langlearning start [--dir DIR] [--port 8460]
    singine tools langlearning status | stop

Standard library only. It also runs where the whole command line does not
(Windows has no `pwd`): python -m singine.langlearning start --dir DIR
"""

import argparse
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from contextlib import closing
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8460
SKILLS = {"L": "listening", "R": "reading", "S": "speaking", "W": "writing"}
LEVELS = ("Pre-A1", "A1", "A2", "A2+", "B1", "B1+", "B2", "B2+", "C1", "C2")
STUDENT = re.compile(r"/api/students/([A-Za-z0-9_-]{1,64})")
MOST = 256 * 1024        # bytes in one student

SCHEMA = """
CREATE TABLE IF NOT EXISTS students (
  id        TEXT PRIMARY KEY,
  name      TEXT NOT NULL,
  listening TEXT NOT NULL,
  reading   TEXT NOT NULL,
  speaking  TEXT NOT NULL,
  writing   TEXT NOT NULL,
  updated   INTEGER NOT NULL        -- milliseconds since 1970
);
CREATE TABLE IF NOT EXISTS goals (  -- the can-do statements ticked for a student
  student    TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
  descriptor INTEGER NOT NULL,      -- "n" in descriptors.json
  PRIMARY KEY (student, descriptor)
);
"""


# ── students.db ──────────────────────────────────────────────────────────────

class Students:
    def __init__(self, path: Path):
        self.path = path
        with closing(self._open()) as db:
            db.executescript(SCHEMA)

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def all(self) -> dict:
        """{id: {name, lv: {L, R, S, W}, ok: {descriptor: 1}, updated}}, as the page keeps them."""
        with closing(self._open()) as db, db:
            db.execute("BEGIN")                         # both tables as they were at one moment
            found = {row[0]: {"name": row[1], "lv": dict(zip(SKILLS, row[2:6])), "ok": {}, "updated": row[6]}
                     for row in db.execute("SELECT id, name, listening, reading, speaking, writing, updated"
                                           " FROM students ORDER BY name")}
            for student, descriptor in db.execute("SELECT student, descriptor FROM goals"):
                found[student]["ok"][str(descriptor)] = 1
        return found

    def put(self, key: str, body, only_new: bool = False) -> bool:
        """Save one student whole. With only_new, one that is there already is left alone."""
        name, levels, goals, updated = checked(body)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if only_new and db.execute("SELECT 1 FROM students WHERE id = ?", (key,)).fetchone():
                return False
            db.execute("INSERT INTO students VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                       " name = excluded.name, listening = excluded.listening, reading = excluded.reading,"
                       " speaking = excluded.speaking, writing = excluded.writing, updated = excluded.updated",
                       (key, name, *levels, updated))
            db.execute("DELETE FROM goals WHERE student = ?", (key,))
            db.executemany("INSERT INTO goals VALUES (?, ?)", [(key, n) for n in goals])
        return True

    def delete(self, key: str) -> None:
        with closing(self._open()) as db, db:
            db.execute("DELETE FROM students WHERE id = ?", (key,))


def checked(body) -> tuple:
    """What the page sent, or ValueError."""
    if not isinstance(body, dict):
        raise ValueError("a student is an object")
    name, lv, ok = body.get("name"), body.get("lv"), body.get("ok", {})
    updated = body.get("updated", 0)
    if not isinstance(name, str) or len(name) > 200:
        raise ValueError("name")
    if not isinstance(lv, dict) or any(lv.get(k) not in LEVELS for k in SKILLS):
        raise ValueError("levels")
    if not isinstance(ok, dict) or not all(re.fullmatch(r"[0-9]{1,6}", n) for n in ok):
        raise ValueError("goals")
    if type(updated) is not int or not 0 <= updated < 2 ** 53:
        raise ValueError("updated")
    return name, [lv[k] for k in SKILLS], sorted({int(n) for n, ticked in ok.items() if ticked}), updated


# ── server ───────────────────────────────────────────────────────────────────

class Handler(SimpleHTTPRequestHandler):
    server_version = "singine"
    timeout = 30
    # Windows takes these from the registry, which may say text/plain
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript",
                      ".json": "application/json", ".css": "text/css", ".html": "text/html; charset=utf-8"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(args[2].site), **kwargs)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def log_request(self, code="-", size="-") -> None:
        pass                                            # errors only

    def _json(self, code: int, value) -> None:
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self, change: bool = False) -> bool:
        """Only pages of this server may ask: no other name for this PC, no other site's page."""
        port = self.server.server_port
        origins = [f"http://localhost:{port}", f"http://127.0.0.1:{port}"]
        host, origin = self.headers.get("Host", ""), self.headers.get("Origin")
        if f"http://{host}" in origins and (origin in origins or (origin is None and not change)):
            return True
        self.close_connection = True
        self._json(403, {"error": "forbidden"})
        return False

    def do_GET(self) -> None:
        if not self._allowed():
            return
        if self.path == "/api/status":
            return self._json(200, {"app": "langlearning", "students": len(self.server.students.all())})
        if self.path == "/api/students":
            return self._json(200, self.server.students.all())
        super().do_GET()

    def do_HEAD(self) -> None:
        if self._allowed():
            super().do_HEAD()

    def list_directory(self, path):
        self.send_error(404)

    def do_PUT(self) -> None:
        found = STUDENT.fullmatch(self.path)
        if not self._allowed(change=True):
            return
        size = self.headers.get("Content-Length", "")
        if not found or not re.fullmatch(r"[0-9]{1,9}", size) or int(size) > MOST:
            self.close_connection = True
            return self._json(400, {"error": "bad request"})
        try:
            new = self.server.students.put(found[1], json.loads(self.rfile.read(int(size))),
                                           only_new=self.headers.get("If-None-Match") == "*")
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        self._json(200, {"saved": new})

    def do_DELETE(self) -> None:
        if not self._allowed(change=True):
            return
        found = STUDENT.fullmatch(self.path)
        if not found:
            return self._json(404, {"error": "not found"})
        self.server.students.delete(found[1])
        self._json(200, {"deleted": True})

    def do_POST(self) -> None:
        """/api/stop, with the token in the state file: `singine tools langlearning stop`."""
        given = self.headers.get("Authorization", "").encode()
        if self.path != "/api/stop" or not hmac.compare_digest(given, b"Bearer " + self.server.token.encode()):
            return self._json(403, {"error": "forbidden"})
        self._json(200, {"stopping": True})
        threading.Thread(target=self.server.shutdown).start()


class Server(ThreadingHTTPServer):
    request_queue_size = 128     # a page asks for many files at once; with the usual 5, some are refused
    daemon_threads = False                              # a save under way is finished before the end
    allow_reuse_address = os.name != "nt"               # on Windows it would let two servers share the port

    def __init__(self, folder: Path, port: int, token: str):
        self.site, self.token = folder / "site", token
        super().__init__(("127.0.0.1", port), Handler)
        try:
            self.students = Students(folder / "students.db")
        except BaseException:
            self.server_close()
            raise


# ── commands ─────────────────────────────────────────────────────────────────

def state_file(folder: Path) -> Path:
    return folder / ".langlearning.json"


def ask(port: int, path: str, token: str = None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST" if token else "GET",
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with direct.open(request, timeout=5) as answer:
        return json.load(answer)


def running(folder: Path):
    """The state of this folder's server and what it answers, or None."""
    try:
        state = json.loads(state_file(folder).read_text(encoding="utf-8"))
        answer = ask(state["port"], "/api/status")
        return {**state, **answer} if answer.get("app") == "langlearning" else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def folder_of(args) -> Path:
    given = args.dir or os.environ.get("SINGINE_LANGLEARNING")
    if not given:
        sys.exit("langlearning: say where the planner is: --dir DIR, or SINGINE_LANGLEARNING")
    folder = Path(given).resolve()
    if not (folder / "site" / "index.html").is_file():
        sys.exit(f"langlearning: there is no site/index.html in {folder}")
    return folder


def show(folder: Path, now: dict) -> None:
    print(f"Language learning  running on http://localhost:{now['port']}/\n"
          f"  students         {now['students']}, in {folder / 'students.db'}")


def cmd_start(args) -> int:
    folder = folder_of(args)
    if args.foreground:
        return serve(folder, args.port)
    now = running(folder)
    if not now:
        command = [sys.executable, "-m", "singine.langlearning", "start", "--foreground",
                   "--dir", str(folder), "--port", str(args.port)]
        repo = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [repo, os.environ.get("PYTHONPATH")]))}
        apart = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} \
            if os.name == "nt" else {"start_new_session": True}
        log = folder / "langlearning.log"
        with open(log, "w", encoding="utf-8") as out:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env,
                                     cwd=folder, **apart)
        until = time.monotonic() + 20
        while not (now := running(folder)):
            if child.poll() is not None or time.monotonic() > until:
                if child.poll() is None:
                    child.terminate()
                print(f"langlearning: did not start\n{log.read_text(encoding='utf-8').strip()}", file=sys.stderr)
                return 1
            time.sleep(0.1)
    show(folder, now)
    if not args.no_browser:
        webbrowser.open(f"http://localhost:{now['port']}/")
    return 0


def serve(folder: Path, port: int) -> int:
    token = secrets.token_urlsafe(32)
    try:
        server = Server(folder, port, token)
    except OSError as exc:
        sys.exit(f"langlearning: cannot serve on port {port}: {exc}")
    state = state_file(folder)
    try:
        state.unlink(missing_ok=True)
        with open(os.open(state, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump({"port": server.server_port, "token": token}, f)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.unlink(missing_ok=True)
    return 0


def cmd_status(args) -> int:
    folder = folder_of(args)
    now = running(folder)
    if not now:
        print("Language learning  not running; start it with: singine tools langlearning start")
        return 1
    show(folder, now)
    return 0


def cmd_stop(args) -> int:
    folder = folder_of(args)
    now = running(folder)
    if not now:
        print("Language learning  not running")
        return 0
    ask(now["port"], "/api/stop", now["token"])
    until = time.monotonic() + 15
    while state_file(folder).exists():
        if time.monotonic() > until:
            print("langlearning: still stopping", file=sys.stderr)
            return 1
        time.sleep(0.1)
    print("Language learning  stopped; the students are kept in students.db")
    return 0


def add_langlearning_commands(parser) -> None:
    sub = parser.add_subparsers(dest="langlearning_command", required=True)
    for name, func, words in (("start", cmd_start, "Start it, if it is not running, and open it"),
                              ("stop", cmd_stop, "Stop it; the students are kept"),
                              ("status", cmd_status, "Say whether it is running; exit status 1 if not")):
        p = sub.add_parser(name, help=words)
        p.add_argument("--dir", help="Folder with site/ and students.db (default: $SINGINE_LANGLEARNING)")
        if name == "start":
            p.add_argument("--port", type=int, default=PORT, help=f"HTTP port (default: {PORT})")
            p.add_argument("--no-browser", action="store_true", help="Do not open the browser")
            p.add_argument("--foreground", action="store_true", help="Serve here until Ctrl-C")
        p.set_defaults(func=func)


def add_tools_parser(sub) -> None:
    tools = sub.add_parser("tools", help="Small local applications: langlearning")
    tools_sub = tools.add_subparsers(dest="tool", required=True)
    add_langlearning_commands(tools_sub.add_parser(
        "langlearning", help="The CEFR planner, with its students in students.db"))


def main() -> int:
    parser = argparse.ArgumentParser(prog="singine tools langlearning")
    add_langlearning_commands(parser)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
