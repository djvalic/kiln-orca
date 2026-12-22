# Kiln IFS Tool Map (OrcaSlicer plugin)

An [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) plugin for
Flashforge AD5X printers running [Kiln OS](https://github.com/kilnos-labs/kiln-os).
When you export or upload a print, it looks at what is loaded in the IFS and
sends each slicer tool to the slot that holds its filament. Nothing needs
installing on the printer.

## Kiln OS profiles for OrcaSlicer

Printer (every nozzle size), process and filament profiles for the AD5X on
Kiln OS are in [`profiles/`](profiles/README.md): download
`kiln-ad5x-orcaslicer-profiles.zip` from the
[latest release](https://github.com/kilnos-labs/kiln-orca/releases/latest) and
import it with File > Import > Import Configs.

## What it does

On Kiln OS, slicer tool T*n* loads IFS slot *n*+1 unless the file says
otherwise: T0-T3 to slots 1-4 on one IFS, and up to T15 to slot 16 with two
to four IFS units through a splitter (Kiln OS v1.3.0-rc7 and later). At the
G-code post-processing step this plugin:

1. reads the tools the file uses and their filament type and colour;
2. asks the printer how many slots it has and what is in each (Moonraker,
   `/printer/objects/query?ifs_materials&ifs`, read-only; an older Kiln OS
   that doesn't report `channel_count` counts as 4 slots);
3. picks for each tool a slot with filament and the same material (exact
   match first, then the same family such as PLA+ or silk for PLA; carbon-
   or glass-filled filaments (-CF, -GF) only match their own kind),
   nearest colour first, and the tool's own slot on a tie. A same-family
   slot of a close colour beats an exact-material slot of a clearly
   different colour, so red PLA goes to red PLA+ rather than to black PLA;
4. adds `IFS_MAP_TOOL TOOL=n SLOT=m` lines at the top of the file, with a
   comment per tool:

```
; kiln-orca start (tool map from http://<printer-ip>)
; kiln-orca: T0 PLA #FF0000 -> slot 3 PLA #E60A0A
IFS_MAP_TOOL TOOL=0 SLOT=3
; kiln-orca: T2 PETG #FFFFFF -> slot 1 PETG #FAFAFA
IFS_MAP_TOOL TOOL=2 SLOT=1
; kiln-orca end
```

The map applies to that print only. If a mapped slot is empty when the print
starts, the printer stops with an error instead of printing the wrong
filament.

Slot materials come from the printer's touch screen or
`IFS_SET_MATERIAL SLOT=n TYPE=PLA COLOR=RRGGBB`. A slot without a type is
matched by colour alone. Control characters in a slot or lane material
become spaces, and an AFC lane whose name isn't letters, digits, `_`, `.`
or `-` is left out, so printer text can't add a G-code line to the file.

### Printers with AFC

When the printer runs [AFC](https://github.com/AFCProject/AFC-Klipper-Add-On)
(for example the KILN_AFC plugin), the plugin maps to AFC's lanes instead:
every lane of every unit, with AFC's material and colour, and a lane counts
as loaded when AFC says so. Each tool gets AFC's own command, after an
`IFS_MAP_TOOL` line for a lane of an IFS unit, so Kiln's tool map agrees
(KILN_AFC copies Kiln's tool map into AFC):

```
; kiln-orca start (AFC lane map from http://<printer-ip>)
; kiln-orca: T0 PLA #FF0000 -> lane5 PLA #FF0000
SET_MAP LANE=lane5 MAP=T0
; kiln-orca: T2 PETG #FFFFFF -> lane1 PETG #FAFAFA
IFS_MAP_TOOL TOOL=2 SLOT=1
SET_MAP LANE=lane1 MAP=T2
; kiln-orca end
```

A tool AFC doesn't have yet gets `AFC_ADD_MAPPING`. Two tools on one lane
and new tools need `enable_multiple_mapping: True` in `[AFC]`; without it
the export stops and says so. AFC keeps the map after the print (Kiln puts
the IFS lanes back to T*n* -> slot *n*+1 when the print ends). A tool added
with `AFC_ADD_MAPPING` stays in AFC for good: AFC saves it, so the extra tool
is still there after the print and after a restart, until you remove it with
`AFC_REMOVE_MAPPING MAPPING=T5` (for T5). Set
`use_afc` to `never` to map to the IFS slots as on a printer without AFC.

### Review window

With `review` set to `on`, the export or upload stops on a window before the
file is written: the print's thumbnail, time and weight, and one row per
tool with the lane (or slot) the plugin picked. A note under a row says when
the lane is only the same family, its colour differs, or its material
differs. Change any lane in its list; empty lanes can't be picked.

- **Continue** writes the map with your picks and lets OrcaSlicer go on
  (export, upload, or upload and print). A material you picked by hand
  is not refused; the comment line says "picked by hand".
- **Skip mapping** goes on without a map.
- **Cancel** (or closing the window) stops the export.
- **Refresh** reads the printer again.
- **Don't show this window again**, ticked when you Continue or Skip, sets
  `review` back to `off` (turn it on again in the plugin's Config).

These set print options for this file only (with Continue and with
Skip mapping; Skip mapping with every box left as it started leaves the
file unchanged):

- **Bed mesh before printing**: whether the printer meshes the bed for
  this print. It starts as the file's own `LEVEL=`, else what the printer
  does anyway: its Z mode (`KILN_Z_MODE`; only `mesh` meshes), or
  `mesh_every_print` on a Kiln without Z modes. The plugin writes `LEVEL=1`
  or `LEVEL=0` on the file's `PRINT_START` line only when your choice
  differs from that; a choice equal to it takes the file's `LEVEL=` out, so
  the Z mode decides (`LEVEL=0` would probe the bed centre, even in mode
  `none`). Left as it starts, the box changes nothing. Shown only when the
  file starts with `PRINT_START` (the Kiln profiles do).
- **Mesh area** (next to the bed mesh box, used only while it is
  ticked): **Full bed** or **Adaptive (print area)**. It starts as the
  file's own `ADAPTIVE=`, else the printer's `adaptive_mesh`; `ADAPTIVE=0`
  or `ADAPTIVE=1` is written only to differ from `adaptive_mesh`. With the
  bed mesh off, `ADAPTIVE=` is left as it is. Adaptive needs the slicer's
  object labels (Orca: Label objects); without them the printer probes the
  whole bed.
- **Timelapse** (printers with the timelapse plugin, found by Moonraker's
  `/machine/timelapse/settings`): ticked, it adds `TIMELAPSE_TAKE_FRAME` at
  every layer change; unticked, it removes the file's frame lines. It
  starts as the file is (ticked when the file has frame lines), and left
  as it starts it changes nothing. Frames are only taken while timelapse is
  enabled in the printer's timelapse settings (Fluidd's Timelapse tab); the
  window says when it is off. Turn it on there once: a print without frame
  lines then makes no video. In `hyperlapse` mode the printer takes frames
  on a timer and ignores layer frames; the window says so.

The window needs an OrcaSlicer with plugin windows (`orca.host.ui`); on an
older one the plugin maps without asking. If the window can't open, or hasn't
shown after 5 minutes (it waits while OrcaSlicer's own export warnings are
open), the plugin maps without it, as with `review` off, and the export
message says so. A window that stays blank is closed and opened again. It
works with AFC's multiple tool mapping and with tools beyond the IFS slots,
which the separate "AFC tool remap" plugin refuses; turn that plugin off for
a Kiln printer so only one of them maps.

## Requirements

- OrcaSlicer with the plugin system: nightly builds or a release after 2.4.2.
- A printer on Kiln OS v0.0.4 or later.
- The printer added in OrcaSlicer as an Octo/Klipper physical printer
  (upload), or any export.

## Install

1. In OrcaSlicer: main menu > **Plugins** > **Install local plugin**, then
   pick `kiln_ifs_map.py`.
2. Open **Kiln IFS Tool Map** > **Config** and set `printer_url`, e.g.
   `http://<printer-ip>`.
3. Turn it on in your process preset: in Advanced mode, **Others**, next to
   the post-processing scripts, add *Kiln IFS Tool Map* to **Slicing
   Pipeline Plugin** (`slicing_pipeline_plugin`).
4. On the first export, OrcaSlicer asks whether the plugin may connect to the
   printer (`http://<printer-ip>`, the whole printer, so it asks only once).
   Answer Yes, then export again: OrcaSlicer blocks that first request even
   when you allow it, and the plugin stops the export rather than send an
   unmapped file.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `printer_url` | `""` | The printer, e.g. `http://<printer-ip>`. If empty, the plugin uses the physical printer's host when OrcaSlicer passes it. |
| `on_mismatch` | `"error"` | `error`: stop the export when a tool's material is in no slot (or no slot has filament). `keep`: leave that tool on its default slot and map the rest. |
| `if_offline` | `"skip"` | `skip`: printer unreachable, file left unchanged. `error`: stop the export. |
| `timeout` | `3` | Seconds to wait for the printer. |
| `review` | `"off"` | `on`: show the [review window](#review-window) before the file is written, to check or change each tool's lane. `off`: map without asking. |
| `use_afc` | `"auto"` | `auto`: map to AFC's lanes when the printer runs AFC (see [Printers with AFC](#printers-with-afc)). `never`: always map to the IFS slots. |

The settings are a JSON object, e.g. `{"printer_url": "http://<printer-ip>",
"use_afc": "never"}`. OrcaSlicer 2.5 keeps them in two places: the global
**Plugins > Kiln IFS Tool Map > Config**, and the process preset's own
**Others > Plugin Configuration** (Configure). When the process preset has
its own, that one is used and the global Config is not. A key the plugin
doesn't know (`use-afc`), a value it doesn't know (`nevr`) or a Config
that isn't a JSON object stops the export with a message naming it, rather
than mapping with the defaults. Upper case and spaces around a value don't
matter; `true`/`false` work for `review` and `use_afc`.

The map in the file starts with the settings it was made with, e.g.
`; kiln-orca: use_afc auto, no AFC on the printer, review off`.

## Related: filament sync

Kiln OS also publishes the slots in Moonraker's `lane_data`. OrcaSlicer's
Moonraker printer agent reads it to fill the filament list. If your project's
filaments already come from the printer in slot order, the default map is
right, and this plugin only confirms it.

The filament list and OrcaSlicer's own **Device** tab are part of OrcaSlicer
2.5 and work without this plugin. First enter the printer's address in the
printer's **Connection** window (the Wi-Fi icon next to "Printer"; it's hidden
while the setting in step 1 is on). Then:

1. **Preferences > Developer > Experimental Features**: turn on "Use printer
   agents instead of print hosts". The Device tab needs it; the filament sync
   button works without it. Printing then goes through OrcaSlicer's own print
   window instead of the upload window.
2. **Printer settings > Basic information > Advanced > Printer Agent**: pick
   **Moonraker** (Advanced mode; not "Orca") and save the printer preset.
   Already done in the [Kiln OS profiles](profiles/README.md) newer than
   v1.2.0; with v1.2.0 or older, or your own profile, do it by hand.
3. Pick the printer in the Device tab, if it isn't picked already.

If OrcaSlicer asks for a printer access code, the Printer Agent isn't
Moonraker yet, or the address isn't in the Connection window: Kiln OS has no
access code (that's Flashforge's own firmware).

This plugin doesn't fill OrcaSlicer's filament list; `use_afc` only picks
whether the file is mapped to AFC lanes or IFS slots. With AFC on the
printer, AFC writes `lane_data` (one record per tool, `T0`..) and Kiln OS
leaves it to AFC. AFC's records have no `filament_id` unless a lane has one
(Spoolman's `orca_filament_id`, or `SET_FILAMENT_INFO LANE=lane1 FILAMENT_ID=PKLNPLA`), so OrcaSlicer picks a
system filament profile by material for them, not Kiln's AD5X profiles.

## Development

```
python3 test_kiln_ifs_map.py                        # offline tests
python3 test_kiln_ifs_map.py http://<printer-ip>    # + a read-only query of a printer
```

OrcaSlicer's plugin API is new and may change; this plugin uses only
`orca.slicing.SlicingPipelineCapabilityBase` at `Step.psGCodePostProcess`.

Licence: GPL-3.0 (LICENSE).
