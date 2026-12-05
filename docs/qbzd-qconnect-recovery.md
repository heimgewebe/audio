# QBZD QConnect recovery (retired)

The Heim-PC uses the Qobuz browser player via PipeWire and MOTU. QBZD is an optional legacy provider, not a required part of desktop playback. The permanent QBZD reconnect watchdog is retired. Its old implementation and tests are retained in this compatibility release, because the already-installed deployer uses the existing script sentinel, unit template and rollback helper.

The unit is now a one-shot compatibility drain (prepare-rollback, RemainAfterExit=yes, Restart=no). The existing deployment flow stops the old watcher through PartOf when it restarts the UI, then starts/restarts the retained recovery unit. The drain resolves and verifies any durable QConnect re-enable obligation before projecting the legacy state. A failed drain fails deployment; the existing rollback path retains the helper and stops the candidate before restoring the old release. Successful activation is active/exited, with no background process, and later deployment timer runs do not repeat the drain. The UI no longer requests the watchdog or includes it in required recording/desktop recovery. Shared MOTU desktop/recording recovery and optional provider status and reference gates remain.

Do not remove the sentinel, helper or legacy unit from this compatibility release: older deployers still depend on that contract. A subsequent deletion is a separate optional cleanup only after the drain is verified and skipped-release upgrades are addressed. No general guarantee of track-native Qobuz playback is made.

Historical implementation documentation remains in Git.
