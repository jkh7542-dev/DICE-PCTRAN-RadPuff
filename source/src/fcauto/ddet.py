# -*- coding: utf-8 -*-
"""Dynamic event tree (DDET) engine - one PC, one or more run slots of the physics module.

Branching
  - Each event sequence runs the physics module from t = 0. For each branching in the branch history, the calculation is frozen at
    the exact time T, the component actions of that branch (TC) are applied, and the calculation continues.
    A delayed branch also stops at T + delay to turn its components on.
  - All result rows are read in time order and the branching rules are evaluated. Rows after a freeze time that has
    not been handled yet are processed after the actions at that time (if another heading rises in the same row, it is judged
    with the actions applied).
  - When a new heading rises (time t_b), a child event sequence is made for each branch with its conditional probability. One child
    that needs no component action continues the current run; the others are queued and rerun from t = 0, stopping at t_b.
  - A child whose cumulative probability (IE frequency not included) is below the truncation cutoff ends as truncated (C)
    without a physics run. Probability 0 ends as Z.
  - End state: if the core-damage criterion of barrier_criteria.csv (row BARRIER_FUEL_DAMAGE: Name = variable, mapped through
    SimVarList like the Rules variables, Operator, Setpoint) was ever met, the run continues to the mission time (setting
    mission_time_s, otherwise MISSION_TIME) and ends as D (core damage), otherwise N (no core damage).
  - Time step: the start value is the setting dt (required). On an error of the physics code the DT moves to the next value of the ladder
    start x (1, 0.8, 1.2, 0.6) and the event sequence is rerun; if every DT fails,
    the end state is D if core damage had already occurred, otherwise U (undetermined). An exit of the code, a missed freeze,
    a component action without effect, or a stall is retried up to max_retries times with the same DT, then ends as U.
  - Problems not caused by the event sequence (a component that cannot be switched, a variable of the rules or criteria missing from the results, the code failing to start several times in a row) do not
    become event sequence results. The whole run stops instead; running event sequences go back to the queue and running cli.py again (without --new) resumes.
  - Tolerances (settings, defaults in brackets): freeze_miss_s [4.0] = a freeze counts as missed when the results pass
    its time by more than this. A component check table (cfg["verify"]: {TC: {var, pmax, delay}}) comes from the
    verify_var, verify_pmax and verify_delay entries of the ui_simulator UI profile; the external program module has none.
"""
import collections
import csv
import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .logic import OPS, HeadingTracker, assess_barriers, eval_rules
from .util import LOG, write_json

DT_FACTORS = (1.0, 0.8, 1.2, 0.6)          # retry ladder = start DT x these factors


def dt_ladder(dt0):
    return [round(float(dt0) * f, 9) for f in DT_FACTORS]


class EngineFatal(RuntimeError):
    """A setup or machine problem, not an event sequence result: running event sequences go back to the queue and the whole run stops (running cli.py again resumes it)."""
    pass


def _verify_parts(spec):
    """'FLOW|LEVEL<10' -> ('FLOW', 'LEVEL<10')"""
    var, cond = (spec.split("|", 1) + [""])[:2] if "|" in spec else (spec, "")
    return var.strip(), cond.strip()


def seq_id(tokens):
    return "S_" + hashlib.md5("^".join(tokens).encode()).hexdigest()[:16]


def node_id(node):
    """Event sequence ID: seq_id of the branch history (MCET: of the sample number and the branch history)."""
    return "S_" + hashlib.md5(node.history.encode()).hexdigest()[:16]


@dataclass
class Node:
    tokens: List[str]
    times: Dict[str, float] = field(default_factory=dict)
    cond: Dict[str, Tuple[float, float, float]] = field(default_factory=dict)
    acc: Tuple[float, float, float] = (1.0, 1.0, 1.0)
    qsteps: List[Tuple[str, float]] = field(default_factory=list)     # branches that enter the probability (single-branch headings and dependency rules excluded)
    retries: int = 0
    dt: Optional[float] = None          # None = the engine's start value
    dt_tried: List[float] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    sample: Optional[int] = None        # MCET sample number (None in the DDET)

    @property
    def history(self):
        h = "^".join(self.tokens)
        return h if self.sample is None else "M%d:%s" % (self.sample, h)     # MCET: every sample is its own event sequence

    def to_dict(self):
        return {"tokens": self.tokens, "times": self.times, "cond": self.cond, "acc": list(self.acc),
                "qsteps": self.qsteps, "retries": self.retries, "dt": self.dt, "dt_tried": self.dt_tried, "notes": self.notes,
                "sample": self.sample}

    @staticmethod
    def from_dict(d):
        return Node(list(d["tokens"]), dict(d.get("times", {})), {k: tuple(v) for k, v in d.get("cond", {}).items()},
                    tuple(d.get("acc", (1.0, 1.0, 1.0))), [tuple(x) for x in d.get("qsteps", [])], int(d.get("retries", 0)),
                    None if d.get("dt") is None else float(d["dt"]), list(d.get("dt_tried", [])), list(d.get("notes", [])),
                    None if d.get("sample") is None else int(d["sample"]))


class RunCtx:
    """State of one event sequence running in one run slot of the physics module"""

    def __init__(self, node: Node, wb):
        self.node = node
        self.tracker = HeadingTracker(wb)
        self.sched: Dict[float, list] = {}
        self.done_T = set()
        self.deferred: List[dict] = []
        self.tc = dict(wb.tc_init)
        self.phys = {t for t, (o, s) in wb.tc_init.items() if o and not s}   # components actually on in the physics run (toggled on every action)
        self.cd_time = None
        self.damage_peak = None             # peak of the core-damage variable (maximum for > / >=, minimum for < / <=)
        self.vars_checked = False
        self.last_row = {}
        self.last_t = -1.0
        self.last_new_wall = time.time()
        self.cpu0 = None
        self.cpu_wall = time.time()
        self.stall_warned = False
        self.expect = []
        self.warnings = []
        self.wall0 = time.time()


class DDETEngine:
    method_label = "DDET"

    def __init__(self, wb, quant, drivers: list, cfg: dict, out_dir: str, log=LOG, stop=None,
                 on_leaf: Optional[Callable] = None, on_progress: Optional[Callable] = None):
        self.wb = wb
        self.q = quant
        self.drivers = drivers
        self.cfg = cfg
        self.out = out_dir
        self.log = log
        self.stop = stop
        self.on_leaf = on_leaf
        self.on_progress = on_progress
        self.queue = collections.deque()
        self.leaves: List[dict] = []
        self.ctx: Dict[str, Optional[RunCtx]] = {d.name: None for d in drivers}
        self.ie = cfg["ie"]
        self.ie_freq = float(cfg["ie_frequency"])
        self.cutoff = float(cfg["cutoff"])                          # required input (pre-run check)
        # sub-trees this run handles when the tree is split over several PCs (start of the branch history: tokens after "0", joined by ^). Empty = whole tree
        self.branch_filter = [str(p).split("^") for p in (cfg.get("branch_filter") or []) if str(p).strip()]
        # mission time: the value the pipeline passes (setting mission_time_s), otherwise MISSION_TIME of barrier_criteria.csv
        ms = cfg.get("mission_time_s")
        if ms in (None, ""):
            ms = wb.criterion_value("MISSION_TIME")
        if ms in (None, ""):
            raise EngineFatal("No mission time: set mission_time_s or add a MISSION_TIME row to barrier_criteria.csv")
        self.mission = float(ms)
        dc = wb.damage_criterion()
        if dc is None:
            raise EngineFatal("barrier_criteria.csv has no usable BARRIER_FUEL_DAMAGE row (core-damage criterion: Name = result "
                              "variable, Operator, Setpoint)")
        self.damage_var, self.damage_op, self.damage, self.damage_name = dc
        self._dmg_f = OPS[self.damage_op]
        self._dmg_peak = max if self.damage_op in (">", ">=") else min
        self.verify_p_var = cfg.get("verify_pressure_var") or ""
        self.freeze_miss_s = float(cfg.get("freeze_miss_s", 4.0))
        self.freeze_match_s = float(cfg.get("freeze_match_s", 0.002))
        self.verify_window_s = float(cfg.get("verify_window_s", 60.0))
        self.verify_delay = dict(cfg.get("verify_delay_s") or {})
        self.dt0 = None                  # start value of the time step (set in run())
        self.dt_ladder = []
        self.tc_rule = cfg.get("tc_rule", "state")
        self.no_recovery = bool(cfg.get("no_recovery", True))
        self.max_retries = int(cfg.get("max_retries", 3))
        self.click_check = cfg.get("click_check", "retry")
        self.stall_s = float(cfg.get("stall_wall_s", 600))
        self.counts = collections.Counter()
        self.ddir = os.path.join(out_dir, "ddet")
        self.sdir = os.path.join(out_dir, "sequences")
        os.makedirs(self.ddir, exist_ok=True)
        os.makedirs(self.sdir, exist_ok=True)
        self.koon_by_tok = {k.token: k for ks in wb.koons.values() for k in ks}
        self.verify = dict(cfg.get("verify", {}))
        self.lost_lock = 0.0             # probability sum of branches not created because of a lock (no recovery), IE frequency not included
        self.fatal = None
        self._start_fails = 0
        self._csv_dirty = False
        self._verify_missing = set()          # component-check variables missing from the results (external or user modules): reported once, then the check is skipped
        self.need_vars = self._run_variables()

    def _run_variables(self) -> Dict[str, object]:
        """Variables the engine reads from every result row -> (why, alternative name or None). A missing one stops the run."""
        need = {"TIME": ("time of each result row", None),
                self.damage_var: ("core-damage criterion (barrier_criteria.csv BARRIER_FUEL_DAMAGE: %s %s %g)"
                                  % (self.damage_name, self.damage_op, self.damage), None)}
        for pos, ru in enumerate(self.wb.rules, 1):
            v = ru.var or ru.name
            need.setdefault(v, ("branching rule, Rules.csv data row %d (%s %s %s)" % (pos, ru.name, ru.operator, ru.setpoint),
                                ru.name if ru.name != v else None))
        return need

    def _check_variables(self, drv, rows):
        """First rows of a run: every variable of the rules and criteria must be in the results (otherwise a rule would be
        silently false). Columns come from the driver (attribute columns) when it has them, otherwise from the rows."""
        cols = getattr(drv, "columns", None) or getattr(drv, "_hdr", None)
        cols = set(cols) if cols else set().union(*[set(r) for r in rows])
        miss = [(v, why) for v, (why, alt) in self.need_vars.items() if v not in cols and not (alt and alt in cols)]
        if miss:
            raise EngineFatal("The thermal-hydraulics results have no variable %s. Check the variable names in Rules.csv, "
                              "SimVarList.csv, barrier_criteria.csv and the settings, or the physics module's output"
                              % "; ".join("'%s' (needed for: %s)" % m for m in miss[:12]))

    # ============================================================ state file
    def save_state(self):
        st = {"queue": [n.to_dict() for n in self.queue],
              "running": [c.node.to_dict() for c in self.ctx.values() if c is not None],
              "counts": dict(self.counts), "lost_lock": self.lost_lock, "n_leaves": len(self.leaves),
              "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        p = os.path.join(self.ddir, "state.json")
        try:
            if os.path.exists(p):
                shutil.copy2(p, p + ".bak")
            write_json(p, st)
        except OSError as e:
            self.log.warn("Could not save state.json (will retry): %s" % e)

    def load_state(self) -> bool:
        p = os.path.join(self.ddir, "state.json")
        if not os.path.exists(p):
            return False
        try:
            st = json.load(open(p, encoding="utf-8"))
        except Exception:
            st = json.load(open(p + ".bak", encoding="utf-8"))
            self.log.warn("state.json is damaged; resuming from state.json.bak")
        self.leaves = st.get("leaves", [])          # older versions
        lp = os.path.join(self.ddir, "leaves.jsonl")
        if os.path.exists(lp):
            seen = set()
            self.leaves = []
            for line in open(lp, encoding="utf-8"):
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r["history"] not in seen:
                    seen.add(r["history"])
                    self.leaves.append(r)
        self.counts = collections.Counter(r["end_state"] for r in self.leaves)
        self.lost_lock = float(st.get("lost_lock", 0.0))
        done = {r["history"] for r in self.leaves}
        for d in st.get("running", []) + st.get("queue", []):
            n = Node.from_dict(d)
            if n.history not in done and not any(q.history == n.history for q in self.queue):
                self.queue.append(n)
        self.log("Resume: %d event sequences finished, %d queued (event sequences that were running at the stop start again from t = 0)" % (len(self.leaves), len(self.queue)))
        return True

    def _jsonl(self, name, rec):
        try:
            with open(os.path.join(self.ddir, name), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            return True
        except OSError as e:
            self.log.warn("Could not write %s: %s" % (name, e))
            return False

    # ============================================================ results
    def _known(self, tokens) -> bool:
        """Event sequence already finished, queued, or running in another run slot"""
        h = "^".join(tokens)
        return (any(r["history"] == h for r in self.leaves) or any(n.history == h for n in self.queue)
                or any(c is not None and c.node.history == h for c in self.ctx.values()))

    def _csv_row(self, rec):
        return [rec["seq_id"], rec["end_state"], "%.6e" % rec["frequency"], "%.6e" % rec["frequency_p5"],
                "%.6e" % rec["frequency_p95"], "%.6e" % rec["prob"], rec.get("cd_time"), rec.get("damage_peak"),
                rec["history"], rec.get("why", "")]

    CSV_HEAD = ["seq_id", "end_state", "frequency", "frequency_p5", "frequency_p95", "prob", "cd_time_s",
                "damage_var_peak", "history", "why"]

    def _write_csv(self):
        """Rewrite sequences.csv from the event sequence list in memory (after an append failed, e.g. because Excel had the file open)."""
        p = os.path.join(self.ddir, "sequences.csv")
        try:
            with open(p, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(self.CSV_HEAD)
                for r in self.leaves:
                    w.writerow(self._csv_row(r))
            self._csv_dirty = False
        except OSError:
            self._csv_dirty = True

    def _record_leaf(self, node: Node, end: str, ctx: Optional[RunCtx] = None, files=None, why=""):
        if any(r["history"] == node.history for r in self.leaves):
            self.log.warn("  Event sequence %s is already recorded; not recording it again" % node.history)
            return None
        sid = node_id(node)
        rec = {"seq_id": sid, "history": node.history, "tokens": node.tokens, "times": node.times,
               "cond": {k: list(v) for k, v in node.cond.items()}, "qsteps": node.qsteps,
               "prob": node.acc[0], "prob_p5": node.acc[1], "prob_p95": node.acc[2],
               "frequency": self.ie_freq * node.acc[0], "frequency_p5": self.ie_freq * node.acc[1],
               "frequency_p95": self.ie_freq * node.acc[2], "end_state": end, "why": why,
               "ie": self.ie.get("code"), "ie_frequency": self.ie_freq, "dt": node.dt, "notes": node.notes,
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        if ctx is not None:
            rec.update({"cd_time": ctx.cd_time, "damage_peak": ctx.damage_peak, "end_sim_time": ctx.last_t,
                        "damage_var": self.damage_var,
                        "wall_s": round(time.time() - ctx.wall0), "warnings": ctx.warnings,
                        "tc_final": {k: list(v) for k, v in ctx.tc.items() if v != (False, False)},
                        "tc_physically_on": sorted(ctx.phys),
                        "barriers": assess_barriers(self.wb, ctx.last_row, self.ie.get("code", ""), node.history, ctx.cd_time is not None),
                        "cv": {c.cv: ctx.last_row.get(c.cv) for c in self.wb.cvs if c.cv in ctx.last_row}})
        rec.update(self._extra_rec(node))
        if files:
            rec["files"] = files
        # keep it in memory first (so the event sequence is not lost if a file write fails)
        self.leaves.append(rec)
        self.counts[end] += 1
        self._jsonl("leaves.jsonl", rec)
        if end in ("N", "D", "U"):
            try:
                d = os.path.join(self.sdir, sid)
                os.makedirs(d, exist_ok=True)
                write_json(os.path.join(d, "seq.json"), rec)
            except OSError as e:
                self.log.warn("  Could not write seq.json (the event sequence is recorded in leaves.jsonl): %s" % e)
        p = os.path.join(self.ddir, "sequences.csv")
        try:
            if self._csv_dirty:
                raise OSError("rewrite")
            new = not os.path.exists(p)
            with open(p, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(self.CSV_HEAD)
                w.writerow(self._csv_row(rec))
        except OSError:
            self._write_csv()
            if self._csv_dirty:
                self.log.warn("  Could not write sequences.csv (another program has it open). It is rewritten when the file is closed")
        self.log("  Event sequence end %s [%s] frequency %.3e /ry  %s %s" % (sid, end, rec["frequency"], node.history, ("(" + why + ")") if why else ""))
        self.save_state()
        if self.on_leaf and end in ("N", "D"):
            try:
                self.on_leaf(rec)
            except Exception as e:
                self.log.error("Post-processing error for event sequence %s: %s" % (sid, e))
        return rec

    def _extra_rec(self, node):
        return {}

    def progress(self):
        running = sum(1 for c in self.ctx.values() if c is not None)
        p = {"N": self.counts["N"], "D": self.counts["D"], "C": self.counts["C"], "U": self.counts["U"], "Z": self.counts["Z"],
             "queue": len(self.queue), "running": running,
             "cdf": sum(r["frequency"] for r in self.leaves if r["end_state"] == "D"),
             "truncated": sum(r["frequency"] for r in self.leaves if r["end_state"] == "C"),
             "budget": {es: sum(r["prob"] for r in self.leaves if r["end_state"] == es) for es in ("N", "D", "C", "Z", "U")},
             "lost_lock": self.lost_lock,
             "pending_prob": sum(n.acc[0] for n in self.queue) + sum(c.node.acc[0] for c in self.ctx.values() if c is not None)}
        if self.on_progress:
            try:
                self.on_progress(p)
            except Exception:
                pass
        return p

    # ============================================================ TC action plan
    def _locked(self, tokens):
        locked = set()
        if not self.no_recovery:
            return locked
        for tok in tokens:
            k = self.koon_by_tok.get(tok)
            if k is None:
                continue
            locked |= (set(k.fail_on) - (set(k.on) if k.delayed else set())) | set(k.fail_off)
        return locked

    def row_plan(self, k, cur: Dict[str, tuple], locked: set, phys=None) -> dict:
        running = set(phys) if phys is not None else {t for t, (o, s) in cur.items() if o and not s}
        if self.tc_rule == "dice":
            new = dict(cur)
            for t in k.rec_on:
                new[t] = (True, False)
            for t in k.rec_off:
                new[t] = (False, False)
            for t in k.on:
                new[t] = (True, True) if k.delayed else (True, new.get(t, (False, False))[1])
            for t in k.off:
                new[t] = (False, new.get(t, (False, False))[1])
            for t in k.fail_on:
                if not (k.delayed and t in k.on):
                    new[t] = (True, True)
            for t in k.fail_off:
                new[t] = (False, True)
            on = [t for t, v in new.items() if v == (True, False) and t not in running]
            off = [t for t in k.off if t in running]
            return {"new_tc": new, "on": sorted(on), "off": sorted(off), "delayed": list(k.on) if k.delayed else [], "refused": []}
        # 'state': only the clicks needed to reach the new component states
        on_l = list(k.on)
        refused = [t for t in on_l if t in locked]
        delayed = [t for t in on_l if k.delayed and t not in locked]
        on_now = [t for t in on_l if not k.delayed and t not in locked]
        goal = dict(cur)
        for t in k.rec_on:
            goal[t] = (True, False)          # Rec_On is an explicit recovery and is not blocked by a lock (no-recovery rule)
        for t in k.rec_off:
            goal[t] = (False, False)
        for t in k.off:
            goal[t] = (False, True) if t in locked else (False, False)
        for t in on_now:
            goal[t] = (True, False)
        for t in delayed:
            goal[t] = (True, True)
        for t in list(k.fail_on) + refused:
            goal[t] = (True, True)
        for t in k.fail_off:
            goal[t] = (False, True)
        changed = set(k.rec_on) | set(k.rec_off) | set(k.off) | set(on_now) | set(delayed) | set(k.fail_on) | set(refused) | set(k.fail_off)
        on = [t for t in changed if goal[t] == (True, False) and t not in running]
        off = [t for t in changed if goal[t] != (True, False) and t in running]
        return {"new_tc": goal, "on": sorted(on), "off": sorted(off), "delayed": delayed, "refused": refused}

    # ============================================================ start
    def seed(self):
        if not self.queue and not self.leaves:
            self.queue.append(Node(["0"], dt=self.dt0))

    def _init_dt(self):
        """Start value of the time step (setting dt). The retry ladder is start x DT_FACTORS."""
        dt = self.cfg.get("dt")
        if dt in (None, ""):
            raise EngineFatal("The time step DT is not set (setting dt)")
        dt = float(dt)
        if not dt > 0:
            raise EngineFatal("The time step DT must be greater than 0 (found %s)" % dt)
        self.dt0 = dt
        self.dt_ladder = dt_ladder(dt)
        for n in self.queue:
            if n.dt is None:
                n.dt = dt
        self.log("Time step DT: start value %g s (setting dt); after an error of the physics code the event sequence is rerun with DT %s s"
                 % (dt, ", ".join("%g" % d for d in self.dt_ladder[1:])))
        return dt

    def _next_dt(self, node):
        """Next DT of the ladder after node.dt failed, or None if every DT has been tried."""
        lad = self.dt_ladder or dt_ladder(node.dt)
        pos = next((i for i, d in enumerate(lad) if abs(d - node.dt) <= 1e-9 * max(1.0, d)), None)
        if pos is not None:
            nxt = lad[pos + 1:]
        else:
            nxt = [d for d in lad if not any(abs(d - x) <= 1e-9 * max(1.0, d) for x in node.dt_tried)]
        return nxt[0] if nxt else None

    def _start(self, drv, node: Node):
        ctx = RunCtx(node, self.wb)
        for tok in node.tokens[1:]:
            T = float(node.times[tok])
            ctx.sched.setdefault(T, []).append(("apply", tok))
            k = self.koon_by_tok.get(tok)
            if k is not None and k.delayed:
                ctx.sched.setdefault(T + float(k.delay), []).append(("delayed", tok))
            ctx.tracker.mark_done("_".join(tok.split("_")[:2]))
        self.log("[%s] Event sequence start: %s (cumulative probability %.3e, DT %s s, freeze times %s)" % (
            drv.name, node.history, node.acc[0], node.dt, sorted(ctx.sched)))
        self.ctx[drv.name] = ctx            # show it as running while it starts
        try:
            drv.start_run(sorted(ctx.sched), self.ie, node.dt)
        except Exception:
            self.ctx[drv.name] = None
            raise
        ctx.last_new_wall = time.time()
        ctx.cpu0 = drv.cpu() if hasattr(drv, "cpu") else None
        ctx.cpu_wall = time.time()

    # ============================================================ end a run
    def _end_run(self, drv, ctx):
        if self.ctx.get(drv.name) is ctx:
            self.ctx[drv.name] = None
        try:
            drv.close()
        except Exception as e:
            self.log.warn("[%s] Error closing the physics run: %s" % (drv.name, e))

    def _fail(self, drv, ctx, reason, error_box=False):
        """Error: rerun (front of the queue) or end as U or D."""
        node = ctx.node
        self.log.warn("[%s] %s: %s" % (drv.name, node.history, reason))
        if error_box:
            try:
                drv.save_error_data(os.path.join(self.sdir, node_id(node), "error_DT%s" % str(node.dt).replace(".", "")))
            except Exception:
                pass
            node.dt_tried.append(node.dt)
            nxt = self._next_dt(node)
            if nxt is not None:
                node.dt = nxt
                node.notes.append("Physics code error at %.1f s, re-run with DT %s s" % (ctx.last_t, node.dt))
                try:
                    drv.clear_error()
                except Exception:
                    pass
                self._end_run(drv, ctx)
                self.queue.appendleft(node)
                self.save_state()
                return
            damaged = ctx.cd_time is not None or (ctx.damage_peak is not None and self._dmg_f(ctx.damage_peak, self.damage))
            lad = ", ".join("%g" % d for d in (self.dt_ladder or dt_ladder(node.dt_tried[0])))
            if damaged:
                files = None
                try:
                    files = drv.collect(os.path.join(self.sdir, node_id(node)), node_id(node))
                except Exception:
                    pass
                self._record_leaf(node, "D", ctx, files, why="Physics code error after core damage with every DT [%s]" % lad)
                self._end_run(drv, ctx)
                return
            self._record_leaf(node, "U", ctx, None, why="Physics code error before core damage with every DT [%s]" % lad)
            self._end_run(drv, ctx)
            return
        node.retries += 1
        if node.retries <= self.max_retries:
            node.notes.append("retry %d: %s" % (node.retries, reason))
            self._end_run(drv, ctx)
            self.queue.appendleft(node)
            self.save_state()
        else:
            self._record_leaf(node, "U", ctx, None, why=reason)
            self._end_run(drv, ctx)

    def _complete(self, drv, ctx, end):
        node = ctx.node
        sid = node_id(node)
        files = drv.collect(os.path.join(self.sdir, sid), sid)
        self._record_leaf(node, end, ctx, files)      # record first (if this fails, run() reruns the event sequence)
        self._end_run(drv, ctx)

    # ============================================================ branching
    def _in_filter(self, tokens) -> bool:
        ct = [t for t in tokens if t != "0"]
        for pat in self.branch_filter:
            n = min(len(ct), len(pat))
            if ct[:n] == pat[:n]:
                return True
        return False

    def _branch(self, drv, ctx, hid, t_b) -> bool:
        """Heading hid rose at t_b. Returns True if the current run continues."""
        node = ctx.node
        ctx.tracker.mark_done(hid)
        ks = self.wb.koons.get(hid, [])
        if not ks:
            self.log("  Heading %s (%s) rose at %.1f s but has no KooN rows; no branching" % (hid, self.wb.headings[hid].name, t_b))
            return True
        rows = self.q.branch_table([s for s, _ in node.qsteps], hid, t_b, full_history=list(node.tokens))
        locked = self._locked(node.tokens)
        single = len(ks) == 1
        kids = []
        rec = {"history": node.history, "heading": hid, "name": self.wb.headings[hid].name, "time": t_b,
               "method": self.q.method, "branches": []}
        lost = 0.0
        for r in rows:
            k = r["koon"]
            tok = k.token
            plan = self.row_plan(k, ctx.tc, locked, ctx.phys)
            why = None
            if not single and plan["refused"] and self.tc_rule == "state":
                why = "lock: needs %s failed earlier" % plan["refused"]
                lost += r["cond"]
                self.lost_lock += node.acc[0] * r["cond"]
            forced = "forced" in r.get("note", "") or "impossible" in r.get("note", "")
            info = {"token": tok, "label": k.label, "cond": r["cond"], "cond_p5": r["cond_p5"], "cond_p95": r["cond_p95"],
                    "note": r.get("note", ""), "on": plan["on"], "off": plan["off"], "delayed": plan["delayed"],
                    "refused": plan["refused"], "created": why is None}
            if why:
                info["why_not"] = why
            rec["branches"].append(info)
            if why:
                continue
            child = Node(node.tokens + [tok], dict(node.times), dict(node.cond),
                         (node.acc[0] * r["cond"], node.acc[1] * r["cond_p5"], node.acc[2] * r["cond_p95"]),
                         list(node.qsteps) + ([] if (forced or (single and self.q.method != "dice")) else [(tok, t_b)]),
                         0, node.dt, list(node.dt_tried), [])
            child.times[tok] = t_b
            child.cond[tok] = (r["cond"], r["cond_p5"], r["cond_p95"])
            kids.append((child, plan))
        rec["sum_cond"] = sum(b["cond"] for b in rec["branches"])
        rec["lost_by_lock"] = lost
        self._jsonl("branch_points.jsonl", rec)
        self.log("  Branching %s %s @ %.1f s: %s (sum %.6f)" % (hid, self.wb.headings[hid].name, t_b,
                                                     "; ".join("%s %.3e%s" % (b["token"], b["cond"], "" if b["created"] else " (not created)")
                                                               for b in rec["branches"]), rec["sum_cond"]))
        cont = None
        for child, plan in kids:
            if self._known(child.tokens):
                self.log.warn("  %s is already queued, running or finished; skipped" % child.history)
                continue
            if self.branch_filter and not self._in_filter(child.tokens):
                self._jsonl("filtered_out.jsonl", {"history": child.history, "acc": child.acc[0]})
                self.log("  %s belongs to a sub-tree handled by another PC; not created (branch_filter)" % child.history)
                continue
            if child.acc[0] <= 0.0:
                self._record_leaf(child, "Z", None, why="branch probability 0")
                continue
            if child.acc[0] < self.cutoff:
                self._record_leaf(child, "C", None, why="acc %.2e < cutoff %.1e" % (child.acc[0], self.cutoff))
                continue
            if cont is None and not plan["on"] and not plan["off"] and not plan["delayed"]:
                cont = (child, plan)
                continue
            self.queue.append(child)
        if cont is None:
            self.log("  [%s] This run ends at the branching point (all children rerun from t = 0)" % drv.name)
            self._end_run(drv, ctx)
            self.save_state()
            return False
        child, plan = cont
        ctx.node = child
        ctx.tc = plan["new_tc"]
        self.save_state()
        return True

    # ============================================================ freeze handling
    def _click(self, drv, ctx, t):
        if not drv.click_tc(t):
            raise EngineFatal("The physics module could not switch component '%s' (check the component names of TC_List.csv in "
                              "the physics module)" % t)
        ctx.phys ^= {t}

    def _apply_token(self, drv, ctx, tok, T):
        k = self.koon_by_tok.get(tok)
        if k is None:
            return
        idx = ctx.node.tokens.index(tok)
        prior = [t for t in ctx.node.tokens[1:idx] if float(ctx.node.times.get(t, 1e30)) <= T]
        plan = self.row_plan(k, ctx.tc, self._locked(prior), ctx.phys)
        before = dict(ctx.tc)
        for t in plan["off"]:
            self._click(drv, ctx, t)
        ctx.expect = [e for e in ctx.expect if e["tc"] not in plan["off"]]
        for t in plan["on"]:
            self._click(drv, ctx, t)
            self._expect(ctx, t, T)
        ctx.tc = plan["new_tc"]
        self._off_checks(ctx, plan["off"], before, T)
        self.log("  [%s] %.3f s: %s applied (on %s, off %s, delayed %s)" % (drv.name, T, tok, plan["on"], plan["off"], plan["delayed"]))

    def _apply_delayed(self, drv, ctx, tok, T):
        k = self.koon_by_tok.get(tok)
        if k is None:
            return
        idx = ctx.node.tokens.index(tok)
        prior = [t for t in ctx.node.tokens[1:idx] if float(ctx.node.times.get(t, 1e30)) <= T]
        locked = self._locked(prior) if self.tc_rule == "state" else set()
        for t in k.on:
            if t in locked:
                self.log("  [%s] Delayed start of %s refused: it failed earlier in the branch history" % (drv.name, t))
                continue
            if t not in ctx.phys:           # click only if it is really off (a click toggles, so a running pump would stop)
                self._click(drv, ctx, t)
                self._expect(ctx, t, T)
            ctx.tc[t] = (True, False)
        self.log("  [%s] %.3f s: %s delayed branch, components turned on %s" % (drv.name, T, tok, list(k.on)))

    def _verify_of(self, tc):
        v = self.verify.get(tc)
        if not v or not v.get("var"):
            return None
        var, cond = _verify_parts(v["var"])
        return var, cond, v.get("pmax")

    def _window(self, tc):
        """Seconds allowed for the effect of a click on tc: Verify_Delay of the TC row (verify[tc]['delay']), the setting
        verify_delay_s {TC: s}, otherwise verify_window_s (default 60)."""
        for tc1 in str(tc).split(","):
            d = (self.verify.get(tc1) or {}).get("delay")
            if d in (None, ""):
                d = self.verify_delay.get(tc1)
            if d not in (None, ""):
                return float(d)
        return self.verify_window_s

    def _expect(self, ctx, tc, T):
        vv = self._verify_of(tc)
        if vv:
            w = self._window(tc)
            ctx.expect.append({"tc": tc, "var": vv[0], "skip": vv[1], "pmax": vv[2], "t0": T, "deadline": T + w, "window": w, "mode": "on"})

    def _off_checks(self, ctx, off, before, T):
        """Components turned off: once all components that share a flow variable are off, that variable must drop to
        max(0.01, 0.1 x value before the stop) or less within the verify window (default 60 s)."""
        by_var = {}
        for t in off:
            vv = self._verify_of(t)
            if vv:
                by_var.setdefault(vv[0], []).append(t)
        for var, tcs in by_var.items():
            still = [k for k in ctx.phys if (self._verify_of(k) or ("",))[0] == var]
            if still:
                continue
            v0 = float(ctx.last_row.get(var) or 0.0)
            w = max(self._window(t) for t in tcs)
            ctx.expect.append({"tc": ",".join(tcs), "var": var, "mode": "off", "thr": max(0.01, 0.1 * v0), "v0": v0,
                               "t0": T, "deadline": T + w, "window": w})

    def _skip_true(self, cond, row):
        if not cond:
            return False
        import re
        m = re.match(r"\s*([A-Za-z_0-9]+)\s*(<=|>=|<|>)\s*([-\d.eE+]+)\s*$", cond)
        if not m:
            return False
        v = row.get(m.group(1))
        if v is None:
            return False
        a, op, b = float(v), m.group(2), float(m.group(3))
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]

    def _check_expect(self, drv, ctx, row) -> bool:
        if not ctx.expect:
            return True
        t = row.get("TIME", 0.0)
        keep = []
        cols = getattr(drv, "columns", None) or getattr(drv, "_hdr", None)
        for e in ctx.expect:
            if e["var"] not in row:
                if cols and e["var"] in cols:          # empty value in this row only
                    keep.append(e)
                    continue
                if e["var"] not in self._verify_missing:
                    self._verify_missing.add(e["var"])
                    self.log.warn("Component-check variable %s is not in the thermal-hydraulics results; checks on it are skipped" % e["var"])
                continue
            val = float(row.get(e["var"]) or 0.0)
            if e["mode"] == "off":
                if val <= e["thr"]:
                    continue
                if t <= e["deadline"]:
                    keep.append(e)
                    continue
                msg = "stop effect missing: %s stopped at %.1f s, %s still %.3g at %.1f s" % (e["tc"], e["t0"], e["var"], val, t)
            else:
                if val > 0.01 or self._skip_true(e.get("skip"), row):
                    continue
                if e["pmax"] is not None:
                    pv = row.get(self.verify_p_var)
                    if pv is None and cols and self.verify_p_var in cols:
                        pv = -float("inf")           # empty value in this row: no extension
                    if pv is None:
                        raise EngineFatal("Component check of %s: the results have no pressure variable '%s' to compare with "
                                          "Verify_Pmax %g (setting verify_pressure_var)" % (e["tc"], self.verify_p_var, e["pmax"]))
                    if pv >= e["pmax"]:
                        e["deadline"] = t + e.get("window", self.verify_window_s)
                if t <= e["deadline"]:
                    keep.append(e)
                    continue
                msg = "click effect missing: %s clicked at %.1f s, %s still 0 at %.1f s" % (e["tc"], e["t0"], e["var"], t)
            if self.click_check == "retry":
                self._fail(drv, ctx, msg)
                return False
            ctx.warnings.append(msg)
            self.log.warn("  " + msg)
        ctx.expect = keep
        return True

    # ============================================================ row processing
    def _rows(self, drv, ctx, rows) -> bool:
        rows = ctx.deferred + list(rows)
        ctx.deferred = []
        opn = [T for T in ctx.sched if T not in ctx.done_T]
        if opn:
            t1 = min(opn) - 1e-6
            for i, r in enumerate(rows):
                if r.get("TIME", 0.0) >= t1:
                    ctx.deferred = rows[i:]
                    rows = rows[:i]
                    break
        if rows and not ctx.vars_checked:
            self._check_variables(drv, rows)
            ctx.vars_checked = True
        for r in rows:
            if self.ctx.get(drv.name) is not ctx:
                return False
            t = r["TIME"]
            ctx.last_row, ctx.last_t = r, t
            dv = r.get(self.damage_var)
            if dv is not None:
                ctx.damage_peak = dv if ctx.damage_peak is None else self._dmg_peak(ctx.damage_peak, dv)
            truth = eval_rules(self.wb, r)
            for hid in ctx.tracker.rising(truth, t):
                if not self._branch(drv, ctx, hid, t):
                    return False
            if not self._check_expect(drv, ctx, r):
                return False
            if dv is not None and self._dmg_f(dv, self.damage) and ctx.cd_time is None:
                ctx.cd_time = t
                self.log("  [%s] %s %.4g %s %g: core damage at %.0f s (calculation continues to the mission time)"
                         % (drv.name, self.damage_var, dv, self.damage_op, self.damage, t))
            if t >= self.mission:
                self._complete(drv, ctx, "D" if ctx.cd_time is not None else "N")
                return False
        return True

    def _freeze(self, drv, ctx) -> bool:
        mb = drv.met_box()
        if not mb:
            return True
        _, T, _ = mb
        if T is not None and T not in ctx.sched:
            # the box shows T rounded: accept the nearest open freeze time within half a unit of the last digit shown
            tol = max(self.freeze_match_s, float(getattr(drv, "met_tol", 0.0) or 0.0))
            near = sorted((k for k in ctx.sched if abs(k - T) <= tol), key=lambda k: (k in ctx.done_T, abs(k - T)))
            if near:
                T = near[0]
        end = time.time() + 15
        while time.time() < end:     # read the rows up to the freeze time first (the simulator may write the last rows a few seconds late)
            if not self._rows(drv, ctx, drv.new_rows()):
                return False
            if T is None or drv.last_t >= T - 0.01:
                break
            time.sleep(0.5)
        if T is None or T not in ctx.sched or T in ctx.done_T:
            drv.run()
            return True
        for kind, tok in ctx.sched[T]:
            if kind == "apply":
                self._apply_token(drv, ctx, tok, T)
            else:
                self._apply_delayed(drv, ctx, tok, T)
        ctx.done_T.add(T)
        if ctx.deferred and not self._rows(drv, ctx, []):
            return False
        drv.run()
        ctx.last_new_wall = time.time()
        return True

    def _poll(self, drv, ctx):
        prob = drv.problem()
        if prob in ("error", "dead"):
            for _ in range(6):                     # process the remaining rows first (core damage may be in the last rows)
                rows = drv.new_rows()
                if not rows:
                    break
                if not self._rows(drv, ctx, rows):
                    return
                time.sleep(0.5)
            if prob == "error":
                self._fail(drv, ctx, "Physics code error at %.1f s" % ctx.last_t, error_box=True)
            else:
                self._fail(drv, ctx, "Physics process ended at %.1f s" % ctx.last_t)
            return
        rows = drv.new_rows()
        if rows:
            ctx.last_new_wall = time.time()
            ctx.stall_warned = False
        if not self._rows(drv, ctx, rows):
            return
        missed = [T for T in ctx.sched if T not in ctx.done_T and drv.last_t > T + self.freeze_miss_s]
        if missed:
            self._fail(drv, ctx, "Freeze at TIME >= %.3f did not happen (results at %.1f)" % (min(missed), drv.last_t))
            return
        if not self._freeze(drv, ctx):
            return
        stale = time.time() - ctx.last_new_wall
        if stale > self.stall_s and not drv.met_box():
            # A stall needs no new rows for stall_wall_s (default 600 s) and (no process, or a dialog, or no CPU progress).
            # CPU progress is measured over a 60 s window (no decision before the window is full).
            cpu = drv.cpu() if hasattr(drv, "cpu") else None
            dialog = drv.has_dialog() if hasattr(drv, "has_dialog") else False
            now = time.time()
            if cpu is not None and not dialog:
                if ctx.cpu0 is None:
                    ctx.cpu0, ctx.cpu_wall = cpu, now
                    return
                if now - ctx.cpu_wall < 60.0:
                    return
            busy = cpu is not None and ctx.cpu0 is not None and (cpu - ctx.cpu0) >= 2.0
            if busy and not dialog:
                ctx.cpu0, ctx.cpu_wall = cpu, now
                if stale > 3600 and not ctx.stall_warned:
                    ctx.stall_warned = True
                    self.log.warn("[%s] No new result rows for 1 h, but the physics run is still using CPU: waiting, not restarting" % drv.name)
                return
            self._fail(drv, ctx, "Results not updated for %.0f s at %.1f s%s" % (stale, ctx.last_t, " (dialog)" if dialog else ""))

    # ============================================================ main loop
    def _stop_all(self, why):
        for name, c in list(self.ctx.items()):
            if c is not None:
                if not self._known_leaf(c.node):
                    self.queue.appendleft(c.node)
                drv = next(d for d in self.drivers if d.name == name)
                self._end_run(drv, c)
        self.save_state()
        if self._csv_dirty:
            self._write_csv()
        self.log.warn(why)

    def _known_leaf(self, node):
        return any(r["history"] == node.history for r in self.leaves)

    def run(self, resume=False):
        if resume:
            self.load_state()
        try:
            self._init_dt()
        except EngineFatal as e:
            self.fatal = str(e)
            self.log.error("Stopping because of a setup problem: %s" % e)
            self.save_state()
            return False
        self.seed()
        self.log("%s start: initiating event %s (frequency %.3e /ry), cutoff %.1e, mission time %.0f s, core damage when %s %s %g "
                 "(barrier_criteria BARRIER_FUEL_DAMAGE), probabilities %s, TC rule %s, run slots %d"
                 % (self.method_label, self.ie.get("code"), self.ie_freq, self.cutoff, self.mission, self.damage_var, self.damage_op, self.damage,
                    self.q.method, self.tc_rule, len(self.drivers)))
        poll = float(self.cfg.get("poll_s", 0.5))
        last_prog = 0
        while True:
            if self.stop is not None and self.stop.is_set():
                self._stop_all("Stop requested: running event sequences go back to the queue; running cli.py again without --new resumes later")
                return False
            for drv in self.drivers:
                ctx = self.ctx.get(drv.name)
                if ctx is None and self.queue:
                    node = self.queue.popleft()
                    try:
                        self._start(drv, node)
                        self._start_fails = 0
                    except EngineFatal as e:
                        self.queue.appendleft(node)
                        self.fatal = str(e)
                        self._stop_all("Stopping because of a setup problem of the physics module (fix it, then run cli.py again to resume): %s" % e)
                        return False
                    except Exception as e:
                        self._start_fails += 1
                        self.log.error("[%s] The physics run failed to start (%d times in a row): %s" % (drv.name, self._start_fails, e))
                        try:
                            drv.close()
                        except Exception:
                            pass
                        self.queue.appendleft(node)        # a machine problem does not become an event sequence result (U)
                        if self._start_fails >= 4:
                            self.fatal = "The physics run failed to start 4 times in a row: %s" % e
                            self._stop_all("Stopping because the physics run does not start (check the physics module, then run cli.py again to resume): %s" % e)
                            return False
                        (self.stop.sleep(60) if self.stop else time.sleep(60))
                        continue
                ctx = self.ctx.get(drv.name)
                if ctx is not None:
                    try:
                        self._poll(drv, ctx)
                    except EngineFatal as e:
                        self.fatal = str(e)
                        self._stop_all("Stopping because of a setup problem (fix it, then run cli.py again to resume): %s" % e)
                        return False
                    except Exception as e:
                        self.log.error("[%s] Processing error: %s" % (drv.name, e))
                        if self.ctx.get(drv.name) is ctx:
                            try:
                                self._fail(drv, ctx, "engine error: %s" % e)
                            except Exception as e2:
                                self.log.error("[%s] Error while handling an error: %s" % (drv.name, e2))
                                self.ctx[drv.name] = None
                                if not self._known_leaf(ctx.node):
                                    self.queue.appendleft(ctx.node)
            if not self.queue and all(c is None for c in self.ctx.values()):
                break
            if time.time() - last_prog > 5:
                self.progress()
                if self._csv_dirty:
                    self._write_csv()
                last_prog = time.time()
            time.sleep(poll)
        p = self.progress()
        self.log("%s end: N %d, D %d, C %d, Z %d, U %d, CDF %.4e /ry, sum of truncated frequencies %.3e /ry"
                 % (self.method_label, p["N"], p["D"], p["C"], p["Z"], p["U"], p["cdf"], p["truncated"]))
        self.save_state()
        if self._csv_dirty:
            self._write_csv()
        return True
