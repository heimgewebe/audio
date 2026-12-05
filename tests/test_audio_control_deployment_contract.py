import hashlib
import os
import pathlib
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX_PATH = ROOT / "ui" / "index.html"
DEPLOY_UNIT_PATH = ROOT / "systemd" / "user" / "audio-control-deploy.service"
UI_UNIT_PATH = ROOT / "systemd" / "user" / "audio-control-ui-v1.service"
LEVEL_OBSERVER_UNIT_PATH = (
    ROOT / "systemd" / "user" / "audio-control-level-observer-v1.service"
)
QOBUZ_RECOVERY_UNIT_PATH = (
    ROOT / "systemd" / "user" / "audio-qobuz-desktop-recovery-v1.service"
)
QBZD_QCONNECT_RECOVERY_UNIT_PATH = (
    ROOT / "systemd" / "user" / "audio-qbzd-qconnect-recovery-v1.service"
)
LEGACY_INDEX_BLOB_SHA = "4a1e80316512a24f780359c8f7e45194226c4f88"
DEPLOYMENT_CONTRACT_PATTERN = (
    r'<meta\s+name="audio-control-deployment-contract"\s+'
    r'content="revision-bound-v1"\s*>'
)


def address_families(path: pathlib.Path) -> set[str]:
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("RestrictAddressFamilies=")
    ]
    if len(lines) != 1:
        raise AssertionError(
            f"expected exactly one RestrictAddressFamilies line in {path.name}"
        )
    return set(lines[0].split("=", 1)[1].split())


def read_write_paths(path: pathlib.Path) -> set[str]:
    lines = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("ReadWritePaths=")
    ]
    if len(lines) != 1:
        raise AssertionError(f"expected exactly one ReadWritePaths line in {path.name}")
    return set(lines[0].split("=", 1)[1].split())


class AudioControlDeploymentContractTests(unittest.TestCase):
    def test_index_distinguishes_revision_bound_first_hop_from_legacy(self):
        payload = INDEX_PATH.read_bytes()
        git_blob = hashlib.sha1(
            f"blob {len(payload)}\0".encode("ascii") + payload,
            usedforsecurity=False,
        ).hexdigest()

        self.assertNotEqual(git_blob, LEGACY_INDEX_BLOB_SHA)
        self.assertRegex(payload.decode("utf-8"), DEPLOYMENT_CONTRACT_PATTERN)

    def test_nixos_deploy_uses_declared_jsonschema_python_runtime(self):
        deploy = DEPLOY_UNIT_PATH.read_text(encoding="utf-8")
        interpreter = pathlib.Path("/etc/profiles/per-user/alex/bin/python3")
        self.assertIn(
            f"ExecStart=/usr/bin/env {interpreter} %h/.local/libexec/audio-control-deploy.py sync",
            deploy,
        )
        self.assertNotIn(
            "ExecStart=/usr/bin/python3 %h/.local/libexec/audio-control-deploy.py sync",
            deploy,
        )
        # CI outside this NixOS host checks the pinned service contract; on
        # the target host, also exercise the exact interpreter and dependency.
        if interpreter.is_file():
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
            proc = subprocess.run(
                [str(interpreter), "-c", "import jsonschema"],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_deploy_git_ssh_avoids_unprivileged_user_namespace_root_owner_drift(self):
        deploy = DEPLOY_UNIT_PATH.read_text(encoding="utf-8")
        # In user-systemd ProtectSystem/ProtectHome, /nix/store files are
        # mapped from root to uid 65534; OpenSSH rejects the global Include.
        # Preserve the existing user-configured GitHub IdentityFile; /dev/null
        # drops this identity and fails after the user's SSH agent restarts.
        # The explicit user config avoids the invalid global systemd Include.
        self.assertIn(
            'Environment="GIT_SSH_COMMAND=ssh -F /home/alex/.ssh/config -o BatchMode=yes"',
            deploy,
        )
        self.assertNotIn("ssh -F /dev/null", deploy)
        self.assertIn("ProtectSystem=strict", deploy)
        self.assertIn("ProtectHome=read-only", deploy)
        self.assertIn("NoNewPrivileges=yes", deploy)

    def test_deploy_unit_allows_only_required_address_families(self):
        self.assertEqual(
            address_families(DEPLOY_UNIT_PATH),
            {"AF_UNIX", "AF_INET", "AF_INET6", "AF_NETLINK"},
        )

    def test_ui_unit_does_not_gain_deploy_only_netlink_access(self):
        self.assertEqual(
            address_families(UI_UNIT_PATH),
            {"AF_UNIX", "AF_INET"},
        )

    def test_ui_mode_receipts_use_systemd_managed_private_state(self):
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        self.assertIn("StateDirectory=audio-control-ui", ui)
        self.assertIn("StateDirectoryMode=0700", ui)
        self.assertIn("ProtectHome=read-only", ui)

    def test_ui_sandbox_grants_only_exact_runtime_write_roots(self):
        self.assertEqual(
            read_write_paths(UI_UNIT_PATH),
            {
                "%h/Music/Audio-Aufnahmen",
                "-%h/Music/Audio-Material/H2",
                "%h/.local/state/audio/recordings-v1",
                "%h/.local/state/audio/profile-transitions-v1",
                "%h/.local/state/audio/laboratory",
            },
        )
        self.assertNotIn("%h/.local/state", read_write_paths(UI_UNIT_PATH))
        self.assertNotIn("%h/.local/state/audio", read_write_paths(UI_UNIT_PATH))

    def test_ui_bootstraps_canonical_transition_root_before_sandboxed_start(self):
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        prepare = (
            "ExecStartPre=+/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/audio_control.py "
            "prepare-runtime-state"
        )
        start = (
            "ExecStart=/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/audio_control.py serve"
        )
        self.assertIn(prepare, ui)
        self.assertIn(start, ui)
        self.assertLess(ui.index(prepare), ui.index(start))
        self.assertNotIn(
            "%h/.local/state/audio/profile-transitions-v1",
            read_write_paths(DEPLOY_UNIT_PATH),
        )

    def test_ui_first_upgrade_schedules_release_bound_h2_migration_before_start(self):
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        primary = (
            "ExecStartPre=-+/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/h2_ingest.py "
            "migrate-legacy-manifests --launch-only --library-root "
            "%h/Music/Audio-Aufnahmen/H2-Material"
        )
        legacy = (
            "ExecStartPre=-+/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/h2_ingest.py "
            "migrate-legacy-manifests --launch-only --library-root "
            "%h/Music/Audio-Material/H2"
        )
        prepare = (
            "ExecStartPre=+/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/audio_control.py "
            "prepare-runtime-state"
        )
        start = (
            "ExecStart=/usr/bin/python3 "
            "%h/.local/share/audio-control-ui/current/scripts/audio_control.py serve"
        )
        for command in (primary, legacy, prepare, start):
            self.assertIn(command, ui)
        self.assertLess(ui.index(primary), ui.index(legacy))
        self.assertLess(ui.index(legacy), ui.index(prepare))
        self.assertLess(ui.index(prepare), ui.index(start))
        self.assertNotIn("migrate-legacy-manifests --library-root", ui)

    def test_deploy_sandbox_allows_only_named_h2_migration_roots(self):
        paths = read_write_paths(DEPLOY_UNIT_PATH)
        self.assertIn("-%h/Music/Audio-Aufnahmen/H2-Material", paths)
        self.assertIn("-%h/Music/Audio-Material/H2", paths)
        self.assertNotIn("%h/Music", paths)
        self.assertNotIn("%h/Music/Audio-Aufnahmen", paths)
        self.assertNotIn("%h/Music/Audio-Material", paths)

    def test_level_observer_is_pipewire_only_and_coupled_to_the_ui_lifecycle(self):
        self.assertEqual(address_families(LEVEL_OBSERVER_UNIT_PATH), {"AF_UNIX"})
        observer = LEVEL_OBSERVER_UNIT_PATH.read_text(encoding="utf-8")
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        self.assertIn("PartOf=audio-control-ui-v1.service", observer)
        # The observer uses pactl; its socket provider must be ready first.
        self.assertIn(
            "pipewire-pulse.service",
            next(line for line in observer.splitlines() if line.startswith("After=")),
        )
        self.assertIn(
            "pipewire-pulse.service",
            next(line for line in observer.splitlines() if line.startswith("Wants=")),
        )
        self.assertIn("RuntimeDirectory=audio-control-level-observer", observer)
        self.assertNotIn("--target auto", observer)
        self.assertIn("audio_level_observer.py run --output", observer)
        self.assertIn("Wants=audio-control-level-observer-v1.service", ui)

    def test_qobuz_recovery_uses_systemd_exported_state_directory(self):
        self.assertEqual(address_families(QOBUZ_RECOVERY_UNIT_PATH), {"AF_UNIX"})
        recovery = QOBUZ_RECOVERY_UNIT_PATH.read_text(encoding="utf-8")
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        self.assertIn("PartOf=audio-control-ui-v1.service", recovery)
        self.assertIn("StateDirectory=audio-qobuz-desktop-recovery", recovery)
        self.assertIn("StateDirectoryMode=0700", recovery)
        self.assertIn("${STATE_DIRECTORY}/state.json", recovery)
        self.assertNotIn("%S/audio-qobuz-desktop-recovery/state.json", recovery)
        self.assertNotIn("RuntimeDirectory=audio-qobuz-desktop-recovery", recovery)
        self.assertIn("qobuz_desktop_recovery.py run", recovery)
        self.assertIn("audio-qobuz-desktop-recovery-v1.service", ui)

    def test_qbzd_retirement_is_one_shot_and_preserves_legacy_lifecycle(self):
        self.assertEqual(
            address_families(QBZD_QCONNECT_RECOVERY_UNIT_PATH),
            {"AF_UNIX", "AF_INET"},
        )
        recovery = QBZD_QCONNECT_RECOVERY_UNIT_PATH.read_text(encoding="utf-8")
        ui = UI_UNIT_PATH.read_text(encoding="utf-8")
        self.assertIn("PartOf=audio-control-ui-v1.service", recovery)
        self.assertNotIn("Wants=qbzd.service", recovery)
        self.assertIn("After=network.target qbzd.service", recovery)
        self.assertIn("StateDirectory=audio-qbzd-qconnect-recovery", recovery)
        self.assertIn("StateDirectoryMode=0700", recovery)
        self.assertIn("${STATE_DIRECTORY}/state.json", recovery)
        self.assertIn("Type=oneshot", recovery)
        self.assertIn("RemainAfterExit=yes", recovery)
        self.assertIn("Restart=no", recovery)
        self.assertIn("TimeoutStartSec=50s", recovery)
        self.assertIn("qbzd_qconnect_recovery.py prepare-rollback --state-file", recovery)
        self.assertNotIn("qbzd_qconnect_recovery.py run", recovery)
        self.assertNotIn("audio-qbzd-qconnect-recovery-v1.service", ui)
        self.assertTrue((ROOT / "scripts/qbzd_qconnect_recovery.py").is_file())
        self.assertTrue((ROOT / "tests/test_qbzd_qconnect_recovery.py").is_file())


if __name__ == "__main__":
    unittest.main()
