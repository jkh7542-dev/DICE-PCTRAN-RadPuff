# -*- coding: utf-8 -*-
"""Command line: python src\\cli.py --config run_config.json --mode batch|sequential [--new] [--set key=value ...]
The settings file (run_config.json) is also saved in the output folder of every run.
Exit codes: 0 finished, 2 stopped (STOP file in the output folder), 3 stopped because of a configuration problem,
4 pre-run check failed, 5 error, 6 finished but there is no N or D event sequence at all,
7 command-line usage error or settings file that cannot be read."""
import argparse
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


USAGE = 7                                           # exit code: command-line usage error or unreadable settings file


def main(argv=None):
    from fcauto.config import load
    from fcauto.pipeline import Pipeline, PreflightError
    from fcauto.util import LOG, StopFlag
    ap = argparse.ArgumentParser(description="Automated frequency-consequence analysis (command line)")
    ap.add_argument("--config", help="run settings file (run_config.json)")
    ap.add_argument("--mode", choices=["batch", "sequential"],
                    help="run order. batch = all first: run every event sequence, then compute doses and plot each point as its dose "
                         "finishes; sequential = one by one: when an event sequence finishes, compute its dose and plot it before the next "
                         "event sequence (one at a time)")
    ap.add_argument("--new", action="store_true", help="start from scratch instead of resuming (stops if the output folder already has results)")
    ap.add_argument("--set", nargs="*", default=[], help="override settings, key=value (the value is a Python literal, e.g. cutoff=1e-9)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:                         # argparse exits with 2, which would look like "stopped"
        return 0 if e.code in (0, None) else USAGE
    if not a.config or not a.mode:
        print("--config and --mode are required")
        ap.print_usage()
        return USAGE
    try:
        cfg = load(a.config)
    except Exception as e:
        print("Could not read the settings file %s: %s" % (a.config, e))
        return USAGE
    import ast
    for kv in a.set:
        if "=" not in kv:
            print("--set needs key=value (got %r), e.g. --set cutoff=1e-9" % kv)
            return USAGE
        k, v = kv.split("=", 1)
        k = k.strip()
        if not k:
            print("--set needs a key before '=' (got %r)" % kv)
            return USAGE
        try:
            v = ast.literal_eval(v)
        except Exception:
            pass                                    # plain text such as a path
        cfg[k] = v
    if not cfg.get("out_dir"):
        print("The settings have no output folder (out_dir)")
        return 4
    stop = StopFlag(os.path.join(cfg["out_dir"], "STOP"))
    try:
        s = Pipeline(cfg, LOG, stop).run(a.mode, resume=not a.new)
    except PreflightError as e:
        print(str(e))
        return 4
    except Exception as e:
        LOG.error("Run error: %s\n%s" % (e, traceback.format_exc()))
        print("Run error: %s (details: %s)" % (e, os.path.join(cfg["out_dir"], "log.txt")))
        return 5
    if s.get("fatal"):
        return 3
    if s.get("stopped"):
        return 2
    return 6 if s.get("no_sequences") else 0


if __name__ == "__main__":
    sys.exit(main())
