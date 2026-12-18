# -*- coding: utf-8 -*-
"""Run settings (run_config.json), saved in the output folder of every run.
They are separate from the input files (DICE WB inputs, IE lists)."""
import copy
import json
import os


DEFAULTS = {
    # Inputs
    "wb_dir": "",                      # folder with the DICE WB inputs and IE_List/IE_Status
    "out_dir": "",
    # Modules (fcauto.modules): physics 'external' (external program) or 'ui_simulator' (UI-based simulator); dose 'external'
    "physics_module": "external",
    "dose_module": "external",
    "physics_options": {},             # settings of the chosen physics module (external program: command, folder, release_file, ...)
    "dose_options": {},                # settings of the chosen dose module (external program: command, folder)
    "n_physics": 1,                    # number of event sequences computed at the same time
    "dt": None,                        # time step (s) passed to the physics module. Required.
                                       # Re-runs after a numerical failure use 0.8, 1.2 and 0.6 times this value
    # Initiating event and event tree
    "ie_code": "",                     # empty = the IE with Active=1 in IE_Status
    "ie_delay": 0.0,                   # initiating-event parameters passed to the physics module (request.json initiating_event)
    "ie_ramp": 0.0,
    "ie_fraction": None,               # size of the initiating event, passed to the physics module (optional; meaning defined
                                       # by your physics code or wrapper)
    "branch_filter": [],               # to split a run over several PCs: history prefixes of the sub-trees this run handles
                                       # (e.g. ["A_1_1^A_2_3^A_3_3"]). Empty = the whole tree
    "extra_events": [],          # further events passed to the physics module after the initiating event, e.g.
                                       # [{"scenario": "<scenario name>", "delay": <s>, "ramp": <s>, "fraction": <size>}] (ramp and fraction optional)
    "ie_frequency_override": None,
    "mission_time_s": None,            # empty = MISSION_TIME in barrier_criteria.csv
    "cutoff": None,                    # truncation cutoff of the event sequence probability (IE frequency not included). Required for the DDET (no default)
    "tree_method": "ddet",             # 'ddet' discrete dynamic event tree | 'mcet' Monte Carlo event tree (single-branch selection)
    "mcet_samples": None,              # MCET: number of samples N (each sample is one event sequence, frequency IE frequency / N)
    "mcet_seed": None,                 # MCET: seed of the random numbers (empty = drawn once and stored in ddet/mcet.json)
    "quant_method": "bdd",             # 'bdd' history-conditional (exact) | 'dice' DICE cut-set method
    "prob_source": "fm_list",          # 'fm_list' | 'fm_status'
    "caltype1_time": None,             # None = according to the method ('dice': branch time, 'bdd': Tau or mission time)
    "complement_pairs": "",            # complementary event pairs 'A/B, C/D' (second = 1 - first)
    "complement_auto": False,          # automatically pair events whose means add up to 1, whose 5th/95th cross-sums are 1
                                       # and that never appear in the same cut set
    "tc_rule": "state",                # 'state' state-based component actions (recommended) | 'dice' original DICE rule
    "no_recovery": True,
    "max_retries": 3,
    "stall_wall_s": 600,               # s without a new result row before the physics run is checked for a hang
    "freeze_miss_s": 4.0,              # a freeze counts as missed when the results pass the freeze time by more than this (s)
    "freeze_match_s": 0.002,           # smallest tolerance when a shown freeze time is matched to a freeze time (s)
    "click_check": "retry",            # component check without effect: 'retry' re-run the event sequence | 'warn' log only
    "verify_window_s": 60.0,           # time allowed for a component action to show its effect (verify_var), s
    "verify_delay_s": {},              # per-component delay before the check starts, {TC: s}
    "verify_pressure_var": "",         # result variable compared with verify_pmax; required when a component check has verify_pmax
    "poll_s": 0.5,
    # Release and dose
    "source_mode": "module",           # 'module': the release file of the physics module is passed to the dose module as is
    "cif_split": False,                # optional isolation-failure split: each N/D event sequence becomes isolation success (x (1 - P))
                                       # and isolation failure (x P)
    "cif_prob": None,                  # mean conditional probability P of containment isolation failure. Required when cif_split is on
    "cif_alpha": None,                 # alpha of the beta distribution of P for the frequency samples (beta = alpha(1 - P)/P).
                                       # 0 = use P as a constant in the samples. Required when cif_split is on
    "n_dose": 1,                       # number of dose runs at the same time
    "dose_marks_s": [],                # dose read-out times (s). Required
    "wall_limit_h": 40,                # wall-clock limit (h) of one dose run
    # F–C
    "dose_time_s": None,               # dose time used for F–C (empty = the last of dose_marks_s)
    "mc_samples": 2000,
    "seed": 20261108,
}

def merged(cfg):
    c = copy.deepcopy(DEFAULTS)
    for k, v in (cfg or {}).items():
        c[k] = v
    return c


def resolve_paths(cfg):
    return dict(cfg)


PATH_KEYS = ("wb_dir", "out_dir")


def load(path):
    """Read a settings file. Relative paths are taken relative to the settings file. Keys starting with '_' are comments."""
    d = json.load(open(path, encoding="utf-8-sig"))
    base = os.path.dirname(os.path.abspath(path))
    for k in PATH_KEYS:
        v = d.get(k)
        if v and not os.path.isabs(v):
            d[k] = os.path.normpath(os.path.join(base, v))
    for k in ("physics_options", "dose_options"):        # module folders may also be relative to the settings file
        o = d.get(k)
        for sub in ("folder", "profile"):
            if isinstance(o, dict) and o.get(sub) and not os.path.isabs(o[sub]):
                o = dict(o, **{sub: os.path.normpath(os.path.join(base, o[sub]))})
                d[k] = o
    return merged({k: v for k, v in d.items() if not k.startswith("_")})

