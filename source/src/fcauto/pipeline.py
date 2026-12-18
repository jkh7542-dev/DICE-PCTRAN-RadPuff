# -*- coding: utf-8 -*-
"""Overall flow: pre-run check > DDET or MCET (physics module) > release > dose module > F–C plots.

Run modes
  batch      : physics module for all event sequences > dose module for all N and D event sequences (n_dose at a time) > F–C plot
  sequential : one event sequence at a time; as soon as an event sequence ends: release > dose > F–C plot update > next event sequence
Restarting with the same output folder skips finished event sequences and doses and continues (only if the calculation settings are the same).
"""
import csv
import hashlib
import json
import os
import shutil
import time

from . import fc as FC
from . import modules as M
from .config import resolve_paths
from .mcet import MCETEngine
from .ddet import DDETEngine
from .quant import Quantifier
from .sourceterm import build_source
from .util import LOG, StopFlag, read_json, write_json
from .wb import WBInput

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

# Settings that must be the same when resuming (otherwise new results would mix with old ones)
CALC_KEYS = ["tree_method", "mcet_samples", "mcet_seed", "ie_code", "ie_delay", "ie_ramp", "ie_fraction", "extra_events", "branch_filter", "ie_frequency_override", "mission_time_s", "cutoff", "dt",
             "quant_method", "prob_source", "caltype1_time", "complement_pairs", "complement_auto", "tc_rule", "no_recovery",
             "source_mode", "dose_marks_s", "cif_split", "cif_prob",
             "physics_module", "dose_module", "physics_options", "dose_options"]


def _norm(v):
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    return v


def calc_diff(old, new, active_ie=None):
    """Compare calculation settings when resuming. 14 and 14.0, and an empty ie_code and the Active initiating event in IE_Status,
    count as equal."""
    def prep(c):
        from .config import DEFAULTS
        c = dict(DEFAULTS, **(c or {}))
        c["ie_code"] = c.get("ie_code") or active_ie or ""
        for k in ("physics_options", "dose_options"):            # wall-clock and stall-check values do not affect results; leave them out
            c[k] = {a: b for a, b in (c.get(k) or {}).items() if a not in ("segment_limit_h", "stall_check")}
        return c
    o, n = prep(old), prep(new)
    return [k for k in CALC_KEYS if json.dumps(_norm(o.get(k)), sort_keys=True) != json.dumps(_norm(n.get(k)), sort_keys=True)]


def hms(t):
    """Seconds in a readable unit (7200 -> '2 h', 1800 -> '30 min', 300 -> '5 min', 1000 -> '1000 s')."""
    t = float(t)
    if t >= 3600 and abs(t / 36.0 - round(t / 36.0)) < 1e-9:      # whole hundredths of an hour (5400 -> 1.5 h)
        return "%g h" % round(t / 3600, 3)
    if t >= 60 and abs(t / 60.0 - round(t / 60.0)) < 1e-9:
        return "%g min" % round(t / 60)
    return "%g s" % t


class PreflightError(ValueError):
    pass


def input_hash(folder):
    h = hashlib.md5()
    for f in sorted(os.listdir(folder)):
        p = os.path.join(folder, f)
        if os.path.isfile(p) and not f.startswith("~$"):
            h.update(f.encode())
            h.update(open(p, "rb").read())
    return h.hexdigest()


def _md5_files(paths):
    h = hashlib.md5()
    n = 0
    for p in paths:
        if p and os.path.isfile(p):
            h.update(os.path.basename(p).lower().encode())
            with open(p, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
            n += 1
    return h.hexdigest() if n else None


def settings_fingerprint(c):
    """md5 of the module programs in the program folders of the module options (stored in input_hash.json, compared on resume)."""
    fp = {}
    for kind in ("physics", "dose"):
        d = (c.get("%s_options" % kind) or {}).get("folder")
        if d and os.path.isdir(d):
            fp["%s_folder_md5" % kind] = _md5_files(sorted(os.path.join(d, f) for f in os.listdir(d)
                                                           if os.path.isfile(os.path.join(d, f)) and f.lower().endswith((".py", ".bat", ".cmd", ".exe"))))
    return {k: v for k, v in fp.items() if v}


class Pipeline:
    def __init__(self, cfg, log=LOG, stop: StopFlag = None, on_progress=None):
        self.cfg = resolve_paths(cfg)
        self.log = log
        self.stop = stop or StopFlag()
        self.on_progress = on_progress
        self.wb = None
        self.q = None
        self.out = os.path.abspath(self.cfg["out_dir"]) if self.cfg.get("out_dir") else ""
        self.doses = {}
        self.dose_errors = {}
        self.dose_fatal = None
        self.step = 0
        self.ie = None

    # ============================================================ pre-run check
    def check(self, mode=None, resume=True, for_run=True):
        """Pre-run check. Returns (list of things to fix, list of notes). Reads the inputs and fills self.wb etc."""
        c = self.cfg
        errs, notes = [], []
        if not c.get("wb_dir"):
            errs.append("Required field empty: DICE WB input folder (config key wb_dir)")
            return errs, notes
        if not os.path.isdir(c["wb_dir"]):
            errs.append("DICE WB input folder not found: %s" % c.get("wb_dir"))
            return errs, notes
        pk, dk = M.physics_key(c), M.dose_key(c)
        pcls = dcls = None
        try:
            pcls = M.physics_cls(c)
        except ValueError as e:
            errs.append(str(e))
        try:
            dcls = M.dose_cls(c)
        except ValueError as e:
            errs.append(str(e))
        if errs:
            return errs, notes
        try:
            self.wb = WBInput(c["wb_dir"], self.log)
        except Exception as e:
            errs.append("Could not read the DICE WB input: %s" % e)
            return errs, notes
        errs += list(getattr(self.wb, "errors", None) or [])
        errs += self._required(c, pk)
        errs += self._ranges(c, pk, dk)
        try:
            self._ie()
        except ValueError as e:
            errs.append(str(e))
            return errs, notes
        if self._mission() is None:
            errs.append("barrier_criteria.csv has no MISSION_TIME row and no simulation time is set. Enter the simulation time "
                        "(config key mission_time_s) or add a MISSION_TIME row")
        errs += self._path_errors(c)
        if c.get("source_mode") not in pcls.source_modes:
            errs.append("Unknown release method (source_mode) '%s'. Physics module '%s' supports: %s (the release file of the physics "
                        "module is passed to the dose module as is)" % (c.get("source_mode"), pk, ", ".join(pcls.source_modes)))
        try:
            e2, n2 = pcls.check(c)
            errs += e2
            notes += n2
            if hasattr(pcls, "check_wb"):
                e2, n2 = pcls.check_wb(c, self.wb)
                errs += e2
                notes += n2
            e2, n2 = dcls.check(c)
            errs += e2
            notes += n2
        except Exception as e:
            errs.append("Module check error: %s" % e)
        notes += self.wb.warnings
        marks = [float(x) for x in c.get("dose_marks_s") or []]
        if not marks:
            errs.append("Enter the dose read-out times (config key "
                        "dose_marks_s). At least one time is needed")
        dt_ = float(c.get("dose_time_s") or (max(marks) if marks else 0))
        if marks and int(dt_) not in [int(m) for m in marks]:
            errs.append("The F–C dose time %.0f s is not one of the dose read-out times %s. Add it to the read-out times or change the F–C dose time"
                        % (dt_, marks))
        mission = self._mission() or 0.0
        if marks and mission and max(marks) > mission + 1:
            notes.append("The last dose read-out time %.0f s is later than the mission time %.0f s. The release ends at the mission time, so check that "
                         "the dose module reaches that time"
                         % (max(marks), mission))
        vt = getattr(pcls, "verify_table", lambda _c: {})(c) or {}
        if any(v.get("pmax") is not None for v in vt.values()) and not str(c.get("verify_pressure_var") or "").strip():
            errs.append("A component check uses verify_pmax: enter the result variable of the pressure it is compared with "
                        "(config key verify_pressure_var)")
        if c.get("cif_split"):
            if c.get("source_mode") == "module":
                notes.append("Isolation-failure split: the module's release file is used as is, so each isolation-failure event sequence gets the same "
                             "dose as its isolation-success pair (to include isolation-failure leakage, the module must write it into the release file)")
        if self.out and for_run:
            if os.path.exists(self.out) and not os.path.isdir(self.out):
                errs.append("The output folder path is an existing file: %s. Choose another folder" % self.out)
            st = os.path.join(self.out, "ddet", "state.json")
            if os.path.exists(st) and not resume:
                errs.append("The output folder already has results of an earlier run. To start over, choose an empty folder: %s" % self.out)
            if os.path.exists(st) and resume:
                old = read_json(os.path.join(self.out, "run_config.json"), {})
                act = next((x.code for x in self.wb.ies if x.active == 1 and x.code != "MANUAL"), None)
                diff = calc_diff(old, c, act)
                if diff:
                    errs.append("The settings differ from the earlier calculation in this output folder (%s). Resume with the same settings or choose a new folder"
                                % ", ".join(diff))
                ih = read_json(os.path.join(self.out, "input_hash.json"), {})
                oh = ih.get("hash")
                if oh and oh != input_hash(c["wb_dir"]):
                    errs.append("The WB input files have changed since this output folder was created. Choose a new folder")
                now = settings_fingerprint(c)
                for k, what in (("physics_folder_md5", "The program folder of the physics module"),
                                ("dose_folder_md5", "The program folder of the dose module")):
                    if ih.get(k) and now.get(k) and ih[k] != now[k]:
                        errs.append("%s has changed since this output folder was created, so new results would not match the old ones. "
                                    "Undo the change or choose a new output folder" % what)
        if mode == "sequential" and int(c.get("n_dose", 1)) > 1:
            notes.append("Sequential mode runs one dose calculation at a time (the number of parallel dose runs is not used)")
        return errs, notes

    def _mission(self):
        """Simulation (mission) time: the setting, or MISSION_TIME of barrier_criteria.csv. None if neither is given."""
        v = self.cfg.get("mission_time_s")
        if v not in (None, ""):
            return float(v)
        m = self.wb.criterion_value("MISSION_TIME") if self.wb is not None else None
        return float(m) if m not in (None, "") else None

    @staticmethod
    def _ranges(c, pk, dk):
        """Range checks of the settings."""
        errs = []

        def num(key):
            v = c.get(key)
            if v is None or (isinstance(v, str) and not v.strip()):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                errs.append("The setting %s must be a number: %r" % (key, v))
                return "bad"

        def need_int(key, lo, label):
            v = num(key)
            if v is None:
                errs.append("Enter %s (config key %s)" % (label, key))
            elif v != "bad" and (v < lo or abs(v - round(v)) > 1e-9):
                errs.append("%s (config key %s) must be a whole number of at least %d: %s" % (label, key, lo, c.get(key)))

        for key, label in (("ie_delay", "Initiating-event delay"), ("ie_ramp", "Ramp time")):
            v = num(key)
            if v is None:
                errs.append("Enter the %s in seconds (config key %s)" % (label, key))
            elif v != "bad" and v < 0:
                errs.append("The %s (config key %s) must be at least 0 s: %s" % (label, key, c.get(key)))
        v = num("dt")
        if v is None:
            errs.append("Enter the time step DT for the physics module (config key dt)")
        if v not in (None, "bad") and v <= 0:
            errs.append("The time step DT (config key dt) must be greater than 0: %s" % c.get("dt"))
        need_int("n_physics", 1, "the number of parallel physics runs")
        need_int("n_dose", 1, "the number of parallel dose runs")
        need_int("max_retries", 0, "the maximum number of re-runs")
        need_int("mc_samples", 0, "the number of Monte Carlo samples")
        v = num("mission_time_s")
        if v not in (None, "bad") and v <= 0:
            errs.append("The simulation time (config key mission_time_s) must be greater than 0: %s" % c.get("mission_time_s"))
        bad = []
        for x in c.get("dose_marks_s") or []:
            try:
                if float(x) <= 0:
                    bad.append(x)
            except (TypeError, ValueError):
                bad.append(x)
        if bad:
            errs.append("Dose read-out times (config key dose_marks_s) must be numbers greater than 0: %s" % bad)
        v = num("wall_limit_h")
        if v not in (None, "bad") and v <= 0:
            errs.append("The wall-clock limit of a dose run (config key wall_limit_h) must be greater than 0 h: %s" % c.get("wall_limit_h"))
        return errs

    @staticmethod
    def _path_errors(c):
        """A wrapper command of an external program module that names a file in {folder}: that file must exist."""
        import re
        errs = []
        for kind, label in (("physics", "Physics"), ("dose", "Dose")):
            if (c.get("%s_module" % kind) or "external") != "external":
                continue
            o = c.get("%s_options" % kind) or {}
            cmd, fd = (o.get("command") or "").strip(), (o.get("folder") or "").strip()
            for name in re.findall(r"\{folder\}[\\/]([^\"'\s]+)", cmd):
                if not fd:
                    errs.append("%s module: the command uses {folder}, but the program folder is empty (config key %s_options, folder)"
                                % (label, kind))
                elif not os.path.isfile(os.path.join(fd, name)):
                    errs.append("%s module: the program file named in the command does not exist: %s" % (label, os.path.join(fd, name)))
        return errs

    @staticmethod
    def _required(c, pk):
        """Inputs that have no program default: the user must enter them. Each message names the field and the config key."""
        errs = []

        def val(key):
            v = c.get(key)
            if v is None or (isinstance(v, str) and not v.strip()):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return "bad"

        tm = c.get("tree_method") or "ddet"
        cut = val("cutoff")
        if tm not in ("ddet", "mcet"):
            errs.append("tree_method must be 'ddet' or 'mcet': %s" % c.get("tree_method"))
        if tm == "mcet":
            n = val("mcet_samples")
            if n is None:
                errs.append("MCET: enter the number of samples (config key mcet_samples)")
            elif n == "bad" or n < 1 or abs(n - round(n)) > 1e-9:
                errs.append("MCET: the number of samples (config key mcet_samples) must be a whole number of at least 1: %s" % c.get("mcet_samples"))
            sd = val("mcet_seed")
            if sd == "bad" or (sd is not None and abs(sd - round(sd)) > 1e-9):
                errs.append("MCET: the seed (config key mcet_seed) must be a whole number or empty: %s" % c.get("mcet_seed"))
            if c.get("branch_filter"):
                errs.append("MCET: branch_filter (splitting the tree over several PCs) is for the DDET only; leave it empty")
        elif cut is None:
            errs.append("Enter the truncation cutoff (config key cutoff). "
                        "A number between 0 and 1")
        elif cut == "bad" or not 0 < cut < 1:
            errs.append("The truncation cutoff (config key cutoff) must be a number between 0 and 1: %s" % c.get("cutoff"))
        fr = val("ie_fraction")
        if fr == "bad" or (fr is not None and fr < 0):
            errs.append("The initiating-event size (config key ie_fraction) must be a number of at least 0: %s" % c.get("ie_fraction"))
        if c.get("cif_split"):
            pc = val("cif_prob")
            if pc is None:
                errs.append("The isolation-failure split is on: enter the isolation-failure probability P (config key cif_prob)")
            elif pc == "bad" or not 0 < pc < 1:
                errs.append("The isolation-failure probability (cif_prob) must be between 0 and 1: %s" % c.get("cif_prob"))
            al = val("cif_alpha")
            if al is None:
                errs.append("The isolation-failure split is on: enter the beta alpha for P (config key cif_alpha). Use 0 to keep P constant")
            elif al == "bad" or al < 0:
                errs.append("The beta alpha for P (cif_alpha) must be a number of at least 0: %s" % c.get("cif_alpha"))
        return errs

    def prepare(self, mode=None, resume=True):
        c = self.cfg
        if not c.get("out_dir"):
            raise PreflightError("Set the output folder")
        os.makedirs(self.out, exist_ok=True)
        self.log.set_file(os.path.join(self.out, "log.txt"))
        self.log("=" * 70)
        self.log("Thermal-hydraulics module %s, dose module %s, source term %s" % (M.physics_key(c), M.dose_key(c), c.get("source_mode")))
        stopf = os.path.join(self.out, "STOP")
        if os.path.exists(stopf):
            os.remove(stopf)
            self.log.warn("Removed a leftover STOP file from the output folder")
        errs, notes = self.check(mode, resume)
        for n in notes:
            self.log.warn("Note: " + n)
        if errs:
            for e in errs:
                self.log.error("To fix: " + e)
            raise PreflightError("Pre-run check: %d item(s) to fix:\n- %s" % (len(errs), "\n- ".join(errs)))
        try:
            self.q = Quantifier(self.wb, c["quant_method"], c["prob_source"], c.get("caltype1_time"),
                                complement_pairs=c.get("complement_pairs"), complement_auto=bool(c.get("complement_auto")),
                                mission_time_s=self._mission(), log=self.log)
        except ValueError as e:
            raise PreflightError("Pre-run check: the branch probabilities cannot be computed: %s" % e)
        self._snapshot()
        write_json(os.path.join(self.out, "run_config.json"), c)
        if not os.path.exists(os.path.join(self.out, "input_hash.json")):
            write_json(os.path.join(self.out, "input_hash.json"), dict({"hash": input_hash(c["wb_dir"])}, **settings_fingerprint(c)))
        self.log("Input summary: %s" % json.dumps(self.wb.summary(), ensure_ascii=False))
        return {"summary": self.wb.summary(), "notes": notes, "ie": self.ie}

    def _ie(self):
        c = self.cfg
        code = c.get("ie_code") or next((x.code for x in self.wb.ies if x.active == 1 and x.code != "MANUAL"), None)
        if not code:
            raise ValueError("No initiating event has Active=1 in IE_Status.csv. Set one there or set ie_code")
        ie = self.wb.ie(code)
        if ie is None:
            raise ValueError("Initiating event '%s' is not in IE_List.csv" % code)
        freq = float(c["ie_frequency_override"]) if c.get("ie_frequency_override") else ie.effective_frequency
        self.ie = {"code": ie.code, "scenario": ie.scenario, "delay": float(c["ie_delay"]), "ramp": float(c["ie_ramp"]),
                   "fraction": None if c.get("ie_fraction") in (None, "") else float(c["ie_fraction"]), "frequency": freq, "name": ie.name,
                   "extra": [dict(scenario=str(x["scenario"]), delay=float(x.get("delay", c["ie_delay"])), ramp=float(x.get("ramp", c["ie_ramp"])),
                                  fraction=None if x.get("fraction") in (None, "") else float(x["fraction"])) for x in (c.get("extra_events") or [])]}
        return self.ie

    def _snapshot(self):
        d = os.path.join(self.out, "input_snapshot")
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(self.cfg["wb_dir"]):
            p = os.path.join(self.cfg["wb_dir"], f)
            if os.path.isfile(p):
                shutil.copy2(p, os.path.join(d, f))

    # ============================================================ drivers
    def _drivers(self, n):
        """n run slots of the physics module (registry in modules.py)."""
        c = self.cfg
        cls = M.physics_cls(c)
        dcfg = dict(c, mission_time_s=float(self._mission()),
                    initial_on=sorted(t for t, (o, s) in self.wb.tc_init.items() if o and not s))   # components that are on in TC_Status_Init
        if cls.max_parallel:
            n = min(n, int(cls.max_parallel))
        return [cls.make("P%d" % (i + 1), dcfg, self.log, self.out) for i in range(n)]

    def _engine(self, n, on_leaf=None):
        c = self.cfg
        ecfg = dict(c, ie=self.ie, ie_frequency=self.ie["frequency"], verify=getattr(M.physics_cls(c), "verify_table", lambda _c: {})(c))
        cls = MCETEngine if (c.get("tree_method") or "ddet") == "mcet" else DDETEngine
        return cls(self.wb, self.q, self._drivers(n), ecfg, self.out, self.log, self.stop,
                   on_leaf=on_leaf, on_progress=self.on_progress)

    # ============================================================ isolation-failure split (optional)
    def _split_cif(self, leaves):
        """Isolation-failure split (cif_split): each N and D event sequence is split into isolation success (frequency x (1 - P))
        and isolation failure (frequency x P). An isolation-failure event sequence is created only if the event sequence probability x P is
        at or above the truncation cutoff. Both use the same physics run and the same release file, so the dose is the same."""
        c = self.cfg
        if not c.get("cif_split"):
            return leaves
        p = float(c["cif_prob"])
        cut = float(c.get("cutoff") or 0.0)
        out = []
        for s in leaves:
            ok = dict(s, cif=False)
            for k in ("frequency", "frequency_p5", "frequency_p95"):
                if s.get(k) is not None:
                    ok[k] = s[k] * (1.0 - p)
            out.append(ok)
            if float(s.get("prob") or 0.0) * p >= cut:
                f = dict(s, cif=True, base_id=s["seq_id"], seq_id=s["seq_id"] + "_CIF", history=s["history"] + " (isolation failure)")
                for k in ("frequency", "frequency_p5", "frequency_p95"):
                    if s.get(k) is not None:
                        f[k] = s[k] * p
                out.append(f)
        return out

    def _cif_reuse(self, seq):
        """With the module's release file as is, an isolation-failure event sequence has the same release
        as its pair, so the dose calculation is not repeated and the pair's dose is used."""
        return bool(seq.get("cif")) and self.cfg["source_mode"] == "module"

    # ============================================================ dose module
    def _dose_class(self):
        return M.dose_cls(self.cfg)

    def _dose_name(self):
        k = M.dose_key(self.cfg)
        return {"external": "Dose (external program)"}.get(k, "Dose (%s)" % k)

    def _finish_error(self, sid, run):
        """Put an error that finish() wrote into the result (dose module ended without an exception) into the log and missing_dose."""
        err = (getattr(run, "result", None) or {}).get("error")
        if err and err != "stopped":
            self.dose_errors[sid] = str(err)
            self.log.error("%s: no result for %s: %s" % (self._dose_name(), sid, err))

    def _dose_poll(self):
        return float(getattr(self._dose_class(), "poll_s", 10.0))

    def _dose_time(self):
        return float(self.cfg.get("dose_time_s") or max(self.cfg["dose_marks_s"]))

    def _dose_dir(self, sid):
        dk = M.dose_key(self.cfg)
        return os.path.join(self.out, "sequences", sid, "dose_%s_%s" % (dk, self.cfg["source_mode"]))

    def _load_dose(self, sid):
        r = read_json(os.path.join(self._dose_dir(sid), "result.json"))
        if r and r.get("marks") and not r.get("error"):
            m = r["marks"].get(str(int(self._dose_time())))
            if m is not None and m.get("rem") is not None:
                return float(m["rem"])
        return None

    def _make_run(self, seq):
        c = self.cfg
        sid = seq["seq_id"]
        sdir = os.path.join(self.out, "sequences", sid)
        src = build_source(seq, c["source_mode"], sdir, log=self.log)
        rcfg = {"marks_s": c["dose_marks_s"], "wall_limit_h": c["wall_limit_h"], "options": M.options_of(c, "dose")}
        cls = self._dose_class()
        return cls(self._dose_dir(sid), src, rcfg, self.log, label="%s %s" % (cls.title or M.dose_key(c), sid))

    def dose_one(self, seq):
        sid = seq["seq_id"]
        if self._cif_reuse(seq):
            d = self.doses.get(seq["base_id"])
            if d is None:
                d = self._load_dose(seq["base_id"])
            if d is not None:
                self.doses[sid] = d
            return d
        d = self._load_dose(sid)
        if d is not None:
            self.doses[sid] = d
            return d
        run = None
        err = None
        try:
            run = self._make_run(seq)
            run.start()
            while not run.poll():
                if self.stop.is_set():
                    err = "stopped"
                    return None
                self.stop.sleep(self._dose_poll())
        except Exception as e:
            err = e
            self.dose_errors[sid] = str(e)
            self.log.error("%s failed for %s: %s" % (self._dose_name(), sid, e))
            if type(e).__name__.endswith("SetupError"):    # a setup problem fails every event sequence the same way: stop the dose queue
                self.dose_fatal = str(e)
                self.stop.set()
            return None
        finally:
            if run is not None:
                run.finish(error=err)
        self._finish_error(sid, run)
        d = run.dose_rem(self._dose_time())
        if d is not None:
            self.doses[sid] = d
        return d

    def dose_all(self, seqs):
        """All-first order: compute the doses (n_dose in parallel). The F–C preview (fc_latest.png, fc\\steps) gains one point
        each time a dose finishes; the final F–C plots are drawn afterwards by fc_final()."""
        reuse = [s for s in seqs if self._cif_reuse(s)]

        def share():
            for s in reuse:
                d = self.doses.get(s["base_id"])
                if d is not None:
                    self.doses[s["seq_id"]] = d

        def on_dose():
            share()
            try:
                self._fc_step(seqs)
            except Exception as e:                    # a plot problem must never stop the dose queue
                self.log.warn("F–C preview could not be updated: %s" % e)

        ok = self._dose_all([s for s in seqs if not self._cif_reuse(s)], on_dose=on_dose)
        share()
        return ok

    def _dose_all(self, seqs, on_dose=None):
        todo = []
        for s in seqs:
            d = self._load_dose(s["seq_id"])
            if d is not None:
                self.doses[s["seq_id"]] = d
            else:
                todo.append(s)
        self.log("%s: %d done, %d to run, %d at a time" % (self._dose_name(), len(seqs) - len(todo), len(todo), self.cfg["n_dose"]))
        if on_dose and len(todo) < len(seqs):
            on_dose()                                  # doses already computed before a resume
        running = []
        while todo or running:
            if self.stop.is_set():
                for s, r in running:
                    try:
                        r.finish(error="stopped")
                    except Exception:
                        pass
                self.log.warn("Stop requested: stopping the %s queue" % self._dose_name())
                return False
            while todo and len(running) < int(self.cfg["n_dose"]):
                s = todo.pop(0)
                r = None
                try:
                    r = self._make_run(s)
                    r.start()
                    running.append((s, r))
                except Exception as e:
                    self.dose_errors[s["seq_id"]] = str(e)
                    self.log.error("%s could not start for %s: %s" % (self._dose_name(), s["seq_id"], e))
                    if r is not None:
                        try:
                            r.finish(error=e)
                        except Exception:
                            pass
                    if type(e).__name__.endswith("SetupError"):    # the same setup problem would fail every run: stop the queue
                        self.dose_fatal = str(e)
                        for s2, r2 in running:
                            try:
                                r2.finish(error="stopped")
                            except Exception:
                                pass
                        return False
                gap = float(getattr(self._dose_class(), "start_gap_s", 0.0) or 0.0)
                if gap > 0 and todo and len(running) < int(self.cfg["n_dose"]):
                    self.stop.sleep(gap)       # start interval between dose runs (start_gap_s of the dose module)
            keep = []
            for s, r in running:
                try:
                    done = r.poll()
                except Exception as e:
                    self.dose_errors[s["seq_id"]] = str(e)
                    self.log.error("%s error for %s: %s" % (self._dose_name(), s["seq_id"], e))
                    r.finish(error=e)
                    continue
                if done:
                    r.finish()
                    self._finish_error(s["seq_id"], r)
                    d = r.dose_rem(self._dose_time())
                    if d is not None:
                        self.doses[s["seq_id"]] = d
                    self.log("%s finished %s: %s rem" % (self._dose_name(), s["seq_id"], "%.4g" % d if d is not None else "no value"))
                    if on_dose and d is not None:
                        on_dose()
                else:
                    keep.append((s, r))
            running = keep
            self._progress_dose(len(seqs), len(todo), len(running))
            if running:
                self.stop.sleep(self._dose_poll())
        return True

    def _progress_dose(self, total, todo, running):
        if self.on_progress:
            self.on_progress({"dose_total": total, "dose_done": len(self.doses), "dose_running": running,
                              "dose_queue": todo})

    # ============================================================ F–C
    def freq_samples(self, seqs):
        n = int(self.cfg.get("mc_samples", 0) or 0)
        if n <= 0 or np is None:
            return {}
        rng = np.random.default_rng(int(self.cfg.get("seed", 1)))
        vals = self.q.sample_events(n, rng)
        ie = self.wb.ie(self.ie["code"])
        f0 = self.ie["frequency"]
        if ie is not None and ie.dist_type.lower().startswith("gamma") and ie.alpha > 0 and ie.beta > 0:
            ies = rng.gamma(ie.alpha, 1.0 / ie.beta, n)
            base = ie.alpha / ie.beta
        else:
            prm = Quantifier._lognormal_params(ie.frequency if ie else f0, ie.p5 if ie else 0, ie.p95 if ie else 0)
            ies = rng.lognormal(prm[0], prm[1], n) if prm else np.full(n, ie.frequency if ie else f0)
            base = ie.frequency if ie else f0
        if base > 0 and abs(base - f0) > 1e-12 * f0:
            ies = ies * f0 / base           # if the frequency was entered directly, keep the distribution shape and scale it to that mean
        pc = None
        if self.cfg.get("cif_split"):
            p0 = float(self.cfg["cif_prob"])
            a = float(self.cfg.get("cif_alpha") or 0.0)
            pc = rng.beta(a, a * (1.0 - p0) / p0, n) if a > 0 else np.full(n, p0)     # Beta(alpha, alpha (1 - p0) / p0): mean p0
        out = {}
        for s in seqs:
            if s.get("mcet_weight") is not None:          # MCET sample: weight 1/N (IE frequency uncertainty only)
                p = float(s["mcet_weight"])
            else:
                p = self.q.sequence_prob_samples([tuple(x) for x in s.get("qsteps", [])], vals)
            v = ies * np.asarray(p, dtype=float) * np.ones(n)
            if pc is not None:
                v = v * (pc if s.get("cif") else (1.0 - pc))
            out[s["seq_id"]] = v
        return out

    def fc_final(self, seqs, tag=None):
        tag = tag or "final_%s" % self.cfg["source_mode"]
        fdir = os.path.join(self.out, "fc")
        samples = self.freq_samples(seqs)
        fcfg = dict(self.cfg, dose_time_h=self._dose_time() / 3600.0)
        res = FC.evaluate(seqs, self.doses, samples, self.wb, fcfg, fdir, self.log, tag)
        src_txt = {"module": "module release"}.get(self.cfg["source_mode"],
                                                                                                           self.cfg["source_mode"])
        if (self.cfg.get("tree_method") or "ddet") == "mcet":
            title = "%s, MCET samples (N = %s, each IE frequency / N), %s" % (self.ie["code"], self.cfg.get("mcet_samples"), src_txt)
        else:
            title = "%s, %s, %s" % (self.ie["code"], "BDD" if self.q.method == "bdd" else "DICE cut sets", src_txt)
        imgs = [FC.plot(res, os.path.join(fdir, "fc_sequences_%s.png" % tag), title, self._dose_time() / 3600)]
        if samples:
            cd = [samples[s["seq_id"]] for s in seqs if s["end_state"] == "D" and s["seq_id"] in samples]
            res["cdf_sample_mean"] = float(np.sum(cd, axis=0).mean()) if cd else 0.0
        missing = [s for s in seqs if s["seq_id"] not in self.doses]
        with open(os.path.join(fdir, "missing_dose.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["seq_id", "end_state", "frequency", "dose_error", "history"])
            for s in missing:
                w.writerow([s["seq_id"], s["end_state"], "%.4e" % s["frequency"], self.dose_errors.get(s["seq_id"], ""), s["history"]])
        res["missing_dose"] = [s["seq_id"] for s in missing]
        return res, imgs

    def _fc_step(self, seqs):
        self.step += 1
        fdir = os.path.join(self.out, "fc", "steps")
        res = FC.evaluate(seqs, self.doses, {}, self.wb, dict(self.cfg, dose_time_h=self._dose_time() / 3600.0), fdir,
                          self.log, "step%04d" % self.step)
        img = FC.plot(res, os.path.join(fdir, "fc_step%04d.png" % self.step),
                      "%d event sequences with a dose, point estimates (not percentiles)" % len(res["sequences"]),
                      self._dose_time() / 3600)
        shutil.copy2(img, os.path.join(self.out, "fc", "fc_latest.png"))

    # ============================================================ run
    def run(self, mode, resume=True):
        self.prepare(mode, resume)
        self.log("Run order: %s" % {"batch": "All first: run every event sequence, then compute doses and plot each point as its dose finishes",
                                    "sequential": "One by one: when an event sequence finishes, compute its dose and plot it before the next event sequence "
                                                  "(one at a time)"}[mode])
        write_json(os.path.join(self.out, "run_mode.json"), {"mode": mode, "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        if mode == "sequential":
            def on_leaf(rec):
                try:
                    for r in self._split_cif([rec]):
                        self.dose_one(r)
                    self._fc_step(self._split_cif([r for r in eng.leaves if r["end_state"] in ("N", "D")]))
                except Exception as e:
                    self.log.error("Event sequence %s: dose or F–C processing error: %s" % (rec["seq_id"], e))

            eng = self._engine(1, on_leaf=on_leaf)
            if not eng.run(resume=resume):
                return self._summary(eng, None, stopped=True)
            leaves = self._split_cif([r for r in eng.leaves if r["end_state"] in ("N", "D")])
            for r in leaves:                     # event sequences without a dose (when resuming)
                if r["seq_id"] not in self.doses:
                    try:
                        self.dose_one(r)
                    except Exception as e:
                        self.log.error("%s processing error for %s: %s" % (self._dose_name(), r["seq_id"], e))
                if self.stop.is_set():
                    return self._summary(eng, None, stopped=True)
        else:
            eng = self._engine(int(self.cfg["n_physics"]))
            if not eng.run(resume=resume):
                return self._summary(eng, None, stopped=True)
            leaves = self._split_cif([r for r in eng.leaves if r["end_state"] in ("N", "D")])
            if not self.dose_all(leaves):
                return self._summary(eng, None, stopped=True)
        res, imgs = self.fc_final(leaves)
        return self._summary(eng, res, imgs=imgs)

    def _summary(self, eng, res, imgs=None, stopped=False):
        p = eng.progress()
        fatal = eng.fatal or ("Dose calculation setup problem: %s" % self.dose_fatal if self.dose_fatal else None)
        s = {"stopped": stopped and not fatal, "fatal": fatal, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "ie": self.ie, "counts": p,
             "quant_method": self.q.method, "source_mode": self.cfg["source_mode"], "dose_time_s": self._dose_time(),
             "doses": len(self.doses), "images": imgs or [], "complement_pairs": self.q.pairs, "quant_warnings": self.q.warnings,
             "physics_module": M.physics_key(self.cfg), "dose_module": M.dose_key(self.cfg),
             "no_sequences": (p["N"] + p["D"]) == 0 and not stopped and not eng.fatal}
        if res:
            s["missing_dose"] = res.get("missing_dose", [])
            s["cdf_sample_mean"] = res.get("cdf_sample_mean")
        write_json(os.path.join(self.out, "summary.json"), s)
        b = p["budget"]
        tot = sum(b.values()) + p["lost_lock"] + p["pending_prob"]
        lines = (
                 ["[Warning] There are no event sequences with no core damage (N) or core damage (D). All thermal-hydraulics runs may have failed "
                  "(see log.txt and the reasons given for undetermined (U) event sequences)."]
                 if s["no_sequences"] else []) + ["Automated F–C analysis: result summary (%s)" % s["time"],
                 "Initiating event %s, frequency %.3e /ry" % (self.ie["code"], self.ie["frequency"]),
                 "Event sequences: no core damage (N) %d, core damage (D) %d, truncated (C) %d, probability 0 (Z) %d, undetermined (U) %d"
                 % (p["N"], p["D"], p["C"], p["Z"], p["U"]),
                 "CDF (point estimate) %.4e /ry, sum of truncated frequencies %.3e /ry" % (p["cdf"], p["truncated"]),
                 "Probability sums (IE frequency not included): N %.6f, D %.3e, C %.3e, Z %.3e, U %.3e, branches not created (lock, no recovery) %.3e, "
                 "still queued %.3e, total %.9f"
                 % (b["N"], b["D"], b["C"], b["Z"], b["U"], p["lost_lock"], p["pending_prob"], tot),
                 "Thermal-hydraulics module %s, dose module %s, branch probabilities %s, source term %s, dose time %s"
                 % (M.physics_key(self.cfg), M.dose_key(self.cfg),
                    ("DICE cut sets, MCET with %s samples (seed %s), each sample frequency IE frequency / N"
                     % (self.cfg.get("mcet_samples"), getattr(eng, "mc_seed", None)))
                    if (self.cfg.get("tree_method") or "ddet") == "mcet" else self.q.method,
                    self.cfg["source_mode"], hms(self._dose_time()))]
        if self.cfg.get("cif_split"):
            ncif = sum(1 for f in (res or {}).get("sequences", []) if str(f["seq_id"]).endswith("_CIF"))
            lines.append("Isolation-failure split (optional): each N/D event sequence is split into isolation success x (1 - P) and isolation failure x P, "
                         "P = %g (beta alpha %s); isolation-failure event sequences at or above the cutoff: %d"
                         % (float(self.cfg["cif_prob"]), self.cfg.get("cif_alpha"), ncif))
        if self.q.pairs:
            lines.append("Basic events paired as complementary events: %s" % ", ".join("%s / %s" % x for x in self.q.pairs))
        if eng.fatal:
            lines.append("Stopped because of a setup problem: %s" % eng.fatal)
        if stopped:
            lines.append("The run was stopped. Fix the cause, then run cli.py again with the same output folder (without --new) to continue.")
        if res:
            if res.get("cdf_sample_mean") is not None:
                lines.append("CDF sample mean %.4e /ry (%s Monte Carlo samples)" % (res["cdf_sample_mean"], self.cfg.get("mc_samples")))
            if res.get("missing_dose"):
                lines.append("N/D event sequences without a dose, left out of the F–C: %d (fc\\missing_dose.csv; resuming runs these dose "
                             "calculations again)" % len(res["missing_dose"]))
            lines.append("")
            lines.append("Event sequences with a dose (frequency /ry, dose rem; table fc\\fc_sequences_*.csv):")
            for f in sorted(res["sequences"], key=lambda r: -r["freq_mean"])[:50]:
                lines.append("  %s [%s]: frequency %.2e (5th %.2e, 95th %.2e), dose %.3g rem"
                             % (f["seq_id"], f["end_state"], f["freq_mean"], f["freq_p5"], f["freq_p95"], f["dose_rem"]))
            if len(res["sequences"]) > 50:
                lines.append("  ... %d more (see the table)" % (len(res["sequences"]) - 50))
        try:
            open(os.path.join(self.out, "summary.txt"), "w", encoding="utf-8-sig").write("\n".join(lines) + "\n")
        except OSError as e:
            self.log.warn("Could not write summary.txt: %s" % e)
        self.log("\n".join(lines))
        return s
