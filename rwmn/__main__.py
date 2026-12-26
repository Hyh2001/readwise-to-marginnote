"""Local command line and per-user launchd management."""
import argparse
import fcntl
import getpass
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile

from .api import MarginNote, Problem, Reader, identifier, loopback
from .sync import Sync, database, import_one, register

HOME = Path.home() / "Library" / "Application Support" / "rwmn"
LABEL = "local.rwmn.sync"
PLIST = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")


def save_private(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(contents)
    os.replace(temp.name, path)


def clients(path):
    cfg = {}
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise Problem("Config must be private (chmod 600)")
        cfg = json.loads(path.read_text())
    if not isinstance(cfg, dict):
        raise Problem("Invalid configuration")
    reader = os.getenv("READWISE_TOKEN") or cfg.get("reader")
    token = os.getenv("MARGINNOTE_TOKEN") or cfg.get("token")
    url = os.getenv("MARGINNOTE_URL") or cfg.get("url")
    if not all(isinstance(v, str) and v and v.isascii() and v.isprintable()
               for v in (reader, token)):
        raise Problem("Missing or invalid tokens. Run rwmn configure")
    return Reader(reader), MarginNote(url, token)


def plist(home):
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "rwmn", "sync"],
        "WorkingDirectory": str(Path(__file__).resolve().parent.parent),
        "RunAtLoad": True,
        "StartInterval": 300,
        "ProcessType": "Background",
        "Umask": 0o077,
        "StandardErrorPath": str(home / "errors.log"),
    })


def service(install):
    if sys.platform != "darwin":
        raise Problem("LaunchAgents require macOS")
    domain = f"gui/{os.getuid()}"
    if PLIST.exists():
        if plistlib.loads(PLIST.read_bytes()).get("Label") != LABEL:
            raise Problem("Unrelated LaunchAgent at destination")
        target = f"{domain}/{LABEL}"
        if subprocess.run(["/bin/launchctl", "print", target],
                          capture_output=True).returncode == 0:
            subprocess.run(["/bin/launchctl", "bootout", target], check=True)
        PLIST.unlink()
    if install:
        save_private(PLIST, plist(HOME))
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(PLIST)], check=True)


def parser():
    root = argparse.ArgumentParser(prog="rwmn")
    sub = root.add_subparsers(dest="cmd", required=True)
    for cmd in ("configure", "doctor", "status", "enable", "disable"):
        sub.add_parser(cmd)
    sub.add_parser("search").add_argument("term")
    linking = sub.add_parser("link")
    linking.add_argument("reader_id")
    linking.add_argument("book_id")
    listing = sub.add_parser("list")
    listing.add_argument("--tag", default="to-marginnote")
    transfer = sub.add_parser("import")
    group = transfer.add_mutually_exclusive_group(required=True)
    group.add_argument("--id", action="append")
    group.add_argument("--tag")
    transfer.add_argument("--reopen", action="store_true")
    restore = sub.add_parser("reimport", help="restore a missing document or reopen a pending import")
    restore.add_argument("--id", required=True)
    sync = sub.add_parser("sync")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--retry", action="store_true", help="also retry unmatched/rejected passages")
    sync.add_argument("--id")
    return root


def run(args, db):
    path = HOME / "config.json"
    if args.cmd == "configure":
        if not sys.stdin.isatty():
            raise Problem("Run configure in an interactive terminal")
        url = loopback(input("Local MarginNote bridge URL with port: ").strip())
        data = {"url": url, "reader": getpass.getpass("Readwise token: ").strip(),
                "token": getpass.getpass("MarginNote bearer token: ").strip()}
        if not all(data.values()):
            raise Problem("No empty credentials allowed")
        save_private(path, json.dumps(data).encode())
        return 0
    if args.cmd == "status":
        for row in db.execute("SELECT * FROM docs"):
            state = "missing" if row["missing"] else row["book"] or "pending"
            print(row["reader"], state, row["filename"])
        for row in db.execute("SELECT stage, count(*) FROM highlights GROUP BY stage"):
            print(*row)
        for row in db.execute("""SELECT reader,note,stage FROM highlights
                                WHERE stage NOT IN ('synced','existing')"""):
            print(*row)
        return 0
    if args.cmd == "disable":
        service(False)
        return 0
    if args.cmd == "enable":
        if not path.exists() or any(os.getenv(k) for k in (
                "MARGINNOTE_URL", "MARGINNOTE_TOKEN", "READWISE_TOKEN")):
            raise Problem("Use configure and unset token/URL overrides before enabling launchd")
    reader, mn = clients(path)
    if args.cmd in ("doctor", "enable"):
        reader.call("list", query={"limit": 1})
        mn.call("/status")
        mn.search("rwmn-connectivity-check")
        print("Reader and MarginNote responded. Run sync --dry-run to test linked documents.")
        if args.cmd == "enable":
            service(True)
        return 0
    if args.cmd == "list":
        for row in reader.selected(args.tag):
            print(identifier(row["id"]), row["category"], json.dumps(row.get("title")))
    elif args.cmd == "search":
        for row in mn.search(args.term):
            print(identifier(row.get("bookmd5")), json.dumps(row.get("title")))
    elif args.cmd == "link":
        register(db, mn, identifier(args.reader_id), args.book_id)
        print("linked", args.reader_id)
    elif args.cmd == "reimport":
        state = import_one(db, HOME / "files", reader, mn, args.id, reimport=True)
        print(args.id, state)
    elif args.cmd == "import":
        ids = args.id or [row["id"] for row in reader.selected(args.tag)]
        errors = 0
        for rid in dict.fromkeys(ids):
            rid = identifier(rid)
            try:
                state = import_one(db, HOME / "files", reader, mn, rid, args.reopen)
                print(rid, state)
            except (Problem, subprocess.CalledProcessError) as exc:
                errors += 1
                print(rid, "Import failed:", exc if isinstance(exc, Problem) else "open failed",
                      file=sys.stderr)
        return int(bool(errors))
    elif args.cmd == "sync":
        stats = Sync(db, reader, mn, args.dry_run).run(args.retry, args.id)
        print(json.dumps(stats, sort_keys=True))
        if any(stats.get(k) for k in ("errors", "truncated", "card_unavailable", "text_unavailable")):
            print("Incomplete sync", json.dumps(stats), file=sys.stderr)
            return 1
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    previous = os.umask(0o077)
    try:
        HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
        if HOME.stat().st_mode & 0o077:
            raise Problem("The rwmn state directory must have permissions 700")
        with (HOME / "run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            db = database(HOME)
            try:
                return run(args, db)
            finally:
                db.close()
    except BlockingIOError:
        print("Another rwmn command is running", file=sys.stderr)
    except Problem as exc:
        print(exc, file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError,
            KeyError, TypeError, EOFError) as exc:
        print("Local command failed:", type(exc).__name__, file=sys.stderr)
    finally:
        os.umask(previous)
    return 1


if __name__ == "__main__":
    sys.exit(main())
