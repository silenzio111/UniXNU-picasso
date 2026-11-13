# The lock screen's 10 Hz: CA frame-rate arbitration follows the clock icon link

Date: 2026-11-13
Builds: nm109–nm132 (plugin-only changes; kernel unchanged since nm108)
Fix shipped in: nm131 (global clamp experiment), nm132 (SpringBoard-scoped, verified)

## Symptom

The lock screen's floating animation runs at exactly 10 Hz (100 ms per step)
in both the CPU-copy (`sheng-dpu-scanout=0`) and direct (`=3`) scanout paths.
The Setup Assistant "Hello" ran at 60 fps on the same render server, so the
display path itself was never the problem.

## Evidence chain

- nm109–nm114: the UI client's `CADisplayLink`s (SpringBoard and UIKit's
  `UIViewInProcessAnimationManager`) tick at 60 Hz while the render server
  commits at 100 ms. The throttle is server-side, not the client clock.
- nm120–nm124: the server's `IOMFBServer::timer_callback` fires at 25.5 ms
  during the float (16.7 ms idle), `refresh_rate()` reports the correct
  16.7 ms, the display's registered reason vector is empty, and
  `_CADisplayTimerSetInterval` is never called after plugin load. Setting
  `CAWindowServerDisplay` min/max/ideal refresh to 60 changes nothing.
- nm125: a plain client `CABasicAnimation` (a red square added to a SpringBoard
  window) makes the same server commit at 16–18 ms, and the kernel's GPU
  submission counter climbs to ~60/s for the animation's whole life, dropping
  to 9.4/s the moment it is removed. The renderer can do 60 fps; the 10 Hz is
  not a system-wide limit.
- nm126–nm129: no client layer changes when the float starts (1119 layers, 6
  animated, 13 backdrops before and during); no steady 10 Hz `CADisplayLink`;
  removing `_UIParallaxMotionEffect` animations does not change the cadence.
- nm130: `+[CATransaction commit]` now logs timestamps. **No process commits at
  all during the float** — the scene's changes are produced entirely inside
  the render server. The frame-rate-range probe shows exactly one client
  request that matches the period: SpringBoard's home-screen clock icon link,
  `SBHClockApplicationImageView _timerFired:`, is given
  `setPreferredFrameRateRange:` with **min 10, max 120, pref 10**.
- nm131: rewriting that request's preferred value to 60 in the plugin's
  `CADisplayLink` range hook moves the whole scene from a flat 100 ms to
  17 ms. Three independent channels agree: `NMFRME` med=17, the server timer
  `NMCT` back to 16.67 ms, and the kernel GPU submission census at 59.6/s.
- nm132 (final): the clamp is scoped to SpringBoard. Verified on hardware:
  `NMDL pid=26 ev=rangeFIX min=10.0 max=120.0 pref=10.0->60`, ten consecutive
  `NMFRME` windows at med=17, GPU submissions 59.5/s sustained for over an
  hour, no crash.

## Root cause

CoreAnimation's frame-rate arbitration (`CADisplayEnableFrameRateArbitration`)
was taking the home-screen clock icon's `pref=10 fps` as the target for the
display's server display link. Every server-side animation — match-move,
parallax, the float — and the compositor itself were therefore advanced and
committed at the clock icon's 10 Hz, not at the panel's 60 Hz.

## Fix

`native_metal/src/frontend/nm_metal_plugin.mm`, `nm_dl_range_hook`: for
SpringBoard only, raise a `preferredFrameRateRange` whose preferred value is
between 0 and 60 to 60 (and a maximum below 60 to 60) before calling the
original, logging `rangeFIX`. Other processes keep their own rate choices.

Caveat: the clamp covers SpringBoard's links. Arbitration is display-global,
so a different process asking for a low rate could throttle the display again;
the global alternatives are clamping in every process or forcing
`CADisplayEnableFrameRateArbitration()` to return false inside backboardd.

## Probe notes

- The kernel user-text stream (ION `0x41470000` byte protocol) carries roughly
  11 KB/s; per-frame logging at 60 fps wedges it. Use `NMFRME` summaries and,
  when the text channel dies (it can go silent after long uptime), trust the
  kernel's `PICASSO_GPU submits live` census.
- `nm_metal_stream_note` uses a fixed 384-byte line buffer and sends one byte
  per `IOServiceOpen`/`Close`; long diagnostic lines must stay below that or
  be split.
