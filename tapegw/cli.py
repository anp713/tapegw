"""tapegw command line: `serve` runs the gateway, the other commands talk to its admin API."""
from __future__ import annotations

from . import __version__

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .config import load_config


def _admin(args, method: str, path: str, params: dict = None, timeout: float = 60):
    cfg = load_config(args.config)
    host, _, port = cfg.admin_listen.rpartition(":")
    url = f"http://{host or '127.0.0.1'}:{port}{path}" + (("?" + urlencode(params)) if params else "")
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:
            return {"error": f"HTTP {e.code}"}
    except urllib.error.URLError as e:
        sys.exit(f"cannot reach the gateway admin API at {url}: {e.reason}")


def _gib(n) -> str:
    return f"{n / 1024**3:,.1f} GiB"


def cmd_serve(args):
    from .gateway import Gateway
    from .s3server import start_servers
    cfg = load_config(args.config)
    if not cfg.drives:
        sys.exit("no [[drive]] sections in the config")
    from . import logs
    logs.setup(cfg, getattr(logging, args.log_level.upper()))
    # one gateway per library: a second copy must stop before it touches the changer
    import fcntl
    os.makedirs(cfg.state_dir, exist_ok=True)
    lockf = open(os.path.join(cfg.state_dir, "tapegw.lock"), "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lockf.seek(0)
        sys.exit(f"another tapegw is already running with this config (pid {lockf.read().strip() or '?'}); "
                 f"stop it first (systemctl stop tapegw, or Ctrl+C in its terminal)")
    lockf.seek(0)
    lockf.truncate()
    lockf.write(str(os.getpid()))
    lockf.flush()
    gw = Gateway(cfg)
    sup = None
    if cfg.s3_frontend == "versitygw" and cfg.versitygw_bin:
        from .supervisor import VersityGW
        sup = VersityGW(cfg)
        try:
            sup.check()
        except RuntimeError as e:
            sys.exit(f"cannot run versitygw: {e}")
    try:
        s3, admin = start_servers(gw)          # bind the ports before the library is touched
    except OSError as e:
        sys.exit(f"cannot open the S3/admin ports ({e}); is another program using {cfg.listen} or {cfg.admin_listen}?")
    if sup is not None:
        sup.start()                            # S3 is served by versitygw from here on
        gw.frontend = sup
    gw.start()
    front = f"unix:{cfg.backend_socket} (for versitygw)" if cfg.s3_frontend == "versitygw" else cfg.listen
    logging.getLogger("tapegw").info("S3 backend on %s, admin on %s", front, cfg.admin_listen)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    logging.getLogger("tapegw").info("shutting down: unmounting tapes")
    if sup is not None:
        sup.stop()                             # no new S3 requests while the tapes are unmounted
    s3.shutdown()
    admin.shutdown()
    gw.stop()


def cmd_status(args):
    s = _admin(args, "GET", "/status")
    print(f"version        {s.get('version', 'unknown')} (running)"
          + (f", {__version__} installed: restart tapegw" if s.get("version") not in (None, __version__) else ""))
    if s.get("catalog"):
        print(f"catalog        {s['catalog']}")
    print(f"objects        {s['objects']:,}  ({_gib(s['bytes'])})")
    print(f"disk cache     {_gib(s['cache_bytes'])} of {_gib(s['cache_max_bytes'])}")
    print(f"staged (not yet {s['copies']}x on tape)  {s['staged_objects']:,} objects, {_gib(s['staged_bytes'])}")
    ra = s.get("recalls_readahead", 0)
    print(f"recalls pending {s['recalls_pending']}" + (f" (+{ra} read ahead)" if ra else "") +
          f";  writing to: {s['migrating_to'] or '-'}")
    v = s.get("versitygw")
    if v is not None:
        state = f"running, pid {v['pid']}, up {v['uptime_s']} s" if v["running"] else "NOT RUNNING"
        print(f"S3 (versitygw) {v['listen']}: {state}; restarts {v['restarts']}")
    elif s.get("s3_frontend") == "versitygw":
        print("S3             versitygw, separate service")
    for d in s["drives"]:
        print(f"  drive {d['drive']}: {d['barcode'] or 'empty':10} mounted={d['mounted']} busy={d['busy']}")


def cmd_flush(args):
    print(_admin(args, "POST", "/flush"))


def _day(t) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "-"


def cmd_tapes_list(args):
    r = _admin(args, "GET", "/tapes")
    print(f"{'BARCODE':10} {'COPY':6} {'STATE':8} {'WRITTEN':>12} {'DEAD':>12} {'OBJECTS':>9}  {'VERIFIED':10}  LOCATION")
    for t in sorted(r["tapes"], key=lambda t: (t.get("copy_set") or 99, t["barcode"])):
        if t["state"] == "offsite":
            loc = "offsite: " + (t.get("location") or "?")
        else:
            loc = "in drive" if t["in_drive"] else ("in library" if t["in_library"] else "NOT IN LIBRARY")
        cs = f"copy{t['copy_set']}" if t.get("copy_set") else "-"
        print(f"{t['barcode']:10} {cs:6} {t['state']:8} {_gib(t['written_bytes']):>12} {_gib(t['dead_bytes']):>12} "
              f"{t['objects']:>9}  {_day(t.get('verified')):10}  {loc}")
    if r["unregistered_in_library"]:
        print("\nin the library but not registered (use `tapes add`):", " ".join(r["unregistered_in_library"]))


def cmd_tapes_add(args):
    for bc in args.barcodes:
        r = _admin(args, "POST", "/tapes/add", {"barcode": bc, "formatted": "1" if args.formatted else "0"})
        print(bc, "->", r.get("error") or r)


def cmd_tapes_copyset(args):
    r = _admin(args, "POST", "/tapes/copyset", {"barcode": args.barcode, "set": str(args.set),
                                                "force": "1" if args.force else "0"})
    if "error" in r:
        sys.exit(r["error"])
    print(f"{r['barcode']}: copy set {r['copy_set'] or 'none'}")


def _job_line(j) -> str:
    p = j.get("progress") or {}
    prog = ""
    if "checked" in p:
        prog = f"  {p['checked']}/{p['objects']} read, {p['bad']} bad"
    elif "moved" in p:
        prog = f"  {p['moved']}/{p['objects']} moved, {p['failed']} failed"
    return f"{j['id']}  {j['action']:10} {j['barcode']:10} {j['state']:8}{prog}  {j['message']}"


def _maint(args, action, barcode, wait=False, **opts):
    params = {"action": action, "barcode": barcode}
    params.update({k: ("1" if v is True else "0" if v is False else v) for k, v in opts.items() if v is not None})
    r = _admin(args, "POST", "/maint", params, timeout=3600)
    if "error" in r:
        print(f"{barcode}: {r['error']}")
        return False
    if r["state"] in ("done", "failed"):
        print(_job_line(r))
        for e in r.get("errors", []):
            print("  error:", e)
        return r["state"] == "done"
    print(f"{barcode}: {action} queued as job {r['id']}" + ("" if wait else "  (tapegw jobs to follow it)"))
    if not wait:
        return True
    while True:
        time.sleep(10)
        j = _admin(args, "GET", "/maint", {"job": r["id"]})
        print("\r\033[K" + _job_line(j), end="", flush=True)
        if j["state"] in ("done", "failed"):
            print()
            for e in j.get("errors", []):
                print("  error:", e)
            return j["state"] == "done"


def cmd_tapes_maint(args):
    action = args.tcmd
    opts = {}
    if action == "export":
        opts = {"location": args.location, "force": args.force}
    elif action == "verify":
        opts = {"repair": args.repair}
    elif action == "reformat":
        if not args.yes:
            sys.exit("reformat erases the cartridges; add --yes")
        opts = {"confirm": True}
    barcodes = list(args.barcodes)
    if getattr(args, "all_new", False):
        barcodes += [t["barcode"] for t in _admin(args, "GET", "/tapes")["tapes"]
                     if t["state"] == "new" and t["in_library"] and t["barcode"] not in barcodes]
    if not barcodes:
        sys.exit("no cartridges given")
    ok = True
    for bc in barcodes:
        ok &= _maint(args, action, bc, wait=getattr(args, "wait", False), **opts)
    sys.exit(0 if ok else 1)


def cmd_tapes_offsite(args):
    r = _admin(args, "GET", "/maint/offsite-candidates")
    print(f"{'BARCODE':10} {'STATE':8} {'OBJECTS':>9} {'WRITTEN':>12}  OFFSITE?")
    for t in r["tapes"]:
        verdict = ("recommended" if t["recommended"] else "safe (not full yet)" if t["safe"] else
                   f"no: {t['sole_onsite_objects']} object(s) have no other copy in the library")
        print(f"{t['barcode']:10} {t['state']:8} {t['objects']:>9} {_gib(t['written_bytes']):>12}  {verdict}")


def _not_running(cfg):
    import fcntl
    lock = os.path.join(cfg.state_dir, "tapegw.lock")
    if os.path.exists(lock):
        with open(lock, "a+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                sys.exit("tapegw is running: stop it first (systemctl stop tapegw)")


def cmd_catalog_migrate(args):
    from .catalog_migrate import migrate
    cfg = load_config(args.config)
    _not_running(cfg)
    src = args.source or cfg.catalog_path
    if not os.path.exists(src):
        sys.exit(f"{src} does not exist")
    print(f"copying {src} -> PostgreSQL")
    counts = migrate(src, args.to)
    for t, n in counts.items():
        print(f"  {t:15} {n:>14,}")
    print("done. Now set in tapegw.toml:")
    print(f'  catalog_url = "{args.to}"')
    print("and start tapegw. The SQLite file stays as it is (remove catalog_url to go back).")


def cmd_catalog_info(args):
    from .catalog import Catalog
    cfg = load_config(args.config)
    _not_running(cfg)
    cat = Catalog(cfg.catalog_url or cfg.catalog_path)
    s = cat.stats(cfg.copies)
    print(f"catalog   {cat.describe()}")
    print(f"objects   {s['objects']:,}  ({_gib(s['bytes'])})")
    print(f"tapes     {len(cat.list_tapes(with_counts=False))}")
    cat.close()


def cmd_catalog_rebuild(args):
    from .catalog_rebuild import library_inventory, rebuild, scan_dir, scan_library
    cfg = load_config(args.config)
    _not_running(cfg)
    target = args.to or cfg.catalog_url or cfg.catalog_path
    renames = {}
    for r in args.rename or []:
        if "=" not in r:
            sys.exit(f"--rename takes OLD=NEW, not {r!r}")
        old, new = r.split("=", 1)
        renames[old] = new
    if args.from_dir:
        if not os.path.isdir(args.from_dir):
            sys.exit(f"{args.from_dir} is not a folder")
        scans = scan_dir(args.from_dir)
        print(f"read manifests of {len(scans)} cartridge(s) from {args.from_dir}")
        in_library = None if args.no_library else library_inventory(cfg)
    else:
        save = None if args.no_save else os.path.join(cfg.state_dir, "rebuild-manifests",
                                                      time.strftime("%Y%m%dT%H%M%S"))
        if save:
            print(f"copies of all manifests go to {save}")
        scans = scan_library(cfg, args.barcodes or None, save)
        in_library = library_inventory(cfg)
    if not any(s.manifests for s in scans.values()):
        sys.exit("no tapegw manifests found: nothing to rebuild")
    print(("dry run, nothing written. " if args.dry_run else "") + f"target catalog: {target}")
    res = rebuild(cfg, target, scans, renames, in_library, dry_run=args.dry_run)
    print(f"objects        {res.objects:>14,}  ({_gib(res.bytes)})")
    print(f"tape copies    {res.copies:>14,}")
    if res.single_copy:
        print(f"  with fewer than {cfg.copies} copies: {res.single_copy:,}" if res.single_copy > 0
              else "  (copy check skipped for the dry run)")
    print(f"older versions {res.superseded:>14,}  (replaced by a newer upload; their space counts as dead)")
    print(f"cached         {res.cached:>14,}  (still in the disk cache)")
    print(f"buckets        {', '.join(res.buckets)}")
    states = {}
    for bc, st in res.tapes.items():
        states.setdefault(st, []).append(bc)
    for st, bcs in sorted(states.items()):
        print(f"cartridges {st:8} {len(bcs):>3}: {' '.join(sorted(bcs))}")
    for bc, why in sorted(res.skipped.items()):
        print(f"not used: {bc}  {why}")
    if not args.dry_run:
        print("Deletions and bucket renames are not on tape: objects deleted before the catalog was lost are back.")
        print("Blank cartridges in the library are registered as new. Check with `tapegw ls`, then start tapegw.")


def cmd_bucket_rename(args):
    r = _admin(args, "POST", "/bucket/rename", {"from": args.old, "to": args.new})
    if "error" in r:
        sys.exit(r["error"])
    print(f"bucket {r['from']} is now {r['to']} ({r['objects']:,} objects). "
          f"Update the bucket name in every S3 client (Starfish target, rclone, ...).")


def cmd_jobs(args):
    if args.job:
        j = _admin(args, "GET", "/maint", {"job": args.job})
        if "error" in j:
            sys.exit(j["error"])
        print(_job_line(j))
        for e in j.get("errors", []):
            print("  error:", e)
        return
    r = _admin(args, "GET", "/maint")
    if not r["jobs"]:
        print("no maintenance jobs")
    for j in r["jobs"]:
        print(_job_line(j))


def cmd_ls(args):
    if not args.path:
        for b in _admin(args, "GET", "/buckets")["buckets"]:
            print(b + "/")
        return
    bucket, _, prefix = args.path.partition("/")
    after, shown = "", 0
    while True:
        r = _admin(args, "GET", "/browse", {"bucket": bucket, "prefix": prefix, "after": after, "limit": 1000,
                                             "recursive": "1" if args.recursive else "0"})
        if "error" in r:
            sys.exit(r["error"])
        for d in r["dirs"]:
            print(f"{'':>12}  {'':16}  {'folder':<16}  {d}")
        for f in r["files"]:
            if f["tapes"]:
                where = ("cache+" if f["in_cache"] else "TAPE:") + ",".join(f["tapes"])
            else:
                where = "cache only" if f["in_cache"] else "MISSING"
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(f["mtime"]))
            print(f"{f['size']:>12,}  {ts:16}  {where:<16}  {f['key']}")
        shown += len(r["dirs"]) + len(r["files"])
        if not r["truncated"] or (args.limit and shown >= args.limit):
            break
        after = r["next_after"]


def _h(n) -> str:
    n, u = float(n), ["B", "KB", "MB", "GB", "TB", "PB"]
    i = 0
    while n >= 1000 and i < len(u) - 1:
        n /= 1000
        i += 1
    return f"{n:.0f} {u[i]}" if i == 0 else f"{n:.1f} {u[i]}"


def _restore_line(j):
    pct = 100 * j["restored_bytes"] / j["to_restore_bytes"] if j["to_restore_bytes"] else 100
    return (f"{j['id']}  {j['state']:<8} {j['bucket']}/{j['prefix']}  "
            f"{j['restored']:,}/{j['to_restore']:,} objects  {_h(j['restored_bytes'])} of "
            f"{_h(j['to_restore_bytes'])} ({pct:.0f} %)  failed {j['failed']}  "
            f"already on disk {j['already_cached']:,}")


def cmd_restore(args):
    if args.list or not args.path:
        jobs = _admin(args, "GET", "/restores")["jobs"]
        if not jobs:
            print("no restore jobs")
        for j in jobs:
            print(_restore_line(j))
        return
    bucket, _, prefix = args.path.partition("/")
    plan = _admin(args, "GET", "/restore", {"bucket": bucket, "prefix": prefix})
    if "error" in plan:
        sys.exit(plan["error"])
    print(f"{plan['objects']:,} objects ({_h(plan['bytes'])}) under {bucket}/{prefix}: "
          f"{plan['already_cached']:,} already on disk, {plan['to_restore']:,} to read from tape "
          f"({_h(plan['to_restore_bytes'])}), {plan['missing']:,} missing")
    if args.dry_run or plan["to_restore"] == 0:
        return
    r = _admin(args, "POST", "/restore", {"bucket": bucket, "prefix": prefix, "force": "1" if args.force else "0"})
    if "error" in r:
        sys.exit(r["error"])
    print(f"restore job {r['job']} started")
    if not args.wait:
        print(f"progress: tapegw restore --list   (or the Files tab)")
        return
    while True:
        j = _admin(args, "GET", "/restores", {"job": r["job"]})
        print("\r\033[K" + _restore_line(j), end="", flush=True)
        if j["state"] in ("done", "failed"):
            print()
            for e in j["errors"]:
                print("  error:", e)
            sys.exit(0 if j["state"] == "done" else 1)
        time.sleep(5)


def cmd_logs(args):
    from . import logs
    cfg = load_config(args.config)
    if not cfg.log_dir:
        sys.exit("log_dir is not set in the config: tapegw logs only to the journal (journalctl -u tapegw)")
    path = os.path.join(cfg.log_dir, logs.LOG_FILES[args.name])
    if not os.path.exists(path):
        sys.exit(f"{path} does not exist (yet)")
    grep = args.tape or args.grep or ""
    for line in logs.read_tail(path, args.lines, grep, args.days):
        print(line)
    if not args.follow:
        return
    import time as _t
    f = open(path, encoding="utf-8", errors="replace")
    f.seek(0, 2)
    ino = os.fstat(f.fileno()).st_ino
    try:
        while True:
            line = f.readline()
            if line:
                if not grep or grep in line:
                    print(line.rstrip("\n"), flush=True)
                continue
            _t.sleep(0.5)
            try:
                if os.stat(path).st_ino != ino:              # rotated at midnight
                    f.close()
                    f = open(path, encoding="utf-8", errors="replace")
                    ino = os.fstat(f.fileno()).st_ino
            except FileNotFoundError:
                pass
    except KeyboardInterrupt:
        pass


def cmd_top(args):
    from .top import run
    if args.url:
        url = args.url
    else:
        cfg = load_config(args.config)
        host, _, port = cfg.admin_listen.rpartition(":")
        if host in ("", "0.0.0.0", "::", "[::]"):
            host = "127.0.0.1"
        url = f"http://{host}:{port}"
    run(url, args.interval)


def main(argv=None):
    p = argparse.ArgumentParser(prog="tapegw", description="LTFS tape library behind an S3 API")
    p.add_argument("-c", "--config", default="/etc/tapegw/tapegw.toml")
    p.add_argument("-V", "--version", action="version", version=f"tapegw {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the gateway")
    s.add_argument("--log-level", default="info")
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("status", help="show cache, queue and drive state").set_defaults(fn=cmd_status)
    sub.add_parser("flush", help="write everything staged to tape now").set_defaults(fn=cmd_flush)
    ls = sub.add_parser("ls", help="list buckets, or files under bucket[/prefix] with their location")
    ls.add_argument("path", nargs="?", default="", help="bucket or bucket/prefix (folders end with /)")
    ls.add_argument("-r", "--recursive", action="store_true", help="no folders, list every key")
    ls.add_argument("--limit", type=int, default=0, help="stop after about this many entries")
    ls.set_defaults(fn=cmd_ls)
    rs = sub.add_parser("restore", help="read everything under bucket/prefix from tape into the disk cache")
    rs.add_argument("path", nargs="?", default="", help="bucket/prefix, e.g. archive/projectA/")
    rs.add_argument("--wait", action="store_true", help="show progress until the restore is finished")
    rs.add_argument("--dry-run", action="store_true", help="only show what would be read")
    rs.add_argument("--force", action="store_true", help="start even if it is larger than the free cache")
    rs.add_argument("--list", action="store_true", help="list restore jobs and their progress")
    rs.set_defaults(fn=cmd_restore)
    lg = sub.add_parser("logs", help="show a log file: tapegw, tape, commands, s3, recall")
    lg.add_argument("name", nargs="?", default="tapegw", choices=["tapegw", "tape", "commands", "s3", "recall"],
                    help="tapegw: everything; tape: cartridge/drive history; commands: LTFS and changer commands; "
                         "s3: one line per S3 request; recall: objects clients waited for")
    lg.add_argument("-n", "--lines", type=int, default=50, help="how many lines (default 50)")
    lg.add_argument("-f", "--follow", action="store_true", help="keep showing new lines (Ctrl+C stops)")
    lg.add_argument("--grep", help="only lines containing this text")
    lg.add_argument("--tape", metavar="BARCODE", help="only lines about this cartridge")
    lg.add_argument("--days", type=int, default=30,
                    help="look back at most this many days in the rotated .gz files (default 30; 0 = all, up to 12 years)")
    lg.set_defaults(fn=cmd_logs)
    tp = sub.add_parser("top", help="full-screen terminal monitor (q quits)")
    tp.add_argument("-n", "--interval", type=float, default=2.0, help="refresh interval in seconds")
    tp.add_argument("--url", help="admin API URL of a remote gateway, e.g. http://127.0.0.1:8334 via an ssh tunnel")
    tp.set_defaults(fn=cmd_top)
    t = sub.add_parser("tapes", help="manage the tape pool").add_subparsers(dest="tcmd", required=True)
    t.add_parser("list").set_defaults(fn=cmd_tapes_list)
    cs = t.add_parser("copy-set", help="set which copy (1, 2, ...) a cartridge holds; 0 clears it")
    cs.add_argument("barcode")
    cs.add_argument("set", type=int)
    cs.add_argument("--force", action="store_true", help="also for a cartridge that already holds objects")
    cs.set_defaults(fn=cmd_tapes_copyset)
    a = t.add_parser("add", help="register cartridges that are in the library")
    a.add_argument("barcodes", nargs="+")
    a.add_argument("--formatted", action="store_true",
                   help="the tape already carries an (empty or ours) LTFS filesystem; otherwise it is "
                        "treated as blank and formatted on first use (needs auto_format = true)")
    a.set_defaults(fn=cmd_tapes_add)
    m = t.add_parser("prepare", help="calibrate and format new (blank) cartridges ahead of time")
    m.add_argument("barcodes", nargs="*")
    m.add_argument("--all-new", action="store_true", help="every registered blank cartridge in the library")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("calibrate", help="only load a cartridge and wait until the drive is ready (LTO-9 media optimization)")
    m.add_argument("barcodes", nargs="*")
    m.add_argument("--all-new", action="store_true")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("verify", help="read every object on a cartridge and check size and MD5")
    m.add_argument("barcodes", nargs="+")
    m.add_argument("--repair", action="store_true", help="copy damaged objects again from their other copy")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("check", help="run ltfsck on a cartridge (after a crash or power loss)")
    m.add_argument("barcodes", nargs="+")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("recopy", help="move all objects off a cartridge onto others (it is retired, then empty)")
    m.add_argument("barcodes", nargs="+")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("reformat", help="erase an EMPTY cartridge (after recopy) and use it again")
    m.add_argument("barcodes", nargs="+")
    m.add_argument("--yes", action="store_true")
    m.add_argument("--wait", action="store_true")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("retire", help="stop writing to a cartridge (it is still read when needed)")
    m.add_argument("barcodes", nargs="+")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("reactivate", help="undo retire")
    m.add_argument("barcodes", nargs="+")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("export", help="send a cartridge offsite (refused if it holds the last onsite copy)")
    m.add_argument("barcodes", nargs="+")
    m.add_argument("--location", help="where it is stored, e.g. 'Vault building B'")
    m.add_argument("--force", action="store_true", help="export even if objects would have no onsite copy")
    m.set_defaults(fn=cmd_tapes_maint)
    m = t.add_parser("import", help="bring an offsite cartridge back (put it into the I/E station first)")
    m.add_argument("barcodes", nargs="+")
    m.set_defaults(fn=cmd_tapes_maint)
    t.add_parser("offsite-candidates", help="which cartridges can go offsite safely").set_defaults(fn=cmd_tapes_offsite)
    ct = sub.add_parser("catalog", help="catalog database (tapegw stopped)").add_subparsers(dest="ccmd", required=True)
    cm = ct.add_parser("migrate", help="copy the SQLite catalog into an empty PostgreSQL database")
    cm.add_argument("--to", required=True, help='e.g. "postgresql://tapegw@/tapegw?host=/run/postgresql"')
    cm.add_argument("--from", dest="source", default="", help="SQLite file (default: catalog_path)")
    cm.set_defaults(fn=cmd_catalog_migrate)
    ct.add_parser("info", help="which database, how many objects").set_defaults(fn=cmd_catalog_info)
    cr = ct.add_parser("rebuild", help="build a new catalog from the manifests on the cartridges")
    cr.add_argument("barcodes", nargs="*", help="cartridges to read (default: every cartridge in the library)")
    cr.add_argument("--from-dir", default="", help="read manifests copied off the cartridges from this folder "
                                                   "instead of loading cartridges")
    cr.add_argument("--to", default="", help="target catalog (default: catalog_url, else catalog_path); must be empty")
    cr.add_argument("--rename", action="append", metavar="OLD=NEW", help="bucket renamed after it was written")
    cr.add_argument("--dry-run", action="store_true", help="read and merge, report, write nothing")
    cr.add_argument("--no-save", action="store_true", help="do not keep copies of the manifests in state_dir")
    cr.add_argument("--no-library", action="store_true", help="with --from-dir: do not ask the library which "
                                                              "cartridges are present (all count as present)")
    cr.set_defaults(fn=cmd_catalog_rebuild)
    bk = sub.add_parser("bucket", help="bucket administration").add_subparsers(dest="bcmd", required=True)
    br = bk.add_parser("rename", help="rename a bucket (catalog only, nothing moves on tape)")
    br.add_argument("old")
    br.add_argument("new")
    br.set_defaults(fn=cmd_bucket_rename)
    jb = sub.add_parser("jobs", help="maintenance jobs and their progress")
    jb.add_argument("job", nargs="?")
    jb.set_defaults(fn=cmd_jobs)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
