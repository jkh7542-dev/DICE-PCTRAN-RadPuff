# -*- coding: utf-8 -*-
"""Reading the DICE WB inputs and the initiating-event inputs.

Uses the same file names and column positions as DICE.
  Rules.csv              ID, Name, Types, Operator, Setpoint, Description
  Rules_Auto.csv         ID, Heading, Logic (Rules row numbers alternating with + and *)
  Rules_Manual.csv       same as above (operator headings)
  Koon_Auto.csv          ID_Rule, ID (KooN), Heading, On (3-7), Off (8-12), Rec_On (13-17), Rec_Off (18-22),
                         Fail_On (23-27), Fail_Off (28-32), Manual_Tag (33)          * column positions as in the DICE code (from 0)
  Koon_Manual.csv        same as above, with column 33 TC_Index_Delay and column 34 Manual_Tag
  Cutset_Auto/Manual     .xlsx or .csv. Column 0 Rule ID, 1 KooN ID, 2 Cutset ID, 3-8 BE#1-6
  FM_List                .xlsx or .csv. ID, Name, Description, CalType, Original, 5th, Mean, 95th, Tau, CCF, Initial
  FM_Status              .xlsx or .csv. ID, Name, 5th, Mean, 95th, Reserve
  TC_List, TC_Status_Init, CV_List, CV_Status, SimVarList, barrier_criteria.csv, koon_dependencies.json
  IE_List.csv, IE_Status.csv

Input errors (WBInput.errors): problems that make a calculation impossible or wrong are collected, not raised, so that the
pre-run check can list them all: a missing barrier_criteria.csv, no BARRIER_FUEL_DAMAGE row, an empty IE frequency, and
numbers that cannot be read (IE_List frequency and parameters, FM_List probabilities, barrier_criteria setpoints, KooN
numeric columns, Rules setpoints). Each message names the file, row and column. No default values replace them.
MISSION_TIME may be absent from barrier_criteria.csv if the mission time is set in the settings (mission_time_s).
"""
import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .util import (LOG, cell, cell_str, col_of, find_file, header_index, is_number, num_cell, read_table_rows,
                   read_text_rows, to_bool, to_float, to_int)

DAMAGE_TYPE = "BARRIER_FUEL_DAMAGE"
MISSION_TYPE = "MISSION_TIME"
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
_DATE_LABEL = re.compile(r"^\s*(\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}[-/ ](%s)[a-z]*([-/ ]\d{2,4})?|(%s)[a-z]*[-/ ]\d{1,4})\s*$"
                         % (_MONTHS, _MONTHS), re.IGNORECASE)


def looks_like_excel_date(label: str) -> bool:
    """Text that Excel made from a number such as 1-1 or 01-01: '1월 2일' (Korean), '1-Jan', 'Jan-01', '01-Jan-2020'."""
    return bool(label and _DATE_LABEL.match(label))


# ---------------------------------------------------------------- data types
@dataclass
class SimVar:
    id: int
    name: str
    types: str
    description: str
    physics_var: str


@dataclass
class Rule:
    id: int
    name: str            # variable name (Name in SimVarList or a result variable of the physics module)
    types: str
    operator: str
    setpoint: float
    description: str = ""
    var: str = ""        # result column name (mapped through SimVarList)


@dataclass
class Heading:
    kind: str            # 'A' automatic, 'M' operator
    id: int
    name: str
    terms: List[str]     # Rules row numbers and operators

    @property
    def hid(self):
        return "%s_%d" % (self.kind, self.id)


@dataclass
class KooN:
    kind: str
    rule_id: int
    id: int
    label: str
    on: List[str] = field(default_factory=list)
    off: List[str] = field(default_factory=list)
    rec_on: List[str] = field(default_factory=list)
    rec_off: List[str] = field(default_factory=list)
    fail_on: List[str] = field(default_factory=list)
    fail_off: List[str] = field(default_factory=list)
    delay: float = 0.0
    manual_tag: bool = False

    @property
    def token(self):
        return "%s_%d_%d" % (self.kind, self.rule_id, self.id)

    @property
    def is_failure(self):
        """DICE rule: a branch with Fail_On is a failure branch (cut-set probability), otherwise a success branch"""
        return bool(self.fail_on)

    @property
    def delayed(self):
        """Delayed branch: with both Fail_On and On and a delay > 0, the On TCs are turned on at (branch time + delay)"""
        return bool(self.fail_on and self.on and self.delay > 0)


@dataclass
class Cutset:
    kind: str
    rule_id: int
    koon_id: int
    id: int
    events: List[str]


@dataclass
class BasicEvent:
    id: int
    name: str
    description: str
    cal_type: int        # -1 DUMMY, -2 HEP, 0 failure on demand, 1 failure while running (1-exp(-λt))
    original: float
    p5: float
    mean: float
    p95: float
    tau: float
    ccf: float
    initial: bool


@dataclass
class TCItem:
    id: int
    tc: str
    types: str
    description: str


@dataclass
class CVItem:
    id: int
    cv: str
    types: str
    description: str
    value: float = 0.0


@dataclass
class Criterion:
    name: str
    types: str
    operator: str
    setpoint: object


@dataclass
class InitiatingEvent:
    id: int
    code: str
    name: str
    scenario: str        # Scenario column of IE_List: scenario name passed to the physics module
    frequency: float
    p5: float
    median: float
    p95: float
    alpha: float
    beta: float
    error_factor: float
    dist_type: str
    source: str
    notes: str
    active: int = 0
    override: float = -1.0

    @property
    def effective_frequency(self):
        """Override of IE_Status (Active = 1, Override_Frequency > 0), otherwise Frequency of IE_List (NaN if that cell is
        empty or unreadable; WBInput.errors then names the cell)."""
        if self.active == 1 and self.override is not None and self.override > 0:
            return self.override
        return self.frequency


# ---------------------------------------------------------------- reading
class WBInput:
    """Contents of one WB folder. The input files are not changed."""

    def __init__(self, folder: str, log=LOG):
        self.folder = os.path.abspath(folder)
        self.log = log
        self.files: Dict[str, Optional[str]] = {}
        self.simvars: List[SimVar] = []
        self.rules: List[Rule] = []
        self.headings: Dict[str, Heading] = {}
        self.koons: Dict[str, List[KooN]] = {}
        self.koon_first: Dict[str, KooN] = {}
        self.cutsets: Dict[str, List[Cutset]] = {}     # key: 'A_2_1' (token)
        self.events: Dict[str, BasicEvent] = {}
        self.event_order: List[str] = []
        self.fm_status: Dict[str, dict] = {}
        self.tcs: List[TCItem] = []
        self.tc_init: Dict[str, tuple] = {}
        self.cvs: List[CVItem] = []
        self.criteria: List[Criterion] = []
        self.dependencies: List[dict] = []
        self.ies: List[InitiatingEvent] = []
        self.warnings: List[str] = []
        self.errors: List[str] = []          # hard input errors (listed by the pre-run check; nothing is replaced by a default)
        self._read_all()

    # -- common
    def _warn(self, s):
        self.warnings.append(s)
        self.log.warn(s)

    def _error(self, s):
        if s not in self.errors:
            self.errors.append(s)

    def _where(self, stem, rowno, col, colname):
        """'IE_List.csv row 3, column 5 (Frequency)': rowno = line number in the file (header = 1), col from 0."""
        p = self.files.get(stem)
        return "%s row %d, column %d (%s)" % (os.path.basename(p) if p else stem, rowno, col + 1, colname)

    def _num(self, stem, r, rowno, col, colname, required=True, default=None):
        return num_cell(r, col, self._where(stem, rowno, col, colname), required=required, default=default, errors=self.errors)

    def _f(self, stem, exts=(".csv",), required=True):
        p = find_file(self.folder, stem, exts, required)
        self.files[stem] = p
        return p

    def _read_all(self):
        self._read_simvars()
        self._read_rules()
        self._read_headings("A", "Rules_Auto", required=True)
        self._read_headings("M", "Rules_Manual", required=False)
        self._read_koon("A", "Koon_Auto", required=True)
        self._read_koon("M", "Koon_Manual", required=False)
        self._read_fm_list()
        self._read_fm_status()
        self._read_cutsets("A", "Cutset_Auto", required=True)
        self._read_cutsets("M", "Cutset_Manual", required=False)
        self._read_tc()
        self._read_cv()
        self._read_criteria()
        self._read_dependencies()
        self._read_ie()
        self._validate()

    # -- SimVarList
    def _read_simvars(self):
        p = self._f("SimVarList")
        rows = read_text_rows(p)
        hdr = [str(h).strip().upper() for h in rows[0]] if rows else []
        pv = next((i for i, h in enumerate(hdr) if h == "PHYSICS_VAR"), 4 if len(hdr) > 4 else -1)
        for r in rows[1:]:
            if len(r) >= 4 and cell_str(r, 0):
                name = cell_str(r, 1)
                self.simvars.append(SimVar(to_int(r[0]), name, cell_str(r, 2), cell_str(r, 3),
                                           cell_str(r, pv) if pv >= 0 and cell_str(r, pv) else name))

    def plot_var(self, name: str) -> str:
        """Map a variable name of Rules or criteria to the result column name (column Physics_Var of SimVarList if it is a Name there)."""
        for sv in self.simvars:
            if name == sv.name:
                return sv.physics_var
        return name

    # -- Rules
    def _read_rules(self):
        rows = read_text_rows(self._f("Rules"))
        for n, r in enumerate(rows[1:], 2):
            if len(r) >= 5 and cell_str(r, 0):
                sp = self._num("Rules", r, n, 4, "Setpoint", default=float("nan"))
                ru = Rule(to_int(r[0]), cell_str(r, 1), cell_str(r, 2), cell_str(r, 3), sp, cell_str(r, 5))
                if not ru.name:
                    self._error("%s is empty (variable name of the rule)" % self._where("Rules", n, 1, "Name"))
                if ru.operator not in (">", "<", ">=", "<=", "==", "=", "!=", "<>"):
                    self._error("%s: '%s' is not a comparison operator (>, <, >=, <=, ==, !=)" % (self._where("Rules", n, 3, "Operator"), ru.operator))
                ru.var = self.plot_var(ru.name)
                self.rules.append(ru)
        ids = [r.id for r in self.rules]
        if ids != list(range(1, len(ids) + 1)):
            self._warn("The IDs in Rules.csv do not run from 1 without gaps. As in the original DICE, numbers in Logic are read as row positions (from 1): ID %s" % ids[:10])

    def rule_by_id(self, rid: int) -> Optional[Rule]:
        """Number in Logic = data row position in Rules.csv (from 1, as in the original DICE)"""
        if 1 <= rid <= len(self.rules):
            return self.rules[rid - 1]
        return None

    def _read_headings(self, kind, stem, required):
        p = self._f(stem, required=required)
        if not p:
            return
        rows = read_text_rows(p)
        pos = 0
        for r in rows[1:]:
            if len(r) >= 2 and cell_str(r, 0):
                pos += 1
                if to_int(r[0]) != pos:
                    self._warn("%s: row %d has ID %s. As in the original DICE, the row position (%d) is used as the heading number (Rule IDs in KooN and Cutset are row positions too)"
                               % (stem, pos, cell_str(r, 0), pos))
                h = Heading(kind, pos, cell_str(r, 1), [cell_str(r, i) for i in range(2, len(r)) if cell_str(r, i)])
                self.headings[h.hid] = h

    # -- KooN
    def _read_koon(self, kind, stem, required):
        p = self._f(stem, required=required)
        if not p:
            return
        rows = read_text_rows(p)
        manual = kind == "M"

        def rng(r, a, b):
            return [cell_str(r, i) for i in range(a, b) if cell_str(r, i)]

        for n, r in enumerate(rows[1:], 2):
            if len(r) >= 3 and cell_str(r, 0):
                rid = self._num(stem, r, n, 0, "ID_Rule", default=0.0)
                kid = self._num(stem, r, n, 1, "ID", default=0.0)
                for v, c, nm in ((rid, 0, "ID_Rule"), (kid, 1, "ID")):
                    if v is not None and v != int(v):
                        self._error("%s: '%s' is not a whole number" % (self._where(stem, n, c, nm), cell_str(r, c)))
                k = KooN(kind, int(rid or 0), int(kid or 0), cell_str(r, 2),
                         on=rng(r, 3, 8), off=rng(r, 8, 13), rec_on=rng(r, 13, 18), rec_off=rng(r, 18, 23),
                         fail_on=rng(r, 23, 28), fail_off=rng(r, 28, 33))
                if manual:
                    k.delay = self._num(stem, r, n, 33, "TC_Index_Delay", required=False, default=0.0)
                    if k.delay is None:
                        k.delay = 0.0
                    k.manual_tag = to_bool(cell(r, 34))
                else:
                    k.manual_tag = to_bool(cell(r, 33))
                hid = "%s_%d" % (kind, k.rule_id)
                self.koons.setdefault(hid, []).append(k)
                self.koon_first.setdefault(hid, k)      # first row of that heading in the file (delay condition of operator headings, as in the original)
        for hid in self.koons:
            self.koons[hid].sort(key=lambda x: x.id)

    # -- FM_List / FM_Status
    def _read_fm_list(self):
        p = self._f("FM_List", exts=(".xlsx", ".csv"))
        rows = read_table_rows(p)
        hi, hdr = header_index(rows, must=("id", "name"))
        ix = {k: col_of(hdr, pats) for k, pats in {
            "id": ["ID"], "name": ["Name"], "desc": ["Description"], "cal": ["CalType"], "orig": ["Original", "Lambda"],
            "p5": ["5th"], "mean": ["Mean"], "p95": ["95th"], "tau": ["Tau"], "ccf": ["CCF"], "init": ["Initial"]}.items()}
        if ix["id"] != 0:   # exact match, so that 'ID' is not found inside another column such as 'Description'
            ix["id"] = next((i for i, h in enumerate(hdr) if h.strip().lower() == "id"), ix["id"])
        if ix["mean"] < 0:
            self._error("%s has no Mean column (header: %s)" % (os.path.basename(p), ", ".join(h for h in hdr if h)[:200]))
        for n, r in enumerate(rows[hi + 1:], hi + 2):
            if not r or cell(r, 0) is None or not is_number(cell(r, 0)):
                continue
            name = cell_str(r, ix["name"])
            if not name:
                continue

            def num(key, label, required=False, default=0.0):
                i = ix[key]
                if i < 0:
                    return default
                v = self._num("FM_List", r, n, i, "%s of %s" % (label, name), required=required, default=default)
                return default if v is None else v

            cal = num("cal", "CalType", default=0.0)
            if cal != int(cal):
                self._error("%s: '%s' is not a whole number" % (self._where("FM_List", n, ix["cal"], "CalType of %s" % name), cell_str(r, ix["cal"])))
            be = BasicEvent(to_int(cell(r, ix["id"])), name, cell_str(r, ix["desc"]), int(cal),
                            num("orig", "Original"), num("p5", "5th"), num("mean", "Mean", required=ix["mean"] >= 0),
                            num("p95", "95th"), num("tau", "Tau"), num("ccf", "CCF"),
                            to_bool(cell(r, ix["init"])))
            for v, label in ((be.mean, "Mean"), (be.p5, "5th"), (be.p95, "95th")):
                if be.cal_type != -1 and (v < 0 or (v > 1 and be.cal_type != 1)):
                    self._error("%s: %g is not a probability between 0 and 1" % (self._where("FM_List", n, ix[{"Mean": "mean", "5th": "p5", "95th": "p95"}[label]], "%s of %s" % (label, name)), v))
            if name in self.events:
                self._warn("FM_List has the name %s twice (the first row is used, as in the original DICE)" % name)
                continue
            self.event_order.append(name)
            self.events[name] = be

    def _read_fm_status(self):
        p = self._f("FM_Status", exts=(".xlsx", ".csv"), required=False)
        if not p:
            return
        rows = read_table_rows(p)
        hi, hdr = header_index(rows, must=("id", "name"))
        i_name = col_of(hdr, ["Name"])
        i5, im, i95, ir = col_of(hdr, ["5th"]), col_of(hdr, ["Mean"]), col_of(hdr, ["95th"]), col_of(hdr, ["Reserve"])
        empty_mean = []
        for ln, r in enumerate(rows[hi + 1:], hi + 2):
            if not r or not is_number(cell(r, 0)):
                continue
            n = cell_str(r, i_name)
            if n:
                def num(i, label):
                    if i < 0:
                        return None
                    return self._num("FM_Status", r, ln, i, "%s of %s" % (label, n), required=False, default=None)
                st = {"p5": num(i5, "5th"), "mean": num(im, "Mean"), "p95": num(i95, "95th"), "reserve": num(ir, "Reserve")}
                if st["mean"] is None:
                    empty_mean.append(n)
                for k in ("p5", "p95", "reserve"):
                    st[k] = 0.0 if st[k] is None else st[k]
                self.fm_status[n] = st              # mean None = empty (prob_source 'fm_status' then stops with an error for that event)
        if empty_mean:
            self._warn("FM_Status: %d events have an empty Mean (%s). With probability source 'fm_status' they cannot be used"
                       % (len(empty_mean), ", ".join(empty_mean[:8])))

    # -- Cutset
    def _read_cutsets(self, kind, stem, required):
        p = self._f(stem, exts=(".xlsx", ".csv"), required=required)
        if not p:
            return
        rows = read_table_rows(p)
        n = 0
        for r in rows:
            if not r or not is_number(cell(r, 0)) or not is_number(cell(r, 1)):
                continue   # title and header rows (first column not a number) are skipped, as in DICE
            evs = [cell_str(r, i) for i in range(3, 9) if cell_str(r, i)]
            c = Cutset(kind, to_int(r[0]), to_int(r[1]), to_int(cell(r, 2)), evs)
            self.cutsets.setdefault("%s_%d_%d" % (kind, c.rule_id, c.koon_id), []).append(c)
            n += 1
        self.log("  %s: %d cut sets (%s)" % (stem, n, os.path.basename(p)))

    # -- TC, CV
    def _read_tc(self):
        rows = read_text_rows(self._f("TC_List"))
        for r in rows[1:]:
            if len(r) >= 2 and cell_str(r, 0):
                self.tcs.append(TCItem(to_int(r[0]), cell_str(r, 1), cell_str(r, 2), cell_str(r, 3)))
        p = self._f("TC_Status_Init", required=False)
        for r in (read_text_rows(p)[1:] if p else []):
            if len(r) >= 4 and cell_str(r, 0):
                self.tc_init[cell_str(r, 1)] = (to_bool(r[2]), to_bool(r[3]))
        for t in self.tcs:
            self.tc_init.setdefault(t.tc, (False, False))

    def _read_cv(self):
        p = self._f("CV_List", required=False)
        if not p:
            return
        for r in read_text_rows(p)[1:]:
            if len(r) >= 2 and cell_str(r, 0):
                self.cvs.append(CVItem(to_int(r[0]), cell_str(r, 1), cell_str(r, 2), cell_str(r, 3)))
        p2 = self._f("CV_Status", required=False)
        if p2:
            vals = {cell_str(r, 1): to_float(cell(r, 2)) for r in read_text_rows(p2)[1:] if len(r) >= 3}
            for c in self.cvs:
                c.value = vals.get(c.cv, 0.0)

    # -- barrier_criteria
    def _read_criteria(self):
        p = self._f("barrier_criteria", required=False)
        if not p:
            self._error("barrier_criteria.csv not found in %s. It must define at least the core-damage criterion (a row with Types "
                        "BARRIER_FUEL_DAMAGE: Name = result variable, Operator, Setpoint) and the mission time (Types MISSION_TIME, "
                        "or set mission_time_s in the settings). No default criteria are used" % self.folder)
            return
        for n, r in enumerate(read_text_rows(p), 1):
            if not r or not cell_str(r, 0) or cell_str(r, 0).startswith("#") or cell_str(r, 0) == "Name":
                continue
            if len(r) < 4:
                if len(r) >= 2 and cell_str(r, 1):
                    self._error("barrier_criteria.csv row %d (%s) has %d columns; Name, Types, Operator and Setpoint are needed"
                                % (n, cell_str(r, 1), len(r)))
                continue
            op = cell_str(r, 2)
            if op == "contains":
                sp = cell_str(r, 3)
            else:
                if op not in (">", "<", ">=", "<=", "==", "=", "!=", "<>"):
                    self._error("barrier_criteria.csv row %d, column 3 (Operator of %s): '%s' is not a comparison operator "
                                "(>, <, >=, <=, ==, != or contains)" % (n, cell_str(r, 1), op))
                sp = self._num("barrier_criteria", r, n, 3, "Setpoint of %s" % cell_str(r, 1), default=float("nan"))
            self.criteria.append(Criterion(cell_str(r, 0), cell_str(r, 1), op, sp))
        dmg = self.criterion(DAMAGE_TYPE)
        if dmg is None:
            self._error("barrier_criteria.csv has no %s row. Add the core-damage criterion: Name = result variable (a "
                        "column, or a Name in SimVarList.csv), Types = %s, Operator (> or >=, < or <=), Setpoint "
                        "(form: <variable>,%s,>,<setpoint>)" % (DAMAGE_TYPE, DAMAGE_TYPE, DAMAGE_TYPE))
        elif dmg.operator not in (">", ">=", "<", "<=") or dmg.name in ("IE_CODE", "BRANCH_HISTORY"):
            self._error("barrier_criteria.csv: the %s row must compare a result variable with >, >=, < or <= (found: %s %s %s)"
                        % (DAMAGE_TYPE, dmg.name, dmg.operator, dmg.setpoint))
        mt = self.criterion(MISSION_TYPE)
        if mt is not None and (mt.operator == "contains" or (isinstance(mt.setpoint, float) and mt.setpoint == mt.setpoint
                                                             and mt.setpoint <= 0)):
            self._error("barrier_criteria.csv: the %s setpoint must be a time in seconds greater than 0 (found: %s %s)"
                        % (MISSION_TYPE, mt.operator, mt.setpoint))

    def criterion(self, types) -> Optional[Criterion]:
        """First row of barrier_criteria.csv with these Types (as in the original DICE), or None."""
        for c in self.criteria:
            if c.types == types:
                return c
        return None

    def criterion_value(self, types, default=None):
        """Setpoint of the first row with these Types; default (None) if there is no such row. Callers must not pass a case
        default: a missing row is an input error (see errors) or must be given in the settings."""
        c = self.criterion(types)
        return default if c is None else c.setpoint

    def damage_criterion(self):
        """(result variable, operator, setpoint, row name) of BARRIER_FUEL_DAMAGE, or None. The Name is mapped through
        SimVarList.csv (Name -> Physics_Var) like the Rules variables."""
        c = self.criterion(DAMAGE_TYPE)
        if c is None or not isinstance(c.setpoint, float):
            return None
        return self.plot_var(c.name), c.operator, float(c.setpoint), c.name

    # -- koon_dependencies.json
    def _read_dependencies(self):
        p = os.path.join(self.folder, "koon_dependencies.json")
        self.files["koon_dependencies"] = p if os.path.exists(p) else None
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8-sig") as f:
                    self.dependencies = json.load(f).get("dependencies", []) or []
            except Exception as e:
                self._warn("Could not read koon_dependencies.json: %s" % e)

    # -- IE
    def _read_ie(self):
        rows = read_text_rows(self._f("IE_List"))
        empty_freq = {}
        for n, r in enumerate(rows[1:], 2):
            if len(r) < 5 or not cell_str(r, 0):
                continue
            code = cell_str(r, 1)

            def num(i, label, default=0.0):
                v = self._num("IE_List", r, n, i, "%s of %s" % (label, code), required=False, default=default)
                return default if v is None else v

            if not cell_str(r, 4):
                f = float("nan")
                empty_freq[code] = self._where("IE_List", n, 4, "Frequency of %s" % code)
            else:
                f = num(4, "Frequency", default=float("nan"))
                if f == f and f < 0:
                    self._error("%s: %g is negative" % (self._where("IE_List", n, 4, "Frequency of %s" % code), f))
            self.ies.append(InitiatingEvent(
                to_int(r[0]), code, cell_str(r, 2), cell_str(r, 3) or code, f,
                num(5, "P5"), num(6, "Median"), num(7, "P95"), num(8, "Alpha"), num(9, "Beta"),
                num(10, "Error_Factor", 1.0), cell_str(r, 11) or "Gamma", cell_str(r, 12), cell_str(r, 13)))
        for ie in self.ies:
            ie.active = 1              # original DICE: every initiating event in IE_List is Active=1, overridden by IE_Status if present
        p = self._f("IE_Status", required=False)
        if p:
            st = {}
            for n, r in enumerate(read_text_rows(p)[1:], 2):
                if len(r) >= 4 and cell_str(r, 0):
                    code = cell_str(r, 1)
                    act = self._num("IE_Status", r, n, 3, "Active of %s" % code, required=False, default=0.0)
                    ov = self._num("IE_Status", r, n, 4, "Override_Frequency of %s" % code, required=False, default=-1.0)
                    st[code] = (int(act or 0), -1.0 if ov is None else ov)
            for ie in self.ies:
                if ie.code in st:
                    ie.active, ie.override = st[ie.code]
        for ie in self.ies:
            if ie.code in empty_freq and not (ie.active == 1 and ie.override > 0):
                self._error("%s is empty. Enter the initiating-event frequency (/reactor-year) or an Override_Frequency in "
                            "IE_Status.csv; an empty frequency is not taken as 1.0" % empty_freq[ie.code])
        act = [ie.code for ie in self.ies if ie.active == 1 and ie.code != "MANUAL"]
        if len(act) > 1:
            self._warn("%d initiating events have Active=1 (%s). The first is used (set ie_code to choose)" % (len(act), ", ".join(act[:6])))

    def ie(self, code) -> Optional[InitiatingEvent]:
        for x in self.ies:
            if x.code == code:
                return x
        return None

    # -- checks
    def _validate(self):
        tcs = {t.tc for t in self.tcs}
        for hid, ks in self.koons.items():
            if hid not in self.headings:
                self._warn("The heading of KooN %s is not in Rules_%s.csv" % (hid, "Auto" if hid[0] == "A" else "Manual"))
            ids = [k.id for k in ks]
            if len(set(ids)) != len(ids):
                self._warn("Heading %s has duplicate KooN IDs: %s" % (hid, ids))
            for k in ks:
                for lst in (k.on, k.off, k.rec_on, k.rec_off, k.fail_on, k.fail_off):
                    for t in lst:
                        if t not in tcs:
                            self._warn("%s: TC '%s' is not in TC_List.csv" % (k.token, t))
                if looks_like_excel_date(k.label):      # Excel date text such as "1월 2일", "1-Jan", "Jan-01" (month/day)
                    self._warn("%s: the Heading text '%s' of %s looks like a date made by Excel from a number such as 1-1. "
                               "Give the branch a name (used in logs; "
                               "no effect on the calculation)" % (k.token, k.label, os.path.basename(self.files.get(
                                   "Koon_Auto" if k.kind == "A" else "Koon_Manual") or "")))
        for hid, h in self.headings.items():
            for i, t in enumerate(h.terms):
                if i % 2 == 0:
                    if not t.isdigit() or self.rule_by_id(int(t)) is None:
                        self._warn("Heading %s: term %s '%s' of the Logic is not a Rules.csv row number" % (hid, i + 1, t))
                elif t not in ("+", "*"):
                    self._warn("Heading %s: operator '%s' of the Logic is not + or *" % (hid, t))
            if hid not in self.koons:
                self.log("  Note: heading %s (%s) has no KooN rows, so it never branches even when its condition is met (as in DICE)" % (hid, h.name))
            if hid.startswith("A_") and not h.terms:
                self._warn("Automatic heading %s (%s) has an empty Logic, so it never branches (as in DICE)" % (hid, h.name))
        missing = set()
        for tok, cs in self.cutsets.items():
            for c in cs:
                for e in c.events:
                    if e not in self.events and not e.startswith("#DUMMY"):
                        missing.add(e)
        if missing:
            self._warn("%d basic events in the cut sets are not in FM_List (as in DICE, they are left out of the calculation): %s"
                       % (len(missing), ", ".join(sorted(missing)[:12])))
        self.missing_events = missing
        for name, be in self.events.items():
            if be.cal_type == 1 and be.mean > 0.5:
                self._warn("Basic event %s has CalType 1 (failure while running), but its Mean %.3g is large for a failure rate" % (name, be.mean))
        # MISSION_TIME may be absent if the settings give mission_time_s (checked with the settings by the pre-run check)

    def summary(self) -> dict:
        nA = sum(1 for h in self.headings if h.startswith("A_"))
        nM = sum(1 for h in self.headings if h.startswith("M_"))
        dc = self.damage_criterion()
        return {"folder": self.folder, "rules": len(self.rules), "headings_auto": nA, "headings_manual": nM,
                "koon_rows": sum(len(v) for v in self.koons.values()),
                "cutsets": sum(len(v) for v in self.cutsets.values()), "basic_events": len(self.events),
                "fm_status": len(self.fm_status), "tc": len(self.tcs), "cv": len(self.cvs),
                "criteria": len(self.criteria), "dependencies": len(self.dependencies), "ie": len(self.ies),
                "mission_time_s": self.criterion_value(MISSION_TYPE),          # None = not in barrier_criteria.csv
                "damage_setpoint": self.criterion_value(DAMAGE_TYPE),             # setpoint of BARRIER_FUEL_DAMAGE (None = missing)
                "damage_criterion": ("%s %s %g" % dc[:3]) if dc else None,
                "damage_var": dc[0] if dc else None,
                "warnings": len(self.warnings), "errors": len(self.errors),
                "files": {k: (os.path.basename(v) if v else None) for k, v in self.files.items()}}
