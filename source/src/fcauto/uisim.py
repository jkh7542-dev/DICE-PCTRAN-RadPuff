# -*- coding: utf-8 -*-
"""Generic physics driver for a UI-based plant simulator (robotic process automation, RPA): module key "ui_simulator".

The driver operates the windows of a simulator program like a user would, with the mouse and keyboard (fcauto.winui). Everything that depends on the simulator product comes from a profile file (JSON) filled in by the
user: program and window titles, menu command IDs, the dialogs to answer, the way freeze times are given to the simulator,
the component buttons (caption or window-relative position), the result source and the release file. A template with every
key is input_template/UI_Profile.json; a value that still starts with "TO BE FILLED BY THE USER" counts as missing.

Context-driven RPA loop for one event sequence (the DDET engine in fcauto.ddet calls these methods; Algorithm 1 of the paper):
  start_run   close the simulator, give it the freeze times of the branch history (freeze.method), start it from t = 0,
              run the start steps and the initiating-event steps, then the run command
  new_rows    read the result rows written since the last call (results.method); the engine evaluates the branching rules
  met_box     the freeze box of the simulator is open at a freeze time T (freeze.box_*): the engine then applies the
              component actions of the branch at T with click_tc (mouse click on the control found by caption or
              position), checks their effect (optional verify_var of the component), and calls run to resume
  problem     process ended ("dead") or the error window is open ("error"); listed dialogs are answered on the way
  collect     at the end: stop command, then copy the result file and the release file into the event sequence folder
A branch that needs a component change at T is computed again from t = 0 with freeze times up to T (the engine queues it).
"""
import csv
import glob
import json
import os
import re
import shutil
import subprocess
import time
from typing import Dict, List, Optional

from .util import LOG

FILL = "TO BE FILLED BY THE USER"
_ADOPTED = set()           # simulator processes taken over after their launcher exited (one per run slot)
NUM = re.compile(r"-?\d+(?:[.,]\d+)?(?:[eE][-+]?\d+)?")


class UISimError(RuntimeError):
    pass


def is_missing(v):
    return v is None or (isinstance(v, str) and (not v.strip() or v.strip().startswith(FILL)))


def load_profile(path):
    """Profile dict (keys starting with '_' are comments). Raises ValueError for a missing or unreadable file."""
    if not path or not os.path.isfile(path):
        raise ValueError("UI profile file not found: %s" % path)
    try:
        d = json.load(open(path, encoding="utf-8-sig"))
    except Exception as e:
        raise ValueError("UI profile %s cannot be read: %s" % (path, e))
    d["_path"] = os.path.abspath(path)
    return d


def _get(d, dotted, default=None):
    x = d
    for k in dotted.split("."):
        if not isinstance(x, dict) or k not in x:
            return default
        x = x[k]
    return x


def profile_problems(p) -> List[str]:
    """Missing or invalid profile values (each message names the key)."""
    errs = []
    name = os.path.basename(p.get("_path", "UI profile"))

    def need(key, why):
        if is_missing(_get(p, key)):
            errs.append("%s: %s is missing (%s)" % (name, key, why))
    need("program.exe", "program file of the simulator")
    need("main_window.title", "title of the main window, or the beginning of it")
    need("run_command", "action that starts or resumes the calculation, e.g. menu:<id> or button:<caption>")
    fm = _get(p, "freeze.method")
    if fm not in ("csv", "odbc"):
        errs.append("%s: freeze.method must be 'csv' or 'odbc' (found %r)" % (name, fm))
    elif fm == "csv":
        need("freeze.csv.file", "file into which the freeze times are written before the start")
        need("freeze.csv.row", "line written for each freeze time, with {i} and {t}")
    else:
        need("freeze.odbc.connection", "ODBC connection string, with {inst} for the instance folder")
        need("freeze.odbc.row_sql", "SQL statement for each freeze time, with {i} and {t}")
        bs = [x for x in (_get(p, "freeze.odbc.before_sql") or []) if not is_missing(x)]
        if not bs:
            errs.append("%s: freeze.odbc.before_sql is missing (SQL statements that remove the freeze rows of the previous "
                        "event sequence before the new rows are written)" % name)
    need("freeze.box_title_contains", "text in the title or text of the window the simulator shows at a freeze time")
    rm = _get(p, "results.method")
    if rm not in ("csv", "odbc"):
        errs.append("%s: results.method must be 'csv' or 'odbc' (found %r)" % (name, rm))
    elif rm == "csv":
        need("results.csv.file", "result file (relative to the instance folder)")
    else:
        need("results.odbc.connection", "ODBC connection string of the result file")
        need("results.odbc.table", "table with the result rows")
    need("results.time_column", "name of the time column in the results")
    need("release.file", "release file of the simulator (relative to the instance folder)")
    for key in ("start_steps", "ie_steps", "stop_steps", "close_steps"):
        v = _get(p, key) or []
        if not isinstance(v, list):
            errs.append("%s: %s must be a list of actions" % (name, key))
            continue
        for a in v:
            if isinstance(a, str) and a.strip().startswith(FILL):
                errs.append("%s: %s still has an entry 'TO BE FILLED BY THE USER' (fill it in or delete it)" % (name, key))
    comps = p.get("components")
    if not isinstance(comps, dict):
        errs.append("%s: components must be an object {component name: {caption or x, y, ...}}" % name)
    else:
        for k, c in comps.items():
            if k.startswith("_"):
                continue
            if not isinstance(c, dict) or (is_missing(c.get("caption")) and (is_missing(c.get("x")) or is_missing(c.get("y")))):
                errs.append("%s: component %s needs a caption or x and y (window-relative position)" % (name, k))
    if (fm == "odbc" or rm == "odbc"):
        try:
            import importlib
            importlib.import_module("pyodbc")
        except Exception as e:
            errs.append("%s: the profile uses ODBC, but pyodbc cannot be loaded (pip install pyodbc): %s" % (name, e))
    return errs


def component_names(p):
    return sorted(k for k in (p.get("components") or {}) if not k.startswith("_"))


def verify_table(p) -> Dict[str, dict]:
    """{component: {var, pmax, delay}} for the engine's component check (components with verify_var only)."""
    out = {}
    for k, c in (p.get("components") or {}).items():
        if k.startswith("_") or not isinstance(c, dict) or is_missing(c.get("verify_var")):
            continue
        out[k] = {"var": c["verify_var"], "pmax": None if is_missing(c.get("verify_pmax")) else float(c["verify_pmax"]),
                  "delay": None if is_missing(c.get("verify_delay")) else float(c["verify_delay"])}
    return out


class UISimDriver:
    """One run slot: one copy of the simulator folder and one simulator process."""

    def __init__(self, name, profile, cfg, log=LOG, inst_dir=""):
        from . import winui as W
        self.W = W
        self.name = name
        self.p = profile
        self.cfg = cfg
        self.log = log
        self.dir = inst_dir
        self.proc = None
        self.pid = None
        self.hwnd = None
        self.last_t = -1.0
        self.met_tol = 0.0
        self.columns = None
        self._tc_cache = {}
        self._answered = {}
        self._csv_pos = 0
        self._csv_hdr = None
        self._db = None
        self.click_mode = "mouse_keyboard"
        self.tcol = _get(profile, "results.time_column")

    # ------------------------------------------------------------ helpers
    def _path(self, rel):
        rel = str(rel).replace("{inst}", self.dir)
        return rel if os.path.isabs(rel) else os.path.join(self.dir, rel)

    def _fill(self, s, extra=None):
        d = {"inst": self.dir}
        d.update(extra or {})
        out = str(s)
        for k, v in d.items():
            out = out.replace("{%s}" % k, "" if v is None else str(v))
        return out

    def alive(self):
        if self.proc is not None:
            return self.proc.poll() is None
        return self.W.proc_alive(self.pid)

    def _pids(self):
        """The simulator process and its child processes (a launcher may start the program that owns the windows; if the
        launcher exits, open() adopts the process of the main window it started)."""
        if not self.pid:
            return set()
        out = {self.pid}
        try:
            import psutil
            out |= {c.pid for c in psutil.Process(self.pid).children(recursive=True)}
        except Exception:
            pass
        return out

    def _tops(self):
        pids = self._pids()
        return [h for h in self.W.tops() if self.W.pid_of(h) in pids] if pids else []

    def _title_match(self, h, want):
        return bool(want) and str(want) in self.W.text(h)

    def main_window(self):
        W = self.W
        if self.hwnd and W.u32.IsWindow(self.hwnd) and W.pid_of(self.hwnd) in self._pids():
            return self.hwnd
        self.hwnd = None
        title = _get(self.p, "main_window.title")
        klass = _get(self.p, "main_window.class")
        for h in self._tops():
            if W.text(h).startswith(title) and (is_missing(klass) or W.cls(h) == klass):
                self.hwnd = h
                self._tc_cache = {}
                break
        return self.hwnd

    def _adopt_after_launcher(self, t0):
        """The launcher exited: take the main window (title and class of the profile) of a process started after t0 and
        not already used by another run slot, and continue with that process."""
        W = self.W
        title = _get(self.p, "main_window.title")
        klass = _get(self.p, "main_window.class")
        try:
            import psutil
        except Exception:
            return None
        for h in W.tops():
            if not (W.text(h).startswith(title) and (is_missing(klass) or W.cls(h) == klass)):
                continue
            pid = W.pid_of(h)
            if pid in _ADOPTED:
                continue
            try:
                if psutil.Process(pid).create_time() < t0 - 1.0:
                    continue
            except Exception:
                continue
            _ADOPTED.add(pid)
            self.proc, self.pid, self.hwnd = None, pid, h
            self._tc_cache = {}
            self.log("[%s] The launcher exited; continuing with process %d of the main window" % (self.name, pid))
            return h
        return None

    def _window(self, title):
        if not title:
            return self.main_window()
        return next((h for h in self._tops() if self._title_match(h, title)), None)

    def _wait_window(self, title, timeout=15.0):
        end = time.time() + timeout
        while time.time() < end:
            h = self._window(title)
            if h:
                return h
            time.sleep(0.3)
        return None

    def _button(self, win, caption):
        W = self.W
        if not win:
            return None
        if caption.startswith("id:"):
            want = int(caption[3:])
            return next((c for c in W.children(win) if W.u32.GetDlgCtrlID(c) == want), None)
        cap = caption.replace("&", "")
        kids = W.children(win)
        hit = next((c for c in kids if W.text(c).replace("&", "") == cap), None)
        if hit is None:          # controls of another process: GetWindowText may return nothing, so ask with WM_GETTEXT
            hit = next((c for c in kids if W.get_text(c, 1000).replace("&", "") == cap), None)
        return hit

    def do(self, action, extra=None):
        """Run one profile action: menu:<id> | button:<caption> | button:<window title>|<caption> | point:<x>,<y> |
        settext:<window title>|<control id>|<text> | wait:<s> | waitwindow:<title> | close:<title>. Placeholders: {inst},
        {scenario}, {delay}, {ramp}, {fraction}, {dt}."""
        W = self.W
        action = self._fill(action, extra)
        kind, _, arg = action.partition(":")
        kind = kind.strip().lower()
        if kind == "menu":
            if not self.main_window():
                raise UISimError("main window not found for %s" % action)
            W.menu(self.hwnd, int(arg))
        elif kind == "button":
            win_t, sep, cap = arg.rpartition("|")
            win = self._wait_window(win_t) if sep else self.main_window()
            b = self._button(win, cap)
            if b is None:
                raise UISimError("button '%s' not found (%s)" % (cap, action))
            W.bm_click(b)
        elif kind == "point":
            x, y = (float(v) for v in arg.split(","))
            h = self._control_at(x, y, float(_get(self.p, "component_tolerance_px", 25) or 25))
            if h is None:
                raise UISimError("no control at (%g, %g) (%s)" % (x, y, action))
            self._press(h)
        elif kind == "settext":
            win_t, cid, txt = arg.split("|", 2)
            win = self._wait_window(win_t)
            box = next((c for c in W.children(win) if W.u32.GetDlgCtrlID(c) == int(cid)), None) if win else None
            if box is None:
                raise UISimError("text box %s not found (%s)" % (cid, action))
            W.settext(box, txt)
        elif kind == "wait":
            time.sleep(float(arg))
        elif kind == "waitwindow":
            if not self._wait_window(arg):
                raise UISimError("window '%s' did not appear" % arg)
        elif kind == "close":
            h = self._window(arg)
            if h:
                W.close_window(h)
        else:
            raise UISimError("unknown profile action '%s'" % action)
        time.sleep(float(_get(self.p, "action_pause_s", 0.3) or 0.3))

    def _press(self, h):
        if "button" in self.W.cls(h).lower():
            self.W.bm_click(h)
        else:
            self.W.click(h)

    def _control_at(self, x, y, tol):
        """The control nearest to the window-relative point (x, y): within tol pixels, and the second nearest at least 1.3 times
        farther; otherwise None."""
        W = self.W
        if not self.main_window():
            return None
        wr = W.rect(self.hwnd)
        tx, ty = wr[0] + x, wr[1] + y
        kinds = [k for k in (_get(self.p, "component_classes") or []) if not is_missing(k)]
        maxs = float(_get(self.p, "component_max_size_px", 60) or 60)
        cand = []
        for c in W.children(self.hwnd):
            if (kinds and W.cls(c) not in kinds) or not W.visible(c):
                continue
            r = W.rect(c)
            if not (0 < (r[2] - r[0]) <= maxs and 0 < (r[3] - r[1]) <= maxs):
                continue
            cand.append((abs((r[0] + r[2]) / 2 - tx) + abs((r[1] + r[3]) / 2 - ty), c))
        cand.sort(key=lambda z: z[0])
        if cand and cand[0][0] < tol and (len(cand) < 2 or cand[1][0] >= 1.3 * cand[0][0]):
            return cand[0][1]
        if cand:
            self.log.warn("[%s] point (%g, %g): nearest control %.1f pixels, next %.1f pixels - cannot decide"
                          % (self.name, x, y, cand[0][0], cand[1][0] if len(cand) > 1 else -1))
        return None

    # ------------------------------------------------------------ freeze times
    def write_freeze(self, times, dt=None):
        ts = sorted(set(float(x) for x in times))
        if _get(self.p, "freeze.method") == "csv":
            f = self._path(_get(self.p, "freeze.csv.file"))
            os.makedirs(os.path.dirname(f) or ".", exist_ok=True)
            hdr = _get(self.p, "freeze.csv.header")
            with open(f, "w", encoding="utf-8", newline="") as fh:
                if not is_missing(hdr):
                    fh.write(self._fill(hdr, {"dt": dt}) + "\n")
                for i, t in enumerate(ts, 1):
                    fh.write(self._fill(_get(self.p, "freeze.csv.row"), {"i": i, "t": repr(t), "dt": dt}) + "\n")
            return ts
        import pyodbc
        c = pyodbc.connect(self._fill(_get(self.p, "freeze.odbc.connection")), autocommit=False)
        try:
            cur = c.cursor()
            for sql in _get(self.p, "freeze.odbc.before_sql") or []:
                if not is_missing(sql):
                    cur.execute(self._fill(sql, {"dt": dt}))
            for i, t in enumerate(ts, 1):
                cur.execute(self._fill(_get(self.p, "freeze.odbc.row_sql"), {"i": i, "t": repr(t), "dt": dt}))
            c.commit()
        finally:
            c.close()
        return ts

    # ------------------------------------------------------------ windows
    def _answer_dialogs(self, limit=5):
        """Answer the dialogs listed in the profile (answer_dialogs: [{"title_contains", "button"}]), each at most limit
        times, 5 s apart."""
        W = self.W
        hit = False
        for rule in _get(self.p, "answer_dialogs") or []:
            if not isinstance(rule, dict) or is_missing(rule.get("title_contains")):
                continue
            for h in self._tops():
                if rule["title_contains"] not in (W.text(h) + " " + W.box_text(h)):
                    continue
                hit = True
                n, last = self._answered.get(h, (0, 0.0))
                if n >= limit or time.time() - last < 5.0:
                    continue
                b = self._button(h, str(rule.get("button") or "id:1"))
                if b is not None:
                    W.bm_click(b)
                    self._answered[h] = (n + 1, time.time())
                    self.log("[%s] Answered dialog '%s' (%s)" % (self.name, W.text(h), rule.get("button")))
        return hit

    def open(self, wait_s=None):
        exe = self._path(self._fill(_get(self.p, "program.exe")))
        args = [self._fill(a) for a in (_get(self.p, "program.args") or []) if not is_missing(a)]
        self.log("[%s] Starting the simulator: %s %s" % (self.name, exe, " ".join(args)))
        t0 = time.time()
        self.proc = subprocess.Popen([exe] + args, cwd=self.dir)
        self.pid = self.proc.pid
        self.hwnd = None
        self._tc_cache = {}
        end = t0 + float(wait_s or _get(self.p, "program.start_wait_s", 120) or 120)
        while time.time() < end:
            if self.main_window():
                break
            if self.proc is not None and self.proc.poll() is not None and not self._pids() - {self.pid}:
                if self._adopt_after_launcher(t0):      # a launcher that started the simulator and exited
                    break
            self._answer_dialogs()
            time.sleep(0.5)
        if not self.hwnd:
            raise UISimError("main window '%s' not found (program %s)" % (_get(self.p, "main_window.title"), exe))
        self._answer_dialogs()
        self.last_t = -1.0
        return True

    def close(self):
        W = self.W
        self._close_db()
        if not self.pid:
            return
        try:
            if self.alive():
                for a in _get(self.p, "close_steps") or []:
                    if not is_missing(a):
                        try:
                            self.do(a)
                        except Exception:
                            pass
                if self.main_window():
                    W.close_window(self.hwnd)
                end = time.time() + 15
                while time.time() < end and self.alive():
                    self._answer_dialogs()
                    time.sleep(0.5)
        finally:
            if self.alive():
                self.kill()
            _ADOPTED.discard(self.pid)
            self.pid = None
            self.proc = None
            self.hwnd = None

    def kill(self):
        try:
            import psutil
            p = psutil.Process(self.pid)
            for ch in p.children(recursive=True):
                ch.kill()
            p.kill()
        except Exception:
            pass

    # ------------------------------------------------------------ engine interface
    def start_run(self, freeze_times, ie, dt=None):
        """Close > write the freeze times > start > start steps > initiating-event steps (also for extra events) > run."""
        probs = profile_problems(self.p)
        if probs:
            from .ddet import EngineFatal
            raise EngineFatal("; ".join(probs))
        self.close()
        old = [_get(self.p, "release.file")]                     # files of the previous event sequence
        if _get(self.p, "results.method") == "csv":
            old.append(_get(self.p, "results.csv.file"))
        for f in old:
            if not is_missing(f) and os.path.exists(self._path(f)):
                try:
                    os.remove(self._path(f))
                except OSError:
                    pass
        if _get(self.p, "results.method") == "odbc" and _get(self.p, "results.odbc.clear_sql"):
            import pyodbc
            c = pyodbc.connect(self._fill(_get(self.p, "results.odbc.connection")), autocommit=True)
            try:
                for sql in _get(self.p, "results.odbc.clear_sql") or []:
                    if not is_missing(sql):
                        c.cursor().execute(self._fill(sql))
            finally:
                c.close()
        ts = self.write_freeze(freeze_times, dt)
        self.log("[%s] Freeze times %s" % (self.name, ", ".join("%.3f" % t for t in ts)[:200] or "none"))
        self.open()
        for a in _get(self.p, "start_steps") or []:
            if not is_missing(a):
                self.do(a, {"dt": dt})
        events = ([ie] if ie and ie.get("scenario") else []) + list((ie or {}).get("extra") or [])
        for ev in events:
            for a in _get(self.p, "ie_steps") or []:
                if not is_missing(a):
                    self.do(a, {"scenario": ev.get("scenario"), "delay": ev.get("delay"), "ramp": ev.get("ramp"),
                                "fraction": ev.get("fraction"), "dt": dt})
        self._csv_pos, self._csv_hdr, self.last_t = 0, None, -1.0
        self.do(_get(self.p, "run_command"))

    def run(self):
        mb = self.met_box()
        if mb:
            self.dismiss_met_box()
        self.do(_get(self.p, "run_command"))

    def met_box(self):
        """(window, T, None) while the freeze box is open; T is read from its title or text (None if there is no number)."""
        W = self.W
        want = _get(self.p, "freeze.box_title_contains")
        for h in self._tops():
            if h == self.hwnd:
                continue
            txt = W.text(h) + " " + W.box_text(h)
            if want and want in txt:
                nums = NUM.findall(txt)
                T = None
                if nums:
                    s = nums[-1].replace(",", ".")
                    T = float(s)
                    mant = s.lower().split("e")[0]
                    dec = len(mant.split(".")[1]) if "." in mant else 0
                    exp = int(s.lower().split("e")[1]) if "e" in s.lower() else 0
                    self.met_tol = 0.5 * 10.0 ** (exp - dec)
                return h, T, None
        return None

    def dismiss_met_box(self, wait=10.0):
        mb = self.met_box()
        if not mb:
            return False
        act = _get(self.p, "freeze.box_dismiss") or "id:1"
        if act == "close":
            self.W.close_window(mb[0])
        else:
            b = self._button(mb[0], act)
            if b is None:
                btns = [c for c in self.W.children(mb[0]) if "button" in self.W.cls(c).lower()]
                b = btns[0] if len(btns) == 1 else None
            if b is None:
                self.W.close_window(mb[0])
            else:
                self.W.bm_click(b)
        end = time.time() + wait
        while time.time() < end and self.met_box():
            time.sleep(0.25)
        return True

    def click_tc(self, name) -> bool:
        c = (self.p.get("components") or {}).get(name)
        if not isinstance(c, dict):
            self.log.warn("[%s] component '%s' is not in the UI profile" % (self.name, name))
            return False
        if self.met_box() and _get(self.p, "freeze.dismiss_before_actions"):
            self.dismiss_met_box()
        if not self.main_window():
            return False
        h = self._tc_cache.get(name)
        if not (h and self.W.u32.IsWindow(h)):
            h = self._button(self.hwnd, str(c["caption"])) if not is_missing(c.get("caption")) else None
            if h is None and not is_missing(c.get("x")):
                h = self._control_at(float(c["x"]), float(c["y"]),
                                     float(c.get("tolerance") or _get(self.p, "component_tolerance_px", 25) or 25))
            if h is None:
                self.log.warn("[%s] control of component '%s' not found (check the UI profile)" % (self.name, name))
                return False
            self._tc_cache[name] = h
        self._press(h)
        self.log("[%s] component %s pressed" % (self.name, name))
        time.sleep(float(_get(self.p, "action_pause_s", 0.3) or 0.3))
        return True

    # ------------------------------------------------------------ results
    def _close_db(self):
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                pass
            self._db = None

    def new_rows(self) -> List[Dict[str, float]]:
        try:
            raw = self._rows_csv() if _get(self.p, "results.method") == "csv" else self._rows_odbc()
        except Exception:
            self._close_db()
            return []
        out = []
        for d in raw:
            t = d.pop(self.tcol, None) if self.tcol != "TIME" else d.get("TIME")
            if t is None:
                continue
            d["TIME"] = float(t)
            if d["TIME"] > self.last_t:
                out.append(d)
        if out:
            self.last_t = out[-1]["TIME"]
        return out

    @staticmethod
    def _num_row(cols, row):
        d = {}
        for k, v in zip(cols, row):
            try:
                d[k] = float(v)
            except (TypeError, ValueError):
                pass
        return d

    def _rows_csv(self):
        f = self._path(_get(self.p, "results.csv.file"))
        if not os.path.exists(f):
            return []
        with open(f, "rb") as fh:
            fh.seek(self._csv_pos)
            data = fh.read()
        if not data:
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            return []
        self._csv_pos += cut + 1
        lines = data[:cut + 1].decode("utf-8-sig", "replace").splitlines()
        rows = list(csv.reader(lines, delimiter=str(_get(self.p, "results.csv.delimiter") or ",")))
        out = []
        for r in rows:
            if not r:
                continue
            if self._csv_hdr is None:
                self._csv_hdr = [x.strip() for x in r]
                self.columns = set(self._csv_hdr) | {"TIME"}
                continue
            out.append(self._num_row(self._csv_hdr, r))
        return out

    def _rows_odbc(self):
        import pyodbc
        if self._db is None:
            self._db = pyodbc.connect(self._fill(_get(self.p, "results.odbc.connection")), autocommit=True)
        cur = self._db.cursor()
        cur.execute("SELECT * FROM [%s] WHERE [%s] > ? ORDER BY [%s]" % (_get(self.p, "results.odbc.table"), self.tcol, self.tcol),
                    float(self.last_t))
        cols = [c[0] for c in cur.description]
        self.columns = set(cols) | {"TIME"}
        return [self._num_row(cols, r) for r in cur.fetchall()]

    def problem(self) -> Optional[str]:
        if not self.alive():
            return "dead"
        et = _get(self.p, "error_window_title_contains")
        if not is_missing(et) and any(et in self.W.text(h) for h in self._tops()):
            return "error"
        self._answer_dialogs()
        return None

    def cpu(self):
        if not self.pid:
            return None
        vals = [self.W.proc_cpu(p) for p in self._pids()]
        vals = [v for v in vals if v is not None]
        return sum(vals) if vals else None

    def has_dialog(self):
        """A standard dialog box (window class #32770) other than the freeze window is open."""
        mb = self.met_box()
        return any(self.W.cls(h) == "#32770" and h != self.hwnd and not (mb and h == mb[0]) for h in self._tops())

    def clear_error(self):
        et = _get(self.p, "error_window_title_contains")
        for h in self._tops():
            if not is_missing(et) and et in self.W.text(h):
                self.W.close_window(h)

    def save_error_data(self, dest):
        try:
            os.makedirs(dest, exist_ok=True)
            self._close_db()
            for key in ("results.csv.file", "results.odbc.file", "release.file"):
                f = _get(self.p, key)
                if not is_missing(f) and os.path.exists(self._path(f)):
                    shutil.copy2(self._path(f), os.path.join(dest, os.path.basename(self._path(f))))
        except Exception as e:
            self.log.warn("[%s] Could not save the error data: %s" % (self.name, e))

    def collect(self, out_dir, stem) -> dict:
        """At the end of an event sequence: stop steps, then copy the result file and the release file."""
        for a in _get(self.p, "stop_steps") or []:
            if not is_missing(a):
                try:
                    self.do(a)
                except Exception as e:
                    self.log.warn("[%s] stop step %s: %s" % (self.name, a, e))
        time.sleep(float(_get(self.p, "collect_wait_s", 1.0) or 1.0))
        self._close_db()
        os.makedirs(out_dir, exist_ok=True)
        out = {}
        rf = _get(self.p, "results.csv.file") if _get(self.p, "results.method") == "csv" else _get(self.p, "results.odbc.file")
        if not is_missing(rf) and os.path.exists(self._path(rf)):
            out["rows"] = os.path.join(out_dir, "%s_%s" % (stem, os.path.basename(self._path(rf))))
            shutil.copy2(self._path(rf), out["rows"])
        rel = self._path(_get(self.p, "release.file"))
        if os.path.exists(rel):
            out["release"] = os.path.join(out_dir, "%s_%s" % (stem, os.path.basename(rel)))
            shutil.copy2(rel, out["release"])
        return out


def make_instance(name, cfg, log, out_dir, profile):
    """Copy the template folder of the profile to <out>/ui_inst/<name> (once) and return a driver for it."""
    tpl = _get(profile, "program.template_dir")
    if not is_missing(tpl) and not os.path.isabs(tpl):                 # relative to the profile folder
        tpl = os.path.normpath(os.path.join(os.path.dirname(profile.get("_path", "")), tpl))
    inst = os.path.join(out_dir, "ui_inst", name)
    mark = os.path.join(inst, ".fcauto_copy_ok")
    if not is_missing(tpl):
        if os.path.exists(inst) and not os.path.exists(mark):
            shutil.rmtree(inst, ignore_errors=True)
        if not os.path.exists(inst):
            log("Copying the simulator template folder: %s" % inst)
            shutil.copytree(tpl, inst)
            open(mark, "w").write(os.path.abspath(tpl) + "\n")
    else:
        os.makedirs(inst, exist_ok=True)
    for f in glob.glob(os.path.join(inst, "*.lock")):
        try:
            os.remove(f)
        except OSError:
            pass
    return UISimDriver(name, profile, cfg, log, inst)
