# QBZD QConnect recovery (retired)

QBZ/QBZD distribution was discontinued in September 2026. The Heim-PC uses the Qobuz browser player via PipeWire and MOTU instead. The automatic QBZD-only watchdog is retired: its source and release sentinel are absent, it is not wanted by the UI and is not required for healthy desktop playback. Historical releases retain their previous behavior. The inert legacy unit template and deployer support for older release sentinels remain solely to permit rolling upgrades and rollback. PartOf stops the old watcher when the UI is stopped during deployment; ConditionPathExists prevents launching it on the new release. The shared MOTU desktop/recording recovery remains active. Optional legacy provider status remains observable and the reference mode does not imply playback or track-native proof.

For the historical watchdog implementation, see the earlier Git revisions.
