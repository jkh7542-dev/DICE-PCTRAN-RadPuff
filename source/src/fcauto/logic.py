# -*- coding: utf-8 -*-
"""Branching rules and barrier criteria (same rules as DICE).

- One row of Rules.csv = one variable comparison. For every result row, each rule row is evaluated as true or false.
- A heading's Logic is "row number, operator, row number, ..."; * (AND) is evaluated before + (OR).
- Branching happens only at the 'rising moment': the heading was false in the previous row, is true in this row, and has
  not been handled yet in that event sequence.
- An operator heading with an empty Logic is always true, and is selected only after the TC_Index_Delay time of its first KooN row.
"""
from typing import Dict, List

OPS = {
    ">": lambda a, b: a > b, "<": lambda a, b: a < b, ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b, "=": lambda a, b: a == b, "!=": lambda a, b: a != b, "<>": lambda a, b: a != b,
}


def eval_rules(wb, values: Dict[str, float]) -> Dict[int, bool]:
    """Data row position in Rules.csv (from 1) -> true/false. Numbers in Logic are row positions, as in the original DICE."""
    out = {}
    for pos, r in enumerate(wb.rules, 1):
        v = values.get(r.var)
        if v is None:
            v = values.get(r.name)
        f = OPS.get(r.operator)
        out[pos] = bool(f(float(v), float(r.setpoint))) if (v is not None and f is not None) else False
    return out


def eval_logic(terms: List[str], truth: Dict[int, bool]) -> bool:
    """As in DICE: AND before OR. An empty expression is true."""
    if not terms:
        return True
    # build the AND products, then their sum (OR)
    products = [[]]
    for i, t in enumerate(terms):
        if i % 2 == 0:
            try:
                products[-1].append(bool(truth.get(int(t), False)))
            except ValueError:
                products[-1].append(False)
        elif t == "+":
            products.append([])
        # '*' keeps adding to the same product
    return any(all(g) for g in products if g)


class HeadingTracker:
    """Finds the 'rising moment' of headings in one run (from t = 0)."""

    def __init__(self, wb):
        self.wb = wb
        self.prev = {hid: False for hid in wb.headings}
        self.done = set()

    def mark_done(self, hid):
        self.done.add(hid)

    def rising(self, truth: Dict[int, bool], t: float) -> List[str]:
        """Headings that became true in this row (ID order: automatic first, then operator), the same processing order as DICE."""
        out = []
        for kind in ("A", "M"):
            hs = sorted((h for h in self.wb.headings.values() if h.kind == kind), key=lambda h: h.id)
            for h in hs:
                # as in the original DICE: an empty Logic is true only for operator headings; automatic headings stay false (never rise)
                cur = eval_logic(h.terms, truth) if (h.terms or kind == "M") else False
                if kind == "M" and cur:
                    k0 = self.wb.koon_first.get(h.hid)
                    if k0 is not None and t < (k0.delay or 0.0):
                        cur = False       # not selected before the delay time of the heading's first KooN row in the file (as in the original)
                was = self.prev.get(h.hid, False)
                self.prev[h.hid] = cur
                if cur and not was and h.hid not in self.done:
                    out.append(h.hid)
        return out


def criterion_true(c, values: Dict[str, float], ie_code: str = "", history: str = "", var: str = None) -> bool:
    """var: result column of the criterion's Name (mapped through SimVarList; default the Name itself)."""
    if c.operator == "contains":
        if c.name == "IE_CODE":
            actual = ie_code
        else:
            actual = str(values.get(c.name, ""))     # names not in the results (BRANCH_HISTORY etc.) are empty text, as in the original
        return any(k and k in actual for k in str(c.setpoint).split("|"))
    v = values.get(var or c.name)
    if v is None and var and var != c.name:
        v = values.get(c.name)
    if v is None:
        return False
    f = OPS.get(c.operator)
    try:
        return bool(f(float(v), float(c.setpoint))) if f else False
    except (TypeError, ValueError):
        return False


def any_type(wb, types, values, ie_code="", history=""):
    """As in DICE, only the first row of each Types value is used. IE codes are compared in upper case."""
    out = False
    pv = getattr(wb, "plot_var", None)
    for t in types:
        c = next((c for c in wb.criteria if c.types == t), None)
        if c is not None and criterion_true(c, values, (ie_code or "").upper(), history, pv(c.name) if pv else None):
            out = True
    return out


def assess_barriers(wb, values: Dict[str, float], ie_code: str, history: str, cd_detected: bool) -> dict:
    """End-state judgement as in DICE (criteria in barrier_criteria.csv)."""
    a = lambda *ts: any_type(wb, ts, values, ie_code, history)
    pv = getattr(wb, "plot_var", lambda n: n)
    crit_vals = {}
    for c in wb.criteria:            # last values of the variables named in barrier_criteria.csv (for information)
        if c.operator != "contains" and c.name not in ("TIME", "IE_CODE", "BRANCH_HISTORY"):
            crit_vals[c.name] = values.get(pv(c.name), values.get(c.name))
    fuel ="failed" if a("BARRIER_FUEL_FAILED") else ("challenged" if a("BARRIER_FUEL_CHALLENGED") else "intact")
    sg = "rupture" if a("SG_RUPTURE_IE", "SG_RUPTURE") else ("leak" if a("SG_LEAK", "SG_LEAK_VALVE", "SG_LEAK_CONDENSER") else "intact")
    paths = []
    if a("PATH_CONTAINMENT", "PATH_CONTAINMENT_MASS"):
        paths.append("containment_leak")
    if a("PATH_SG_VALVES"):
        paths.append("sg_valves")
    if a("PATH_CONDENSER"):
        paths.append("condenser_offgas")
    if a("PATH_AUX_BUILDING"):
        paths.append("auxiliary_building")
    return {
        "cd_like": bool(cd_detected or a("BARRIER_FUEL_FAILED") or (a("BARRIER_FUEL_CHALLENGED") and a("CD_LIKE_H2"))),
        "barrier_fuel_clad": fuel,
        "barrier_rcs_boundary": "breached" if a("RCS_BREACH") else "intact",
        "barrier_sg_boundary": sg,
        "barrier_containment": "leakage" if a("CONTAINMENT_LEAK_RATE", "CONTAINMENT_LEAK_MASS") else "intact",
        "release_path": "contained" if not paths else (paths[0] if len(paths) == 1 else "mixed"),
        "active_release_paths": paths,
        "criteria_values": crit_vals,
    }
