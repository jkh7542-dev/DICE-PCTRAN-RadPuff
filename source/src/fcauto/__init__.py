# -*- coding: utf-8 -*-
"""Automated frequency-consequence (F-C) analysis

From the DICE WB inputs (Rules, Koon, Cutset, FM, TC, CV, SimVarList, barrier_criteria)
and the initiating-event inputs (IE_List, IE_Status),
The code runs the following automatically on one PC:

  1) Dynamic event tree (DDET, or MCET with tree_method 'mcet'): runs the physics (thermal-hydraulics) module
     and creates event sequences according to the branching rules
  2) Branch probabilities: DICE cut-set method or BDD history-conditional (exact) method
  3) Releases per event sequence: the release file of the physics module, as is
  4) EAB dose with the dose module
  5) Frequency and dose of each event sequence plotted on the F-C plane
The physics and dose modules are connected as an external program command or, for physics, the ui_simulator driver
(fcauto.modules). Drivers for PCTRAN and RadPuff are not included in this repository.
"""
__version__ = "1.2.1"
APP_NAME = "Automated F–C analysis"
