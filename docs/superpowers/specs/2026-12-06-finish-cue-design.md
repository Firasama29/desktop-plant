# Finish cue (issue #12)

## Goal
Make it easy to notice that the growth period has ended, without being noisy.

## Behaviour
- Trigger: `PlantState.progress` crosses 1.0 during a run. A plant already full at launch does not animate.
- Pulse phase: a warm gold halo behind the plant swells and fades 3 times over ~4 s.
- Marker phase: afterwards a faint steady glow stays on the pot.
- Clearing: the marker clears on the first hover or click of the plant, and on "Restart growth". The plant stays fully bloomed until restarted (unchanged).
- Not persisted to disk. No sound.

## Design
- `PlantState` gets a `done_pending` flag, set in `update()` when progress crosses 1.0, cleared by `restart()` and by a new `acknowledge()`.
- `PlantWidget` tracks when the cue started (monotonic time) and draws the halo/marker in `paintEvent` before the plant, in design units like everything else.
- The click-through mask grows to include the glow while the cue is active (setMask also clips painting).
- Hover (`enterEvent`) and left-click release call `acknowledge()`.

## Testing
- Offscreen unit checks: crossing sets the flag, load at 1.0 does not, restart/acknowledge clear it.
- Offscreen render of the pulse and marker frames, checking the glow is not clipped.
- `./run.sh --demo` (starts at 90%) for a live look.
