# DICE–PCTRAN–RadPuff: Source Code for Automated Frequency–Consequence Analysis

This repository shares the source code used in our paper "Frequency and Consequence Analysis for Nuclear Events Using DICE–PCTRAN–RadPuff" (Y. Lee, S. Jin and G. Heo, Kyung Hee University). We share it in the hope that it helps readers follow the procedure described in the paper.

DICE (Dynamic Integrated Consequence Evaluation) is a dynamic event tree analysis (D-ETA) tool developed at Kyung Hee University. It couples a physics code with branching rules on the state variables and generates event sequences by a discrete dynamic event tree (DDET) or a Monte Carlo event tree (MCET). The code in this repository follows the DICE input format and terminology (branching rules, headings, KooN branches, cut sets, end states, etc.). It generates event sequences by DDET and MCET, quantifies their branch probabilities from the reliability inputs (logic data based on basic events), obtains the physics results and the dose of each event sequence through connected modules, and plots the frequency and dose of each event sequence on the F–C plane.

This is the research code used in the paper, shared as it is; no separate maintenance or support is provided. It does not run a calculation by itself: the user prepares the inputs from the templates and connects a physics code and a dose code.

## PCTRAN and RadPuff

PCTRAN and RadPuff are commercial software products of Micro-Simulation Technology, and their use requires a valid licence for each product and the hardware licence key (USB dongle) supplied with the software. The authors are a university research group and have no right to distribute these programs or any part of them. Accordingly, neither program, nor any of their files, data or interfaces, is included in this repository, and the drivers used in the case study (the code and settings written specifically to operate PCTRAN and RadPuff) are not included and cannot be provided by the authors. Users who wish to use these programs should obtain them and their licences from Micro-Simulation Technology. This repository is not affiliated with or endorsed by Micro-Simulation Technology.

Users who hold the licences can connect these programs in either of two ways: (1) the generic ui_simulator driver, by filling in UI_Profile.json for their own installation (program folder and file, main-window title, the actions that set the initial condition and the initiating event, the buttons of the components switched by the KooN branches, how the freeze times are given, and where the result rows and the release file are read); or (2) an external program of their own that follows the request.json / rows.csv / dose.csv interface described under Modules.

## Repository structure

The repository is organized as follows.

```
README.md                      this file
source/
  requirements.txt             Python packages needed
  input_template/              empty input templates (header rows only; see Input files)
    Rules.csv                  branching conditions
    Rules_Auto.csv             logic of the automatic headings
    Rules_Manual.csv           logic of the operator headings
    Koon_Auto.csv              branches of the automatic headings
    Koon_Manual.csv            branches of the operator headings
    Cutset_Auto.csv            cut sets of the automatic branches
    Cutset_Manual.csv          cut sets of the operator branches
    FM_List.csv                basic events
    FM_Status.csv              basic-event values
    TC_List.csv                components
    TC_Status_Init.csv         initial component states
    CV_List.csv                control variables
    CV_Status.csv              control-variable values
    SimVarList.csv             variable-name map
    barrier_criteria.csv       core-damage criterion and mission time
    IE_List.csv                initiating events
    IE_Status.csv              active initiating event
    koon_dependencies.json     optional branch dependencies
    UI_Profile.json            UI profile for the ui_simulator driver
  src/
    cli.py                     command-line entry
    fcauto/
      __init__.py              version
      config.py                settings and defaults
      pipeline.py              whole procedure: pre-run check, physics runs, dose runs, F–C plot
      ddet.py                  DDET engine (Algorithm A1; each branch is rerun from t = 0 with the operations replayed at the freeze times, Algorithm 1)
      mcet.py                  MCET mode (Algorithm A2)
      quant.py                 branch probabilities
      bdd.py                   binary decision diagrams for the probabilities
      logic.py                 branching rules, heading logic, end states
      wb.py                    reads the DICE-format inputs
      modules.py               module interface (external program, ui_simulator)
      uisim.py                 context-driven RPA driver for a UI-based simulator (Algorithm 1)
      winui.py                 mouse and keyboard input and window lookup for uisim.py
      sourceterm.py            passes the release file to the dose module
      fc.py                    frequency–dose table and F–C plot of each event sequence
      util.py                  input-table reading and log
```

## Run

Python 3.11 or 3.12 (64-bit, Windows).

```
pip install -r source/requirements.txt
python source/src/cli.py --config <run_config.json> --mode batch
```

`run_config.json` holds the settings (defaults in `source/src/fcauto/config.py`); at least `wb_dir` (input folder), `out_dir`, `physics_module`/`physics_options`, `dose_module`/`dose_options`, `dt`, `cutoff` (DDET) and `dose_marks_s`. Set `tree_method` to `mcet` and `mcet_samples` (N) to generate event sequences by MCET from the same inputs; each sample is one event sequence with frequency λIE/N, the branch probabilities in this mode use the DICE cut-set method normalized to 1, and `mcet_seed` (optional) makes the samples reproducible. `--mode sequential` computes the dose of each event sequence before the next one; `--set key=value` overrides a setting; running again with the same `out_dir` resumes, and `--new` starts over in an empty `out_dir`. The pre-run check lists the problems it finds in the inputs and settings before any run starts.

## Input files (`source/input_template`)

| File | Content |
|---|---|
| `Rules.csv` | Branching conditions: variable, operator, setpoint |
| `Rules_Auto.csv`, `Rules_Manual.csv` | Logic of the automatic and operator headings (AND/OR of Rules rows) |
| `Koon_Auto.csv`, `Koon_Manual.csv` | Branches (KooN) of each heading and the components switched on, off, recovered or failed; each of On, Off, Rec_On, Rec_Off, Fail_On and Fail_Off has five columns (up to five components), and `Koon_Manual.csv` adds the delay (s) of the operator action before `Manual_Tag` |
| `Cutset_Auto.csv`, `Cutset_Manual.csv` | Minimal cut sets of each branch |
| `FM_List.csv`, `FM_Status.csv` | Basic events: type, 5th/mean/95th values, Tau |
| `TC_List.csv`, `TC_Status_Init.csv` | Components and their initial state |
| `CV_List.csv`, `CV_Status.csv` | Control variables written to the results |
| `SimVarList.csv` | Map from rule variable names to result variable names (`Physics_Var`) |
| `barrier_criteria.csv` | Core-damage criterion (`BARRIER_FUEL_DAMAGE`) and mission time |
| `IE_List.csv`, `IE_Status.csv` | Initiating events, frequencies and the active event |
| `koon_dependencies.json` | Optional branch dependencies on the history |
| `UI_Profile.json` | UI profile of a simulator for the `ui_simulator` module (empty optional values use the defaults) |

## Modules

With the external program module (`external`), the code writes a `request.json` for every run segment (physics: from t = 0 up to the next freeze time; dose: one per event sequence) and starts the user's command. The physics program writes `rows.csv`, with a time column `TIME` (s) and the result variables named in `SimVarList.csv` (`Physics_Var`, otherwise `Name`), and a release file; the dose program writes `dose.csv` with the columns `time_s` and `tede_rem`, with a row within 1 s of each time in `dose_marks_s`. The `ui_simulator` module is a generic driver that operates a simulator through its windows, using a UI profile (`UI_Profile.json`) filled in by the user; it reproduces the user's mouse and keyboard operations on the simulator windows. While a calculation is running, the mouse and keyboard of the PC are used by the driver, so keep the session unlocked, use 100% display scaling and do not use the PC.

## Citation

If you use this code, please cite: Y. Lee, S. Jin and G. Heo, "Frequency and Consequence Analysis for Nuclear Events Using DICE–PCTRAN–RadPuff," Korean Journal of Chemical Engineering (submitted).

## License

The source code in this repository is released under the MIT License (see `LICENSE`). PCTRAN and RadPuff are not covered by this license; see "PCTRAN and RadPuff" above.
