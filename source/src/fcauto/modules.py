# -*- coding: utf-8 -*-
"""Connection layer for the physics (thermal-hydraulics) module and the dose module: registry and interface.

The dynamic event tree (DDET), branch probabilities (BDD, DICE), event sequence management, containment isolation failure
event sequences and the F–C plots are not tied to a specific code. Only the physics calculation and the dose
calculation of one event sequence are plugged in as "modules". This file defines the interface a module must follow and the
list of available modules.

  Physics module (physics_module)               Dose module (dose_module)
    external      external program (runs a command)   external  external program (runs a command)
    ui_simulator  UI-based simulator, operated by
                  mouse and keyboard (RPA) with a user-filled UI profile (fcauto.uisim)

Drivers for PCTRAN and RadPuff are not included in this repository.

The external program module ("external") connects a script or program that wraps another code (MAAP, MELCOR, RELAP,
RASCAL, HotSpot, ...) without writing Python. Exchanged files: request.json (request); rows.csv, release file, dose.csv
(results); see ExternalPhysics and ExternalDose below.
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import time

from .util import LOG, write_json

PHYSICS = {}
DOSE = {}


# ============================================================ Interface (base classes)
class PhysicsModule:
    """One run slot of a physics module. For each event sequence the DDET engine calls, in this order:

    start_run(freeze times, IE, DT)  Start the calculation at accident start (t = 0). Freeze at each freeze time.
    new_rows()     New rows [{"TIME": s, variable: value, ...}]. Variable names follow SimVarList of the WB input.
                   Required: the core-damage variable of barrier_criteria.csv, the containment pressure (MPa) for the early
                   containment failure check, and every variable used in the branch rules (Rules).
    met_box()      (0, that time, 1) while frozen at a freeze time, otherwise None.
    click_tc(name) At that time, toggle a component (TC name from TC_List): on becomes off, off becomes on. True on success.
    run()          Continue after a freeze.
    problem()      None | "error" (numerical error: the engine reruns with another DT) | "dead" (process ended).
    collect(folder, stem)  When the event sequence ends, copy the result files into the folder and return
                   {"rows": results file path, "release": release file path, ...}.
    close()        Shut down.
    """
    key = ""                    # value of the setting physics_module
    title = ""                  # name shown in messages
    description = ""
    settings = []               # module settings [(key, label, default, note)] -> cfg["physics_options"]
    source_modes = ("module",)  # release methods this module supports
    max_parallel = None         # limit on parallel runs (None = no limit)

    click_mode = "mouse_keyboard"
    pid = None

    def __init__(self, name, cfg, log=LOG):
        self.name = name
        self.cfg = cfg
        self.log = log
        self.last_t = -1.0

    def start_run(self, freeze_times, ie, dt=None):
        raise NotImplementedError

    def new_rows(self):
        raise NotImplementedError

    def met_box(self):
        return None

    def run(self):
        pass

    def click_tc(self, name):
        raise NotImplementedError

    def problem(self):
        return None

    def collect(self, out_dir, stem):
        return {}

    def close(self):
        pass

    def cpu(self):
        return None

    def has_dialog(self):
        return False

    def dismiss_met_box(self, wait=10.0):
        return False

    def save_error_data(self, dest):
        pass

    def clear_error(self):
        pass

    # ---- per module (no instance needed)
    @classmethod
    def make(cls, name, cfg, log, out_dir):
        """Create one run slot. cfg["mission_time_s"] = mission time (s), cfg["initial_on"] = components on from the start
        (TC_Status_Init)."""
        return cls(name, cfg, log)

    @classmethod
    def check(cls, cfg):
        """Pre-run check. Returns (items to fix, notes)."""
        return [], []


class DoseModule:
    """One dose module run (one event sequence). The pipeline calls start, poll (True when done), finish, dose_rem in this order.

    __init__(run folder, source file, settings, logger, label)
      settings = {"marks_s": times (s) at which the dose is read, "wall_limit_h", "options": cfg["dose_options"], ...}
    finish() must write result.json into the run folder ({"marks": {"<time s>": {"time": s, "rem": value}}, "error": ...}),
    so that a resumed run does not repeat finished event sequences.
    """
    key = ""
    title = ""
    description = ""
    settings = []               # -> cfg["dose_options"]
    poll_s = 2.0                # interval (s) for checking whether the run has finished
    start_gap_s = 0.0           # gap (s) between starts when several runs go in parallel

    def __init__(self, run_dir, source_file, cfg, log=LOG, label="dose"):
        self.run_dir = run_dir
        self.source = source_file
        self.cfg = cfg
        self.log = log
        self.label = label
        self.marks = sorted(float(x) for x in cfg.get("marks_s") or [])
        self.result = {"label": label, "source": source_file, "marks": {}, "module": self.key}

    def start(self):
        raise NotImplementedError

    def poll(self):
        raise NotImplementedError

    def finish(self, error=None):
        if error:
            self.result["error"] = str(error)
        os.makedirs(self.run_dir, exist_ok=True)
        write_json(os.path.join(self.run_dir, "result.json"), self.result)
        return self.result

    def dose_rem(self, t=None):
        t = max(self.marks) if t is None else t
        m = self.result["marks"].get(str(int(t)))
        return None if m is None or m.get("rem") is None else float(m["rem"])

    @classmethod
    def check(cls, cfg):
        return [], []


# ============================================================ Registration
def register_physics(cls):
    if not getattr(cls, "key", ""):
        raise ValueError("Physics module class has no key: %s" % cls)
    PHYSICS[cls.key] = cls
    return cls


def register_dose(cls):
    if not getattr(cls, "key", ""):
        raise ValueError("Dose module class has no key: %s" % cls)
    DOSE[cls.key] = cls
    return cls


REMOVED_DRIVERS = ("pctran", "radpuff")
REMOVED_MSG = ("%s module '%s': drivers for PCTRAN and RadPuff are not included in this repository. Connect the code "
               "through the external program module ('external') or the ui_simulator module")


def physics_key(cfg):
    return cfg.get("physics_module") or "external"


def dose_key(cfg):
    return cfg.get("dose_module") or "external"


def physics_cls(cfg_or_key):
    k = physics_key(cfg_or_key) if isinstance(cfg_or_key, dict) else cfg_or_key
    if k in REMOVED_DRIVERS:
        raise ValueError(REMOVED_MSG % ("Physics", k))
    if k not in PHYSICS:
        raise ValueError("Physics module '%s' not found (available modules: %s)" % (k, ", ".join(sorted(PHYSICS))))
    return PHYSICS[k]


def dose_cls(cfg_or_key):
    k = dose_key(cfg_or_key) if isinstance(cfg_or_key, dict) else cfg_or_key
    if k in REMOVED_DRIVERS:
        raise ValueError(REMOVED_MSG % ("Dose", k))
    if k not in DOSE:
        raise ValueError("Dose module '%s' not found (available modules: %s)" % (k, ", ".join(sorted(DOSE))))
    return DOSE[k]


def options_of(cfg, kind):
    """Module settings, with defaults filled in."""
    cls = physics_cls(cfg) if kind == "physics" else dose_cls(cfg)
    o = dict(cfg.get("%s_options" % kind) or {})
    for k, _label, default, _note in getattr(cls, "settings", []) or []:
        o.setdefault(k, default)
    return o


# ============================================================ External program module (runs a command, exchanges files)
def _quote(p):
    return '"%s"' % p


def python_cmd():
    """Value of {python}: the Python interpreter that runs the code."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(cand):
            exe = cand
    return _quote(exe)


def fill_command(cmd, request, work_dir, folder):
    if not cmd:
        raise ValueError("The external program command is empty")
    return (cmd.replace("{python}", python_cmd()).replace("{request}", _quote(request))
            .replace("{work_dir}", _quote(work_dir)).replace("{folder}", os.path.normpath(folder) if folder else work_dir))


def _popen(cmd, cwd, log_path):
    f = open(log_path, "a", encoding="utf-8", errors="replace")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000           # CREATE_NO_WINDOW
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             shell=(os.name != "nt"), **kw)
    except Exception:
        f.close()
        raise
    p._fcauto_log = f
    return p


def _kill_tree(p):
    if p is None or p.poll() is not None:
        return
    try:
        import psutil
        pr = psutil.Process(p.pid)
        for ch in pr.children(recursive=True):
            try:
                ch.kill()
            except Exception:
                pass
        pr.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    try:
        p.wait(10)
    except Exception:
        pass


def _close_log(p):
    try:
        p._fcauto_log.close()
    except Exception:
        pass


def _cpu_tree(p):
    """Total CPU time (s) of the process and its child processes. None if unknown."""
    try:
        import psutil
        pr = psutil.Process(p.pid)
        t = sum(pr.cpu_times()[:2])
        for ch in pr.children(recursive=True):
            try:
                t += sum(ch.cpu_times()[:2])
            except Exception:
                pass
        return t
    except Exception:
        return None


def console_tail(folder, n=6):
    p = os.path.join(folder or "", "console.txt")
    try:
        lines = [x.rstrip() for x in open(p, encoding="utf-8", errors="replace").read().splitlines() if x.strip()]
        return " | ".join(lines[-n:])
    except OSError:
        return ""


def _folder_check(opts, what):
    errs, notes = [], []
    cmd = (opts.get("command") or "").strip()
    if not cmd:
        errs.append("%s module: enter the command for the external program (example: {python} \"{folder}\\%s\" {request})"
                    % (what, "run_mycode.py" if what == "Physics" else "run_mydose.py"))
    fd = (opts.get("folder") or "").strip()
    if fd and not os.path.isdir(fd):
        errs.append("%s module: the external program folder does not exist: %s" % (what, fd))
    return errs, notes


class ExternalPhysics(PhysicsModule):
    """Runs an external physics program again from accident start (t = 0) for every segment.

    Segment k: compute up to freeze time T_k (the mission time if there is none; never beyond the mission time).
    Component actions up to then are given as "actions" in request.json.
    The initial component states come from TC_Status_Init of the WB input (Oper=1 and not failed = on) and are given as
    "initial_state" in request.json.
    The program writes rows.csv (header TIME, variables...; rows may be appended during the calculation), writes the T_k
    row, closes all files and exits (exit code 0).
    The end-time row (first row from T_k - 0.01 s to T_k + end_tol_s; its time is set to T_k) is passed to the engine only
    after the program has exited, so that a program that writes its release file last still delivers the complete file.
    For a code with restart files, the wrapper script may continue from the previous segment in previous_work_dir.
    The release file is written under the name release_file from request.json (in the format the dose module reads).
    """
    key = "external"
    title = "External program (runs a command, exchanges files)"
    description = ("Runs a script or program that wraps another physics code (MAAP, MELCOR, RELAP, ...). "
                   "Request: request.json. Results: rows.csv and the release file.")
    source_modes = ("module",)
    settings = [("command", "Command", "", "{python} = Python, {request} = request file, "
                 "{folder} = program folder below (no quotes). Example: {python} \"{folder}\\run_mycode.py\" {request}"),
                ("folder", "Program folder", "", "Folder with the wrapper script and input templates ({folder} in the command)"),
                ("release_file", "Release file name", "release.csv", "Name of the release file the program writes (passed to the dose module)"),
                ("end_tol_s", "End-time tolerance (s)", 1.0, "The first row up to this much past the end time also counts as the "
                 "end-time row (for codes with a fixed time step)"),
                ("segment_limit_h", "Wall-clock limit per segment (h)", 24.0, "If exceeded, the segment counts as an error and is rerun with another DT"),
                ("stall_check", "Stall check (1 on, 0 off)", 1, "1: stalled if there is no new row for 600 s and the CPU is idle for 60 s. "
                 "Use 0 for a script that computes on another PC or server and only waits")]

    def __init__(self, name, cfg, log=LOG, out_dir=""):
        super().__init__(name, cfg, log)
        self.opts = options_of(cfg, "physics")
        self.base = os.path.join(out_dir or ".", "physics_runs", name)
        self.mission = float(cfg.get("mission_time_s") or 0.0)
        self.initial_on = sorted(cfg.get("initial_on") or [])
        self.tol = float(self.opts.get("end_tol_s") or 1.0)
        self.session = "%d" % os.getpid()              # a resumed run after a crash must not share folders with leftover processes
        self.proc = None
        self.run_dir = None
        self.seg = 0
        self.seg_dir = None
        self.prev_dir = None
        self.freeze = []
        self.passed = set()
        self.frozen = None
        self.actions = []
        self.state = {}
        self._buf = ""
        self._pos = 0
        self._hdr = None
        self._pending = []
        self._held = []
        self._end = None
        self._end_done = False
        self._t0 = None
        self._err = None
        self._told = False
        self._ever_rows = False
        self._tick = 0.0
        self._cpu_base = 0.0                           # CPU time of earlier segment processes (cpu() must not drop when a segment is relaunched)
        self._cpu_last = 0.0
        self.run_no = 0

    @classmethod
    def make(cls, name, cfg, log, out_dir):
        return cls(name, cfg, log, out_dir)

    @classmethod
    def check(cls, cfg):
        return _folder_check(options_of(cfg, "physics"), "Physics")

    # ---- run
    def start_run(self, freeze_times, ie, dt=None):
        self.close()
        if self.run_dir and os.path.isdir(self.run_dir):
            shutil.rmtree(self.run_dir, ignore_errors=True)   # segment files of the previous event sequence (results were copied by collect(), failed segments to failed\)
        self.run_no += 1
        self.freeze = sorted(float(x) for x in freeze_times)
        self.passed = set()
        self.frozen = None
        self.actions = []
        self.state = {t: True for t in self.initial_on}
        self.ie, self.dt = ie, dt
        self.last_t = -1.0
        self.seg = 0
        self.seg_dir = None
        self.prev_dir = None
        self._err = None
        self.run_dir = os.path.join(self.base, "s%s_run%04d" % (self.session, self.run_no))
        if os.path.exists(self.run_dir):
            shutil.rmtree(self.run_dir, ignore_errors=True)
        self._launch()

    def _next_end(self):
        nxt = [T for T in self.freeze if T not in self.passed and T > self.last_t + 1e-9 and T < self.mission - 1e-9]
        return min(nxt) if nxt else self.mission

    def _launch(self):
        self.seg += 1
        self._end = self._next_end()
        self.prev_dir = self.seg_dir
        self.seg_dir = os.path.join(self.run_dir, "seg%02d" % self.seg)
        os.makedirs(self.seg_dir, exist_ok=True)
        req = {"protocol": "fcauto-external-physics-1", "segment": self.seg, "end_time_s": self._end,
               "end_tolerance_s": self.tol, "mission_time_s": self.mission, "dt_s": self.dt,
               "initiating_event": self.ie, "initial_state": {t: "on" for t in self.initial_on},
               "actions": [{"time_s": t, "component": c, "state": s} for t, c, s in self.actions],
               "rows_file": "rows.csv", "release_file": self.opts.get("release_file") or "release.csv",
               "work_dir": self.seg_dir, "previous_work_dir": self.prev_dir, "options": self.opts}
        rq = os.path.join(self.seg_dir, "request.json")
        write_json(rq, req)
        cmd = fill_command(self.opts.get("command"), rq, self.seg_dir, self.opts.get("folder"))
        self._buf, self._pos, self._hdr, self._pending, self._held = "", 0, None, [], []
        self._end_done = False
        self._told = False
        self._cpu_base += self._cpu_last
        self._cpu_last = 0.0
        self._t0 = time.time()
        self.proc = _popen(cmd, self.seg_dir, os.path.join(self.seg_dir, "console.txt"))
        self.pid = self.proc.pid

    def _read(self):
        p = os.path.join(self.seg_dir, "rows.csv")
        if not os.path.exists(p):
            return []
        try:
            with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
                f.seek(self._pos)
                chunk = f.read()
                self._pos = f.tell()
        except OSError:
            return []
        self._buf += chunk
        lines = self._buf.split("\n")
        self._buf = lines.pop()                        # incomplete last line: read it next time
        out = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            cells = next(csv.reader([ln]))
            if self._hdr is None:
                self._hdr = [c.strip() for c in cells]
                if "TIME" not in self._hdr:
                    self._err = "rows.csv header has no TIME column (header: %s)" % ",".join(self._hdr[:8])
                continue
            try:
                r = {h: float(v) for h, v in zip(self._hdr, cells) if v.strip() != ""}
            except ValueError:
                continue
            if "TIME" in r:
                out.append(r)
        if out:
            self._ever_rows = True
        return out

    def _fill(self):
        """Collect new rows.csv lines in _pending (so problem() can see whether the end time was reached without consuming rows)."""
        if self.proc is None:
            return
        done = self.proc.poll() is not None
        self._pending += self._read()
        if done and self._buf.strip():
            self._buf += "\n"                          # process ended: also read a last line without a newline
            self._pending += self._read()

    def _end_zone(self, t):
        return self._end - 0.01 <= t <= self._end + self.tol

    def _has_end(self):
        return bool(self._held) or any(self._end_zone(r["TIME"]) for r in self._pending)

    def new_rows(self):
        if self.proc is None:
            return []
        self._fill()
        rows, self._pending = self._pending, []
        out = []
        for r in rows:
            t = r["TIME"]
            if t <= self.last_t + 1e-9 or self._end_done:
                continue
            if t >= self._end - 0.01:
                if t <= self._end + self.tol and not self._held:
                    self._held.append(dict(r, TIME=self._end))      # end-time row: passed on after the program has exited
                continue
            out.append(r)
        if self._held and self.proc.poll() == 0:
            out.append(self._held.pop(0))
            self._held = []
            self._end_done = True
            if self._end < self.mission - 1e-9:
                self.frozen = self._end
                self.passed.add(self._end)
        if out:
            self.last_t = out[-1]["TIME"]
        return out

    def met_box(self):
        return (0, self.frozen, 1) if self.frozen is not None else None

    def run(self):
        if self.frozen is None:
            return
        self.frozen = None
        _close_log(self.proc)
        self._launch()

    def click_tc(self, name):
        on = not self.state.get(name, False)
        self.state[name] = on
        t = self.frozen if self.frozen is not None else max(self.last_t, 0.0)
        self.actions.append((t, name, "on" if on else "off"))
        return True

    def _keep_failed(self):
        """Copy a failed segment folder to physics_runs\\Pn\\failed\\ (so it is not deleted when the next event sequence starts)."""
        try:
            dst = os.path.join(self.base, "failed", "%s_seg%02d" % (os.path.basename(self.run_dir), self.seg))
            shutil.copytree(self.seg_dir, dst, dirs_exist_ok=True)
            return dst
        except Exception:
            return self.seg_dir

    def _tell(self, why):
        if self._told:
            return
        self._told = True
        where = self._keep_failed()
        self.log.warn("[%s] External physics program: %s (segment %d, end time %g s, last row %g s). Console output: %s\\console.txt%s"
                      % (self.name, why, self.seg, self._end, self.last_t, where,
                         (" Last lines: " + console_tail(self.seg_dir)) if console_tail(self.seg_dir) else ""))

    def problem(self):
        from .ddet import EngineFatal
        if self._err:
            self._tell(self._err)
            raise EngineFatal("The output format of the external physics program is wrong: %s (see the ExternalPhysics docstring)" % self._err)
        if self.proc is None:
            return None
        rc = self.proc.poll()
        if rc is None:
            lim = float(self.opts.get("segment_limit_h") or 24.0) * 3600.0
            if time.time() - self._t0 > lim:
                _kill_tree(self.proc)
                self._tell("stopped: segment wall-clock limit of %g h exceeded" % (lim / 3600))
                return "error"
            return None
        if rc != 0:
            self._fill()
            self._tell("exit code %s" % rc)
            if not self._ever_rows:
                raise EngineFatal("The external physics program ended with exit code %s without writing a single result row. "
                                  "Check the command and the program folder (%s)" % (rc, console_tail(self.seg_dir, 3) or "console.txt is empty"))
            return "error"
        self._fill()
        if self.frozen is None and not self._end_done and not self._has_end():
            self._tell("exited normally (code 0) but wrote no row at the end time %g s (tolerance %g s)" % (self._end, self.tol))
            return "dead"
        return None

    def cpu(self):
        if self.proc is None or self.proc.poll() is not None:
            return None
        if not float(self.opts.get("stall_check", 1) or 0):
            self._tick += 10.0                         # stall check off: always 'busy' (only the segment wall-clock limit applies)
            return self._tick
        c = _cpu_tree(self.proc)
        if c is None:
            return time.time()
        self._cpu_last = max(self._cpu_last, c)
        return self._cpu_base + self._cpu_last

    def save_error_data(self, dest):
        try:
            if self.seg_dir and os.path.isdir(self.seg_dir):
                shutil.copytree(self.seg_dir, dest, dirs_exist_ok=True)
        except Exception:
            pass

    def clear_error(self):
        self._err = None

    def collect(self, out_dir, stem):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.wait(120)                    # the end-time row is passed on after exit, so the process has usually ended already
            except Exception:
                pass
        os.makedirs(out_dir, exist_ok=True)
        files = {}
        src = os.path.join(self.seg_dir, "rows.csv")
        if os.path.exists(src):
            files["rows"] = os.path.join(out_dir, "%s_rows.csv" % stem)
            shutil.copy2(src, files["rows"])
        rel = os.path.join(self.seg_dir, self.opts.get("release_file") or "release.csv")
        if os.path.exists(rel):
            files["release"] = os.path.join(out_dir, "%s_%s" % (stem, os.path.basename(rel)))
            shutil.copy2(rel, files["release"])
        else:
            self.log.warn("[%s] The external physics program did not write the release file %s (no dose can be calculated for this event sequence)" % (self.name, rel))
        extra = os.path.join(self.seg_dir, "outputs.json")       # extra files the program wants to keep {name: relative path}
        if os.path.exists(extra):
            try:
                for k, rp in json.load(open(extra, encoding="utf-8")).items():
                    p = os.path.join(self.seg_dir, rp)
                    if os.path.exists(p):
                        files[k] = os.path.join(out_dir, "%s_%s" % (stem, os.path.basename(p)))
                        shutil.copy2(p, files[k])
            except Exception as e:
                self.log.warn("[%s] Could not read outputs.json: %s" % (self.name, e))
        shutil.copy2(os.path.join(self.seg_dir, "console.txt"), os.path.join(out_dir, "%s_console.txt" % stem)) \
            if os.path.exists(os.path.join(self.seg_dir, "console.txt")) else None
        write_json(os.path.join(out_dir, "%s_actions.json" % stem),
                   {"initial_on": self.initial_on, "actions": self.actions, "segments": self.seg})
        return files

    def close(self):
        if self.proc is not None:
            _kill_tree(self.proc)
            _close_log(self.proc)
        self.proc = None

class ExternalDose(DoseModule):
    """External dose program. It gets request.json (source file, dose times), writes dose.csv (time_s, tede_rem) and exits."""
    key = "external"
    title = "External program (runs a command, exchanges files)"
    description = ("Runs a script or program that wraps another dose code (RASCAL, HotSpot, MACCS, ...). "
                   "Request: request.json. Result: dose.csv.")
    settings = [("command", "Command", "", "Placeholders {python}, {request}, {folder}. Example: {python} \"{folder}\\run_mydose.py\" {request}"),
                ("folder", "Program folder", "", "Folder with the wrapper script and weather input ({folder} in the command)")]
    poll_s = 2.0

    def __init__(self, run_dir, source_file, cfg, log=LOG, label="dose"):
        super().__init__(run_dir, source_file, cfg, log, label)
        self.opts = dict(cfg.get("options") or {})
        self.proc = None
        self._t0 = None

    @classmethod
    def check(cls, cfg):
        return _folder_check(options_of(cfg, "dose"), "Dose")

    def start(self):
        if os.path.exists(self.run_dir):
            shutil.rmtree(self.run_dir, ignore_errors=True)
        os.makedirs(self.run_dir, exist_ok=True)
        req = {"protocol": "fcauto-external-dose-1", "source_file": self.source,
               "marks_s": self.marks, "dose_file": "dose.csv", "work_dir": self.run_dir, "options": self.opts}
        rq = os.path.join(self.run_dir, "request.json")
        write_json(rq, req)
        cmd = fill_command(self.opts.get("command"), rq, self.run_dir, self.opts.get("folder"))
        self._t0 = time.time()
        self.proc = _popen(cmd, self.run_dir, os.path.join(self.run_dir, "console.txt"))

    def poll(self):
        if self.proc is None:
            return True
        if self.proc.poll() is None:
            lim = float(self.cfg.get("wall_limit_h") or 40) * 3600.0
            if time.time() - self._t0 > lim:
                _kill_tree(self.proc)
                raise RuntimeError("The dose program exceeded the wall-clock limit of %g h" % (lim / 3600))
            return False
        return True

    def finish(self, error=None):
        if self.proc is not None:
            if self.proc.poll() is None:
                _kill_tree(self.proc)
            rc = self.proc.poll()
            _close_log(self.proc)
            if rc not in (0, None) and not error:
                error = "Dose program exit code %s (%s\\console.txt%s)" % (rc, self.run_dir,
                                                                    (": " + console_tail(self.run_dir, 3)) if console_tail(self.run_dir, 3) else "")
        self.result["wall_s"] = round(time.time() - (self._t0 or time.time()), 1)
        if not error:
            p = os.path.join(self.run_dir, "dose.csv")
            got = {}
            if os.path.exists(p):
                with open(p, encoding="utf-8-sig") as f:
                    rd = csv.DictReader(f)
                    for r in rd:
                        try:
                            got[float(r["time_s"])] = float(r["tede_rem"])
                        except (KeyError, ValueError, TypeError):
                            continue
            for m in self.marks:
                k = min(got, key=lambda x: abs(x - m)) if got else None
                if k is not None and abs(k - m) <= 1.0:
                    self.result["marks"][str(int(m))] = {"time": m, "raw": got[k], "rem": got[k]}
            if not got:
                error = "dose.csv is missing or empty (expected header time_s, tede_rem; %s)" % self.run_dir
            elif len(self.result["marks"]) < len(self.marks):
                error = "Dose times missing from dose.csv: %s" % [m for m in self.marks if str(int(m)) not in self.result["marks"]]
        self.proc = None
        return DoseModule.finish(self, error)


class UISimPhysics(PhysicsModule):
    """Generic driver for a UI-based simulator (fcauto.uisim): mouse and keyboard RPA with a user-filled UI profile."""
    key = "ui_simulator"
    title = "UI-based simulator (RPA driver with a UI profile)"
    description = ("Operates the windows of a simulator program with the mouse and keyboard, as a user would: freeze times, run, "
                   "component buttons at the branch times, result rows. Every product-specific item comes from the UI profile "
                   "(input_template\\UI_Profile.json).")
    source_modes = ("module",)
    settings = [("profile", "UI profile file (JSON)", "", "Profile of your simulator (template: input_template\\UI_Profile.json)")]

    @classmethod
    def _profile(cls, cfg):
        from .uisim import load_profile
        return load_profile(options_of(cfg, "physics").get("profile"))

    @classmethod
    def make(cls, name, cfg, log, out_dir):
        from .uisim import make_instance
        return make_instance(name, cfg, log, out_dir, cls._profile(cfg))

    @classmethod
    def check(cls, cfg):
        from .uisim import profile_problems
        try:
            p = cls._profile(cfg)
        except ValueError as e:
            return ["Physics module (UI-based simulator): %s (setting physics_options, profile)" % e], []
        errs = profile_problems(p)
        notes = []
        rd_ = p.get("require_desktop")
        if os.name == "nt" and (rd_ in (None, "") or bool(rd_)):
            try:
                import ctypes
                sid = ctypes.c_ulong()
                if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)) and sid.value == 0:
                    errs.append("The UI-based simulator needs the desktop of a logged-on user; this program runs in session 0 "
                                "(service, no display). Run it on a logged-on desktop (or set require_desktop to false in the "
                                "UI profile if your simulator works without one)")
            except Exception:
                pass
        return errs, notes

    @classmethod
    def check_wb(cls, cfg, wb):
        """Components switched in the KooN rows that the UI profile does not define."""
        from .uisim import component_names
        try:
            have = set(component_names(cls._profile(cfg)))
        except ValueError:
            return [], []
        used = {t for ks in wb.koons.values() for k in ks for t in k.on + k.off + k.rec_on + k.rec_off + k.fail_on + k.fail_off}
        miss = sorted(used - have)
        return (["UI profile: no entry under components for %s (switched in the KooN rows)" % ", ".join(miss)] if miss else []), []

    @classmethod
    def verify_table(cls, cfg):
        from .uisim import verify_table
        try:
            return verify_table(cls._profile(cfg))
        except ValueError:
            return {}


register_physics(ExternalPhysics)
register_physics(UISimPhysics)
register_dose(ExternalDose)
