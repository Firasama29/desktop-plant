# Finish cue (issue #12)

## Goal
Make it easy to notice that the growth period has ended, without being noisy.

## Behaviour
- Trigger: `PlantState.progress` crosses 1.0 during a run. A plant already full at launch does not animate.
- Confetti: the plant stays put (no hop, #30) and throws one non-stop stream of multicolour paper strips (flipping as they fall) from its crown for 3.5 s (35 particles a second). They fan out upward, slow with drag, flutter down under gravity and fade within ~3 s.
- Fireworks (#30): three rings of 30 sparks above the plant at +0.4, +1.6 and +2.8 s, one colour each, fading within ~1.6 s.
- Marker: a faint gold glow stays on the pot rim until acknowledged.
- Clearing: the marker clears on the first hover or click of the plant, and on "Restart growth". The plant stays fully bloomed until restarted (unchanged).
- Not persisted to disk. No sound.

## Design
- `PlantState` gets a `done_pending` flag, set in `update()` when progress crosses 1.0, cleared by `restart()` and by a new `acknowledge()`.
- The particles live in a separate `ConfettiBurst` window (transparent, click-through, always on top, centred on the crown) because the plant's own window is too small; it closes itself when the last particle fades or the cue is cleared.
- `PlantWidget` runs the cue timeline and draws the pot glow.
- Hover (`enterEvent`) and left-click release call `acknowledge()`.

## Testing
- Offscreen unit checks: crossing sets the flag, load at 1.0 does not, restart/acknowledge clear it.
- Offscreen render of a burst frame; the overlay closes after the last particle and when the cue is cleared mid-burst.
- `./run.sh --demo` (starts at 90%) for a live look.
