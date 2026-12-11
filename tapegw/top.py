"""`tapegw top`: a full-screen terminal monitor (curses) built on the admin API.

Keys: q quit · arrows / PgUp / PgDn / Home / End scroll the tape list · s change sort column
      r reverse sort · + / - refresh interval · f flush staged data to tape (asks for confirmation)
"""
from __future__ import annotations

import curses
import json
import time
import urllib.error
import urllib.request
from typing import List, Optional

SPARK = " ▁▂▃▄▅▆▇█"
SORTS = [("barcode", "barcode"), ("copy_set", "copy"), ("state", "state"), ("written_bytes", "written"),
         ("dead_bytes", "dead"), ("objects", "objects"), ("last_used", "last used")]


def _size(b) -> str:
    if b is None:
        return "-"
    u, i, b = ["B", "KB", "MB", "GB", "TB", "PB"], 0, float(b)
    while abs(b) >= 1000 and i < len(u) - 1:
        b /= 1000
        i += 1
    return f"{b:.0f} {u[i]}" if i == 0 else f"{b:.2f} {u[i]}" if b < 10 else f"{b:.1f} {u[i]}"


def _ago(t) -> str:
    if not t:
        return "-"
    s = max(0, time.time() - t)
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    if s < 172800:
        return f"{s / 3600:.0f} h"
    return f"{s / 86400:.0f} d"


def _bar(frac: float, width: int) -> str:
    frac = max(0.0, min(1.0, frac))
    full = int(frac * width)
    return "█" * full + "░" * (width - full)


def _spark(vals: List[float], width: int) -> str:
    vals = vals[-width:]
    if not vals:
        return ""
    top = max(max(vals), 1e-9)
    return "".join(SPARK[min(8, int(v / top * 8 + 0.5))] if v > 0 else SPARK[0] for v in vals)


class Top:
    def __init__(self, base_url: str, interval: float):
        self.base = base_url.rstrip("/")
        self.interval = interval
        self.status: Optional[dict] = None
        self.tapes: Optional[dict] = None
        self.error: Optional[str] = None
        self.updated = 0.0
        self.last = None              # (t, written_total, bytes)
        self.w_hist: List[float] = []
        self.i_hist: List[float] = []
        self.sort = 0
        self.rev = False
        self.scroll = 0
        self.msg = ""
        self.msg_until = 0.0

    # -- data -------------------------------------------------------------------------------
    def _get(self, path: str, method: str = "GET") -> dict:
        req = urllib.request.Request(self.base + path, method=method, data=b"" if method == "POST" else None)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)

    def refresh(self):
        try:
            s = self._get("/status")
            t = self._get("/tapes")
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.error = f"gateway not reachable: {getattr(e, 'reason', e)}"
            return
        self.error = None
        self.status, self.tapes, self.updated = s, t, time.time()
        now = s.get("time") or time.time()
        written = sum(x.get("written_bytes") or 0 for x in t["tapes"])
        if self.last:
            dt = now - self.last[0]
            if dt > 0:
                self.w_hist.append(max(0.0, (written - self.last[1]) / dt / 1e6))
                self.i_hist.append(max(0.0, (s["bytes"] - self.last[2]) / dt / 1e6))
                del self.w_hist[:-600], self.i_hist[:-600]
        self.last = (now, written, s["bytes"])

    def flash(self, text: str, secs: float = 4):
        self.msg, self.msg_until = text, time.time() + secs

    # -- drawing ------------------------------------------------------------------------------
    def put(self, win, y, x, text, attr=0):
        h, w = win.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                win.addnstr(y, x, text, max(0, w - x - 1), attr)
            except curses.error:
                pass

    def draw(self, win):
        win.erase()
        h, w = win.getmaxyx()
        C = self.colors
        title = " tapegw top " + (f"· version {self.status['version']} " if self.status and self.status.get("version") else "")
        stamp = time.strftime("%H:%M:%S", time.localtime(self.updated)) if self.updated else "never"
        right = f"updated {stamp} · every {self.interval:g} s "
        self.put(win, 0, 0, " " * (w - 1), C["head"])
        self.put(win, 0, 0, title, C["head"] | curses.A_BOLD)
        self.put(win, 0, max(len(title) + 1, w - len(right) - 1), right, C["head"])
        y = 1
        if self.error:
            self.put(win, y, 1, self.error, C["warn"] | curses.A_BOLD)
            y += 1
        s, t = self.status, self.tapes
        if not s or not t:
            self.put(win, y + 1, 1, "waiting for data ...")
            self.footer(win)
            win.refresh()
            return

        # summary
        y += 1
        bw = max(10, min(40, w - 52))
        pct = s["cache_bytes"] / s["cache_max_bytes"] if s["cache_max_bytes"] else 0
        cache_col = C["warn"] if pct * 100 >= s["cache_high_pct"] else C["blue"]
        self.put(win, y, 1, "Stored  ", C["dim"])
        self.put(win, y, 9, f"{_size(s['bytes']):>10}  {s['objects']:,} objects × {s['copies']} copies")
        y += 1
        self.put(win, y, 1, "Cache   ", C["dim"])
        self.put(win, y, 9, f"{_size(s['cache_bytes']):>10}  ")
        self.put(win, y, 21, _bar(pct, bw), cache_col)
        self.put(win, y, 22 + bw, f"{pct * 100:5.1f} % of {_size(s['cache_max_bytes'])} "
                                  f"(evict {s['cache_high_pct']}→{s['cache_low_pct']} %)", C["dim"])
        y += 1
        self.put(win, y, 1, "Staged  ", C["dim"])
        self.put(win, y, 9, f"{_size(s['staged_bytes']):>10}  {s['staged_objects']:,} objects waiting for tape "
                            f"(batch at {_size(s['batch_min_bytes'])})")
        y += 1
        self.put(win, y, 1, "Recalls ", C["dim"])
        ra = s.get("recalls_readahead", 0)
        self.put(win, y, 9, f"{s['recalls_pending']:>10}  " +
                 ("clients waiting for tape reads" if s["recalls_pending"] else "nobody waiting") +
                 (f", {ra:,} files read ahead" if ra else ""),
                 C["amber"] if s["recalls_pending"] else 0)
        y += 2

        # drives
        writing = set(s.get("writing") or [])
        maint = set(s.get("maintenance") or [])
        self.put(win, y, 1, f"DRIVES  (up to {s['max_writers']} writer{'s' if s['max_writers'] != 1 else ''})",
                 curses.A_BOLD)
        y += 1
        colw = 30
        per_row = max(1, (w - 2) // colw)
        for i, d in enumerate(s["drives"]):
            if not d["barcode"]:
                st, col = "empty", C["dim"]
            elif d["busy"] and d["barcode"] in writing:
                st, col = "WRITING", C["teal"] | curses.A_BOLD
            elif d["busy"] and d["barcode"] in maint:
                st, col = "MAINTENANCE", C["amber"] | curses.A_BOLD
            elif d["busy"]:
                st, col = "READ/FORMAT", C["amber"] | curses.A_BOLD
            elif d["mounted"]:
                st, col = "mounted idle", C["blue"]
            else:
                st, col = "loaded", C["blue"]
            yy, xx = y + i // per_row, 1 + (i % per_row) * colw
            self.put(win, yy, xx, f"{d['drive']}:", C["dim"])
            self.put(win, yy, xx + 3, f"{(d['barcode'] or '-'):<10}")
            self.put(win, yy, xx + 14, st, col)
        y += (len(s["drives"]) + per_row - 1) // per_row + 1

        # throughput
        sw = max(10, w - 34)
        wr = self.w_hist[-1] if self.w_hist else 0.0
        up = self.i_hist[-1] if self.i_hist else 0.0
        self.put(win, y, 1, "THROUGHPUT", curses.A_BOLD)
        self.put(win, y, 12, "(since start of this view)", C["dim"])
        y += 1
        self.put(win, y, 1, f"tape write {wr:7.1f} MB/s ", C["dim"])
        self.put(win, y, 31, _spark(self.w_hist, sw), C["teal"])
        y += 1
        self.put(win, y, 1, f"upload     {up:7.1f} MB/s ", C["dim"])
        self.put(win, y, 31, _spark(self.i_hist, sw), C["blue"])
        y += 2

        # alerts
        alerts = self.alerts(s, t)
        if alerts:
            for lvl, text in alerts:
                self.put(win, y, 1, f"{lvl:<5}", (C["warn"] if lvl == "WARN" else C["blue"]) | curses.A_BOLD)
                self.put(win, y, 7, text)
                y += 1
            y += 1

        # tapes
        tapes = t["tapes"]
        counts = {}
        for x in tapes:
            counts[x["state"]] = counts.get(x["state"], 0) + 1
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        sets = {}
        for x in tapes:
            if x.get("copy_set"):
                sets[x["copy_set"]] = sets.get(x["copy_set"], 0) + 1
        if sets:
            summary += "; " + ", ".join(f"copy {k}: {v}" for k, v in sorted(sets.items()))
        key, label = SORTS[self.sort]
        self.put(win, y, 1, f"CARTRIDGES  {len(tapes)} registered ({summary})", curses.A_BOLD)
        self.put(win, y, max(50, w - 30), f"sort: {label} {'↓' if self.rev else '↑'}", C["dim"])
        y += 1
        cap = s.get("tape_capacity_bytes") or 1
        fw = 20 if w >= 100 else 10
        hdr = f"{'BARCODE':<10} {'COPY':<5} {'STATE':<8} {'FILL':<{fw + 6}} {'WRITTEN':>10} {'DEAD':>10} {'OBJECTS':>9} {'LAST':>7}  LOCATION"
        self.put(win, y, 1, hdr, C["dim"] | curses.A_UNDERLINE)
        y += 1
        rows = sorted(tapes, key=lambda x: (x.get(key) is None, x.get(key) if x.get(key) is not None else ""),
                      reverse=self.rev)
        room = max(1, h - y - 2)
        self.scroll = max(0, min(self.scroll, max(0, len(rows) - room)))
        state_col = {"active": C["teal"], "full": C["blue"], "new": C["dim"], "retired": C["warn"]}
        for x in rows[self.scroll:self.scroll + room]:
            frac = (x["written_bytes"] or 0) / cap
            loc = ("offsite: " + (x.get("location") or "?") if x["state"] == "offsite" else
                   "in drive" if x["in_drive"] else "in library" if x["in_library"] else "NOT IN LIBRARY")
            self.put(win, y, 1, f"{x['barcode']:<10}")
            cs = x.get("copy_set")
            if cs:
                self.put(win, y, 12, f" C{cs} ", C.get(f"c{min(cs, 3)}", curses.A_REVERSE))
            else:
                self.put(win, y, 12, "  -", C["dim"])
            o = 6
            self.put(win, y, 12 + o, f"{x['state']:<8}", state_col.get(x["state"], 0))
            self.put(win, y, 21 + o, _bar(frac, fw), state_col.get(x["state"], 0))
            self.put(win, y, 22 + fw + o, f"{frac * 100:4.0f}%")
            self.put(win, y, 28 + fw + o, f"{_size(x['written_bytes']):>10} {_size(x['dead_bytes']):>10} "
                                          f"{x['objects']:>9,} {_ago(x.get('last_used')):>7}  ")
            self.put(win, y, 28 + fw + 41 + o, loc, C["warn"] if not x["in_library"] and x["state"] != "offsite" else C["dim"])
            y += 1
        if len(rows) > room:
            self.put(win, h - 2, 1, f"rows {self.scroll + 1}-{min(len(rows), self.scroll + room)} of {len(rows)}",
                     C["dim"])
        self.footer(win)
        win.refresh()

    def alerts(self, s, t):
        out = []
        absent = [x["barcode"] for x in t["tapes"] if not x["in_library"] and x["state"] not in ("retired", "offsite")]
        if absent:
            out.append(("WARN", f"{len(absent)} registered cartridge(s) not in the library: "
                                f"{' '.join(absent[:6])}{' ...' if len(absent) > 6 else ''}"))
        pct = 100 * s["cache_bytes"] / s["cache_max_bytes"] if s["cache_max_bytes"] else 0
        if pct >= s["cache_high_pct"]:
            out.append(("WARN", f"disk cache at {pct:.1f} %"))
        writable = [x for x in t["tapes"] if x["state"] in ("active", "new") and x["in_library"]]
        if len(writable) < s["copies"]:
            out.append(("WARN", f"only {len(writable)} writable cartridge(s); {s['copies']} needed"))
        elif len(writable) < 2 * max(1, s["max_writers"]):
            out.append(("INFO", f"{len(writable)} writable cartridges left; register more with `tapegw tapes add`"))
        badv = [x["barcode"] for x in t["tapes"] if "bad" in (x.get("verify_result") or "")]
        if badv:
            out.append(("WARN", f"verify found damaged objects on {' '.join(badv)}; run `tapegw tapes verify --repair`"))
        if t["unregistered_in_library"]:
            out.append(("INFO", f"{len(t['unregistered_in_library'])} cartridge(s) in the library not registered"))
        return out

    def footer(self, win):
        h, w = win.getmaxyx()
        C = self.colors
        if self.msg and time.time() < self.msg_until:
            text, attr = " " + self.msg, C["head"] | curses.A_BOLD
        else:
            text, attr = " q quit  ↑↓ PgUp PgDn scroll  s sort  r reverse  +/- interval  f flush", C["head"]
        self.put(win, h - 1, 0, " " * (w - 1), C["head"])
        self.put(win, h - 1, 0, text, attr)

    # -- main loop ----------------------------------------------------------------------------
    def confirm(self, win, question: str) -> bool:
        h, w = win.getmaxyx()
        self.put(win, h - 1, 0, " " * (w - 1), self.colors["head"])
        self.put(win, h - 1, 0, " " + question + " [y/N] ", self.colors["head"] | curses.A_BOLD)
        win.refresh()
        win.nodelay(False)
        try:
            return win.getch() in (ord("y"), ord("Y"))
        finally:
            win.nodelay(True)

    def run(self, win):
        curses.curs_set(0)
        win.nodelay(True)
        win.keypad(True)
        self.colors = {"head": curses.A_REVERSE, "dim": curses.A_DIM, "warn": curses.A_BOLD,
                       "teal": 0, "blue": 0, "amber": curses.A_BOLD,
                       "c1": curses.A_REVERSE, "c2": curses.A_REVERSE | curses.A_BOLD}
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            pairs = {"teal": curses.COLOR_CYAN, "blue": curses.COLOR_BLUE, "amber": curses.COLOR_YELLOW,
                     "warn": curses.COLOR_YELLOW, "dim": curses.COLOR_WHITE}
            for n, (k, fg) in enumerate(pairs.items(), start=1):
                curses.init_pair(n, fg, bg)
                self.colors[k] = curses.color_pair(n) | (curses.A_DIM if k == "dim" else 0)
            curses.init_pair(10, curses.COLOR_BLACK, curses.COLOR_CYAN)
            self.colors["head"] = curses.color_pair(10)
            curses.init_pair(11, curses.COLOR_BLACK, curses.COLOR_CYAN)      # copy 1
            curses.init_pair(12, curses.COLOR_BLACK, curses.COLOR_MAGENTA)   # copy 2
            curses.init_pair(13, curses.COLOR_BLACK, curses.COLOR_YELLOW)    # copy 3+
            self.colors["c1"] = curses.color_pair(11) | curses.A_BOLD
            self.colors["c2"] = curses.color_pair(12) | curses.A_BOLD
            self.colors["c3"] = curses.color_pair(13) | curses.A_BOLD
        next_at = 0.0
        while True:
            now = time.time()
            if now >= next_at:
                self.refresh()
                next_at = now + self.interval
            self.draw(win)
            ch = win.getch()
            deadline = time.time() + 0.2
            while ch == -1 and time.time() < deadline:
                curses.napms(50)
                ch = win.getch()
            if ch in (ord("q"), ord("Q"), 27):
                return
            elif ch == ord("s"):
                self.sort = (self.sort + 1) % len(SORTS)
            elif ch == ord("r"):
                self.rev = not self.rev
            elif ch in (ord("+"), ord("=")):
                self.interval = min(60.0, self.interval + 1)
            elif ch == ord("-"):
                self.interval = max(1.0, self.interval - 1)
            elif ch == curses.KEY_DOWN:
                self.scroll += 1
            elif ch == curses.KEY_UP:
                self.scroll = max(0, self.scroll - 1)
            elif ch == curses.KEY_NPAGE:
                self.scroll += 10
            elif ch == curses.KEY_PPAGE:
                self.scroll = max(0, self.scroll - 10)
            elif ch == curses.KEY_HOME:
                self.scroll = 0
            elif ch == curses.KEY_END:
                self.scroll = 10 ** 9
            elif ch == ord("f"):
                if self.confirm(win, "Write all staged data to tape now?"):
                    try:
                        self._get("/flush", "POST")
                        self.flash("flush requested")
                    except (urllib.error.URLError, OSError) as e:
                        self.flash(f"flush failed: {e}")
                next_at = 0.0


def run(base_url: str, interval: float = 2.0):
    curses.wrapper(Top(base_url, interval).run)
