# Coordinated IDEX tool changes (Fleet protocol 1)

## The problem

The Modovolo BFP T0/T1 macros lift Z by `toolchange_z_hop`, park the outgoing carriage, move
the incoming nozzle to the outgoing nozzle's last XY and lower to the previous Z. preFlight then
travels from there to the next start point **at layer height**, because after a tool change it
forgets the nozzle position and emits a plain `G1 X Y` with no lift (it emits no `retract_lift`
there either). That travel crosses the part.

A Klipper macro can't see the move after it, and preFlight's `toolchange_gcode` placeholders
don't include the next position (`previous_extruder`, `next_extruder`, `layer_num`, `layer_z`,
`toolchange_z`, `max_layer_z` only). So the slicer worker post-processes its output.

Simulating the current macros in Klipper also showed a second problem. The hop is made in the
outgoing tool's Z frame, and the incoming tool's Z offset is applied afterwards. On BFP7
(T0 +0.900, T1 -0.250), the T0 nozzle crosses from park 1.15 mm lower than the hop.

## How it works

1. `slicer_service/idex_toolchange.py` rewrites each real mid-print change `Tn` into
   `IDEX_TOOLCHANGE TOOL=n X=<next X> Y=<next Y> Z=<next Z> CLEAR_Z=<highest printed Z>`. The
   destination is the slicer's own first travel after the change. Every other line is kept,
   so modes, feed rates, retractions, Z changes and offsets behave as before. Startup selections
   (before anything is printed) and re-selections of the active tool stay plain `T0`/`T1`. No
   priming is added.
2. `klipper/fleet_idex_toolchange.cfg` defines `IDEX_TOOLCHANGE`. It checks the destination,
   Z clearance and carriage reach before anything moves. Then it lifts to
   `max(current Z, next Z, CLEAR_Z) + toolchange_z_hop` and parks the outgoing carriage.
   Next it selects the incoming tool with its X/Y/Z offsets and raises that nozzle to the same
   height at its park position. Finally it travels straight to the destination and lowers to the
   next Z. The slicer's travel that follows is then a zero-length move that keeps its feed rate.
   The bed mesh applies to every move.
3. A processed file starts with `SET_GCODE_VARIABLE MACRO=_IDEX_STATE
   VARIABLE=toolchange_protocol VALUE=1`, before any heater or move command. On a printer without
   the include, that variable doesn't exist and the print stops with an error. Klipper only warns
   about unknown commands such as `IDEX_TOOLCHANGE`, so without the guard the changes would be
   skipped silently.

`CLEAR_Z` is the highest point the file has printed so far. The raised travel therefore clears
every printed part by the hop, which matters when a taller part sits beside the current layer.
It does not know about clips, fixtures or anything else on the bed.

## What is rejected

The processor refuses a file, naming the line, rather than produce motion it can't vouch for.
It rejects:
- a first move after a change that extrudes, retracts, arcs or gives only one of X/Y;
- an unknown position or positioning mode (for example after a custom macro);
- relative positioning (`G91`);
- `G92` X/Y/Z resets;
- a Z move below the destination before the travel;
- any command that could move the head between the change and its travel;
- a second `T` before a travel;
- more than two tools, inch units, or tool selections with parameters;
- a file that was already processed.

The macro errors before any motion when:
- the hop would exceed the Z axis maximum;
- the incoming carriage can't reach the destination;
- the IDEX mode isn't PRIMARY, or the axes aren't homed;
- a parameter is missing.

## Turning it on

- **Klipper (printer operator, between prints):** copy `fleet_idex_toolchange.cfg` next to
  `mainsail_idex.cfg` and add `[include fleet_idex_toolchange.cfg]` after
  `[include mainsail_idex.cfg]` in `printer.cfg`, then `FIRMWARE_RESTART`. The existing T0/T1
  macros are unchanged and still serve manual and startup changes.
- **Fleet:** tick **Coordinated IDEX tool changes** in the printer profile (two extruders) and
  save it. Preflight workers advertise `idex_toolchange` in `/health`. Fleet Manager refuses
  coordinated profiles on older workers rather than return plain changes. A job whose G-code
  can't be processed safely fails with the reason.
- **Existing files:** `python3 slicer_service/idex_toolchange.py in.gcode [out.gcode]`. Without
  an output path it replaces the input. Nothing is written unless the whole file is valid, and
  single-tool files are left as they are.

Install the macros on a printer before sending it processed files.

## Verification

- `slicer_service/test_idex_toolchange.py` covers real preFlight output (absolute E with
  G1 retraction, and relative E with firmware retraction) in both directions, startup and repeated
  selections, and every rejection above.
- The macros were run in Klipper batch mode. That run used BFP7's axes, the real BFP7 macro
  sections, a flat and a tilted bed mesh, and a move log that measured nozzle height above the
  print.
  - **Current macros:** 60 of 120 tool-change travels on the generated files ran below printed
    height plus the hop.
  - **Processed files:** no violations, with a minimum margin of exactly the 10 mm hop. Every
    incoming tool started at the slicer's XYZ.
  - **Real file:** BFP7's own Sprocket_R.gcode (214 changes) gave the same result.
