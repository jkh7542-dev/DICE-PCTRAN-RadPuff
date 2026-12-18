# -*- coding: utf-8 -*-
"""Monte Carlo event tree (MCET) - single-branch selection by random number, as in DICE (Algorithm A2 of the paper).

Same inputs as the DDET (Rules, KooN, Cutset, FM, TC, CV, SimVarList, barrier_criteria, IE); settings tree_method = 'mcet',
mcet_samples (N) and, optionally, mcet_seed.

For each of the N samples:
  - The physics module runs from t = 0. When a heading rises (branching rule met), the branch probabilities of its KooN
    branches are computed with the DICE cut-set method at that time (failure branch = sum over its cut sets of the product of
    the basic-event probabilities at the demand time, DUMMY events left out; success branch = max(0, 1 - sum of the failure
    branches)) and normalized. One uniform random number selects one branch by the cumulative probabilities. A branch that
    is not possible because a component failed earlier (no-recovery rule, tc_rule 'state') gets probability 0.
  - The selected branch's component actions (on, off, fail, and the fixed delay of Koon_Manual TC_Index_Delay) are applied
    and the calculation continues until the mission time.
  - Each sample is one event sequence of its own (samples are not merged): branch path, branch times, normalized branch
    probabilities, end state and physics results. Frequency weight = IE frequency / N.
DICE continues the same simulation after the selection. Here, when the selected branch switches components, the sample is
re-run from t = 0 with its branch history and frozen at the branch times (as the DDET does); the results are the same.

Reproducibility: the random number at a branching point is drawn from a generator seeded with (mcet_seed, sample number,
branch history so far), so a sample gives the same event sequence after a re-run or a resume. Without mcet_seed a seed is
drawn once and stored in ddet/mcet.json.
"""
import json
import os
import random

from .ddet import DDETEngine, EngineFatal, Node
from .util import write_json


class MCETEngine(DDETEngine):
    method_label = "MCET"

    def __init__(self, wb, quant, drivers, cfg, out_dir, log=None, stop=None, on_leaf=None, on_progress=None):
        c = dict(cfg, cutoff=0.0, branch_filter=[])        # no truncation in MCET
        kw = {"stop": stop, "on_leaf": on_leaf, "on_progress": on_progress}
        if log is not None:
            kw["log"] = log
        super().__init__(wb, quant, drivers, c, out_dir, **kw)
        n = cfg.get("mcet_samples")
        if n in (None, "") or int(n) < 1:
            raise EngineFatal("MCET needs the number of samples (setting mcet_samples, at least 1)")
        self.n_samples = int(n)
        self.weight = 1.0 / self.n_samples
        self.mc_seed = None if cfg.get("mcet_seed") in (None, "") else int(cfg["mcet_seed"])

    # ------------------------------------------------------------ seed and samples
    def _load_seed(self):
        p = os.path.join(self.ddir, "mcet.json")
        old = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
        if self.mc_seed is None:
            self.mc_seed = old.get("seed") if old.get("seed") is not None else random.SystemRandom().randrange(1, 2 ** 31)
        write_json(p, {"seed": self.mc_seed, "samples": self.n_samples, "seed_given": self.cfg.get("mcet_seed") not in (None, "")})

    def seed(self):
        self._load_seed()
        have = {r.get("mcet_sample") for r in self.leaves}
        have |= {n.sample for n in self.queue}
        have |= {c.node.sample for c in self.ctx.values() if c is not None}
        for i in range(self.n_samples):
            if i not in have:
                self.queue.append(Node(["0"], acc=(self.weight,) * 3, dt=self.dt0, sample=i))
        self.log("MCET: %d samples, seed %s, %d already finished, %d to run"
                 % (self.n_samples, self.mc_seed, sum(1 for r in self.leaves if r.get("mcet_sample") is not None), len(self.queue)))

    def _rng(self, node):
        key = "%s|%d|%s" % (self.mc_seed, node.sample, "^".join("%s@%.6f" % (t, float(node.times.get(t, 0.0))) for t in node.tokens))
        return random.Random(key)

    def _extra_rec(self, node):
        pp = 1.0
        for v in node.cond.values():
            pp *= float(v[0])
        return {"mcet_sample": node.sample, "mcet_weight": self.weight, "mcet_samples": self.n_samples, "path_prob": pp,
                "tree_method": "mcet"}

    # ------------------------------------------------------------ branching: one branch per sample
    def _branch(self, drv, ctx, hid, t_b) -> bool:
        node = ctx.node
        ctx.tracker.mark_done(hid)
        ks = self.wb.koons.get(hid, [])
        if not ks:
            self.log("  Heading %s (%s) rose at %.1f s but has no KooN rows; no branching" % (hid, self.wb.headings[hid].name, t_b))
            return True
        rows = self.q.mcet_table(hid, t_b, list(node.tokens))
        locked = self._locked(node.tokens)
        plans = [self.row_plan(r["koon"], ctx.tc, locked, ctx.phys) for r in rows]
        w = []
        for r, plan in zip(rows, plans):
            refused = len(ks) > 1 and plan["refused"] and self.tc_rule == "state"
            w.append(0.0 if refused else max(0.0, float(r["cond"])))
        tot = sum(w)
        u = self._rng(node).random()
        rec = {"history": node.history, "sample": node.sample, "heading": hid, "name": self.wb.headings[hid].name, "time": t_b,
               "method": "mcet (DICE cut sets)", "random": u, "branches": []}
        pick = None
        if tot > 0:
            acc = 0.0
            for i, wi in enumerate(w):
                if wi <= 0:
                    continue
                acc += wi / tot
                if u < acc:
                    pick = i
                    break
            if pick is None:                         # rounding at the top end
                pick = max(i for i, wi in enumerate(w) if wi > 0)
        for i, (r, plan) in enumerate(zip(rows, plans)):
            rec["branches"].append({"token": r["koon"].token, "label": r["koon"].label, "cond": r["cond"],
                                    "normalized": (w[i] / tot) if tot > 0 else 0.0, "note": r.get("note", ""),
                                    "refused": plan["refused"], "chosen": i == pick})
        self._jsonl("branch_points.jsonl", rec)
        if pick is None:
            self.log("  [%s] Sample %d: every branch of %s has probability 0 at %.1f s" % (drv.name, node.sample, hid, t_b))
            self._record_leaf(node, "Z", ctx, None, why="every branch of heading %s has probability 0" % hid)
            self._end_run(drv, ctx)
            return False
        r, plan = rows[pick], plans[pick]
        tok = r["koon"].token
        p = w[pick] / tot
        child = Node(node.tokens + [tok], dict(node.times), dict(node.cond), node.acc, list(node.qsteps), 0, node.dt,
                     list(node.dt_tried), [], sample=node.sample)
        child.times[tok] = t_b
        child.cond[tok] = (p, p, p)
        self.log("  [%s] Sample %d: %s %s @ %.1f s, random %.4f -> %s (p %.3e)"
                 % (drv.name, node.sample, hid, self.wb.headings[hid].name, t_b, u, tok, p))
        if not plan["on"] and not plan["off"] and not plan["delayed"]:
            ctx.node = child                          # no component action: the same run continues
            ctx.tc = plan["new_tc"]
            self.save_state()
            return True
        self._end_run(drv, ctx)                       # re-run from t = 0 with the chosen history (see the module docstring)
        self.queue.appendleft(child)
        self.save_state()
        return False

    def progress(self):
        p = super().progress()
        p["mcet_done"] = sum(1 for r in self.leaves if r.get("mcet_sample") is not None)
        p["mcet_samples"] = self.n_samples
        return p
