# Pioneer VSX-830 integration v1

The optional receiver adapter is part of the existing Audio Control service,
not a second daemon. The device is configured only by the operator on the
Heim-PC, via the optional user service environment file
`~/.config/audio-pioneer.env` with `AUDIO_PIONEER_HOST=<private LAN IPv4 or hostname>`.
Do not commit the site-specific address. An absent configuration disables the
adapter. A hostname must resolve unambiguously to private IPv4 via bounded
`getent ahostsv4`. The control protocol uses TCP 8102 without internet exposure.

- GET `/api/v1/pioneer` performs a bounded state read, separately from the
  global snapshot. It is also available on the existing private read bridge.
- Local authenticated POST `/api/v1/actions/pioneer` accepts exactly
  `mode`, `expected_mode_code`, `expected_input_code`, `expected_volume_code`.
  STEREO, PURE DIRECT and ECO MODE 1 are writable. A fresh preimage and
  independent post-read are required. No replay of uncertain writes.
- UI: Hören → Pioneer → Receiver lesen. The displayed values are timestamped
  observations, not live acoustic evidence. Local mode selection uses the
  existing action token/origin/host boundary; the remote bridge remains
  read-only for Pioneer.
- Explicit local output actions use the same endpoint with a typed action
  (volume, mute or input), target and fresh expected mode/input/volume/mute state.
  Volume changes are bounded to two raw codes per click (normally 1 dB);
  increases while muted or beyond the 0 dB reference (code 161) are rejected.
  Decreases from higher device settings remain possible. Unmute requires
  a known volume no higher than that reference. This is not an SPL safety
  guarantee. No automatic volume increase or unmute. The adapter does not
  change speaker trims, calibration or test tones.
  Physical input selection requires a freshly observed target name, mute
  and a volume no higher than code 101 (-30 dB). It verifies volume and
  mute unchanged, allows input-specific listening mode and never un-mutes.
  Network application and tuner selection are not included. The threshold
  is not an acoustic safety guarantee.
  Mute reports the device flag, not measured silence (the receiver has a
  configurable mute attenuation). Do not equate reported active channels,
  cable continuity or receiver reachability with actual sound output.

The same read endpoint includes a passive speaker diagnosis combining receiver
readback with the existing live PipeWire device graph. It accepts only fresh,
complete graph projections and counts directly linked active playback-stream
links to the unique MOTU sink, not stereo channels or sound. Direct ALSA and
indirect paths may be absent from this projection. The recorder-bound
`audio-levels` stream is deliberately not used as a playback measurement.
The report separates configured front trim differences from actual acoustic
levels and provides conditional manual checks for a one-sided analog failure.
No test tone, capture, routing or hardware mutation is started by diagnosis.

The adapter uses the Python standard library and the existing systemd
deployment, not an installed vendor SDK. Tests use synthetic sessions and
ordinary CI has no real receiver or playback effects. Production acceptance
requires the actual enabled release, real endpoint readback, local mode
action/readback, browser use, and graceful offline operation. Acoustic
acceptance remains physical. No auto-power or auto-volume profile effects
are introduced in this first increment.

## Power and boot wake

Local authenticated power actions use exactly action=power, target (boolean),
expected_power (boolean). A fresh power query and explicit PO/PF use the same
port-23 session; independent port-8102 queries verify the result. No toggle,
blind replay, automatic power-off, volume/input change or automatic unmute.
Host opt-in AUDIO_PIONEER_WAKE_ON_BOOT=1 in audio-pioneer.env enables a bounded
once-per-kernel-boot wake in the existing managed user service (linger enabled
on Heim-PC). The boot ID is atomically persisted in StateDirectory before any
effect; restart/deploy cannot wake it again during the same boot. Network
unavailability is bounded; no write on unknown power. Standby consumption
may increase; the receiver's own power-on volume setting remains in effect.
Actual cold boot and device power readback are separate acceptance checks.
