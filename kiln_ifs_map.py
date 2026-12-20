# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Kiln IFS Tool Map"
# description = "Kiln OS (Flashforge AD5X): sends each tool to the IFS slot (or AFC lane) that holds its filament, by material and colour."
# author = "Kiln OS"
# version = "0.2.0"
# type = "slicing-pipeline"
# ///
"""Kiln IFS Tool Map: an OrcaSlicer slicing-pipeline plugin for printers on
Kiln OS (Flashforge AD5X with the IFS: 4 slots, or up to 16 with two to
four IFS units through a splitter, Kiln OS v1.3.0-rc7 and later).

On Kiln OS a slicer tool T<n> loads IFS slot n+1 (T0-T3 -> slots 1-4 on
one IFS) unless the file says otherwise with IFS_MAP_TOOL TOOL=n SLOT=m (valid for that print). At the
G-code post-process step (export or upload) this plugin:

1. reads which tools the file uses and their filament type and colour
   (OrcaSlicer's "filament used", filament_type and filament_colour);
2. asks the printer's Moonraker how many slots there are and what is in
   each (GET /printer/objects/query?ifs_materials&ifs; channel_count, 4
   when an older Kiln OS doesn't report it);
3. picks for each tool the slot with the same material (exact, then the
   same family: PLA+ and silk ~ PLA; -CF and -GF only match their own
   kind)
   and the nearest colour; a same-family slot of a close colour beats an
   exact-material slot of a different colour;
4. writes one IFS_MAP_TOOL line per used tool at the top of the file.

Nothing to install on the printer: Kiln OS has IFS_MAP_TOOL and the
ifs_materials status already. The printer refuses a mapped slot without
filament when the print starts.

With AFC on the printer (the AFC object exists, e.g. the KILN_AFC
plugin), the tools are matched against AFC's lanes instead (any unit, any
number of lanes, AFC's material and colour), and each tool gets
SET_MAP LANE=<lane> MAP=T<n> (AFC_ADD_MAPPING for a tool AFC doesn't have
yet). For a lane of an IFS unit an IFS_MAP_TOOL line comes first, so
Kiln's tool map, which KILN_AFC copies into AFC, agrees.

Config (Plugins > Kiln IFS Tool Map > Config):
  printer_url   "http://<printer-ip>" (empty: the physical printer's host,
                when OrcaSlicer passes it)
  on_mismatch   "error": stop the export/upload when a tool's material is in
                no slot; "keep": leave that tool on its default slot
  if_offline    "skip": printer unreachable -> file unchanged; "error": stop
  timeout       seconds for the printer query (3)
  use_afc       "auto": map to AFC lanes when the printer runs AFC;
                "never": always map to the IFS slots
  review        "on": show a window with the picks before the file is
                written, to change a lane by hand; "off": map silently
A process preset's own Plugin Configuration replaces this Config. A
setting the plugin can't use (unknown key or value, not a JSON object)
stops the export with a message instead of mapping with the defaults.

This file may be distributed under the terms of the GNU GPLv3 license.
"""
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import orca
except ImportError:		# tests: a stand-in is installed before import
    orca = None

# One IFS; a splitter reports more (ifs.channel_count, up to 16)
SLOTS = (1, 2, 3, 4)
TOOLS = (0, 1, 2, 3)
MAX_SLOTS = 16
MARK = "; kiln-orca"
DEFAULTS = {
    "printer_url": "",
    "on_mismatch": "error",
    "if_offline": "skip",
    "timeout": 3,
    "use_afc": "auto",
    "review": "off",
}
# The settings with a fixed set of values: value -> what it means (the
# first word is the one the docs use; the others are taken as the same).
CHOICES = {
    "on_mismatch": {"error": "error", "keep": "keep"},
    "if_offline": {"skip": "skip", "error": "error"},
    "use_afc": {"auto": "auto", "never": "never", "off": "never",
                "no": "never", "false": "never", "on": "auto",
                "yes": "auto", "true": "auto"},
    "review": {"on": "on", "off": "off", "true": "on", "false": "off",
               "yes": "on", "no": "off", "1": "on", "0": "off"},
}
# Where the settings are edited (OrcaSlicer 2.5): the global Config, which a
# process preset's own "Plugin Configuration" replaces when it has one.
CONFIG_HELP = ("fix it in Plugins > Kiln IFS Tool Map > Config, or in the "
               "process preset's Others > Plugin Configuration if it has its "
               "own")


def read_config(text):
    """(settings, problems) from the plugin's stored config: OrcaSlicer's
    get_config(), a JSON object as text ("{}" when never saved).
    settings: DEFAULTS with the stored values, written the way the code
    compares them ("Never " -> "never"). problems: what is wrong with the
    stored config, in words; a wrong value or key is left at its default
    and named there, so the caller can say so instead of mapping with
    settings the user didn't choose."""
    cfg, problems = dict(DEFAULTS), []
    if text is None or (isinstance(text, str) and not text.strip()):
        return cfg, problems
    try:
        stored = json.loads(text) if isinstance(text, (str, bytes)) else text
    except ValueError as e:
        return cfg, [f"the Config is not valid JSON ({e})"]
    if stored is None:
        return cfg, problems
    if not isinstance(stored, dict):
        return cfg, [f"the Config is a JSON {type(stored).__name__}, not an "
                     'object like {"use_afc": "never"}']
    for key, value in stored.items():
        if key not in DEFAULTS:
            near = [k for k in DEFAULTS
                    if re.sub(r"[^a-z]", "", str(key).lower())
                    == k.replace("_", "")]
            problems.append(f'unknown setting "{key}"'
                            + (f' (did you mean "{near[0]}"?)' if near
                               else ""))
            continue
        if key in CHOICES:
            word = (str(value).strip().lower() if not isinstance(value, bool)
                    else str(value).lower())
            if word not in CHOICES[key]:
                allowed = " or ".join(f'"{w}"' for w in
                                      dict.fromkeys(CHOICES[key].values()))
                problems.append(f'{key} is "{value}", not {allowed}')
                continue
            cfg[key] = CHOICES[key][word]
        elif key == "timeout":
            try:
                t = float(value)
            except (TypeError, ValueError):
                t = 0
            if isinstance(value, bool) or not t > 0:
                problems.append(f'timeout is "{value}", not a number of '
                                "seconds")
                continue
            cfg[key] = t
        elif key == "printer_url":
            if value is not None and not isinstance(value, str):
                problems.append(f'printer_url is {value!r}, not text like '
                                '"http://<printer-ip>"')
                continue
            cfg[key] = value or ""
    return cfg, problems


def stored_config(text):
    """The stored config as a dict, without the defaults filled in ({}
    when it isn't a JSON object): what a save should start from, so the
    defaults are not written into the user's config."""
    try:
        stored = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


# OrcaSlicer filament_type -> IFS family (Kiln OS slot types: PLA, PLA-CF,
# SILK, TPU, ABS, PETG, PETG-CF, or what the user typed)
# Redmean distance above which two colours count as different (red vs
# black ~ 575, red vs a darker red ~ 60).
COLOR_FAR = 150

FAMILY = {"PLA+": "PLA", "PLA-S": "PLA", "PETG-HF": "PETG", "SILK": "PLA"}
# Fiber-filled filaments match only themselves: a PLA-CF tool doesn't go to
# plain PLA (or the other way) on a close colour. Silk is PLA (Kiln's "AD5X
# Silk PLA" profile has filament_type PLA).
FILLED = ("CF", "GF")
# Lane names that may go into a G-code command (SET_MAP LANE=...)
LANE_NAME = re.compile(r"[A-Za-z0-9_.-]+")


# --- G-code ---------------------------------------------------------------

def config_list(lines, key):
    """Values of an OrcaSlicer config comment '; key = a;b;c' (last wins)."""
    pat = re.compile(r"^;\s*" + re.escape(key) + r"\s*=\s*(.*)$")
    found = None
    for line in lines:
        m = pat.match(line)
        if m:
            found = m.group(1).strip()
    if found is None:
        return []
    sep = ";" if ";" in found or "," not in found else ","
    return [v.strip().strip('"') for v in found.split(sep)]


def used_tools(lines, tools=TOOLS):
    """Tools the file uses: 'filament used' > 0, T<n> commands, TOOL=.
    tools: the tool numbers kept (None: any)."""
    used = set()
    for key in ("filament used [mm]", "filament used [g]"):
        for i, v in enumerate(config_list(lines, key)):
            try:
                if float(v) > 0:
                    used.add(i)
            except ValueError:
                pass
    tcmd = re.compile(r"^\s*T([0-9]+)\b")
    tool = re.compile(r"^\s*(?:PRINT_START|START_PRINT)\b.*\bTOOL=([0-9]+)\b",
                      re.I)
    for line in lines:
        if line.startswith(";"):
            continue
        m = tcmd.match(line) or tool.match(line)
        if m:
            used.add(int(m.group(1)))
    return sorted(t for t in used if tools is None or t in tools)


def first_tool(lines):
    """The tool the file starts with: PRINT_START/START_PRINT TOOL=, else
    the first T<n> command; None."""
    start = re.compile(r"^\s*(?:PRINT_START|START_PRINT)\b.*\bTOOL=([0-9]+)\b",
                       re.I)
    tcmd = re.compile(r"^\s*T([0-9]+)\b")
    first = None
    for line in lines:
        m = start.match(line)
        if m:
            return int(m.group(1))
        if first is None:
            m = tcmd.match(line)
            if m:
                first = int(m.group(1))
    return first


def renumber_tools(lines, tools, keep=TOOLS, afc=False):
    """Move tools outside keep (the IFS's tools: T0-T3 on one IFS,
    T0..T(n-1) with n slots through a splitter) onto free numbers in it.
    Kiln's own IFS (no AFC) knows those tools only: on one IFS a T4 fails
    the print with 'IFS_SWAP CHANNEL=5'. Kiln's PRINT_START loads the first
    tool through its IFS tool map even when AFC runs, so a file starting on
    T5 stops with 'IFS_SWAP CHANNEL=6' there too.
    afc: AFC takes the tool changes, so when the file uses more tools than
    keep has room for, the first tool moves first and the rest stay outside
    keep for AFC.
    Returns (lines, {old: new}); ({} when nothing moves). LookupError when
    the tools don't fit.

    Rewrites the T<n> commands and PRINT_START/START_PRINT TOOL=, and
    swaps the two entries of every per-filament config list (filament_type,
    filament_colour, filament used, ...: lists as long as filament_colour),
    so the printer reads each moved tool's own material and colour."""
    high = [t for t in tools if t not in keep]
    if not high:
        return lines, {}
    free = [t for t in keep if t not in tools]
    if len(high) > len(free):
        if not afc:
            raise LookupError(
                "the file uses %d tools (%s); without AFC the IFS takes %d "
                "(T%d-T%d)" % (len(tools), ", ".join(f"T{t}" for t in tools),
                               len(keep), keep[0], keep[-1]))
        first = first_tool(lines)
        if first in high:
            if not free:
                raise LookupError(
                    "the file starts with T%d and uses all of T%d-T%d: "
                    "Kiln's PRINT_START loads the first tool from T%d-T%d "
                    "only" % (first, keep[0], keep[-1], keep[0], keep[-1]))
            high = [first] + [t for t in high if t != first]
    ren = dict(zip(high, free))
    if not ren:		# AFC: keep all taken, the higher tools stay for AFC
        return lines, {}
    nfil = len(config_list(lines, "filament_colour"))
    tcmd = re.compile(r"^(\s*T)([0-9]+)\b")
    tool = re.compile(r"^(\s*(?:PRINT_START|START_PRINT)\b.*\bTOOL=)([0-9]+)\b",
                      re.I)
    # Per-filament keys only: other lists can have as many entries by
    # chance (printable_area = 0x0,220x0,220x220,0x220)
    conf = re.compile(r"^(;\s*(?:filament[^=;]*|default_filament_colour"
                      r"|nozzle_temperature(?:_initial_layer)?"
                      r"|[a-z_]*_plate_temp(?:_initial_layer)?)"
                      r"\s*=\s*)(.*?)(\s*)$")
    out = []
    for line in lines:
        if line.startswith(";"):
            m = conf.match(line)
            if m and nfil > 1:
                raw = m.group(2)
                sep = ";" if ";" in raw or "," not in raw else ","
                items = [v.strip() for v in raw.split(sep)]
                if len(items) == nfil and max(ren) < nfil:
                    for a, b in ren.items():
                        items[a], items[b] = items[b], items[a]
                    join = sep + " " if (sep + " ") in raw else sep
                    line = m.group(1) + join.join(items) + m.group(3)
            out.append(line)
            continue
        m = tcmd.match(line) or tool.match(line)
        if m and int(m.group(2)) in ren:
            line = (m.group(1) + str(ren[int(m.group(2))])
                    + line[m.end(2):])
        out.append(line)
    return out, ren


def clean_text(text):
    """Printer text for a G-code comment: control characters (a line break
    would start a live G-code line) become spaces."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ",
                           str(text or "")).split())


def slot_ids(count):
    """IFS slot numbers 1..count and the tools T0..T(count-1)."""
    return tuple(range(1, count + 1)), tuple(range(count))


def channel_count(st):
    """Slots the printer's IFS has: ifs.channel_count (or
    ifs_materials.channel_count), 4 when missing (older Kiln OS)."""
    for obj in ("ifs", "ifs_materials"):
        v = (st.get(obj) or {}).get("channel_count")
        if isinstance(v, int) and not isinstance(v, bool) \
                and 1 <= v <= MAX_SLOTS:
            return v
    return len(SLOTS)


def strip_previous(lines):
    """Drop the lines an earlier run of this plugin added."""
    out, skip = [], False
    for line in lines:
        if line.startswith(MARK + " start"):
            skip = True
            continue
        if skip and line.startswith(MARK + " end"):
            skip = False
            continue
        if not skip:
            out.append(line)
    return out


# --- matching -------------------------------------------------------------

def parse_color(text):
    m = re.match(r"^#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?$",
                 (text or "").strip())
    if not m:
        return None
    v = int(m.group(1), 16)
    return (v >> 16 & 0xff, v >> 8 & 0xff, v & 0xff)


def color_distance(a, b):
    """'Redmean' RGB distance, 0 (same) .. ~765; None if either unknown."""
    if a is None or b is None:
        return None
    rm = (a[0] + b[0]) / 2.
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return ((2 + rm / 256.) * dr * dr + 4 * dg * dg
            + (2 + (255 - rm) / 256.) * db * db) ** .5


def family(mtype):
    """PLA+ and PLA-HF are PLA; PLA-CF stays PLA-CF (PLA CF too); silk is
    its base material (PLA when none is named)."""
    t = (mtype or "").strip().upper()
    t = FAMILY.get(t, t)
    if not t:
        return ""
    parts = [x for x in re.split(r"[-+ _]", t) if x and x != "SILK"]
    if not parts:
        return "PLA"
    parts[0] = FAMILY.get(parts[0], parts[0])
    filled = [x for x in parts[1:] if x in FILLED]
    return parts[0] + ("-" + filled[0] if filled else "")


def material_rank(want, have):
    """0 same material, 1 same family, 2 slot type unknown, 3 different."""
    w, h = (want or "").strip().upper(), (have or "").strip().upper()
    if not h:
        return 2
    if not w or w == h:
        return 0
    if family(w) == family(h):
        return 1
    return 3


def choose(tools, filaments, slots, present, ids=SLOTS, home=None):
    """tool -> (slot, rank, distance) for each used tool.

    filaments: tool -> (type, (r,g,b) or None) from the file
    slots: slot -> (type, (r,g,b) or None) from the printer
    present: slots with filament (None: unknown, all count)
    ids: the slots to try, in order (IFS slots 1-n, or AFC lane names)
    home: home(t, s) is True for the slot tool t uses unmapped; it wins a
          tie (default: T(n) -> slot n+1)

    The same material and the same family (PLA+ for PLA) count as one
    group: within it a slot of a close colour (distance <= COLOR_FAR)
    beats a slot of a different colour, so red PLA goes to red PLA+
    rather than to black PLA. Among close colours the exact material wins,
    then the nearest colour.
    """
    if home is None:
        def home(t, s):
            return s == t + 1
    result = {}
    for t in tools:
        ftype, fcol = filaments.get(t, ("", None))
        best = None
        for i, s in enumerate(ids):
            if present is not None and s not in present:
                continue
            stype, scol = slots.get(s, ("", None))
            rank = material_rank(ftype, stype)
            d = color_distance(fcol, scol)
            far = d is not None and d > COLOR_FAR
            key = (0 if rank <= 1 else rank, far, rank,
                   d if d is not None else 1000., not home(t, s), i)
            if best is None or key < best[0]:
                best = (key, s, rank, d)
        if best is not None:
            result[t] = (best[1], best[2], best[3])
    return result


# --- printer --------------------------------------------------------------

def query_printer(url, timeout):
    q = url.rstrip("/") + "/printer/objects/query?ifs_materials&ifs"
    with urllib.request.urlopen(q, timeout=timeout) as r:
        st = json.load(r)["result"]["status"]
    mats = st.get("ifs_materials")
    if not mats:
        raise LookupError("the printer reports no IFS (ifs_materials); "
                          "is it on Kiln OS?")
    count = channel_count(st)
    slots = {}
    for k, v in (mats.get("slots") or {}).items():
        try:
            n = int(k)
        except ValueError:
            continue
        if 1 <= n <= count:
            slots[n] = (clean_text((v or {}).get("type")),
                        parse_color((v or {}).get("color")))
    ifs = st.get("ifs") or {}
    present = None
    if ifs.get("connected") and ifs.get("loaded_channels") is not None:
        present = set(ifs["loaded_channels"])
    return slots, present, count


def query_count(url, timeout, get=None):
    """IFS slot count when AFC runs (Kiln's PRINT_START still loads the
    first tool through the IFS tool map): 4 when it can't be read."""
    get = get or get_json
    try:
        st = get(url.rstrip("/") + "/printer/objects/query?ifs", timeout)
        return channel_count(st.get("status") or {})
    except Exception as e:
        if permission_denied(e):
            raise
        return len(SLOTS)


def get_json(url, timeout):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)["result"]


def query_afc(url, timeout, get=get_json):
    """The printer's AFC lanes, or None when AFC isn't running.

    Returns {"lanes": [name, ...] in AFC's order,
             "slots": name -> (type, (r,g,b) or None),
             "present": set of lanes with filament,
             "maps": name -> [T<n>, ...] (AFC's current tool map),
             "ifs": name -> IFS slot, for lanes of an IFS unit (Kiln's
                    tool map can follow those),
             "multi": AFC allows several tools on one lane}
    """
    base = url.rstrip("/") + "/printer/objects/"
    objects = get(base + "list", timeout).get("objects") or []
    if "AFC" not in objects:
        return None
    afc = get(base + "query?AFC", timeout)["status"].get("AFC") or {}
    # Lane names go into SET_MAP LANE=...: skip one that isn't a plain name
    names = [n for n in (afc.get("lanes") or [])
             if isinstance(n, str) and LANE_NAME.fullmatch(n)]
    if not names:
        return None
    # A lane's object is "AFC_lane laneN" or "AFC_stepper laneN"
    # (older AFC, or units with their own steppers).
    want = {}
    for obj in objects:
        kind, _, name = obj.partition(" ")
        if name in names and kind.startswith("AFC_"):
            want.setdefault(name, obj)
    q = "&".join(urllib.parse.quote(o) for o in want.values())
    st = get(base + "query?" + q, timeout)["status"] if q else {}
    lanes = {"lanes": names, "slots": {}, "present": set(), "maps": {},
             "ifs": {}, "multi": bool(afc.get("multiple_tool_mapping"))}
    for name in names:
        ln = st.get(want.get(name, ""), {}) or {}
        lanes["slots"][name] = (clean_text(ln.get("material")),
                                parse_color(ln.get("color")))
        if ln.get("load") or ln.get("tool_loaded"):
            lanes["present"].add(name)
        maps = ln.get("map") or []
        if isinstance(maps, str):
            maps = [maps]
        lanes["maps"][name] = [str(m).upper() for m in maps if m]
        if str(ln.get("unit") or "").upper().startswith("IFS") \
                and isinstance(ln.get("lane"), int):
            lanes["ifs"][name] = ln["lane"]
    return lanes


def request_host_access(url):
    """Ask OrcaSlicer once for the printer as a whole. A grant for a bare
    scheme://host covers every path on that host; a grant for a URL with
    a path covers only that URL, so each new query would prompt again.
    Outside OrcaSlicer (no audit hook) this does nothing."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    sys.audit("urllib.Request", f"{parts.scheme}://{host}", None, {}, "GET")


def permission_denied(e):
    """True when e is OrcaSlicer refusing a network request the plugin has
    no permission for yet: its audit hook raises PermissionError, which
    urllib may wrap in a URLError (as its reason) or chain."""
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, PermissionError):
            return True
        reason = getattr(e, "reason", None)
        if isinstance(reason, PermissionError):
            return True
        e = e.__cause__ or e.__context__
    return False


def printer_url(cfg, ctx):
    url = (cfg.get("printer_url") or "").strip()
    if not url and ctx is not None:
        try:
            url = (ctx.config_value("print_host") or "").strip()
        except Exception:
            url = ""
    if url and not re.match(r"^https?://", url):
        url = "http://" + url
    return url


def describe(ftype, col):
    c = "#%02X%02X%02X" % col if col else "?"
    return f"{ftype or '?'} {c}"


def manual_picks(tools, filaments, slots, chosen, ids):
    """tool -> (slot, rank, distance) for slots picked by hand; a pick that
    isn't one of ids (the printer's slots or lanes) is dropped."""
    picks = {}
    for t in tools:
        if t in chosen and chosen[t] in ids:
            s = chosen[t]
            stype, scol = slots.get(s, ("", None))
            ftype, fcol = filaments.get(t, ("", None))
            picks[t] = (s, material_rank(ftype, stype),
                        color_distance(fcol, scol))
    return picks


def pick_note(rank, d, by_hand, unset="lane material not set"):
    note = "" if rank == 0 else {1: " (same family)", 2: f" ({unset})",
                                 3: " (material differs)"}[rank]
    if d is not None and d > COLOR_FAR:
        note += " (colour differs)"
    return note + (" (picked by hand)" if by_hand else "")


def afc_lines(tools, filaments, afc, cfg, chosen=None, count=len(SLOTS)):
    """(G-code lines, problems, picks) mapping the tools to AFC lanes.
    chosen: tool -> lane picked by hand (the review window); a material
    mismatch there is the user's call, not a problem.
    count: the IFS's slots (Kiln's tool map has T0..T(count-1))."""
    names = afc["lanes"]
    current = {m: n for n in names for m in afc["maps"].get(n, [])}

    def home(t, lane):
        return current.get(f"T{t}") == lane
    if chosen is None:
        picks = choose(tools, filaments, afc["slots"], afc["present"],
                       ids=names, home=home)
    else:
        picks = manual_picks(tools, filaments, afc["slots"], chosen, names)
    out, problems, taken = [], [], {}
    for t in tools:
        want = describe(*filaments[t])
        tcmd = f"T{t}"
        if t not in picks:
            problems.append(f"{tcmd} ({want}): no lane has filament"
                            if chosen is None else f"{tcmd}: no lane picked")
            continue
        lane, rank, d = picks[t]
        have = describe(*afc["slots"].get(lane, ("", None)))
        if rank == 3 and chosen is None:
            problems.append(f"{tcmd} ({want}): no lane has this material "
                            f"(closest {lane}: {have})")
            if cfg.get("on_mismatch") != "error":
                out.append(f"{MARK}: {tcmd} {want}: no matching lane, left "
                           f"on {current.get(tcmd, 'its lane')}\n")
            continue
        if lane in taken and not afc["multi"]:
            problems.append(f"{tcmd} ({want}) and T{taken[lane]} both need "
                            f"{lane}; AFC needs [AFC] "
                            "enable_multiple_mapping: True for that")
            continue
        if tcmd not in current and not afc["multi"]:
            problems.append(f"{tcmd} ({want}): AFC has no {tcmd}; adding it "
                            "needs [AFC] enable_multiple_mapping: True")
            continue
        taken.setdefault(lane, t)
        note = pick_note(rank, d, chosen is not None)
        out.append(f"{MARK}: {tcmd} {want} -> {lane} {have}{note}\n")
        # Kiln's tool map first: KILN_AFC replays a change of it into AFC,
        # so both have to agree (an IFS_MAP_TOOL line also keeps Kiln's
        # IFS_MAP_MODE MODE=loaded off the tool for this print).
        if lane in afc["ifs"] and t < count:
            out.append(f"IFS_MAP_TOOL TOOL={t} SLOT={afc['ifs'][lane]}\n")
        if tcmd in current:
            out.append(f"SET_MAP LANE={lane} MAP={tcmd}\n")
        else:
            out.append(f"AFC_ADD_MAPPING LANE={lane} MAPPING={tcmd}\n")
    picks = {t: p for t, p in picks.items()
             if p[1] != 3 or chosen is not None}
    return out, problems, picks


def ifs_lines(tools, filaments, slots, present, cfg, chosen=None,
              count=len(SLOTS)):
    """(G-code lines, problems, picks) mapping T0..T(count-1) to the IFS
    slots 1..count."""
    ids = slot_ids(count)[0]
    if chosen is None:
        picks = choose(tools, filaments, slots, present, ids=ids)
    else:
        picks = manual_picks(tools, filaments, slots, chosen, ids)
    out, problems = [], []
    for t in tools:
        want = describe(*filaments[t])
        if t not in picks:
            problems.append(f"T{t} ({want}): no slot has filament"
                            if chosen is None else f"T{t}: no slot picked")
            continue
        s, rank, d = picks[t]
        have = describe(*slots.get(s, ("", None)))
        if rank == 3 and chosen is None:
            problems.append(f"T{t} ({want}): no slot has this material "
                            f"(closest slot {s}: {have})")
            if cfg.get("on_mismatch") != "error":
                out.append(f"{MARK}: T{t} {want}: no matching slot, "
                           f"left on slot {t + 1}\n")
            continue
        note = pick_note(rank, d, chosen is not None, "slot type not set")
        out.append(f"{MARK}: T{t} {want} -> slot {s} {have}{note}\n")
        out.append(f"IFS_MAP_TOOL TOOL={t} SLOT={s}\n")
    picks = {t: p for t, p in picks.items()
             if p[1] != 3 or chosen is not None}
    return out, problems, picks


# --- review window --------------------------------------------------------

def gcode_details(lines):
    """Facts for the review window: thumbnail (largest PNG, as a data URL),
    print time, total grams, grams per tool."""
    stats, thumb, area, buf, size, w, h = {}, None, 0, None, 0, 0, 0
    keys = ("estimated printing time (normal mode)",
            "total filament used [g]")
    for line in lines:
        m = re.match(r"^;\s*([^=]+?)\s*=\s*(.*?)\s*$", line)
        if m and m.group(1) in keys:
            stats[m.group(1)] = m.group(2)
        b = re.match(r"^;\s*thumbnail begin (\d+)x(\d+)", line)
        if b:
            w, h = int(b.group(1)), int(b.group(2))
            buf = [] if 0 < w <= 1024 and 0 < h <= 1024 else None
            size = 0
        elif buf is not None:
            if re.match(r"^;\s*thumbnail end", line):
                data = "".join(buf)
                if w * h > area and data.startswith("iVBORw0KGgo"):
                    thumb, area = "data:image/png;base64," + data, w * h
                buf = None
            else:
                size += len(line)
                if size < 600000:
                    buf.append(line[1:].strip())
                else:
                    buf = None
    grams = []
    for v in config_list(lines, "filament used [g]"):
        try:
            grams.append(float(v))
        except ValueError:
            grams.append(None)
    try:
        total = float(stats.get("total filament used [g]", ""))
    except ValueError:
        total = sum(g for g in grams if g) or None
    return {"thumbnail": thumb, "grams": grams, "total": total,
            "time": stats.get("estimated printing time (normal mode)")}


def query_extras(url, timeout, get=get_json):
    """Print options the printer offers for the review window:
    {"mesh": PRINT_START's mesh_every_print (None: no PRINT_START macro),
     "adaptive": PRINT_START's adaptive_mesh (None: no PRINT_START macro),
     "z_mode": KILN_Z_MODE's mode (mesh, auto, stock or none; None on a
               Kiln without it),
     "timelapse": None (no timelapse plugin: Moonraker has no
                  /machine/timelapse) or {"enabled": the timelapse
                  "enabled" setting, "mode": "layermacro" or "hyperlapse"}}.
    The timelapse plugin is found by its Moonraker settings, not by the
    TIMELAPSE_TAKE_FRAME macro: Kiln's zmod-compat defines an empty one."""
    base = url.rstrip("/")
    st = get(base + "/printer/objects/query?gcode_macro%20PRINT_START"
             "&gcode_macro%20KILN_Z_MODE", timeout)["status"]
    ps = st.get("gcode_macro PRINT_START")
    extras = {"mesh": None, "adaptive": None, "z_mode": None,
              "timelapse": None}
    if ps:
        extras["mesh"] = int(ps.get("mesh_every_print", 1) or 0)
        extras["adaptive"] = int(ps.get("adaptive_mesh", 1) or 0)
    mode = str((st.get("gcode_macro KILN_Z_MODE") or {}).get("mode")
               or "").lower()
    if mode in Z_MODES:
        extras["z_mode"] = mode
    try:
        tl = get(base + "/machine/timelapse/settings", timeout)
    except Exception as e:
        if permission_denied(e):
            raise
        tl = None		# no timelapse plugin
    if isinstance(tl, dict):
        extras["timelapse"] = {
            "enabled": bool(tl.get("enabled")),
            "mode": str(tl.get("mode") or "layermacro").lower()}
    return extras


# KILN_Z_MODE (Kiln OS): what PRINT_START does about Z when the file has no
# LEVEL=. Only mesh meshes; LEVEL=1 meshes and LEVEL=0 probes the centre
# whatever the mode, so the box writes LEVEL= only to differ from it.
Z_MODES = ("mesh", "auto", "stock", "none")
START_LINE = re.compile(r"^\s*PRINT_START\b", re.I)
FRAME_LINE = re.compile(r"^\s*TIMELAPSE_TAKE_FRAME\b", re.I)


def file_options(lines):
    """(LEVEL= on the PRINT_START line: 0/1, None if not set, or "none"
    when the file has no PRINT_START line; the file takes timelapse
    frames; ADAPTIVE= on that line: 0/1, None if not set or no line)."""
    level, adaptive = "none", None
    for line in lines:
        if START_LINE.match(line):
            code = line.split(";", 1)[0]
            m = re.search(r"\bLEVEL=(\d)", code, re.I)
            level = int(m.group(1)) if m else None
            m = re.search(r"\bADAPTIVE=(\d)", code, re.I)
            adaptive = int(m.group(1)) if m else None
            break
    return level, any(FRAME_LINE.match(x) for x in lines), adaptive


def set_param(code, name, value):
    """code with NAME=value set (replaced, or added at the end); value ""
    takes NAME= out."""
    pat = r"\b" + name + r"=\S*"
    if value == "":
        return re.sub(r"\s*" + pat, "", code, flags=re.I)
    if re.search(pat, code, re.I):
        return re.sub(pat, f"{name}={value}", code, flags=re.I)
    return code.rstrip() + f" {name}={value}"


def chosen_options(opts, offered):
    """What the review window's answer writes: (level, adaptive,
    timelapse, notes) for apply_options. offered: the options the window
    showed, each with its starting "value" and the printer's default.

    A box left as it started leaves the file as it is. A changed box
    writes LEVEL= / ADAPTIVE=, unless the choice is what the printer does
    anyway: then the file's own LEVEL= / ADAPTIVE= comes out (so on Kiln,
    KILN_Z_MODE decides)."""
    def pick(key, value):
        o = offered[key]
        if value is None or value == int(bool(o["value"])):
            return None
        if o.get("printer") is not None and value == int(bool(o["printer"])):
            return ""
        return value
    level = adaptive = timelapse = None
    notes = []
    mesh = None
    if "level" in offered and "level" in opts:
        mesh = int(bool(opts["level"]))
        level = pick("level", mesh)
    elif "level" in offered:
        mesh = int(bool(offered["level"]["value"]))
    if mesh and "adaptive" in offered and "adaptive" in opts:
        adaptive = pick("adaptive", int(bool(opts["adaptive"])))
    if "timelapse" in offered and "timelapse" in opts:
        # Only a changed box: the file's own frame lines stay otherwise
        if bool(opts["timelapse"]) != bool(offered["timelapse"]["value"]):
            timelapse = bool(opts["timelapse"])
    if "level" in opts and "level" in offered:
        mode = offered["level"].get("mode")
        if not mesh:
            text = "off"
        elif "adaptive" in opts and "adaptive" in offered:
            text = "adaptive" if opts["adaptive"] else "full bed"
        else:
            text = "on"
        notes.append("bed mesh " + text
                     + (f" (Z mode {mode})" if mode and level in ("", None)
                        else ""))
    if timelapse is not None:
        notes.append(f"timelapse {'on' if timelapse else 'off'}")
    return level, adaptive, timelapse, notes


def apply_options(lines, level=None, timelapse=None, adaptive=None):
    """Set LEVEL= on the PRINT_START line (level 0/1; None leaves it) and
    ADAPTIVE= (adaptive 1/0: print area / whole bed; None leaves it), add
    TIMELAPSE_TAKE_FRAME at every layer change or remove it (timelapse
    True/False; None leaves it). Returns the new lines."""
    out, frames = [], any(FRAME_LINE.match(x) for x in lines)
    done = level is None and adaptive is None
    for line in lines:
        if timelapse is False and FRAME_LINE.match(line):
            continue
        if not done and START_LINE.match(line):
            done = True
            code, sep, comment = line.rstrip("\r\n").partition(";")
            if level is not None:
                code = set_param(code, "LEVEL", level)
            if adaptive is not None:
                code = set_param(code, "ADAPTIVE", adaptive)
            line = code.rstrip() + (" " + sep + comment if sep else "") + "\n"
        out.append(line)
        if timelapse and not frames and line.startswith(";LAYER_CHANGE"):
            out.append("TIMELAPSE_TAKE_FRAME\n")
    return out


def hexcol(col):
    return "#%02X%02X%02X" % col if col else ""


def review_job(title, tools, filaments, details, state):
    """What the review window shows: the file's tools, the printer's lanes
    (or IFS slots), the automatic pick per tool and how well each lane
    fits each tool."""
    afc = state.get("afc")
    if afc is not None:
        ids, slots, present = afc["lanes"], afc["slots"], afc["present"]
        current = {m: n for n in ids for m in afc["maps"].get(n, [])}
        auto = choose(tools, filaments, slots, present, ids=ids,
                      home=lambda t, s: current.get(f"T{t}") == s)
        label = str
    else:
        ids = slot_ids(state["count"])[0]
        slots, present = state["slots"], state["present"]
        current = {}
        auto = choose(tools, filaments, slots, present, ids=ids)
        label = "Slot {}".format
    grams = details["grams"]
    job = {
        "title": title, "thumbnail": details["thumbnail"],
        "time": details["time"], "total": details["total"],
        "source": "AFC lanes" if afc is not None else "IFS slots",
        "multi": bool(afc["multi"]) if afc is not None else False,
        "known": sorted(current) if afc is not None else None,
        "filaments": [], "lanes": [], "fit": {}, "picks": {},
        "options": state.get("options") or {},
    }
    for s in ids:
        stype, scol = slots.get(s, ("", None))
        job["lanes"].append({
            "id": str(s), "label": label(s), "material": stype,
            "color": hexcol(scol),
            "loaded": present is None or s in present})
    for t in tools:
        ftype, fcol = filaments[t]
        job["filaments"].append({
            "tool": t, "material": ftype, "color": hexcol(fcol),
            "grams": grams[t] if t < len(grams) else None})
        job["fit"][str(t)] = {}
        for s in ids:
            stype, scol = slots.get(s, ("", None))
            d = color_distance(fcol, scol)
            job["fit"][str(t)][str(s)] = [material_rank(ftype, stype),
                                          d is not None and d > COLOR_FAR]
        job["picks"][str(t)] = str(auto[t][0]) if t in auto else None
    return job


REVIEW_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#f6f7f8;--card:#fff;--fg:#1d2125;--dim:#5f6b76;--line:#d9dee3;
--accent:#009688;--warn:#b26a00;--bad:#c62828;--btn:#e9edf0}
@media (prefers-color-scheme:dark){:root{--bg:#232629;--card:#2d3135;
--fg:#e8eaed;--dim:#9aa4ad;--line:#41474d;--accent:#26a69a;--warn:#ffb74d;
--bad:#ef5350;--btn:#393e43}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.4 system-ui,"Segoe UI",sans-serif;display:flex;
flex-direction:column;height:100vh}
header{display:flex;gap:14px;align-items:center;padding:16px 18px 8px}
header img{width:96px;height:96px;object-fit:contain;border-radius:8px;
background:var(--card);border:1px solid var(--line)}
h1{font-size:17px;margin:0 0 4px;word-break:break-word}
.facts{color:var(--dim);font-size:13px}
main{flex:1;overflow:auto;padding:4px 18px}
.row{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);
gap:10px;align-items:center;background:var(--card);border:1px solid
var(--line);border-radius:8px;padding:10px 12px;margin:8px 0}
.tool{display:flex;gap:10px;align-items:center;min-width:0}
.sw{width:22px;height:22px;border-radius:50%;flex:none;border:1px solid
var(--line);background:repeating-linear-gradient(45deg,var(--line) 0 3px,
transparent 3px 6px)}
.t{font-weight:600}.sub{color:var(--dim);font-size:12px}
.pick{display:flex;gap:8px;align-items:center;min-width:0}
select{flex:1;min-width:0;padding:6px 8px;border-radius:6px;border:1px solid
var(--line);background:var(--bg);color:var(--fg);font:inherit}
.note{grid-column:1/-1;font-size:12px;color:var(--warn)}
.note.bad{color:var(--bad)}.note:empty{display:none}.sub.alert{color:var(--bad);font-weight:700}
footer{padding:10px 18px 16px;border-top:1px solid var(--line)}
#status{min-height:18px;font-size:13px;color:var(--dim);margin-bottom:10px;
white-space:pre-line}#status.bad{color:var(--bad)}
.opts{display:flex;gap:18px;flex-wrap:wrap;margin-bottom:10px}
.opts:empty{display:none}
.opt{display:flex;gap:6px;align-items:flex-start;cursor:pointer}
.opt .sub{display:block}.opt select{flex:none;padding:3px 6px}
.buttons{display:flex;gap:8px;flex-wrap:wrap}
.off{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--dim);
margin-bottom:10px;cursor:pointer}
button{padding:8px 14px;border-radius:6px;border:1px solid var(--line);
background:var(--btn);color:var(--fg);font:inherit;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);
color:#fff;margin-left:auto}button:disabled{opacity:.5;cursor:default}
</style></head><body>
<header><img id="thumb" alt="" hidden><div><h1 id="title"></h1>
<div class="facts" id="facts"></div></div></header>
<main id="rows"></main>
<footer><div class="opts" id="opts"></div>
<div id="status">Reading the printer...</div>
<label class="off"><input type="checkbox" id="off"> Don't show this window
again (map automatically; turn it back on in the plugin's Config)</label>
<div class="buttons">
<button id="cancel">Cancel</button><button id="refresh">Refresh</button>
<button id="skip" title="Continue without a tool map">Skip mapping
</button><button id="apply" class="primary" disabled>Continue</button></div>
</footer>
<script>
let job=null,sel={},opt={},busy=true;
const $=id=>document.getElementById(id);
function post(m){window.orca.postMessage(m);}
function el(tag,cls,text){const e=document.createElement(tag);
if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;}
function sw(c){const e=el('span','sw');if(c)e.style.background=c;return e;}
function lane(id){return job.lanes.find(l=>l.id===id);}
function laneText(l){return l.label+' · '+(l.material||'type not set')+
(l.color?' '+l.color:'')+(l.loaded?'':' · empty');}
function render(){
 if(!job)return;
 $('title').textContent=job.title;
 const f=[];if(job.time)f.push(job.time);
 if(job.total!=null)f.push(job.total.toFixed(1)+' g');
 f.push(job.filaments.length+' tool'+(job.filaments.length>1?'s':'')+
 ' → '+job.source);$('facts').textContent=f.join(' · ');
 if(job.thumbnail){$('thumb').src=job.thumbnail;$('thumb').hidden=false;}
 const rows=$('rows');rows.replaceChildren();
 const count={};for(const t in sel)if(sel[t])count[sel[t]]=(count[sel[t]]||0)+1;
 let ok=true;
 for(const f of job.filaments){
  const t=String(f.tool),row=el('div','row'),tool=el('div','tool');
  const info=el('div');info.append(el('div','t','T'+f.tool),
  el('div','sub',(f.material||'?')+(f.color?' '+f.color:'')+
  (f.grams!=null?' · '+f.grams.toFixed(1)+' g':'')));
  tool.append(sw(f.color),info);
  const pick=el('div','pick'),s=el('select');
  const none=el('option',null,'Choose...');none.value='';s.append(none);
  for(const l of job.lanes){const o=el('option',null,laneText(l));o.value=l.id;
   o.disabled=!l.loaded;s.append(o);}
  s.value=sel[t]||'';s.disabled=busy;
  s.onchange=()=>{sel[t]=s.value||null;render();};
  const cur=sel[t]?lane(sel[t]):null;pick.append(sw(cur&&cur.color),s);
  const note=el('div','note');
  if(!cur){note.textContent='Pick a lane with filament';note.className='note bad';ok=false;}
  else{const fit=job.fit[t][sel[t]]||[0,false],w=[];
   if(job.known&&!job.multi&&!job.known.includes('T'+t)){w.push('AFC has no T'+
    t+'; that needs enable_multiple_mapping');ok=false;note.className='note bad';}
   if(count[sel[t]]>1&&(!job.known||!job.multi)){w.push(job.known?
    'Two tools on one lane need enable_multiple_mapping':
    'Shared slot: the later tool wins');if(job.known){ok=false;note.className='note bad';}}
   if(fit[0]===3)w.push('Material differs: '+(f.material||'?')+' → '+cur.material);
   else if(fit[0]===1)w.push('Same family: '+cur.material);
   else if(fit[0]===2)w.push('Lane material not set');
   if(fit[1])w.push('Colour differs');note.textContent=w.join(' · ');}
  row.append(tool,pick,note);rows.append(row);}
 const box=$('opts');box.replaceChildren();
 const o=job.options||{};
 function check(key,text,sub,alert){const l=el('label','opt'),c=el('input');
  c.type='checkbox';c.checked=!!opt[key];c.disabled=busy;
  c.onchange=()=>{opt[key]=c.checked;render();};
  const t=el('span',null,text);t.append(el('span',alert?'sub alert':'sub',sub));
  l.append(c,t);box.append(l);}
 if(o.level)check('level','Bed mesh before printing',o.level.mode?
  'Printer\u2019s Z mode: '+o.level.mode+(o.level.printer?'':' (no mesh)'):
  o.level.printer==null?'':'Printer default: '+(o.level.printer?'on':'off'));
 if(o.level&&o.adaptive){const l=el('label','opt'),s=el('select');
  for(const [v,t] of [['0','Full bed'],['1','Adaptive (print area)']]){
   const e=el('option',null,t);e.value=v;s.append(e);}
  s.value=opt.adaptive?'1':'0';s.disabled=busy||!opt.level;
  s.onchange=()=>{opt.adaptive=s.value==='1';render();};
  const t=el('span',null,'Mesh area');t.append(el('span','sub',
   o.adaptive.printer==null?'':'Printer default: '+
   (o.adaptive.printer?'adaptive':'full bed')));
  l.append(t,s);box.append(l);}
 if(o.timelapse){const hl=o.timelapse.mode==='hyperlapse';
  check('timelapse','Timelapse',hl?'Hyperlapse mode: the printer takes '+
  'frames on a timer and ignores these layer frames':
  opt.timelapse&&!o.timelapse.enabled?
  'Off in the printer\u2019s timelapse settings: turn it on there once':
  'A frame at every layer',hl||(opt.timelapse&&!o.timelapse.enabled));}
 $('apply').disabled=busy||!ok;$('skip').disabled=busy;$('refresh').disabled=busy;
 if(!busy)$('status').textContent=ok?'Check the lanes, then Continue.':
 'Fix the marked tools first.';
}
window.orca.onMessage(m=>{
 if(m.kind==='job'){job=m.job;sel=Object.assign({},job.picks);
  opt={};for(const k in (job.options||{}))opt[k]=job.options[k].value;busy=false;
  $('status').className='';render();}
 else if(m.kind==='error'){busy=false;render();$('status').textContent=m.text;
  $('status').className='bad';}
});
$('apply').onclick=()=>{busy=true;render();$('status').textContent='Writing the map...';
 post({action:'apply',selection:sel,options:opt,review_off:$('off').checked});};
$('skip').onclick=()=>{busy=true;render();post({action:'skip',options:opt,review_off:$('off').checked});};
$('cancel').onclick=()=>post({action:'cancel'});
$('refresh').onclick=()=>{busy=true;render();$('status').textContent='Reading the printer...';
 post({action:'refresh'});};
post({action:'ready'});setInterval(()=>post({action:'heartbeat'}),1000);
</script></body></html>
"""


def window_height(job, cap=900):
    """Review window height (DIPs) that shows every tool row and the
    footer without scrolling, up to cap; the window can't be resized from
    the plugin once open. Title bar + header ~180, footer ~190, a tool row
    with its note ~96, each line of print options ~52 (the mesh boxes take
    one, timelapse wraps to a second)."""
    opts = job.get("options") or {}
    lines = (1 if "level" in opts else 0) + (1 if "timelapse" in opts else 0)
    return min(cap, 370 + 96 * len(job["filaments"]) + 52 * lines)


def review_dialog(ui, job, refresh, cancelled=lambda: False, stall=20.,
                  save=None, first=300., reopen=(10., 20., 40.)):
    """Show the review window; returns ("apply", {"selection": {tool:
    lane id}, "options": {...}}), ("skip", {"selection": None, "options":
    {...}}), ("cancel", reason) or ("auto", reason) when the window can't
    be shown (the caller maps without it, so the export still goes out).
    Runs on the plugin's worker thread: the window's callbacks only queue
    messages.
    save(changes): stores plugin settings on Continue or Skip: review off
    when "don't show again" is ticked.
    OrcaSlicer's docs warn that orca.host.ui can deadlock from a slicing
    pipeline step, so a window that never shows is given up:
    first: seconds to wait for the window to show at all (a slicing
      warning dialog, e.g. "floating cantilever", holds the GUI at export
      until it is answered);
    reopen: seconds after which a window that hasn't shown is closed and
      opened again (WebView2 sometimes leaves a new window blank);
    stall: once shown, seconds without a heartbeat before the export is
      cancelled."""
    messages = queue.Queue()
    beat = [time.monotonic()]
    shown = [False]
    start = time.monotonic()

    def on_message(m):
        if isinstance(m, dict) and m.get("action") in ("ready", "heartbeat"):
            beat[0] = time.monotonic()
            shown[0] = True
            if m["action"] == "heartbeat":
                return
        messages.put(m)

    def open_window():
        # Per window: closing a blank one on purpose is not a cancel
        closed = threading.Event()
        w = ui.create_window(
            html=REVIEW_HTML, title="Kiln tool map", width=600,
            height=window_height(job), style=ui.WINDOW_MODAL,
            on_message=on_message, on_close=closed.set)
        return w, closed, time.monotonic()
    try:
        win, closed, opened = open_window()
    except Exception as e:
        return "auto", f"the review window could not open ({e})"
    delays = list(reopen)
    try:
        while True:
            if closed.is_set() or not win.is_open():
                return "cancel", "review window closed"
            if cancelled():
                return "cancel", "export cancelled"
            now = time.monotonic()
            if not shown[0]:
                if now - start > first:
                    return "auto", "the review window did not open"
                if delays and now - opened > delays[0]:
                    delays.pop(0)
                    win.close()
                    try:
                        win, closed, opened = open_window()
                    except Exception as e:
                        return "auto", ("the review window could not open "
                                        f"({e})")
                    continue
            elif now - beat[0] > stall:
                return "cancel", "the review window stopped responding"
            try:
                m = messages.get(timeout=0.15)
            except queue.Empty:
                continue
            action = m.get("action") if isinstance(m, dict) else None
            if action == "ready":
                win.post({"kind": "job", "job": job})
            elif action == "refresh":
                try:
                    job = refresh()
                    win.post({"kind": "job", "job": job})
                except Exception as e:
                    win.post({"kind": "error",
                              "text": f"Printer not read: {e}"})
            elif action == "cancel":
                return "cancel", "cancelled in the review window"
            elif action in ("apply", "skip"):
                sel = m.get("selection")
                if action == "apply" and not isinstance(sel, dict):
                    continue
                opts = m.get("options")
                opts = opts if isinstance(opts, dict) else {}
                changes = {}
                if m.get("review_off"):
                    changes["review"] = "off"
                if changes and save is not None:
                    try:
                        save(changes)
                    except Exception:
                        pass	# the file still goes out
                return action, {"selection": sel if action == "apply"
                                else None, "options": opts}
    finally:
        win.close()
        # The window goes away later on the GUI thread; don't wait long.
        end = time.monotonic() + 2
        while win.is_open() and time.monotonic() < end:
            time.sleep(0.05)


def process(path, cfg, ctx=None, query=None, afc_query=None, review=None,
            extras_query=None, count_query=None):
    """Edit the G-code at path. Returns (ok, message).
    review(job, refresh) -> see review_dialog: lets the user check or
    change the picks, the bed mesh and timelapse first."""
    query = query or query_printer
    afc_query = afc_query or query_afc
    extras_query = extras_query or query_extras
    count_query = count_query or query_count
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = strip_previous(f.readlines())
    tools = used_tools(lines, None)
    if not tools:
        return True, "no tools used, file unchanged"
    types = config_list(lines, "filament_type")
    colors = config_list(lines, "filament_colour")
    filaments = {t: (types[t] if t < len(types) else "",
                     parse_color(colors[t]) if t < len(colors) else None)
                 for t in tools}
    url = printer_url(cfg, ctx)
    if not url:
        return (cfg.get("if_offline") != "error",
                "no printer_url set (plugin config), file unchanged")
    timeout = float(cfg.get("timeout") or 3)
    use_afc = CHOICES["use_afc"].get(
        str(cfg.get("use_afc", "auto")).strip().lower(), "auto")
    state = {}

    def read_printer():
        afc = None
        if use_afc == "auto":
            afc = afc_query(url, timeout)
        if afc is None:
            slots, present, count = query(url, timeout)
            state.update(afc=None, slots=slots, present=present, count=count)
        else:
            state.update(afc=afc, count=count_query(url, timeout))
        if review is not None:
            # Bed mesh / timelapse boxes: only what both file and printer
            # support; a failed query just leaves the boxes out.
            try:
                extras = extras_query(url, timeout)
            except Exception:
                extras = {"mesh": None, "adaptive": None, "z_mode": None,
                          "timelapse": None}
            level, frames, adaptive = file_options(lines)
            options = {}
            if level != "none":
                # What PRINT_START does without LEVEL=: KILN_Z_MODE's mode
                # (only mesh meshes), else mesh_every_print
                mode = extras.get("z_mode")
                printer = (int(mode == "mesh") if mode is not None
                           else extras["mesh"])
                default = level if level is not None else printer
                options["level"] = {
                    "value": bool(1 if default is None else default),
                    "printer": printer, "mode": mode}
                if extras.get("adaptive") is not None or adaptive is not None:
                    default = (adaptive if adaptive is not None
                               else extras.get("adaptive"))
                    options["adaptive"] = {
                        "value": bool(default),
                        "printer": extras.get("adaptive")}
            if extras["timelapse"] is not None:
                # Starts from the file's own frame lines
                options["timelapse"] = dict(extras["timelapse"],
                                            value=bool(frames))
            state["options"] = options
    try:
        request_host_access(url)
        read_printer()
    except Exception as e:
        if permission_denied(e):
            # OrcaSlicer blocks a request that needs a new network
            # permission even when it is granted in the prompt; the next
            # export gets through. Stop, so no unmapped file goes out.
            return False, ("OrcaSlicer asked for network access to the "
                           f"printer ({e}). Allow it, then export again")
        if not isinstance(e, (OSError, urllib.error.URLError, ValueError,
                              KeyError, LookupError)):
            raise
        msg = f"printer {url} not reachable or not Kiln OS ({e})"
        if cfg.get("if_offline") == "error":
            return False, msg
        return True, msg + ", file unchanged"
    # Kiln's IFS tool map knows T0..T(slots-1) only (and PRINT_START loads
    # the first tool through it, with AFC too): move higher tools onto free
    # numbers (file still unchanged until it is written below)
    keep = slot_ids(state["count"])[1]
    try:
        lines, renamed = renumber_tools(lines, tools, keep=keep,
                                        afc=state["afc"] is not None)
    except LookupError as e:
        return False, str(e)
    if renamed:
        tools = sorted(renamed.get(t, t) for t in tools)
        types = config_list(lines, "filament_type")
        colors = config_list(lines, "filament_colour")
        filaments = {t: (types[t] if t < len(types) else "",
                         parse_color(colors[t]) if t < len(colors) else None)
                     for t in tools}
    moved = ", ".join(f"T{a}->T{b}" for a, b in sorted(renamed.items()))
    chosen, shown_note, notes = None, None, []
    if review is not None:
        details = gcode_details(lines)
        title = os.path.basename(getattr(ctx, "output_name", "") or path)
        title = re.sub(r"\.gcode$", "", title, flags=re.I)

        def refresh():
            read_printer()
            return review_job(title, tools, filaments, details, state)
        try:
            action, answer = review(review_job(title, tools, filaments,
                                               details, state), refresh)
        except Exception as e:
            action, answer = "auto", f"review window failed ({e})"
        if action == "auto":
            # No window: map as with review off, so the export goes out
            shown_note = answer
        elif action not in ("apply", "skip"):
            return False, answer or "cancelled in the review window"
        opts = {}
        if action in ("apply", "skip"):
            opts = answer.get("options") or {}
        level, adaptive, timelapse, notes = chosen_options(
            opts, state.get("options") or {})
        before = lines
        lines = apply_options(lines, level, timelapse, adaptive)
        if moved:
            notes.insert(0, "tools renumbered " + moved)
        if action == "skip":
            # Written only when something changed (renumbered tools or a
            # changed box), as without print options
            if not moved and lines == before:
                notes = []
            if notes:
                with open(path, "w", encoding="utf-8") as f:
                    f.writelines(lines)
            return True, "mapping skipped in the review window" + (
                "; " + ", ".join(notes) if notes else ", file unchanged")
        if action == "apply":
            conv = str if state["afc"] is not None else int
            chosen = {}
            for t, s in answer["selection"].items():
                try:
                    if s:
                        chosen[int(t)] = conv(s)
                except (TypeError, ValueError):
                    pass	# not a slot: that tool counts as not picked
    afc = state["afc"]
    if afc is not None:
        out, problems, picks = afc_lines(tools, filaments, afc, cfg, chosen,
                                         state["count"])
        label = "AFC lanes"
        header = f"{MARK} start (AFC lane map from {url})\n"
    else:
        out, problems, picks = ifs_lines(tools, filaments, state["slots"],
                                         state["present"], cfg, chosen,
                                         state["count"])
        label = "IFS slots"
        header = f"{MARK} start (tool map from {url})\n"
    # Which settings made this map, so a file shows why it went to AFC
    # lanes or IFS slots
    out.insert(0, f"{MARK}: use_afc {use_afc}"
                  + (", no AFC on the printer"
                     if use_afc == "auto" and afc is None else "")
                  + f", review {'on' if review is not None else 'off'}\n")
    if problems and (chosen is not None
                     or cfg.get("on_mismatch", "error") == "error"):
        return False, (f"{label} don't match the file: "
                       + "; ".join(problems)
                       + (f" ({shown_note}; mapped without it)"
                          if shown_note else ""))
    if moved:
        out.insert(0, f"{MARK}: tools renumbered for the IFS "
                      f"(T{keep[0]}-T{keep[-1]}): {moved}\n")
    block = [header] + out + [f"{MARK} end\n"]
    # Keep the first line first (some printers expect a header line)
    at = 1 if lines and lines[0].startswith(";") else 0
    lines[at:at] = block
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    if afc is not None:
        maps = "AFC: " + (", ".join(f"T{t}->{picks[t][0]}" for t in tools
                                    if t in picks) or "no tool mapped")
    else:
        maps = ", ".join(f"T{t}->slot {picks[t][0]}" for t in tools
                         if t in picks) or "no tool mapped"
    if notes:
        maps += "; " + ", ".join(notes)
    elif moved:
        maps += "; tools renumbered " + moved
    if shown_note:
        maps += f"; {shown_note}, mapped without it"
    return True, maps + (("; " + "; ".join(problems)) if problems else "")


# --- OrcaSlicer -----------------------------------------------------------

if orca is not None:
    class KilnIfsToolMap(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return "Kiln IFS Tool Map"

        def get_default_config(self):
            return dict(DEFAULTS)

        def _config(self):
            """(settings, problems): see read_config. A get_config() that
            raises counts as a problem too, not as the defaults."""
            try:
                return read_config(self.get_config())
            except Exception as e:
                return dict(DEFAULTS), [f"the Config could not be read ({e})"]

        def _review(self, cfg, ctx):
            """The review window, when it is on and this OrcaSlicer has
            plugin windows (orca.host.ui); None maps silently."""
            if str(cfg.get("review", "off")).lower() not in (
                    "on", "true", "yes", "1"):
                return None
            ui = getattr(getattr(orca, "host", None), "ui", None)
            if ui is None or not hasattr(ui, "create_window"):
                return None

            def cancelled():
                try:
                    return bool(ctx.cancelled())
                except Exception:
                    return False
            def save(changes):
                # Only what is stored plus the change: writing every
                # setting would pin today's defaults into the user's Config
                self.save_config(json.dumps(dict(
                    stored_config(self.get_config()), **changes)))
            return lambda job, refresh: review_dialog(
                ui, job, refresh, cancelled, save=save)

        def execute(self, ctx):
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.success()
            if not ctx.gcode_path:
                return orca.ExecutionResult.success("no G-code file")
            cfg, problems = self._config()
            if problems:
                # Mapping with settings the user didn't choose (e.g. AFC
                # lanes after "use_afc": "never") is worse than stopping
                return orca.ExecutionResult.failure(
                    orca.PluginResult.RecoverableError,
                    "Kiln IFS: the plugin's settings were not used: "
                    + "; ".join(problems) + f" ({CONFIG_HELP})")
            ok, msg = process(ctx.gcode_path, cfg, ctx,
                              review=self._review(cfg, ctx))
            if not ok:
                return orca.ExecutionResult.failure(
                    orca.PluginResult.RecoverableError, "Kiln IFS: " + msg)
            return orca.ExecutionResult.success("Kiln IFS: " + msg)

    @orca.plugin
    class KilnIfsToolMapPackage(orca.base):
        def register_capabilities(self):
            orca.register_capability(KilnIfsToolMap)
