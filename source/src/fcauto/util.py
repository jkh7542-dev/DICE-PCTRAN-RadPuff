# -*- coding: utf-8 -*-
"""Common tools: log, reading CSV/XLSX tables, number conversion.

CSV files: the delimiter (',' ';' or tab) is detected from the header row (csv.Sniffer when the header is ambiguous).
In a ';'-delimited file, numbers written with a decimal comma ('1,5e-3') are read as decimal numbers.
Encodings tried in order: UTF-8 with BOM, UTF-8, the system ANSI code page, CP949, CP1252.
Numbers that matter for the calculation are read with num_cell(), which reports an empty or unreadable cell with the file,
row and column instead of using a default value.
"""
import csv
import io
import json
import locale
import os
import re
import sys
import threading
import time
from datetime import datetime

try:
    import openpyxl
    HAS_OPENPYXL = True
except ImportError:  # pragma: no cover
    HAS_OPENPYXL = False


# ---------------------------------------------------------------- log
class Logger:
    """Logger that writes to the console and to a file."""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.Lock()

    def set_file(self, path):
        self.path = path
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)

    def __call__(self, msg, level="INFO"):
        line = "%s [%s] %s" % (datetime.now().strftime("%m-%d %H:%M:%S"), level, msg)
        with self._lock:
            try:
                print(line, flush=True)
            except Exception:
                pass
            if self.path:
                try:
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except Exception:
                    pass

    def warn(self, msg):
        self(msg, "WARN")

    def error(self, msg):
        self(msg, "ERROR")


LOG = Logger()

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ---------------------------------------------------------------- numbers
def to_float(v, default=0.0):
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s == "" or s.lower() in ("none", "nan"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


class InputError(ValueError):
    """An input value that is missing or cannot be read (the message names the file, row and column)."""
    pass


_COMMA_NUM = re.compile(r"^[+-]?\d*,\d+([eE][+-]?\d+)?$|^[+-]?\d+,\d*([eE][+-]?\d+)?$")


def parse_number(v):
    """Strict number conversion: float, or ValueError for empty or unreadable text. A decimal comma is accepted only through
    read_text_rows (';'-delimited files), so that '1,500' in a ','-delimited file is never read as 1.5."""
    if isinstance(v, bool):
        raise ValueError("not a number: %r" % v)
    if isinstance(v, (int, float)):
        return float(v)
    s = "" if v is None else str(v).strip()
    if s == "":
        raise ValueError("empty")
    return float(s)


def num_cell(row, i, where, required=True, default=None, errors=None):
    """Number in cell i of a table row, read strictly.

    where: text naming the place, e.g. "IE_List.csv row 3, column 5 (Frequency)".
    Empty cell: an error if required, otherwise default. Unreadable text: always an error.
    errors: list that collects the error messages (default is then returned); without it, InputError is raised."""
    v = cell(row, i) if isinstance(row, (list, tuple)) else row
    empty = v is None or (isinstance(v, str) and v.strip() == "") or (isinstance(v, str) and v.strip().lower() in ("none", "nan"))
    msg = None
    if empty:
        if not required:
            return default
        msg = "%s is empty (a number is needed)" % where
    else:
        try:
            x = parse_number(v)
            if x != x:            # NaN
                raise ValueError("nan")
            return x
        except ValueError:
            msg = "%s: '%s' is not a number" % (where, str(v).strip())
    if errors is not None:
        errors.append(msg)
        return default
    raise InputError(msg)


def to_int(v, default=0):
    if v is None:
        return default
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    if s == "":
        return default
    try:
        return int(float(s))
    except ValueError:
        return default


def to_bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().upper()
    if s in ("1", "T", "TRUE", "Y", "YES", "ON"):
        return True
    if s in ("0", "F", "FALSE", "N", "NO", "OFF", ""):
        return False
    try:
        return bool(int(float(s)))
    except ValueError:
        return default


# ---------------------------------------------------------------- finding files
def find_file(folder, stem, exts=(".csv",), required=True):
    """Find a file with the same rule as DICE: the exact name (extensions in order) first, then a file that contains the name."""
    for ext in exts:
        for name in (stem + ext, stem + ext.upper(), stem.lower() + ext, stem.upper() + ext):
            p = os.path.join(folder, name)
            if os.path.exists(p):
                return p
    if os.path.isdir(folder):
        low = stem.lower()
        for ext in exts:
            for f in sorted(os.listdir(folder)):
                fl = f.lower()
                # check the name boundary so that a search for 'Rules' does not pick 'Rules_Auto'
                if fl.startswith(low) and fl.endswith(ext) and not fl[len(low):len(low) + 1].isalpha() \
                        and not fl[len(low):len(low) + 1] == "_":
                    return os.path.join(folder, f)
    if required:
        raise FileNotFoundError("File %s%s not found in %s" % (stem, "/".join(exts), folder))
    return None


class Rows(list):
    """Rows of a CSV file; .delimiter is the detected delimiter, .encoding the encoding used, .path the file."""
    delimiter = ","
    encoding = "utf-8"
    path = ""


def _encodings():
    out = []
    for e in ("utf-8-sig", "utf-8", locale.getpreferredencoding(False), "mbcs" if os.name == "nt" else None, "cp949", "cp1252"):
        if not e:
            continue
        try:
            import codecs
            n = codecs.lookup(e).name
        except LookupError:
            continue
        if n not in [x[1] for x in out]:
            out.append((e, n))
    return [e for e, _ in out]


def _count_outside_quotes(line, ch):
    n, q = 0, False
    for c in line:
        if c == '"':
            q = not q
        elif c == ch and not q:
            n += 1
    return n


def sniff_delimiter(text):
    """',' ';' or tab: the only one of them in the header row; if the header has several, csv.Sniffer decides; default ','."""
    lines = [ln for ln in text.splitlines() if ln.strip()][:50]
    if not lines:
        return ","
    counts = {d: _count_outside_quotes(lines[0], d) for d in (",", ";", "\t")}
    present = [d for d, n in counts.items() if n > 0]
    if len(present) == 1:
        return present[0]
    if not present:
        return ","
    try:
        d = csv.Sniffer().sniff("\n".join(lines), delimiters=",;\t").delimiter
        if d in present:
            return d
    except csv.Error:
        pass
    return max(present, key=lambda d: counts[d])


def read_text_rows(path):
    """Read a CSV file as a list of rows (Rows). The delimiter is detected (',' ';' tab). In a ';' file, cells such as
    '1,5e-3' are converted to '1.5e-3'. Encodings tried in order: UTF-8 with BOM, UTF-8, the system ANSI code page,
    CP949, CP1252."""
    last = None
    for enc in _encodings():
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                text = f.read()
        except UnicodeDecodeError as e:
            last = e
            continue
        if text.startswith("﻿"):
            text = text[1:]
        d = sniff_delimiter(text)
        rows = Rows(csv.reader(io.StringIO(text, newline=""), delimiter=d))
        if d == ";":
            for r in rows:
                for i, v in enumerate(r):
                    s = v.strip()
                    if "," in s and _COMMA_NUM.match(s):
                        r[i] = s.replace(",", ".")
        rows.delimiter, rows.encoding, rows.path = d, enc, path
        return rows
    raise last


def read_xlsx_rows(path):
    if not HAS_OPENPYXL:
        raise RuntimeError("Cannot read %s because openpyxl is not installed" % path)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        return [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def read_table_rows(path):
    if path.lower().endswith((".xlsx", ".xlsm")):
        return read_xlsx_rows(path)
    return read_text_rows(path)


def cell(row, i):
    if i < 0 or i >= len(row):
        return None
    v = row[i]
    if isinstance(v, str):
        v = v.strip()
    return v


def cell_str(row, i):
    v = cell(row, i)
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s.lower() == "none" else s


def is_number(v):
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return True
    try:
        float(str(v).strip())
        return str(v).strip() != ""
    except ValueError:
        return False


def header_index(rows, must=("id",)):
    """Find the header row after the title rows (the first of the top rows in which every entry of must matches the start of a cell)."""
    for i, r in enumerate(rows[:6]):
        hs = [str(c or "").replace("\n", " ").strip().lower() for c in r]
        if all(any(m == h or h.startswith(m) for h in hs) for m in must):
            return i, [str(c or "").replace("\n", " ").strip() for c in r]
    return 0, [str(c or "").replace("\n", " ").strip() for c in (rows[0] if rows else [])]


def col_of(headers, patterns):
    for pat in patterns:
        for i, h in enumerate(headers):
            if pat.lower() in h.lower():
                return i
    return -1


def write_json(path, obj):
    """Write to a temporary file, then replace. Retries a few times if antivirus or the search indexer briefly holds the file (WinError 32)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
    for i in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.1 * (i + 1))
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1, default=str)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


class StopFlag:
    """Stop signal: set() or a STOP file in the output folder"""

    def __init__(self, stop_file=None):
        self._ev = threading.Event()
        self.stop_file = stop_file

    def set(self):
        self._ev.set()

    def clear(self):
        self._ev.clear()

    def is_set(self):
        if self._ev.is_set():
            return True
        if self.stop_file and os.path.exists(self.stop_file):
            return True
        return False

    def sleep(self, s):
        end = time.time() + s
        while time.time() < end:
            if self.is_set():
                return False
            time.sleep(min(0.2, max(0.0, end - time.time())))
        return True
