# -*- coding: utf-8 -*-
"""Branch probabilities.

Method 1 'dice': the cut-set branch probabilities as in DICE.
                 Failure branch (has Fail_On) = sum over its cut sets of the product of event probabilities (rare-event approximation).
                 Success branch (no Fail_On) = 1 - sum of the failure branches. If a success branch's cut sets contain an event
                 starting with '#OP', that value is used as is.
                 With several success branches the last one gets the remainder; with no success branch the first branch gets
                 1 - failure sum (as in the original).
                 Independent of the branch history (conditional probability = value without history).
Method 2 'bdd' : exact calculation conditional on the branch history. Branch events are built as BDDs; P(history AND branch) / P(history).
                 Event branches = branches with Fail_On, or success branches whose cut sets contain a '#OP' event. Other success
                 branches are reference branches (they get the remaining probability).
                 Event branches are made mutually exclusive in inclusion order (narrower failure first, e.g. failure of both trains;
                 ties in KooN ID order):
                   E_k = F_k AND NOT(OR of the earlier F),   reference branch = NOT(all F)
                 Complementary event pairs (two events of which exactly one occurs, e.g. a delayed and an immediate share) are given by name in
                 the settings, or, with automatic search on, found as pairs whose means sum to 1, whose 5th and 95th match crosswise
                 (a5 + b95 = 1) and that never appear in the same cut set; each pair becomes one event and its complement.
                 The DICE WB format has no mutually exclusive test/maintenance events, so basic events are treated as independent.
Basic-event probability: Mean from FM_List (as DICE) or Mean from FM_Status. CalType -1 (DUMMY) is left out of products and cut sets
                 with only DUMMY events are ignored; -2 (HEP) and 0 (on demand) are used as is; 1 gives 1 - exp(-λ t). Events not in
                 FM_List are left out with a warning, as in DICE.
"""
import math
from typing import Dict, List, Optional, Tuple

from .bdd import BDD, FALSE, TRUE
from .util import LOG

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

Z95 = 1.6448536269514722


def parse_pairs(spec):
    """'A/B, C/D' or [['A','B'], ...] -> [(A, B), ...]"""
    if not spec or spec is True:
        return []
    if isinstance(spec, str):
        out = []
        for part in spec.replace(";", ",").split(","):
            if "/" in part:
                a, b = [x.strip() for x in part.split("/", 1)]
                if a and b:
                    out.append((a, b))
        return out
    return [tuple(x) for x in spec if len(x) == 2]


class Quantifier:
    def __init__(self, wb, method="bdd", prob_source="fm_list", caltype1_time=None, complement_pairs=None,
                 complement_auto=False, mission_time_s=None, log=LOG):
        self.wb = wb
        self.method = method
        self.prob_source = prob_source
        self.log = log
        if method == "bdd" and caltype1_time == "branch":
            log.warn("With the BDD method the CalType 1 time cannot be the branch time (the history probability would use a different time "
                     "at each branching). Tau or the mission time is used instead")
            caltype1_time = "tau"
        self.caltype1_time = caltype1_time or ("branch" if method == "dice" else "tau")
        # mission time: the value the pipeline passes (setting mission_time_s), otherwise MISSION_TIME of barrier_criteria.csv.
        # Needed only for CalType 1 events with Tau 0; if neither is set, such an event stops the calculation with an error.
        ms = mission_time_s if mission_time_s not in (None, "") else wb.criterion_value("MISSION_TIME")
        self.mission_h = float(ms) / 3600.0 if ms not in (None, "") else None
        self.bdd = BDD()
        self.var_of: Dict[str, Tuple[int, bool]] = {}
        self.var_names: List[str] = []
        self.pairs: List[Tuple[str, str]] = []
        self.pair_candidates: List[Tuple[str, str]] = []
        self.fit_warnings: List[str] = []
        self._F: Dict[str, int] = {}
        self._E: Dict[str, Dict[int, int]] = {}
        self._H: Dict[tuple, int] = {(): TRUE}
        self.warnings: List[str] = []
        self.pair_candidates = self.find_pair_candidates()
        if method == "bdd":
            explicit = parse_pairs(complement_pairs)
            if complement_pairs is True:
                complement_auto = True
            self._setup_vars(explicit, complement_auto)

    def _warn(self, s):
        if s not in self.warnings:
            self.warnings.append(s)
            self.log.warn(s)

    # ------------------------------------------------------------ basic-event probability
    def _fm(self, name):
        return self.wb.events.get(name)

    def is_dummy(self, name):
        if name.startswith("#DUMMY"):
            return True
        be = self._fm(name)
        if be is None:
            return True      # DICE: events not in FM_List are left out of the calculation
        return be.cal_type == -1

    def event_value(self, name, which="mean"):
        be = self._fm(name)
        if be is None:
            return 0.0
        if self.prob_source == "fm_status" and name in self.wb.fm_status:
            st = self.wb.fm_status[name]
            if st["mean"] is None:
                raise ValueError("FM_Status: the Mean of basic event %s is empty, and the probability source is 'fm_status'. "
                                 "Enter the Mean in FM_Status or use the probability source 'fm_list'" % name)
            return {"mean": st["mean"], "p5": st["p5"] or st["mean"], "p95": st["p95"] or st["mean"]}[which]
        return {"mean": be.mean, "p5": be.p5 if be.p5 > 0 else be.mean, "p95": be.p95 if be.p95 > 0 else be.mean}[which]

    def _t_hours(self, be, t_branch):
        if self.caltype1_time == "branch":
            # original DICE: t = branch time / 3600; if the branch time is 0, Tau (0 if Tau is 0)
            return t_branch / 3600.0 if t_branch and t_branch > 0 else be.tau
        if be.tau > 0:
            return be.tau
        if self.mission_h is None:
            raise ValueError("Basic event %s has CalType 1 (failure while running) and Tau 0, so its time is the mission time, but no "
                             "mission time is set (MISSION_TIME in barrier_criteria.csv or the setting mission_time_s)" % be.name)
        return self.mission_h

    def event_prob(self, name, which="mean", t_branch=0.0, value=None):
        be = self._fm(name)
        if be is None:
            return 0.0
        v = self.event_value(name, which) if value is None else value
        if be.cal_type == 1:
            th = self._t_hours(be, t_branch)
            if np is not None and not isinstance(v, float):
                return 1.0 - np.exp(-v * th)
            return 1.0 - math.exp(-v * th)
        return v

    # ------------------------------------------------------------ complementary event pairs
    def _cooccur(self):
        co = set()
        for cs in self.wb.cutsets.values():
            for c in cs:
                ev = sorted(set(e for e in c.events if not self.is_dummy(e)))
                for i, a in enumerate(ev):
                    for b in ev[i + 1:]:
                        co.add((a, b))
        return co

    def find_pair_candidates(self):
        """Event pairs with means summing to 1, crosswise 5th/95th summing to 1 (or all constant), never in the same cut set. Each event in one pair only."""
        used = sorted({e for cs in self.wb.cutsets.values() for c in cs for e in c.events if not self.is_dummy(e)})
        co = self._cooccur()
        cands = {}
        for i, a in enumerate(used):
            A = self._fm(a)
            if A.cal_type == 1:
                continue
            ma = self.event_value(a)
            if not (0.0 < ma < 1.0):
                continue
            for b in used[i + 1:]:
                B = self._fm(b)
                if B.cal_type == 1 or (a, b) in co:
                    continue
                mb = self.event_value(b)
                if abs(ma + mb - 1.0) > 1e-9:
                    continue
                a5, a95, b5, b95 = (self.event_value(a, "p5"), self.event_value(a, "p95"),
                                    self.event_value(b, "p5"), self.event_value(b, "p95"))
                if abs(a5 + b95 - 1.0) > 1e-9 or abs(a95 + b5 - 1.0) > 1e-9:
                    continue
                cands.setdefault(a, []).append(b)
                cands.setdefault(b, []).append(a)
        out = []
        for a in sorted(cands):
            if len(cands[a]) == 1 and len(cands[cands[a][0]]) == 1 and a < cands[a][0]:
                out.append((a, cands[a][0]))
        amb = [a for a in cands if len(cands[a]) > 1]
        if amb:
            self.ambiguous_pairs = sorted(amb)
        return out

    # ------------------------------------------------------------ BDD variables
    def _setup_vars(self, explicit, auto):
        used = []
        seen = set()
        for tok in sorted(self.wb.cutsets, key=lambda s: (s[0] != "A", [int(x) for x in s[2:].split("_")])):
            for c in self.wb.cutsets[tok]:
                for e in c.events:
                    if e not in seen and not self.is_dummy(e):
                        seen.add(e)
                        used.append(e)
        partner = {}
        taken = set()
        pairs = list(explicit)
        if auto:
            pairs += [p for p in self.pair_candidates if p not in pairs]
            if getattr(self, "ambiguous_pairs", None):
                self._warn("Events not paired automatically because they have more than one complement candidate: %s" % ", ".join(self.ambiguous_pairs))
        for a, b in pairs:
            if a not in self.wb.events or b not in self.wb.events:
                self._warn("Complementary event pair %s / %s: an event is not in FM_List (pair ignored)" % (a, b))
                continue
            if a in taken or b in taken:
                self._warn("Complementary event pair %s / %s: an event is already in another pair (pair ignored)" % (a, b))
                continue
            if abs(self.event_value(a) + self.event_value(b) - 1.0) > 1e-6:
                self._warn("Complementary event pair %s / %s: the means do not sum to 1 (%.6g). The second event is calculated as 1 - first"
                           % (a, b, self.event_value(a) + self.event_value(b)))
            partner[b] = a
            taken |= {a, b}
            self.pairs.append((a, b))
        for e in used:
            if e in partner:
                continue
            self.var_of[e] = (len(self.var_names), True)
            self.var_names.append(e)
        for b, a in partner.items():
            if a not in self.var_of:
                self.var_of[a] = (len(self.var_names), True)
                self.var_names.append(a)
            self.var_of[b] = (self.var_of[a][0], False)
        if self.pairs:
            self.log.warn("BDD: complementary event pairs (second = 1 - first): %s" % ", ".join("%s / %s" % p for p in self.pairs))

    def var_probs(self, which="mean", t_branch=0.0, values: Optional[Dict[str, object]] = None):
        out = {}
        for name, (v, pos) in self.var_of.items():
            if not pos:
                continue
            val = None if values is None else values.get(name)
            out[v] = self.event_prob(name, which, t_branch, value=val)
        return out

    def F(self, tok) -> Optional[int]:
        if tok in self._F:
            return self._F[tok]
        b = self.bdd
        terms = []
        for c in self.wb.cutsets.get(tok, []):
            lits = []
            for e in c.events:
                if self.is_dummy(e):
                    continue
                v, pos = self.var_of[e]
                lits.append(b.lit(v, pos))
            if lits:
                terms.append(b.AND_all(lits))
        f = b.OR_all(terms) if terms else None
        self._F[tok] = f
        return f

    def _has_op(self, tok):
        return any(e.startswith("#OP") for c in self.wb.cutsets.get(tok, []) for e in c.events if not self.is_dummy(e))

    def E(self, hid) -> Dict[int, int]:
        if hid in self._E:
            return self._E[hid]
        b = self.bdd
        ks = self.wb.koons.get(hid, [])
        out = {}
        events, anchors = [], []
        for k in ks:
            f = self.F(k.token)
            if k.is_failure or self._has_op(k.token):
                if f is None:
                    out[k.id] = FALSE          # failure branch without cut sets: probability 0 (as in DICE)
                else:
                    events.append((k.id, f))
            else:
                if f is not None:
                    self._warn("Heading %s branch %d: a success branch without Fail_On has cut sets without '#OP'. The cut sets are not used; "
                               "the branch gets the remaining probability (as in DICE)"
                               % (hid, k.id))
                anchors.append(k.id)
        # inclusion order: if F_j is contained in F_k (F_j AND NOT F_k = false), j comes first
        order = []
        rest = list(events)
        while rest:
            pick = None
            for j, fj in rest:
                if not any(k_ != j and b.AND(fk, b.NOT(fj)) == FALSE and b.AND(fj, b.NOT(fk)) != FALSE for k_, fk in rest):
                    pick = (j, fj)
                    break
            if pick is None:
                pick = rest[0]
            order.append(pick)
            rest.remove(pick)
        if [j for j, _ in order] != [j for j, _ in events]:
            self.log("  Heading %s: exclusion order set to %s from the inclusion of branch events (differs from the KooN ID order)" % (hid, [j for j, _ in order]))
        union = FALSE
        for j, f in order:
            out[j] = b.AND(f, b.NOT(union))
            if out[j] == FALSE:
                self._warn("Heading %s branch %d: fully contained in the earlier branches, so its probability is 0 (check the cut sets)" % (hid, j))
            union = b.OR(union, f)
        for i, kid in enumerate(anchors):
            out[kid] = b.NOT(union) if i == len(anchors) - 1 else FALSE
        if len(anchors) > 1:
            self._warn("Heading %s has %d reference branches (no Fail_On, no cut sets). As in DICE, only the last one (%s) gets the remaining probability"
                       % (hid, len(anchors), hid + "_" + str(anchors[-1])))
        if not anchors and ks and union != TRUE:
            self._warn("Heading %s has no reference branch; its branch probabilities may sum to less than 1" % hid)
        self._E[hid] = out
        return out

    def H(self, tokens) -> int:
        key = tuple(tokens)
        if key in self._H:
            return self._H[key]
        prev = self.H(tokens[:-1])
        tok = tokens[-1]
        p = tok.split("_")
        e = self.E(p[0] + "_" + p[1]).get(int(p[2]), FALSE)
        r = self.bdd.AND(prev, e)
        self._H[key] = r
        return r

    # ------------------------------------------------------------ branch probabilities
    def branch_table(self, qhistory: List[str], hid: str, t_branch: float = 0.0, full_history: List[str] = None) -> List[dict]:
        """qhistory: earlier branch tokens that enter the probability. full_history: whole branch history ('0' included) for the dependency rules."""
        ks = self.wb.koons.get(hid, [])
        if not ks:
            return []
        if len(ks) == 1 and self.method != "dice":
            # BDD: a heading with a single branch has probability 1. The DICE method applies the cut-set rules as in the original.
            rows = [{"koon": ks[0], "cond": 1.0, "cond_p5": 1.0, "cond_p95": 1.0, "note": "single branch"}]
        elif self.method == "dice":
            rows = self._dice_table(hid, ks, t_branch)
        else:
            rows = self._bdd_table(qhistory, hid, ks, t_branch)
        return self._apply_dependencies(full_history if full_history is not None else qhistory, hid, rows)

    def mcet_table(self, hid: str, t_branch: float, full_history: List[str]) -> List[dict]:
        """Branch probabilities for the MCET draw: the DICE cut-set method at the branch time (whatever quant_method is), with
        the dependency rules. The MCET engine normalizes them."""
        ks = self.wb.koons.get(hid, [])
        if not ks:
            return []
        return self._apply_dependencies(full_history, hid, self._dice_table(hid, ks, t_branch, quiet=True))

    def _dice_cutset_sum(self, tok, which, t_branch, vals=None):
        s = 0.0
        for c in self.wb.cutsets.get(tok, []):
            prod, has = 1.0, False
            for e in c.events:
                if self.is_dummy(e):
                    continue
                has = True
                prod = prod * self.event_prob(e, which, t_branch, value=None if vals is None else vals[e])
            if has:
                s = s + prod
        return s

    def _dice_table(self, hid, ks, t_branch, quiet=False):
        rows = []
        fail_sum = {"mean": 0.0, "p5": 0.0, "p95": 0.0}
        success, success_hep = None, False
        for k in ks:
            r = {"koon": k, "cond": 0.0, "cond_p5": 0.0, "cond_p95": 0.0, "note": ""}
            if not k.is_failure:
                if self._has_op(k.token):
                    for w, key in (("mean", "cond"), ("p5", "cond_p5"), ("p95", "cond_p95")):
                        r[key] = self._dice_cutset_sum(k.token, w, t_branch)
                    r["note"] = "success (HEP value)"
                    success, success_hep = r, True
                else:
                    r["note"] = "success (complement)"
                    success, success_hep = r, False
                rows.append(r)
                continue
            for w, key in (("mean", "cond"), ("p5", "cond_p5"), ("p95", "cond_p95")):
                r[key] = self._dice_cutset_sum(k.token, w, t_branch)
                fail_sum[w] += r[key]
            r["note"] = "failure (cut-set sum)"
            rows.append(r)
        rest = success if success is not None else (rows[0] if rows else None)
        if success is None and rows and not quiet:
            self._warn("Heading %s has no success branch (no Fail_On); as in the original DICE, the first branch gets 1 - failure sum" % hid)
        if rest is not None and not (success is not None and success_hep):
            rest["cond"] = max(0.0, 1.0 - fail_sum["mean"])
            rest["cond_p5"] = max(0.0, 1.0 - fail_sum["p5"])
            rest["cond_p95"] = max(0.0, 1.0 - fail_sum["p95"])
            if success is None:
                rest["note"] = "first branch gets 1 - failure sum (no success branch, DICE)"
        s = sum(r["cond"] for r in rows)
        if abs(s - 1.0) > 1e-6 and not quiet:
            self.log("  DICE method %s: branch probabilities sum to %.6f (not 1; same calculation as the original DICE)" % (hid, s))
        return rows

    def _bdd_table(self, history, hid, ks, t_branch):
        hist = [t for t in history if t != "0"]
        Hn = self.H(hist)
        Es = self.E(hid)
        rows = []
        res = {}
        for which in ("mean", "p5", "p95"):
            p = self.var_probs(which, t_branch)
            cache = {}
            ph = self.bdd.prob(Hn, p, cache)
            res[which] = (ph, {k.id: (self.bdd.prob(self.bdd.AND(Hn, Es.get(k.id, FALSE)), p, cache) if ph > 0 else 0.0)
                               for k in ks})
        ph = res["mean"][0]
        for k in ks:
            r = {"koon": k, "note": "exclusive (BDD)", "p_hist": ph, "p_new": res["mean"][1][k.id]}
            for which, key in (("mean", "cond"), ("p5", "cond_p5"), ("p95", "cond_p95")):
                phw, d = res[which]
                r[key] = (d[k.id] / phw) if phw > 0 else 0.0
            rows.append(r)
        if ph <= 0:
            self._warn("Branch history %s has probability 0 (BDD). No branches are created for %s" % ("^".join(hist), hid))
        return rows

    def _apply_dependencies(self, history, hid, rows):
        """koon_dependencies.json: {"rule": "M_6", "if_history_has": [...], "force_koon": "M_6_2"} (checked against the whole branch history)"""
        for dep in self.wb.dependencies:
            if dep.get("rule") == hid and any(h in history for h in dep.get("if_history_has", [])):
                force = dep.get("force_koon")
                for r in rows:
                    if r["koon"].token == force:
                        r["cond"] = r["cond_p5"] = r["cond_p95"] = 1.0
                        r["note"] = "forced by koon_dependencies"
                    else:
                        r["cond"] = r["cond_p5"] = r["cond_p95"] = 0.0
                        r["note"] = "impossible by koon_dependencies"
        return rows

    # ------------------------------------------------------------ uncertainty (Monte Carlo)
    @staticmethod
    def _lognormal_params(mean, p5, p95):
        """Lognormal fitted to the mean and 95th. If that is impossible (95th/mean > 3.87), the 5th-95th width is used and the mean
        is kept. None for a constant. Returns (mu, sigma, method)"""
        if mean <= 0 or (abs(p95 - mean) <= 1e-15 * max(1.0, mean) and abs(p5 - mean) <= 1e-15 * max(1.0, mean)):
            return None
        if p95 > mean:
            r = math.log(p95 / mean)
            disc = Z95 * Z95 - 2.0 * r
            if disc >= 0:
                s = Z95 - math.sqrt(disc)
                if s > 0:
                    return math.log(mean) - 0.5 * s * s, s, "mean+95th"
        if p5 > 0 and p95 > p5:
            s = (math.log(p95) - math.log(p5)) / (2 * Z95)
            return math.log(mean) - 0.5 * s * s, s, "mean+5th/95th width"
        return None

    def sample_events(self, n, rng):
        vals = {}
        names = self.var_names if self.method == "bdd" else sorted(
            {e for cs in self.wb.cutsets.values() for c in cs for e in c.events if not self.is_dummy(e)})
        partner_of = {b: a for a, b in self.pairs}
        self.fit_warnings = []
        for name in names:
            if name in partner_of:
                continue
            mean, p5, p95 = (self.event_value(name, w) for w in ("mean", "p5", "p95"))
            prm = self._lognormal_params(mean, p5, p95)
            be = self._fm(name)
            if prm is None:
                x = np.full(n, mean)
            else:
                if prm[2] != "mean+95th":
                    self.fit_warnings.append("%s (mean %.3g, 95th %.3g): 95th/mean > 3.87, so fitted to the 5th-95th width with the mean kept" % (name, mean, p95))
                x = rng.lognormal(prm[0], prm[1], n)
            if be is not None and be.cal_type != 1:
                over = float(np.mean(x > 1.0))
                if over > 0.001:
                    self.fit_warnings.append("%s: %.1f %% of the samples are above 1 and were cut to 1 (the mean becomes lower)" % (name, over * 100))
                x = np.clip(x, 0.0, 1.0)
            vals[name] = x
        for a, b in self.pairs:
            vals[b] = 1.0 - vals[a]
        for w in self.fit_warnings[:20]:
            self.log.warn("  Sample distribution: " + w)
        return vals

    def sequence_prob_samples(self, steps: List[Tuple[str, float]], vals):
        """Samples of the event sequence probability (IE frequency not included). steps = [(token, branch time)], without single-branch
        headings and branches fixed by dependency rules. The conditional probability of each branching is recomputed for each
        sample and multiplied (same formula as during the run)."""
        prod = 1.0
        if self.method == "bdd":
            toks = []
            for tok, t_b in steps:
                p = self.var_probs("mean", t_b, values=vals)
                c = {}
                prev = self.bdd.prob(self.H(toks), p, c)
                toks.append(tok)
                cur = self.bdd.prob(self.H(toks), p, c)
                prev_arr = np.asarray(prev, dtype=float)
                prod = prod * np.where(prev_arr > 0, np.asarray(cur, dtype=float) / np.where(prev_arr > 0, prev_arr, 1.0), 0.0)
            return prod
        for tok, t_b in steps:
            p_ = tok.split("_")
            hid, kid = p_[0] + "_" + p_[1], int(p_[2])
            ks = self.wb.koons.get(hid, [])
            if not ks:
                continue
            # same rules as _dice_table: failure branch = cut-set sum, '#OP' success branch = its sum, last success branch (not HEP)
            # = 1 - failure sum, other success branches = 0; with no success branch, first branch = 1 - failure sum
            fail = 0.0
            sums = {}
            for k in ks:
                s = self._dice_cutset_sum(k.token, "mean", t_b, vals)
                sums[k.id] = s
                if k.is_failure:
                    fail = fail + s
            succ = [k for k in ks if not k.is_failure]
            mine = next(k for k in ks if k.id == kid)
            comp = np.clip(1.0 - fail, 0.0, 1.0)
            if not succ:
                f = comp if kid == ks[0].id else sums[kid]
            elif mine.is_failure:
                f = sums[kid]
            elif self._has_op(mine.token):
                f = sums[kid]
            elif kid == succ[-1].id:
                f = comp
            else:
                f = 0.0
            prod = prod * f
        return prod
