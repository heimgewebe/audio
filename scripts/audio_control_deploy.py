#!/usr/bin/env python3
"""Atomic, revision-bound deployment for the local Audiozentrale."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import math
import os
import pathlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable, Iterable

DEFAULT_SOURCE_REPO = pathlib.Path.home() / "repos" / "audio"
DEFAULT_DEPLOY_ROOT = pathlib.Path.home() / ".local" / "share" / "audio-control-ui"
DEFAULT_STATE_ROOT = pathlib.Path.home() / ".local" / "state" / "audio-control-deploy"
H2_LIBRARY_ROOTS = (
    pathlib.Path.home() / "Music" / "Audio-Aufnahmen" / "H2-Material",
    pathlib.Path.home() / "Music" / "Audio-Material" / "H2",
)
H2_RUNTIME_METADATA_MAX_BYTES = 2 * 1024 * 1024
H2_LEGACY_MANIFEST_MAX_BYTES = 144 * 1024 * 1024
H2_LEGACY_ANNOTATIONS_MAX_BYTES = 64 * 1024 * 1024
H2_LEGACY_MIGRATION_MIN_IO_BYTES_PER_SECOND = 512 * 1024
H2_LEGACY_MIGRATION_IO_PASSES = 3
H2_LEGACY_MIGRATION_BASE_TIMEOUT_SECONDS = 60
H2_LEGACY_MIGRATION_PER_MATERIAL_SECONDS = 1
H2_LEGACY_MIGRATION_RUNTIME_MARGIN_SECONDS = 5 * 60
H2_LEGACY_MIGRATION_PARENT_MARGIN_SECONDS = 30
H2_LEGACY_MIGRATION_NOTIFY_MARGIN_SECONDS = 5 * 60
H2_MATERIAL_ID_RE = re.compile(r"^[0-9a-f]{24}$")
DEFAULT_REMOTE = "origin"
DEFAULT_BRANCH = "main"
DEFAULT_UNIT = "audio-control-ui-v1.service"
REMOTE_BRIDGE_UNIT = "audio-remote-bridge-v1.service"
LEVEL_OBSERVER_UNIT = "audio-control-level-observer-v1.service"
QOBUZ_RECOVERY_UNIT = "audio-qobuz-desktop-recovery-v1.service"
QBZD_QCONNECT_RECOVERY_UNIT = "audio-qbzd-qconnect-recovery-v1.service"
QBZD_QCONNECT_RECOVERY_STATE_DIRECTORY = "audio-qbzd-qconnect-recovery"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
SERVICE_STOP_READBACK_ATTEMPTS = 6
SERVICE_STOP_READBACK_INTERVAL_SECONDS = 0.25
UI_RUNTIME_ENV = DEFAULT_STATE_ROOT / "runtime.env"
UI_MANAGED_BY = "audio-control-autodeploy-v1"
LEVEL_OBSERVER_RUNTIME_DIRECTORY = "audio-control-level-observer"
LEVEL_OBSERVER_RELEASE_SENTINEL = "tests/test_audio_level_observer.py"
LEVEL_OBSERVER_CRITICAL_RELEASE_FILES = (
    "scripts/audio_level_observer.py",
    "scripts/audio_live_telemetry.py",
    "tests/test_audio_live_telemetry.py",
    f"systemd/user/{LEVEL_OBSERVER_UNIT}",
    "systemd/user/audio-control-ui-v1.service",
)
RECORDER_BOUND_LEVEL_RELEASE_SENTINEL = (
    "tests/test_audio_recording_source_binding_release.py"
)
RECORDER_BOUND_LEVEL_CRITICAL_RELEASE_FILES = (
    "scripts/motu_capture_identity.py",
    "scripts/voice_capture_observer.py",
    "scripts/level_analyzer.py",
    "scripts/system_truth.py",
    "scripts/laboratory_gate.py",
    "scripts/physical_verification.py",
    "scripts/rate_policy_observer.py",
    "scripts/audio_level_observer.py",
    "scripts/audio_live_telemetry.py",
    f"systemd/user/{LEVEL_OBSERVER_UNIT}",
    RECORDER_BOUND_LEVEL_RELEASE_SENTINEL,
)
QOBUZ_RECOVERY_RELEASE_SENTINEL = "tests/test_qobuz_desktop_recovery.py"
QOBUZ_RECOVERY_CRITICAL_RELEASE_FILES = (
    "scripts/qobuz_desktop_recovery.py",
    "docs/qobuz-desktop-recovery.md",
    QOBUZ_RECOVERY_RELEASE_SENTINEL,
    f"systemd/user/{QOBUZ_RECOVERY_UNIT}",
    "systemd/user/audio-control-ui-v1.service",
)
QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL = "tests/test_qbzd_qconnect_recovery.py"
QBZD_QCONNECT_RECOVERY_CRITICAL_RELEASE_FILES = (
    "scripts/qbzd_qconnect_recovery.py",
    "docs/qbzd-qconnect-recovery.md",
    QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL,
    f"systemd/user/{QBZD_QCONNECT_RECOVERY_UNIT}",
    "systemd/user/audio-control-ui-v1.service",
)
DAUERSONG_HARDENING_RELATIVE = (
    "systemd/user/grabowski-dauersong.service.d/zz-audio-control-v1.conf"
)
DAUERSONG_HARDENING_DESTINATION = (
    pathlib.Path.home()
    / ".config"
    / "systemd"
    / "user"
    / "grabowski-dauersong.service.d"
    / "zz-audio-control-v1.conf"
)
RUNTIME_FILES = {
    "scripts/audio_control_deploy.py": (
        pathlib.Path.home() / ".local" / "libexec" / "audio-control-deploy.py",
        0o700,
    ),
    "systemd/user/audio-control-ui-v1.service": (
        pathlib.Path.home() / ".config" / "systemd" / "user" / "audio-control-ui-v1.service",
        0o600,
    ),
    f"systemd/user/{LEVEL_OBSERVER_UNIT}": (
        pathlib.Path.home()
        / ".config"
        / "systemd"
        / "user"
        / "audio-control-level-observer-v1.service",
        0o600,
    ),
    f"systemd/user/{QOBUZ_RECOVERY_UNIT}": (
        pathlib.Path.home() / ".config" / "systemd" / "user" / QOBUZ_RECOVERY_UNIT,
        0o600,
    ),
    f"systemd/user/{QBZD_QCONNECT_RECOVERY_UNIT}": (
        pathlib.Path.home()
        / ".config"
        / "systemd"
        / "user"
        / QBZD_QCONNECT_RECOVERY_UNIT,
        0o600,
    ),
    "systemd/user/audio-remote-bridge-v1.service": (
        pathlib.Path.home() / ".config" / "systemd" / "user" / "audio-remote-bridge-v1.service",
        0o600,
    ),
    "systemd/user/audio-control-deploy.service": (
        pathlib.Path.home() / ".config" / "systemd" / "user" / "audio-control-deploy.service",
        0o600,
    ),
    "systemd/user/audio-control-deploy.timer": (
        pathlib.Path.home() / ".config" / "systemd" / "user" / "audio-control-deploy.timer",
        0o600,
    ),
    DAUERSONG_HARDENING_RELATIVE: (
        DAUERSONG_HARDENING_DESTINATION,
        0o600,
    ),
}
PWA_CRITICAL_RELEASE_FILES = (
    "inventory/audiozentrale-ipad-pwa.v1.json",
    "schemas/audiozentrale-ipad-pwa.v1.schema.json",
    "ui/sw.js",
    "ui/manifest.webmanifest",
    "ui/icon-180.png",
    "ui/icon-192.png",
    "ui/icon-512.png",
)
PWA_RELEASE_SENTINEL = "tests/test_audio_ipad_pwa.py"
H2_INGEST_CRITICAL_RELEASE_FILES = (
    "scripts/h2_ingest.py",
    "tests/test_h2_ingest.py",
)
REMOTE_BRIDGE_CRITICAL_RELEASE_FILES = (
    "scripts/audio_remote_bridge.py",
    "scripts/audio_remote_bridge_tailscale.py",
    "scripts/audio_remote_bridge_ipad_probe.py",
    "inventory/audiozentrale-remote-bridge.v1.json",
    "schemas/audiozentrale-remote-bridge.v1.schema.json",
    "systemd/user/audio-remote-bridge-v1.service",
)
REMOTE_BRIDGE_RELEASE_SENTINEL = "tests/test_audio_remote_bridge.py"
PROFILE_TRANSITION_RELEASE_SENTINEL = (
    "tests/test_audio_control_profile_transition_release.py"
)
PROFILE_TRANSITION_CRITICAL_RELEASE_FILES = (
    "scripts/profile_transition.py",
    "scripts/profile_planner.py",
    "scripts/audio_doctor.py",
    "scripts/physical_verification.py",
    "scripts/laboratory_gate.py",
    "profiles/audio-profiles.v1.json",
    "inventory/physical-facts.v1.json",
    "inventory/physical-verification.v1.json",
    "inventory/laboratory-gates.v1.json",
    PROFILE_TRANSITION_RELEASE_SENTINEL,
)

PIONEER_RELEASE_SENTINEL = "tests/test_pioneer_receiver.py"
PIONEER_CRITICAL_RELEASE_FILES = (
    "scripts/pioneer_receiver.py",
    PIONEER_RELEASE_SENTINEL,
)

BASE_CRITICAL_RELEASE_FILES = (
    "scripts/audio_control.py",
    *H2_INGEST_CRITICAL_RELEASE_FILES,
    "scripts/dauersong_live.py",
    "inventory/dauersong-v9-legacy.v1.json",
    "systemd/user/grabowski-dauersong.service.d/zz-audio-control-v1.conf",
    "scripts/audio_remote_bridge.py",
    "scripts/audio_remote_bridge_tailscale.py",
    "scripts/audio_remote_bridge_ipad_probe.py",
    "inventory/audiozentrale-remote-bridge.v1.json",
    "schemas/audiozentrale-remote-bridge.v1.schema.json",
    "systemd/user/audio-remote-bridge-v1.service",
    "inventory/audiozentrale-ipad-pwa.v1.json",
    "schemas/audiozentrale-ipad-pwa.v1.schema.json",
    "scripts/audio_telemetry_replay.py",
    "inventory/audiozentrale-telemetry-replay.v1.json",
    "schemas/audiozentrale-telemetry-replay.v1.schema.json",
    "scripts/whale_learning_lesson.py",
    "inventory/buckelwal-learning-lesson.v1.json",
    "schemas/buckelwal-learning-lesson.v1.schema.json",
    "assets/whale-sources/processed/manifest.json",
    "assets/whale-sources/processed/humpback-song-cc0-01.wav",
    "assets/whale-sources/morph/manifest.json",
    "ui/whale-lesson.js",
    "ui/whale-learning-reference.wav",
    "ui/whale-learning-morph.wav",
    "ui/whale-learning-envelope.wav",
    "ui/whale-learning-periodicity.wav",
    "ui/whale-learning-articulation.wav",
    "ui/index.html",
    "ui/app.js",
    "ui/styles.css",
    "ui/sw.js",
    "ui/manifest.webmanifest",
    "ui/icon-180.png",
    "ui/icon-192.png",
    "ui/icon-512.png",
)
STATIC_ENDPOINTS = (
    ("/", "ui/index.html", ("text/html",)),
    ("/app.js", "ui/app.js", ("application/javascript", "text/javascript")),
    ("/styles.css", "ui/styles.css", ("text/css",)),
    ("/sw.js", "ui/sw.js", ("application/javascript", "text/javascript")),
    ("/manifest.webmanifest", "ui/manifest.webmanifest", ("application/manifest+json",)),
    ("/icon-180.png", "ui/icon-180.png", ("image/png",)),
    ("/icon-192.png", "ui/icon-192.png", ("image/png",)),
    ("/icon-512.png", "ui/icon-512.png", ("image/png",)),
    ("/whale-lesson.js", "ui/whale-lesson.js", ("application/javascript", "text/javascript")),
    ("/whale-learning-reference.wav", "ui/whale-learning-reference.wav", ("audio/wav",)),
)
DEFAULT_RELEASE_RETENTION = 3
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
OBJECT_ID_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_OUTPUT_BYTES = 1_048_576
MAX_STATIC_BYTES = 1_048_576


class DeployError(RuntimeError):
    """Controlled deployment failure."""


class ReleaseRuntimeInstallError(DeployError):
    """Partial runtime install whose rollback state belongs to the caller."""

    def __init__(
        self,
        error: Exception,
        *,
        updates: list[dict[str, Any]],
        backups: list[dict[str, Any]],
    ) -> None:
        super().__init__(str(error))
        self.updates = updates
        self.backups = backups


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float

    def receipt(self, *, redact_indexes: set[int] | None = None) -> dict[str, Any]:
        redacted = redact_indexes or set()
        return {
            "argv": [
                "<redacted>" if index in redacted else value
                for index, value in enumerate(self.argv)
            ],
            "returncode": self.returncode,
            "duration_seconds": round(self.duration_seconds, 3),
            "stdout_sha256": hashlib.sha256(self.stdout.encode()).hexdigest(),
            "stderr_sha256": hashlib.sha256(self.stderr.encode()).hexdigest(),
        }


def run_command(
    argv: Iterable[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: float = 60.0,
    check: bool = True,
) -> CommandResult:
    command = tuple(str(item) for item in argv)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise DeployError(f"Zeitüberschreitung: {command[0]}") from error
    stdout = completed.stdout[-MAX_OUTPUT_BYTES:]
    stderr = completed.stderr[-MAX_OUTPUT_BYTES:]
    result = CommandResult(
        argv=command,
        returncode=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=time.monotonic() - started,
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "kein Detail"
        raise DeployError(f"Befehl fehlgeschlagen ({command[0]}): {detail}")
    return result


def ensure_private_directory(path: pathlib.Path) -> pathlib.Path:
    path = path.expanduser()
    if not path.is_absolute():
        raise DeployError(f"Pfad muss absolut sein: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise DeployError(f"Verzeichnis ist nicht vertrauenswürdig: {path}")
    path.chmod(0o700)
    return path


def inspect_private_directory(path: pathlib.Path) -> dict[str, Any]:
    """Project runtime-root trust without mutating or following the root."""
    path = path.expanduser()
    if not path.is_absolute():
        raise DeployError(f"Pfad muss absolut sein: {path}")
    projection: dict[str, Any] = {
        "path": str(path),
        "exists": None,
        "trusted": False,
        "mode": None,
        "error": None,
    }
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        projection["exists"] = False
        return projection
    except OSError as exc:
        projection["error"] = f"inspect-failed:{type(exc).__name__}"
        return projection
    projection["exists"] = True
    projection["mode"] = f"{stat.S_IMODE(metadata.st_mode):04o}"
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        projection["error"] = "untrusted-type"
        return projection
    if metadata.st_uid != os.geteuid():
        projection["error"] = "foreign-owner"
        return projection
    permission_bits = stat.S_IMODE(metadata.st_mode) & 0o777
    if permission_bits != 0o700:
        projection["error"] = "non-private-mode"
        return projection
    projection["trusted"] = True
    return projection


def ensure_source_repo(path: pathlib.Path) -> pathlib.Path:
    path = path.expanduser()
    if not path.is_absolute():
        raise DeployError("Quellrepository muss absolut angegeben werden.")
    result = run_command(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        timeout=15,
    )
    observed = pathlib.Path(result.stdout.strip()).resolve()
    if observed != path.resolve():
        raise DeployError("Quellrepository stimmt nicht mit seinem Git-Wurzelpfad überein.")
    return path.resolve()


def validate_remote_url(value: str) -> str:
    if not value or any(character in value for character in "\n\r\0"):
        raise DeployError("Remote-URL ist leer oder enthält Steuerzeichen.")
    if value.startswith("git@") and ":" in value[4:]:
        return value
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"ssh", "https"} or not parsed.hostname:
        raise DeployError("Nur SSH- und HTTPS-Remotes sind für das Deployment erlaubt.")
    if parsed.username or parsed.password:
        raise DeployError("Remote-URLs mit eingebetteten Zugangsdaten sind verboten.")
    return value


def prepare_deployment_repository(
    source_repo: pathlib.Path,
    state_root: pathlib.Path,
    *,
    remote: str,
) -> tuple[pathlib.Path, list[dict[str, Any]]]:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", remote):
        raise DeployError("Remote-Name ist ungültig.")
    receipts: list[dict[str, Any]] = []
    remote_result = run_command(
        ["git", "-C", str(source_repo), "remote", "get-url", remote],
        timeout=15,
    )
    receipts.append(remote_result.receipt())
    remote_url = validate_remote_url(remote_result.stdout.strip())

    repository = state_root / "repository.git"
    if repository.exists():
        if repository.is_symlink() or not repository.is_dir():
            raise DeployError("Deployment-Repository ist nicht vertrauenswürdig.")
        bare = run_command(
            ["git", "--git-dir", str(repository), "rev-parse", "--is-bare-repository"],
            timeout=15,
        )
        receipts.append(bare.receipt())
        if bare.stdout.strip() != "true":
            raise DeployError("Deployment-Repository ist nicht bare.")
    else:
        initialized = run_command(
            ["git", "init", "--bare", "--quiet", str(repository)],
            timeout=30,
        )
        receipts.append(initialized.receipt())

    existing = run_command(
        ["git", "--git-dir", str(repository), "remote", "get-url", "source"],
        timeout=15,
        check=False,
    )
    receipts.append(existing.receipt())
    if existing.returncode == 0:
        if existing.stdout.strip() != remote_url:
            updated = run_command(
                [
                    "git",
                    "--git-dir",
                    str(repository),
                    "remote",
                    "set-url",
                    "source",
                    remote_url,
                ],
                timeout=15,
            )
            receipts.append(updated.receipt(redact_indexes={6}))
    else:
        added = run_command(
            [
                "git",
                "--git-dir",
                str(repository),
                "remote",
                "add",
                "source",
                remote_url,
            ],
            timeout=15,
        )
        receipts.append(added.receipt(redact_indexes={6}))
    return repository, receipts


def atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    temporary_path = pathlib.Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.chmod(0o600)
        os.replace(temporary_path, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary_path.unlink()


def sha256_path(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(131_072):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_replace_bytes(path: pathlib.Path, payload: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and (path.is_symlink() or not path.is_file()):
        raise DeployError(f"Runtimeziel ist nicht vertrauenswürdig: {path}")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    temporary = pathlib.Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def validate_ui_endpoint(host: str, port: int) -> None:
    if host != DEFAULT_HOST:
        raise DeployError("Version 1 unterstützt als UI-Bind-Adresse nur 127.0.0.1.")
    if not 1024 <= port <= 65535:
        raise DeployError("UI-Port muss zwischen 1024 und 65535 liegen.")


def level_source_runtime_path() -> pathlib.Path:
    runtime_root = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if not runtime_root:
        runtime_root = f"/run/user/{os.getuid()}"
    root = pathlib.Path(os.path.normpath(runtime_root))
    if not root.is_absolute() or str(root) == "/":
        raise DeployError("XDG_RUNTIME_DIR ist kein sicherer absoluter Pfad.")
    return root / LEVEL_OBSERVER_RUNTIME_DIRECTORY / "levels.json"


def environment_file_line(name: str, value: str) -> str:
    if any(character in value for character in "\n\r\0"):
        raise DeployError(f"Ungültiger Laufzeitwert für {name}.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{name}="{escaped}"\n'


def runtime_environment_payload(host: str, port: int) -> bytes:
    validate_ui_endpoint(host, port)
    return "".join(
        [
            environment_file_line("AUDIO_CONTROL_HOST", host),
            environment_file_line("AUDIO_CONTROL_PORT", str(port)),
            environment_file_line("AUDIO_CONTROL_MANAGED_BY", UI_MANAGED_BY),
            environment_file_line(
                "AUDIO_TELEMETRY_LEVEL_SOURCE", str(level_source_runtime_path())
            ),
        ]
    ).encode("utf-8")


def reconcile_runtime_environment(
    path: pathlib.Path,
    *,
    host: str,
    port: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    payload = runtime_environment_payload(host, port)
    expected_sha = hashlib.sha256(payload).hexdigest()
    previous_payload: bytes | None = None
    previous_mode: int | None = None
    if path.exists():
        if path.is_symlink() or not path.is_file():
            raise DeployError(f"UI-Laufzeitkonfiguration ist nicht vertrauenswürdig: {path}")
        previous_payload = path.read_bytes()
        previous_mode = stat.S_IMODE(path.stat().st_mode)
        if (
            hashlib.sha256(previous_payload).hexdigest() == expected_sha
            and previous_mode == 0o600
        ):
            return {
                "path": str(path),
                "changed": False,
                "sha256": expected_sha,
                "mode": "0o600",
                "host": host,
                "port": port,
                "level_source": str(level_source_runtime_path()),
            }, None
    backup = {
        "path": str(path),
        "payload": previous_payload,
        "mode": previous_mode,
    }
    atomic_replace_bytes(path, payload, 0o600)
    return {
        "path": str(path),
        "changed": True,
        "sha256": expected_sha,
        "mode": "0o600",
        "host": host,
        "port": port,
        "level_source": str(level_source_runtime_path()),
    }, backup


def restore_runtime_environment(backup: dict[str, Any] | None) -> None:
    if backup is None:
        return
    destination = pathlib.Path(backup["path"])
    payload = backup["payload"]
    if payload is None:
        with contextlib.suppress(FileNotFoundError):
            destination.unlink()
        return
    atomic_replace_bytes(destination, payload, int(backup["mode"] or 0o600))


def install_release_runtime(
    release: pathlib.Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    present = [relative for relative in RUNTIME_FILES if (release / relative).is_file()]
    if not present:
        return [], []
    if set(present) != set(RUNTIME_FILES):
        missing = sorted(set(RUNTIME_FILES) - set(present))
        raise DeployError(
            "Release enthält einen unvollständigen Deploymechanismus: "
            + ", ".join(missing)
        )

    source_payloads: dict[str, bytes] = {}
    candidates: list[dict[str, Any]] = []
    for relative, (destination, mode) in RUNTIME_FILES.items():
        source = release / relative
        if source.is_symlink() or not source.is_file():
            raise DeployError(f"Runtimequelle ist nicht vertrauenswürdig: {relative}")
        payload = source.read_bytes()
        source_payloads[relative] = payload
        source_sha = hashlib.sha256(payload).hexdigest()
        previous_payload: bytes | None = None
        previous_mode: int | None = None
        if destination.exists():
            if destination.is_symlink() or not destination.is_file():
                raise DeployError(f"Runtimeziel ist nicht vertrauenswürdig: {destination}")
            previous_payload = destination.read_bytes()
            previous_mode = stat.S_IMODE(destination.stat().st_mode)
            if (
                hashlib.sha256(previous_payload).hexdigest() == source_sha
                and previous_mode == mode
            ):
                continue
        candidates.append(
            {
                "relative": relative,
                "destination": destination,
                "mode": mode,
                "payload": payload,
                "sha256": source_sha,
                "previous_payload": previous_payload,
                "previous_mode": previous_mode,
            }
        )

    if not candidates:
        return [], []

    deploy_relative = "scripts/audio_control_deploy.py"
    deploy_source = release / deploy_relative
    try:
        compile(
            source_payloads[deploy_relative].decode("utf-8"),
            str(deploy_source),
            "exec",
        )
    except (SyntaxError, UnicodeDecodeError) as error:
        raise DeployError("Deploymechanismus des Releases ist nicht ausführbar.") from error

    with tempfile.TemporaryDirectory(prefix="audio-control-units-") as directory:
        unit_root = pathlib.Path(directory)
        unit_snapshots: list[pathlib.Path] = []
        for relative, payload in source_payloads.items():
            if not relative.endswith((".service", ".timer")):
                continue
            snapshot = unit_root / pathlib.Path(relative).name
            snapshot.write_bytes(payload)
            snapshot.chmod(0o600)
            unit_snapshots.append(snapshot)
        run_command(
            [
                "systemd-analyze",
                "--user",
                "verify",
                *map(str, unit_snapshots),
            ],
            timeout=30,
        )

    updates: list[dict[str, Any]] = []
    backups: list[dict[str, Any]] = []
    try:
        for candidate in candidates:
            destination = candidate["destination"]
            backups.append(
                {
                    "path": str(destination),
                    "payload": candidate["previous_payload"],
                    "mode": candidate["previous_mode"],
                }
            )
            atomic_replace_bytes(
                destination, candidate["payload"], int(candidate["mode"])
            )
            updates.append(
                {
                    "source": candidate["relative"],
                    "destination": str(destination),
                    "sha256": candidate["sha256"],
                    "mode": oct(int(candidate["mode"])),
                }
            )
    except Exception as error:
        # Once sync() has exposed the candidate through the current pointer,
        # recovery containment must precede every runtime restore. Transfer the
        # complete partial-install state to that outer rollback owner.
        raise ReleaseRuntimeInstallError(
            error,
            updates=updates,
            backups=backups,
        ) from error
    return updates, backups


def restore_release_runtime(backups: list[dict[str, Any]]) -> None:
    for backup in reversed(backups):
        destination = pathlib.Path(backup["path"])
        # The <=100% Dauersong guard is a one-way safety ratchet. A failed
        # Audiozentrale release may roll back application/runtime files, but
        # must never restore the legacy 185% start contract. A forward repair
        # can replace this drop-in; generic rollback cannot remove it.
        if destination == DAUERSONG_HARDENING_DESTINATION:
            continue
        payload = backup["payload"]
        if payload is None:
            with contextlib.suppress(FileNotFoundError):
                destination.unlink()
            continue
        atomic_replace_bytes(destination, payload, int(backup["mode"] or 0o600))


def validate_member_name(name: str) -> tuple[str, ...]:
    candidate = pathlib.PurePosixPath(name)
    if candidate.is_absolute() or not candidate.parts:
        raise DeployError(f"Ungültiger Archivpfad: {name}")
    if any(part in {"", ".", ".."} for part in candidate.parts):
        raise DeployError(f"Unsicherer Archivpfad: {name}")
    return candidate.parts


def copy_exact(source: BinaryIO, destination: pathlib.Path, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(destination, flags, mode & 0o777)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            shutil.copyfileobj(source, handle, length=131_072)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            destination.unlink()
        raise


def extract_commit(repository: pathlib.Path, commit: str, destination: pathlib.Path) -> None:
    process = subprocess.Popen(
        ["git", "--git-dir", str(repository), "archive", "--format=tar", commit],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                parts = validate_member_name(member.name)
                target = destination.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True, mode=member.mode & 0o777)
                    continue
                if not member.isreg():
                    raise DeployError(
                        f"Nicht-regulärer Archiveintrag ist im Deployment verboten: {member.name}"
                    )
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                source = archive.extractfile(member)
                if source is None:
                    raise DeployError(f"Archiveintrag ist nicht lesbar: {member.name}")
                with source:
                    copy_exact(source, target, member.mode)
        stderr = process.stderr.read(MAX_OUTPUT_BYTES).decode(errors="replace")
        returncode = process.wait(timeout=30)
    except Exception:
        process.kill()
        process.wait(timeout=5)
        raise
    if returncode != 0:
        raise DeployError(f"git archive fehlgeschlagen: {stderr.strip()}")


def h2_ingest_release_supported(release: pathlib.Path) -> bool:
    control = release / "scripts" / "audio_control.py"
    if control.is_symlink() or not control.is_file():
        return False
    try:
        return b"h2_material_control" in control.read_bytes()
    except OSError:
        return False


def h2_legacy_migration_budget(root: pathlib.Path) -> dict[str, Any]:
    expanded = root.expanduser()
    result = {
        "library_root": str(expanded),
        "material_count": 0,
        "candidate_file_count": 0,
        "candidate_bytes": 0,
    }
    if not expanded.exists() and not expanded.is_symlink():
        return result
    try:
        root_metadata = expanded.lstat()
    except OSError as exc:
        raise DeployError("H2-Legacy-Bibliothek ist nicht lesbar.") from exc
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        raise DeployError("H2-Legacy-Bibliothek muss ein Verzeichnis ohne Symlink sein.")
    with os.scandir(expanded) as entries:
        for entry in entries:
            if (
                not H2_MATERIAL_ID_RE.fullmatch(entry.name)
                or not entry.is_dir(follow_symlinks=False)
            ):
                continue
            result["material_count"] += 1
            directory = pathlib.Path(entry.path)
            for name, migration_max_bytes in (
                ("manifest.json", H2_LEGACY_MANIFEST_MAX_BYTES),
                ("annotations.json", H2_LEGACY_ANNOTATIONS_MAX_BYTES),
            ):
                path = directory / name
                try:
                    metadata = path.lstat()
                except OSError as exc:
                    raise DeployError(
                        f"H2-Legacy-Metadatei ist nicht lesbar: {path}"
                    ) from exc
                if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                    raise DeployError(
                        f"H2-Legacy-Metadatei ist nicht regulär: {path}"
                    )
                if metadata.st_size > migration_max_bytes:
                    raise DeployError(
                        f"H2-Legacy-Metadatei überschreitet das sichere Migrationslimit: {path}"
                    )
                if metadata.st_size > H2_RUNTIME_METADATA_MAX_BYTES:
                    result["candidate_file_count"] += 1
                    result["candidate_bytes"] += metadata.st_size
    return result


def h2_legacy_migration_timeout_seconds(budget: dict[str, Any]) -> float:
    material_count = budget.get("material_count")
    candidate_file_count = budget.get("candidate_file_count")
    candidate_bytes = budget.get("candidate_bytes")
    if (
        isinstance(material_count, bool)
        or not isinstance(material_count, int)
        or material_count < 0
        or isinstance(candidate_file_count, bool)
        or not isinstance(candidate_file_count, int)
        or candidate_file_count < 0
        or isinstance(candidate_bytes, bool)
        or not isinstance(candidate_bytes, int)
        or candidate_bytes < 0
        or (candidate_file_count == 0) != (candidate_bytes == 0)
    ):
        raise DeployError("H2-Legacy-Migrationsbudget ist ungültig.")
    io_seconds = math.ceil(
        (candidate_bytes * H2_LEGACY_MIGRATION_IO_PASSES)
        / H2_LEGACY_MIGRATION_MIN_IO_BYTES_PER_SECOND
    )
    return float(
        H2_LEGACY_MIGRATION_BASE_TIMEOUT_SECONDS
        + (material_count * H2_LEGACY_MIGRATION_PER_MATERIAL_SECONDS)
        + io_seconds
        + H2_LEGACY_MIGRATION_RUNTIME_MARGIN_SECONDS
        + H2_LEGACY_MIGRATION_PARENT_MARGIN_SECONDS
    )


def extend_systemd_start_timeout(timeout_seconds: float) -> bool:
    notify_socket = os.environ.get("NOTIFY_SOCKET")
    if not notify_socket:
        return False
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise DeployError("Dynamisches systemd-Zeitbudget ist ungültig.")
    address: str | bytes
    if notify_socket.startswith("@"):
        address = b"\0" + notify_socket[1:].encode()
    else:
        address = notify_socket
    payload = (
        "EXTEND_TIMEOUT_USEC="
        f"{math.ceil((timeout_seconds + H2_LEGACY_MIGRATION_NOTIFY_MARGIN_SECONDS) * 1_000_000)}"
    ).encode()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        client.connect(address)
        client.sendall(payload)
    except OSError as exc:
        raise DeployError("systemd-Starttimeout konnte nicht workload-basiert erweitert werden.") from exc
    finally:
        client.close()
    return True


def migrate_h2_legacy_manifests(release: pathlib.Path) -> list[dict[str, Any]]:
    if not h2_ingest_release_supported(release):
        return []
    script = release / "scripts" / "h2_ingest.py"
    receipts: list[dict[str, Any]] = []
    for root in H2_LIBRARY_ROOTS:
        try:
            budget = h2_legacy_migration_budget(root)
            timeout = h2_legacy_migration_timeout_seconds(budget)
            extend_systemd_start_timeout(timeout)
            result = run_command(
                [
                    sys.executable,
                    str(script),
                    "migrate-legacy-manifests",
                    "--launch-only",
                    "--library-root",
                    str(root),
                ],
                cwd=release,
                timeout=timeout,
                check=False,
            )
            receipt = result.receipt()
            receipt["status"] = "scheduled" if result.returncode == 0 else "degraded"
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                if detail:
                    receipt["error"] = detail[-500:]
            receipt["migration_budget"] = budget
            receipt["timeout_seconds"] = timeout
        except DeployError as exc:
            receipt = {
                "kind": "audio_h2_legacy_migration_degraded",
                "library_root": str(root),
                "status": "degraded",
                "error": str(exc)[:500],
            }
        receipts.append(receipt)
    return receipts


def validate_release(release: pathlib.Path) -> list[dict[str, Any]]:
    required = [
        release / "scripts" / "audio_control.py",
        release / "scripts" / "audio_level_observer.py",
        release / "scripts" / "audio_live_telemetry.py",
        release / "scripts" / "qobuz_desktop_recovery.py",
        release / "scripts" / "audio_remote_bridge.py",
        release / "scripts" / "audio_remote_bridge_tailscale.py",
        release / "inventory" / "audiozentrale-remote-bridge.v1.json",
        release / "schemas" / "audiozentrale-remote-bridge.v1.schema.json",
        release / "systemd" / "user" / "audio-remote-bridge-v1.service",
        release / "ui" / "index.html",
        release / "ui" / "app.js",
        release / "ui" / "styles.css",
        release / "ui" / "sw.js",
        release / "ui" / "manifest.webmanifest",
        release / "ui" / "icon-180.png",
        release / "ui" / "icon-192.png",
        release / "ui" / "icon-512.png",
        release / "inventory" / "audiozentrale-ipad-pwa.v1.json",
        release / "schemas" / "audiozentrale-ipad-pwa.v1.schema.json",
        release / "tests" / "test_audio_control.py",
        release / "tests" / "test_audio_level_observer.py",
        release / "tests" / "test_audio_live_telemetry.py",
        release / "tests" / "test_qobuz_desktop_recovery.py",
        release / "tests" / "test_audio_ipad_pwa.py",
        release / "tests" / "test_audio_remote_bridge.py",
    ]
    h2_ingest_supported = h2_ingest_release_supported(release)
    if h2_ingest_supported:
        required.extend(
            [
                release / "scripts" / "h2_ingest.py",
                release / "tests" / "test_h2_ingest.py",
            ]
        )
    qbzd_qconnect_recovery_supported = (
        (release / QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL).is_file()
        and not (release / QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL).is_symlink()
    )
    if qbzd_qconnect_recovery_supported:
        required.extend(
            [
                release / "scripts" / "qbzd_qconnect_recovery.py",
                release / "docs" / "qbzd-qconnect-recovery.md",
                release / "systemd" / "user" / QBZD_QCONNECT_RECOVERY_UNIT,
                release / "tests" / "test_qbzd_qconnect_recovery.py",
            ]
        )
    missing = [str(path.relative_to(release)) for path in required if not path.is_file()]
    if missing:
        raise DeployError("Release ist unvollständig: " + ", ".join(missing))
    checks: list[CommandResult] = [
        run_command(
            [sys.executable, "scripts/audio_control.py", "check"],
            cwd=release,
            timeout=60,
        ),
        run_command(
            [sys.executable, "-m", "unittest", "tests/test_audio_control.py"],
            cwd=release,
            timeout=180,
        ),
        run_command(
            [sys.executable, "scripts/audio_level_observer.py", "check"],
            cwd=release,
            timeout=30,
        ),
        run_command(
            [sys.executable, "scripts/audio_live_telemetry.py", "check"],
            cwd=release,
            timeout=60,
        ),
        run_command(
            [
                sys.executable,
                "-m",
                "unittest",
                "tests/test_audio_level_observer.py",
                "tests/test_audio_live_telemetry.py",
            ],
            cwd=release,
            timeout=180,
        ),
        run_command(
            [sys.executable, "scripts/qobuz_desktop_recovery.py", "check"],
            cwd=release,
            timeout=30,
        ),
        run_command(
            [
                sys.executable,
                "-m",
                "unittest",
                "tests/test_qobuz_desktop_recovery.py",
            ],
            cwd=release,
            timeout=180,
        ),
        run_command(
            [sys.executable, "-m", "unittest", "tests/test_audio_ipad_pwa.py"],
            cwd=release,
            timeout=180,
        ),
        run_command(
            [sys.executable, "scripts/audio_remote_bridge.py", "check"],
            cwd=release,
            timeout=30,
        ),
        run_command(
            [sys.executable, "-m", "unittest", "tests/test_audio_remote_bridge.py"],
            cwd=release,
            timeout=180,
        ),
        run_command(
            [sys.executable, "-m", "compileall", "-q", "scripts", "tests"],
            cwd=release,
            timeout=120,
        ),
    ]
    if h2_ingest_supported:
        checks.append(
            run_command(
                [sys.executable, "-m", "unittest", "tests/test_h2_ingest.py"],
                cwd=release,
                timeout=180,
            )
        )
    if qbzd_qconnect_recovery_supported:
        checks.extend(
            [
                run_command(
                    [sys.executable, "scripts/qbzd_qconnect_recovery.py", "check"],
                    cwd=release,
                    timeout=30,
                ),
                run_command(
                    [
                        sys.executable,
                        "-m",
                        "unittest",
                        "tests/test_qbzd_qconnect_recovery.py",
                    ],
                    cwd=release,
                    timeout=180,
                ),
            ]
        )
    node = shutil.which("node")
    if node:
        checks.append(run_command([node, "--check", "ui/app.js"], cwd=release, timeout=30))
        checks.append(run_command([node, "--check", "ui/sw.js"], cwd=release, timeout=30))
    return [check.receipt() for check in checks]


def release_marker(release: pathlib.Path) -> dict[str, Any]:
    marker = release / ".audio-control-release.json"
    if not marker.is_file() or marker.is_symlink():
        raise DeployError(f"Releasebeleg fehlt: {release}")
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DeployError(f"Releasebeleg ist ungültig: {release}") from error
    if not isinstance(payload, dict):
        raise DeployError(f"Releasebeleg hat falsche Form: {release}")
    return payload


def critical_release_paths(release: pathlib.Path) -> tuple[str, ...]:
    paths = list(BASE_CRITICAL_RELEASE_FILES)
    # Pre-PWA releases predate the sentinel and must remain marker-upgradeable.
    # Once the sentinel exists, every PWA critical file is mandatory.
    if not (release / PWA_RELEASE_SENTINEL).is_file():
        pwa_paths = set(PWA_CRITICAL_RELEASE_FILES)
        paths = [relative for relative in paths if relative not in pwa_paths]
    if not h2_ingest_release_supported(release):
        h2_paths = set(H2_INGEST_CRITICAL_RELEASE_FILES)
        paths = [relative for relative in paths if relative not in h2_paths]
    if not (release / REMOTE_BRIDGE_RELEASE_SENTINEL).is_file():
        remote_bridge_paths = set(REMOTE_BRIDGE_CRITICAL_RELEASE_FILES)
        paths = [relative for relative in paths if relative not in remote_bridge_paths]
    if (release / PROFILE_TRANSITION_RELEASE_SENTINEL).is_file():
        paths.extend(PROFILE_TRANSITION_CRITICAL_RELEASE_FILES)
    if (release / LEVEL_OBSERVER_RELEASE_SENTINEL).is_file():
        paths.extend(LEVEL_OBSERVER_CRITICAL_RELEASE_FILES)
    if (release / RECORDER_BOUND_LEVEL_RELEASE_SENTINEL).is_file():
        paths.extend(RECORDER_BOUND_LEVEL_CRITICAL_RELEASE_FILES)
    if (release / QOBUZ_RECOVERY_RELEASE_SENTINEL).is_file():
        paths.extend(QOBUZ_RECOVERY_CRITICAL_RELEASE_FILES)
    if (release / QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL).is_file():
        paths.extend(QBZD_QCONNECT_RECOVERY_CRITICAL_RELEASE_FILES)
    if (release / PIONEER_RELEASE_SENTINEL).is_file():
        paths.extend(PIONEER_CRITICAL_RELEASE_FILES)
    paths.extend(relative for relative in RUNTIME_FILES if (release / relative).exists())
    return tuple(dict.fromkeys(paths))


def release_hashes(release: pathlib.Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for relative in critical_release_paths(release):
        target = release.joinpath(*validate_member_name(relative))
        if target.is_symlink() or not target.is_file():
            raise DeployError(f"Kritische Releasedatei fehlt oder ist unsicher: {relative}")
        hashes[relative] = sha256_path(target)
    return dict(sorted(hashes.items()))


def release_marker_payload(
    *,
    commit: str,
    created_at_unix: int,
    critical_sha256: dict[str, str],
    upgraded_from_marker_sha256: str | None = None,
) -> dict[str, Any]:
    marker: dict[str, Any] = {
        "schema_version": 2,
        "kind": "audio_control_release",
        "commit": commit,
        "created_at_unix": created_at_unix,
        "critical_sha256": dict(sorted(critical_sha256.items())),
        "index_sha256": critical_sha256["ui/index.html"],
        "app_sha256": critical_sha256["ui/app.js"],
        "styles_sha256": critical_sha256["ui/styles.css"],
    }
    if upgraded_from_marker_sha256 is not None:
        marker["upgraded_at_unix"] = int(time.time())
        marker["upgraded_from_marker_sha256"] = upgraded_from_marker_sha256
    return marker


def verify_recorded_release_marker(
    release: pathlib.Path,
    *,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    marker = release_marker(release)
    if marker.get("kind") != "audio_control_release":
        raise DeployError(f"Releasebeleg hat einen unbekannten Typ: {release}")
    commit = marker.get("commit")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise DeployError(f"Releasebeleg enthält keinen vollständigen Commit: {release}")
    if expected_commit is not None and commit != expected_commit:
        raise DeployError(f"Releasebeleg und erwarteter Commit widersprechen sich: {release}")

    critical = marker.get("critical_sha256")
    if isinstance(critical, dict):
        for relative, expected_hash in critical.items():
            if (
                not isinstance(relative, str)
                or not isinstance(expected_hash, str)
                or not SHA256_RE.fullmatch(expected_hash)
            ):
                raise DeployError(f"Releasebeleg hat ungültige Hashwerte: {release}")
            target = release.joinpath(*validate_member_name(relative))
            if target.is_symlink() or not target.is_file():
                raise DeployError(f"Gebundene Releasedatei fehlt oder ist unsicher: {relative}")
            if sha256_path(target) != expected_hash:
                raise DeployError(f"Releasedatei weicht vom Beleg ab: {relative}")
        return marker

    legacy = {
        "ui/index.html": marker.get("index_sha256"),
        "ui/app.js": marker.get("app_sha256"),
        "ui/styles.css": marker.get("styles_sha256"),
    }
    for relative, expected_hash in legacy.items():
        if not isinstance(expected_hash, str) or not SHA256_RE.fullmatch(expected_hash):
            raise DeployError(f"Legacy-Releasebeleg ist unvollständig: {release}")
        target = release / relative
        if target.is_symlink() or not target.is_file() or sha256_path(target) != expected_hash:
            raise DeployError(f"Legacy-Releasedatei weicht vom Beleg ab: {relative}")
    return marker


def verify_release_marker(
    release: pathlib.Path,
    *,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    marker = verify_recorded_release_marker(release, expected_commit=expected_commit)
    critical = marker.get("critical_sha256")
    if isinstance(critical, dict):
        required = set(critical_release_paths(release))
        missing = sorted(required - set(critical))
        unexpected = sorted(set(critical) - required)
        if missing:
            raise DeployError("Releasebeleg ist unvollständig: " + ", ".join(missing))
        if unexpected:
            raise DeployError(
                "Releasebeleg enthält unerwartete kritische Pfade: "
                + ", ".join(unexpected)
            )
    return marker


def current_release_target(
    deploy_root: pathlib.Path,
) -> tuple[str, pathlib.Path] | None:
    current = deploy_root / "current"
    if not current.exists() and not current.is_symlink():
        return None
    if not current.is_symlink():
        raise DeployError("Deploymentzeiger ist kein symbolischer Link.")
    target = pathlib.PurePosixPath(os.readlink(current))
    if target.is_absolute() or len(target.parts) != 2 or target.parts[0] != "releases":
        raise DeployError("Deploymentzeiger verweist nicht auf einen gebundenen Release.")
    commit = target.parts[1]
    if not COMMIT_RE.fullmatch(commit):
        raise DeployError("Deploymentzeiger enthält keinen vollständigen Commit.")
    release = deploy_root / "releases" / commit
    if release.is_symlink() or not release.is_dir():
        raise DeployError("Deploymentzeiger verweist nicht auf ein vertrauenswürdiges Release.")
    return commit, release


def read_regular_file_snapshot(path: pathlib.Path) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise DeployError(f"Kritische Releasedatei ist nicht sicher lesbar: {path}") from error
    with os.fdopen(descriptor, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise DeployError(f"Kritische Releasedatei ist nicht regulär: {path}")
        return handle.read()


def git_blob_oid(payload: bytes, object_format: str) -> str:
    if object_format != "sha1":
        raise DeployError(f"Nicht unterstütztes Git-Objektformat: {object_format}")
    framed = f"blob {len(payload)}\0".encode("ascii") + payload
    return hashlib.sha1(framed, usedforsecurity=False).hexdigest()


def upgrade_current_release_marker(
    repository: pathlib.Path,
    deploy_root: pathlib.Path,
) -> dict[str, Any]:
    current = current_release_target(deploy_root)
    if current is None:
        return {"changed": False, "reason": "no-current-release"}
    commit, release = current
    marker = verify_recorded_release_marker(release, expected_commit=commit)
    required_paths = critical_release_paths(release)
    critical = marker.get("critical_sha256")
    if isinstance(critical, dict) and set(required_paths) == set(critical):
        verify_release_marker(release, expected_commit=commit)
        return {"changed": False, "commit": commit, "reason": "marker-current"}

    created_at = marker.get("created_at_unix")
    if not isinstance(created_at, int) or created_at < 0:
        raise DeployError("Releasebeleg enthält keinen gültigen Erzeugungszeitpunkt.")
    marker_path = release / ".audio-control-release.json"
    previous_payload = read_regular_file_snapshot(marker_path)
    previous_sha256 = hashlib.sha256(previous_payload).hexdigest()
    previous_mode = stat.S_IMODE(marker_path.stat().st_mode)

    format_result = run_command(
        ["git", "--git-dir", str(repository), "rev-parse", "--show-object-format"],
        timeout=15,
    )
    object_format = format_result.stdout.strip()
    if object_format != "sha1":
        raise DeployError("Deployment-Repository verwendet nicht das erwartete SHA-1-Format.")

    bound_hashes: dict[str, str] = {}
    bindings: list[dict[str, Any]] = []
    git_receipts = [format_result.receipt()]
    for relative in required_paths:
        target = release.joinpath(*validate_member_name(relative))
        payload = read_regular_file_snapshot(target)
        expected_result = run_command(
            [
                "git",
                "--git-dir",
                str(repository),
                "rev-parse",
                "--verify",
                f"{commit}:{relative}",
            ],
            timeout=15,
        )
        git_receipts.append(expected_result.receipt())
        expected_oid = expected_result.stdout.strip()
        observed_oid = git_blob_oid(payload, object_format)
        if not OBJECT_ID_RE.fullmatch(expected_oid) or expected_oid != observed_oid:
            raise DeployError(
                f"Releasedatei ist nicht an den erwarteten Git-Blob gebunden: {relative}"
            )
        payload_sha256 = hashlib.sha256(payload).hexdigest()
        bound_hashes[relative] = payload_sha256
        bindings.append(
            {
                "path": relative,
                "git_blob_oid": observed_oid,
                "sha256": payload_sha256,
            }
        )

    upgraded = release_marker_payload(
        commit=commit,
        created_at_unix=created_at,
        critical_sha256=bound_hashes,
        upgraded_from_marker_sha256=previous_sha256,
    )
    try:
        atomic_write_json(marker_path, upgraded)
        verified = verify_release_marker(release, expected_commit=commit)
    except Exception:
        atomic_replace_bytes(marker_path, previous_payload, previous_mode)
        raise
    return {
        "changed": True,
        "commit": commit,
        "previous_marker_sha256": previous_sha256,
        "marker_sha256": sha256_path(marker_path),
        "critical_file_count": len(bindings),
        "bindings": bindings,
        "git": git_receipts,
        "schema_version": verified.get("schema_version"),
    }

def prune_releases(
    deploy_root: pathlib.Path,
    *,
    current_commit: str,
    keep: int = DEFAULT_RELEASE_RETENTION,
) -> dict[str, Any]:
    releases = deploy_root / "releases"
    candidates: list[tuple[int, str, pathlib.Path]] = []
    warnings: list[str] = []
    if not releases.is_dir() or releases.is_symlink():
        return {"keep": keep, "removed": [], "warnings": ["release-root-unavailable"]}
    for child in releases.iterdir():
        if child.is_symlink() or not child.is_dir() or not COMMIT_RE.fullmatch(child.name):
            warnings.append(f"übersprungen:{child.name}")
            continue
        try:
            marker = verify_release_marker(child, expected_commit=child.name)
            created_at = marker.get("created_at_unix")
            if not isinstance(created_at, int):
                created_at = int(child.stat().st_mtime)
            candidates.append((created_at, child.name, child))
        except (DeployError, OSError) as error:
            warnings.append(f"ungültig:{child.name}:{error}")
    candidates.sort(reverse=True)
    protected = {current_commit}
    for _created_at, commit, _path in candidates:
        if len(protected) >= max(1, keep):
            break
        protected.add(commit)
    removed: list[str] = []
    for _created_at, commit, path in candidates:
        if commit in protected:
            continue
        try:
            shutil.rmtree(path)
            removed.append(commit)
        except OSError as error:
            warnings.append(f"cleanup-fehlgeschlagen:{commit}:{error}")
    return {"keep": max(1, keep), "removed": removed, "warnings": warnings}


def read_current_commit(deploy_root: pathlib.Path) -> str | None:
    current = current_release_target(deploy_root)
    if current is None:
        return None
    commit, release = current
    verify_release_marker(release, expected_commit=commit)
    return commit


def switch_current(deploy_root: pathlib.Path, commit: str) -> None:
    current = deploy_root / "current"
    temporary = deploy_root / f".current-{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    os.symlink(str(pathlib.Path("releases") / commit), temporary)
    os.replace(temporary, current)


def remove_current(deploy_root: pathlib.Path) -> None:
    current = deploy_root / "current"
    if current.is_symlink():
        current.unlink()


def service_command(action: str, unit: str, *, check: bool = True) -> CommandResult:
    return run_command(
        ["systemctl", "--user", action, unit],
        timeout=30,
        check=check,
    )


def activate_service(unit: str) -> list[dict[str, Any]]:
    results = [
        run_command(["systemctl", "--user", "daemon-reload"], timeout=30),
        service_command("stop", unit),
        service_command("reset-failed", unit, check=False),
        service_command("start", unit),
    ]
    return [result.receipt() for result in results]


def stop_service(unit: str) -> None:
    service_command("stop", unit, check=False)


def release_supports_remote_bridge(release: pathlib.Path) -> bool:
    sentinel = release / REMOTE_BRIDGE_RELEASE_SENTINEL
    return sentinel.is_file() and not sentinel.is_symlink()


def release_supports_qobuz_recovery(release: pathlib.Path) -> bool:
    sentinel = release / QOBUZ_RECOVERY_RELEASE_SENTINEL
    return sentinel.is_file() and not sentinel.is_symlink()


def release_supports_qbzd_qconnect_recovery(release: pathlib.Path) -> bool:
    sentinel = release / QBZD_QCONNECT_RECOVERY_RELEASE_SENTINEL
    return sentinel.is_file() and not sentinel.is_symlink()


def read_service_activity_raw(unit: str) -> dict[str, Any]:
    result = run_command(
        [
            "systemctl",
            "--user",
            "show",
            unit,
            "--no-pager",
            "--property=LoadState",
            "--property=ActiveState",
            "--property=SubState",
        ],
        timeout=15,
        check=False,
    )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    load_state = values.get("LoadState", "")
    if load_state == "not-found":
        return {
            "unit": unit,
            "active": False,
            "active_state": "not-found",
            "sub_state": values.get("SubState", "dead"),
            "load_state": load_state,
            "readback": result.receipt(),
        }
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "kein Detail"
        raise DeployError(f"Dienstzustand von {unit} ist nicht lesbar: {detail}")
    if load_state != "loaded":
        raise DeployError(f"Dienst {unit} ist nicht geladen: {load_state!r}.")
    active_state = values.get("ActiveState", "")
    sub_state = values.get("SubState", "")
    if not active_state or not sub_state:
        raise DeployError(f"Dienstzustand von {unit} ist unvollständig.")
    return {
        "unit": unit,
        "active": active_state == "active",
        "active_state": active_state,
        "sub_state": sub_state,
        "load_state": load_state,
        "readback": result.receipt(),
    }


def read_service_activity(unit: str) -> dict[str, Any]:
    activity = read_service_activity_raw(unit)
    active_state = activity["active_state"]
    if active_state == "not-found":
        return activity
    if active_state not in {"active", "inactive", "failed"}:
        raise DeployError(
            f"Dienst {unit} befindet sich in einem nicht stabilen Zustand: {active_state!r}"
        )
    return activity


def converge_qobuz_recovery(
    release: pathlib.Path,
    *,
    restart: bool = False,
) -> dict[str, Any]:
    if not release_supports_qobuz_recovery(release):
        return {
            "unit": QOBUZ_RECOVERY_UNIT,
            "supported": False,
            "active": False,
            "active_state": "not-applicable",
            "activation": [],
        }
    before = read_service_activity(QOBUZ_RECOVERY_UNIT)
    if before["load_state"] != "loaded":
        raise DeployError("Qobuz-Recovery-Unit ist nicht installiert.")
    activation: list[dict[str, Any]] = []
    action = "restart" if before["active"] and restart else None
    if not before["active"]:
        action = "start"
    if action is not None:
        activation.append(service_command(action, QOBUZ_RECOVERY_UNIT).receipt())
    after = read_service_activity(QOBUZ_RECOVERY_UNIT)
    if after["load_state"] != "loaded" or not after["active"]:
        raise DeployError("Qobuz-Recovery-Unit ist nach Konvergenz nicht aktiv.")
    return {
        "unit": QOBUZ_RECOVERY_UNIT,
        "supported": True,
        "before": before,
        "activation": activation,
        "after": after,
        "active": True,
        "active_state": after["active_state"],
    }


def converge_qbzd_qconnect_recovery(
    release: pathlib.Path,
    *,
    restart: bool = False,
) -> dict[str, Any]:
    if not release_supports_qbzd_qconnect_recovery(release):
        return {
            "unit": QBZD_QCONNECT_RECOVERY_UNIT,
            "supported": False,
            "active": False,
            "active_state": "not-applicable",
            "activation": [],
        }
    before = read_service_activity(QBZD_QCONNECT_RECOVERY_UNIT)
    if before["load_state"] != "loaded":
        raise DeployError("QBZD-QConnect-Recovery-Unit ist nicht installiert.")
    activation: list[dict[str, Any]] = []
    action = "restart" if before["active"] and restart else None
    if not before["active"]:
        action = "start"
    if action is not None:
        activation.append(
            service_command(action, QBZD_QCONNECT_RECOVERY_UNIT).receipt()
        )
    after = read_service_activity(QBZD_QCONNECT_RECOVERY_UNIT)
    if after["load_state"] != "loaded" or not after["active"]:
        raise DeployError("QBZD-QConnect-Recovery-Unit ist nach Konvergenz nicht aktiv.")
    return {
        "unit": QBZD_QCONNECT_RECOVERY_UNIT,
        "supported": True,
        "before": before,
        "activation": activation,
        "after": after,
        "active": True,
        "active_state": after["active_state"],
    }


def stop_qobuz_recovery_for_rollback(
    *, sleeper: Callable[[float], None] = time.sleep
) -> list[dict[str, Any]]:
    before = read_service_activity_raw(QOBUZ_RECOVERY_UNIT)
    receipts = [before["readback"]]
    if before["load_state"] == "not-found":
        return receipts
    receipts.append(service_command("stop", QOBUZ_RECOVERY_UNIT).receipt())
    for attempt in range(SERVICE_STOP_READBACK_ATTEMPTS):
        after = read_service_activity_raw(QOBUZ_RECOVERY_UNIT)
        receipts.append(after["readback"])
        if after["load_state"] == "not-found" or (
            after["active_state"] == "inactive" and after["sub_state"] == "dead"
        ):
            return receipts
        if attempt + 1 < SERVICE_STOP_READBACK_ATTEMPTS:
            sleeper(SERVICE_STOP_READBACK_INTERVAL_SECONDS)
    raise DeployError("Rollback konnte Qobuz-Recovery nicht sicher stoppen.")


def stop_qbzd_qconnect_recovery_for_rollback(
    *, sleeper: Callable[[float], None] = time.sleep
) -> list[dict[str, Any]]:
    before = read_service_activity_raw(QBZD_QCONNECT_RECOVERY_UNIT)
    receipts = [before["readback"]]
    if before["load_state"] == "not-found":
        return receipts
    receipts.append(
        service_command("stop", QBZD_QCONNECT_RECOVERY_UNIT).receipt()
    )
    for attempt in range(SERVICE_STOP_READBACK_ATTEMPTS):
        after = read_service_activity_raw(QBZD_QCONNECT_RECOVERY_UNIT)
        receipts.append(after["readback"])
        if after["load_state"] == "not-found" or (
            after["active_state"] == "inactive" and after["sub_state"] == "dead"
        ):
            return receipts
        if attempt + 1 < SERVICE_STOP_READBACK_ATTEMPTS:
            sleeper(SERVICE_STOP_READBACK_INTERVAL_SECONDS)
    raise DeployError("Rollback konnte QBZD-QConnect-Recovery nicht sicher stoppen.")


def prepare_qbzd_qconnect_recovery_state_for_rollback(
    release: pathlib.Path,
) -> dict[str, Any]:
    script = release / "scripts" / "qbzd_qconnect_recovery.py"
    if not script.is_file() or script.is_symlink():
        raise DeployError(
            "Rollback kann den QBZD-QConnect-State nicht vorbereiten: "
            "Recovery-Skript fehlt im Kandidaten-Release."
        )
    result = run_command(
        [
            "systemd-run",
            "--user",
            "--wait",
            "--pipe",
            "--collect",
            "--quiet",
            "--property=Type=exec",
            f"--property=StateDirectory={QBZD_QCONNECT_RECOVERY_STATE_DIRECTORY}",
            "--property=StateDirectoryMode=0700",
            "--property=RuntimeMaxSec=50s",
            sys.executable,
            str(script),
            "prepare-rollback",
        ],
        timeout=60,
    )
    return result.receipt()


def release_file_changed(
    previous_release: pathlib.Path | None,
    release: pathlib.Path,
    relative: str,
) -> bool:
    previous_file = previous_release / relative if previous_release is not None else None
    candidate_file = release / relative
    return (
        previous_file is None
        or not previous_file.is_file()
        or sha256_path(previous_file) != sha256_path(candidate_file)
    )


REMOTE_BRIDGE_EFFECT_SCOPE = [
    "whale:start",
    "whale:mode",
    "whale:stop",
    "recording:plan",
    "recording:prepare",
    "recording:start",
    "recording:stop",
    "recording:recover",
    "recording:categorize",
    "recording:trash",
    "recording:restore",
    "h2:import",
    "h2:annotate",
]
REMOTE_BRIDGE_EFFECT_EXCLUSIONS = [
    "profiles",
    "routing",
    "devices",
    "system",
    "h2:delete-source",
]


def remote_bridge_health_error(marker: str, payload: Any) -> str | None:
    if marker != "read-only-v1":
        return f"Bridge-Marker ist {marker!r}"
    if not isinstance(payload, dict):
        return "Bridge-Healthantwort hat falsche Form"
    if payload.get("kind") != "audio_remote_bridge_health":
        return "Bridge-Healthantwort hat falsche Identität"
    if payload.get("status") != "serving":
        return "Bridge meldet keinen Serving-Zustand"
    if payload.get("projection") != "read-only-plus-scoped-actions":
        return "Bridge meldet nicht die scoped-action Projektion"
    if payload.get("effect_authority") is not True:
        return "Bridge meldet keine scoped Effekt-Autorität"
    if payload.get("effect_scope") != REMOTE_BRIDGE_EFFECT_SCOPE:
        return "Bridge meldet einen falschen Remote-Effektumfang"
    if payload.get("effect_exclusions") != REMOTE_BRIDGE_EFFECT_EXCLUSIONS:
        return "Bridge meldet falsche Remote-Effektausschlüsse"
    if payload.get("allowed_methods") != ["GET", "HEAD", "POST"]:
        return "Bridge meldet einen falschen Methodenvertrag"
    remote_action = payload.get("remote_action")
    if not isinstance(remote_action, dict):
        return "Bridge meldet keinen Remote-Aktionsvertrag"
    expected_remote_action = {
        "session_route": "/bridge/v1/session",
        "action_route": "/bridge/v1/actions/whale",
        "recording_action_route": "/bridge/v1/actions/recording",
        "h2_action_route": "/bridge/v1/actions/h2",
        "session_ttl_seconds": 900,
        "token_header": "X-Audio-Bridge-Session",
        "backend_token_exposed": False,
        "tailscale_identity_required": True,
        "session_identity_bound": True,
    }
    for key, expected in expected_remote_action.items():
        if remote_action.get(key) != expected:
            return f"Bridge meldet einen falschen Remote-Aktionswert: {key}"
    backend = payload.get("backend")
    if not isinstance(backend, dict) or backend.get("remote_exposure") is not False:
        return "Bridge meldet unerwartete Backend-Exposition"
    return None


def verify_remote_bridge(
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    attempts: int = 40,
) -> dict[str, Any]:
    last_error = "noch keine Antwort"
    for _attempt in range(attempts):
        connection = http.client.HTTPConnection(host, port, timeout=3)
        try:
            connection.request(
                "GET",
                "/bridge/v1/health",
                headers={"Host": f"{host}:{port}"},
            )
            response = connection.getresponse()
            body = response.read(MAX_STATIC_BYTES + 1)
            if len(body) > MAX_STATIC_BYTES:
                last_error = "Bridge-Healthantwort ist zu groß"
                continue
            marker = response.getheader("X-Audio-Remote-Bridge", "")
            if response.status != 200:
                last_error = f"Bridge-Healthstatus {response.status}"
                continue
            payload = json.loads(body.decode("utf-8"))
            contract_error = remote_bridge_health_error(marker, payload)
            if contract_error is not None:
                last_error = contract_error
                continue
            return {
                "url": f"http://{host}:{port}/bridge/v1/health",
                "marker": marker,
                "health": payload,
            }
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            last_error = str(error)
        finally:
            connection.close()
        time.sleep(0.25)
    raise DeployError(f"Remote-Bridge ist nicht gesund: {last_error}")


def restart_remote_bridge() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    restart = service_command("restart", REMOTE_BRIDGE_UNIT)
    activity = read_service_activity(REMOTE_BRIDGE_UNIT)
    if not activity["active"]:
        raise DeployError("Remote-Bridge ist nach Restart nicht aktiv.")
    health = verify_remote_bridge()
    return [restart.receipt()], activity, health


def fetch_bytes(host: str, port: int, path: str) -> tuple[int, bytes, str]:
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", path, headers={"Host": f"{host}:{port}"})
        response = connection.getresponse()
        body = response.read(MAX_STATIC_BYTES + 1)
        if len(body) > MAX_STATIC_BYTES:
            raise DeployError(f"HTTP-Antwort ist zu groß: {path}")
        return response.status, body, response.getheader("Content-Type", "")
    finally:
        connection.close()


def verify_service(
    release: pathlib.Path,
    *,
    host: str,
    port: int,
    attempts: int = 40,
) -> dict[str, Any]:
    marker = verify_release_marker(release)
    expected_commit = marker["commit"]
    expected_static = {
        endpoint: {
            "sha256": sha256_path(release / relative),
            "content_types": content_types,
        }
        for endpoint, relative, content_types in STATIC_ENDPOINTS
    }
    last_error = "noch keine Antwort"
    for _attempt in range(attempts):
        try:
            observed: dict[str, str] = {}
            mismatch: str | None = None
            for endpoint, contract in expected_static.items():
                status, body, content_type = fetch_bytes(host, port, endpoint)
                actual = hashlib.sha256(body).hexdigest()
                observed[endpoint] = actual
                if status != 200:
                    mismatch = f"{endpoint}: HTTP {status}"
                    break
                if actual != contract["sha256"]:
                    mismatch = f"{endpoint}: Hash {actual}"
                    break
                if not any(
                    content_type.startswith(expected_type)
                    for expected_type in contract["content_types"]
                ):
                    mismatch = f"{endpoint}: Typ {content_type}"
                    break
            if mismatch is not None:
                last_error = mismatch
            else:
                health_status, health_body, _health_type = fetch_bytes(
                    host, port, "/api/v1/health"
                )
                if health_status != 200:
                    last_error = f"Healthstatus {health_status}"
                else:
                    health = json.loads(health_body.decode("utf-8"))
                    if not isinstance(health, dict):
                        last_error = "Healthantwort hat falsche Form"
                    elif health.get("status") != "serving":
                        last_error = f"Healthstatus ist {health.get('status')!r}"
                    elif health.get("authority") != "local-backend":
                        last_error = "Healthantwort stammt nicht vom lokalen Backend"
                    elif health.get("runtime_head") != expected_commit:
                        last_error = (
                            "Healthrevision ist "
                            f"{health.get('runtime_head')!r} statt {expected_commit}"
                        )
                    else:
                        return {
                            "url": f"http://{host}:{port}/",
                            "static_sha256": observed,
                            "health": health,
                        }
        except (OSError, DeployError, UnicodeDecodeError, json.JSONDecodeError) as error:
            last_error = str(error)
        time.sleep(0.25)
    raise DeployError(f"Dienst bestätigt den erwarteten Release nicht: {last_error}")

def prepare_release(
    repository: pathlib.Path,
    deploy_root: pathlib.Path,
    commit: str,
) -> tuple[pathlib.Path, list[dict[str, Any]], bool]:
    releases = deploy_root / "releases"
    releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    release = releases / commit
    if release.exists():
        if release.is_symlink() or not release.is_dir():
            raise DeployError(f"Releasepfad ist nicht vertrauenswürdig: {release}")
        verify_release_marker(release, expected_commit=commit)
        return release, [], False

    temporary = pathlib.Path(
        tempfile.mkdtemp(prefix=f".{commit}.", dir=str(releases))
    )
    try:
        extract_commit(repository, commit, temporary)
        checks = validate_release(temporary)
        critical_sha256 = release_hashes(temporary)
        marker = release_marker_payload(
            commit=commit,
            created_at_unix=int(time.time()),
            critical_sha256=critical_sha256,
        )
        atomic_write_json(temporary / ".audio-control-release.json", marker)
        os.replace(temporary, release)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return release, checks, True


def resolve_target(
    repository: pathlib.Path,
    *,
    branch: str,
) -> tuple[str, list[dict[str, Any]]]:
    branch_check = run_command(
        ["git", "check-ref-format", "--branch", branch],
        timeout=15,
    )
    fetch = run_command(
        [
            "git",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.ssh.allow=always",
            "-c",
            "protocol.https.allow=always",
            "--git-dir",
            str(repository),
            "fetch",
            "--quiet",
            "--no-tags",
            "--prune",
            "--no-write-fetch-head",
            "source",
            f"+refs/heads/{branch}:refs/audio-deploy/target",
        ],
        timeout=90,
    )
    revision = run_command(
        [
            "git",
            "--git-dir",
            str(repository),
            "rev-parse",
            "--verify",
            "refs/audio-deploy/target^{commit}",
        ],
        timeout=15,
    )
    commit = revision.stdout.strip()
    if not COMMIT_RE.fullmatch(commit):
        raise DeployError("Remoteziel lieferte keinen vollständigen Commit.")
    return commit, [
        branch_check.receipt(),
        fetch.receipt(),
        revision.receipt(),
    ]

def sync(args: argparse.Namespace) -> dict[str, Any]:
    args.deploy_root, args.state_root = validate_runtime_roots(
        args.deploy_root, args.state_root
    )
    validate_ui_endpoint(args.host, args.port)
    source_repo = ensure_source_repo(args.source_repo)
    deploy_root = ensure_private_directory(args.deploy_root)
    state_root = ensure_private_directory(args.state_root)
    lock_path = state_root / "deploy.lock"
    lock_descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(lock_descriptor, "r+") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        repository, repository_receipts = prepare_deployment_repository(
            source_repo,
            state_root,
            remote=args.remote,
        )
        commit, target_receipts = resolve_target(
            repository,
            branch=args.branch,
        )
        git_receipts = repository_receipts + target_receipts
        if args.expected_commit and commit != args.expected_commit:
            raise DeployError(
                f"Remoteziel {commit} entspricht nicht dem erwarteten Commit "
                f"{args.expected_commit}."
            )
        marker_upgrade = upgrade_current_release_marker(repository, deploy_root)
        previous = read_current_commit(deploy_root)
        previous_release = (
            deploy_root / "releases" / previous if previous is not None else None
        )
        bridge_before: dict[str, Any] = {
            "unit": REMOTE_BRIDGE_UNIT,
            "supported": False,
            "active": False,
            "active_state": "not-applicable",
        }
        if previous_release is not None:
            if release_supports_remote_bridge(previous_release):
                bridge_before = {
                    "supported": True,
                    **read_service_activity(REMOTE_BRIDGE_UNIT),
                }
        release, validation_receipts, created = prepare_release(
            repository, deploy_root, commit
        )
        if bridge_before["active"] and not release_supports_remote_bridge(release):
            raise DeployError(
                "Aktiver Remote-Bridge blockiert den Wechsel auf einen Release ohne Bridgevertrag."
            )
        changed = previous != commit
        qobuz_recovery_script_changed = (
            changed
            and release_supports_qobuz_recovery(release)
            and release_file_changed(
                previous_release,
                release,
                "scripts/qobuz_desktop_recovery.py",
            )
        )
        runtime_updates: list[dict[str, Any]] = []
        runtime_backups: list[dict[str, Any]] = []
        runtime_activation: list[dict[str, Any]] = []
        runtime_environment: dict[str, Any] = {}
        runtime_environment_backup: dict[str, Any] | None = None
        service_receipts: list[dict[str, Any]] = []
        h2_legacy_manifest_migration: list[dict[str, Any]] = []
        service_activation_attempted = False
        bridge_activation_receipts: list[dict[str, Any]] = []
        bridge_activity_after: dict[str, Any] | None = None
        bridge_health: dict[str, Any] | None = None
        bridge_activation_attempted = False
        bridge_restart_required = False
        runtime_unit_changed = False
        qobuz_recovery_unit_updated = False
        qbzd_qconnect_recovery_unit_updated = False
        # Arm rollback containment before the current pointer can expose any
        # candidate recovery code to an already loaded, auto-restarting unit.
        qobuz_recovery_candidate_exposed = release_supports_qobuz_recovery(release)
        qbzd_qconnect_recovery_candidate_exposed = (
            release_supports_qbzd_qconnect_recovery(release)
        )
        qobuz_recovery: dict[str, Any] = {
            "unit": QOBUZ_RECOVERY_UNIT,
            "supported": False,
            "active": False,
            "active_state": "not-applicable",
            "activation": [],
        }
        qbzd_qconnect_recovery: dict[str, Any] = {
            "unit": QBZD_QCONNECT_RECOVERY_UNIT,
            "supported": False,
            "active": False,
            "active_state": "not-applicable",
            "activation": [],
        }
        timer_updated = False
        retention: dict[str, Any] = {"keep": DEFAULT_RELEASE_RETENTION, "removed": [], "warnings": []}
        try:
            if changed:
                switch_current(deploy_root, commit)
            runtime_environment, runtime_environment_backup = reconcile_runtime_environment(
                UI_RUNTIME_ENV,
                host=args.host,
                port=args.port,
            )
            try:
                runtime_updates, runtime_backups = install_release_runtime(release)
            except ReleaseRuntimeInstallError as error:
                runtime_updates = error.updates
                runtime_backups = error.backups
                raise
            updated_sources = {update["source"] for update in runtime_updates}
            runtime_unit_changed = any(
                source.startswith("systemd/user/")
                for source in updated_sources
            )
            ui_unit_updated = (
                "systemd/user/audio-control-ui-v1.service" in updated_sources
            )
            level_observer_unit_updated = (
                f"systemd/user/{LEVEL_OBSERVER_UNIT}" in updated_sources
            )
            qobuz_recovery_unit_updated = (
                f"systemd/user/{QOBUZ_RECOVERY_UNIT}" in updated_sources
            )
            qbzd_qconnect_recovery_unit_updated = (
                f"systemd/user/{QBZD_QCONNECT_RECOVERY_UNIT}" in updated_sources
            )
            bridge_unit_updated = (
                "systemd/user/audio-remote-bridge-v1.service" in updated_sources
            )
            bridge_restart_required = bool(bridge_before["active"]) and (
                changed or bridge_unit_updated
            )
            timer_updated = "systemd/user/audio-control-deploy.timer" in updated_sources
            if h2_ingest_release_supported(release):
                h2_legacy_manifest_migration = migrate_h2_legacy_manifests(release)
            restart_required = (
                changed
                or bool(runtime_environment.get("changed"))
                or ui_unit_updated
                or level_observer_unit_updated
                or qobuz_recovery_unit_updated
                or qbzd_qconnect_recovery_unit_updated
            )
            if restart_required:
                service_activation_attempted = True
                service_receipts = activate_service(args.unit)
                service = verify_service(
                    release,
                    host=args.host,
                    port=args.port,
                )
            else:
                if runtime_unit_changed:
                    runtime_activation.append(
                        run_command(
                            ["systemctl", "--user", "daemon-reload"],
                            timeout=30,
                        ).receipt()
                    )
                try:
                    service = verify_service(
                        release,
                        host=args.host,
                        port=args.port,
                        attempts=2,
                    )
                except DeployError:
                    service_activation_attempted = True
                    service_receipts = activate_service(args.unit)
                    service = verify_service(
                        release,
                        host=args.host,
                        port=args.port,
                    )
            qobuz_recovery = converge_qobuz_recovery(
                release,
                restart=(
                    qobuz_recovery_script_changed or qobuz_recovery_unit_updated
                ),
            )
            qbzd_qconnect_recovery = converge_qbzd_qconnect_recovery(
                release,
                restart=qbzd_qconnect_recovery_unit_updated,
            )
            if timer_updated:
                runtime_activation.append(
                    run_command(
                        ["systemctl", "--user", "restart", "audio-control-deploy.timer"],
                        timeout=30,
                    ).receipt()
                )
            if bridge_restart_required:
                bridge_activation_attempted = True
                (
                    bridge_activation_receipts,
                    bridge_activity_after,
                    bridge_health,
                ) = restart_remote_bridge()
            retention = prune_releases(deploy_root, current_commit=commit)
        except Exception as deployment_error:
            # Never restore/remove a failed release while one of its recovery
            # processes may still be executing candidate code.
            if qbzd_qconnect_recovery_candidate_exposed:
                try:
                    stop_qbzd_qconnect_recovery_for_rollback()
                except Exception as error:
                    raise DeployError(
                        "Deployment fehlgeschlagen und QBZD-QConnect-Recovery "
                        f"konnte vor dem Rollback nicht gestoppt werden: {error}"
                    ) from deployment_error
                try:
                    prepare_qbzd_qconnect_recovery_state_for_rollback(release)
                except Exception as error:
                    raise DeployError(
                        "Deployment fehlgeschlagen und der QBZD-QConnect-State "
                        f"konnte nicht rollback-kompatibel vorbereitet werden: {error}"
                    ) from deployment_error
            if qobuz_recovery_candidate_exposed:
                try:
                    stop_qobuz_recovery_for_rollback()
                except Exception as error:
                    raise DeployError(
                        f"Deployment fehlgeschlagen und Qobuz-Recovery konnte "
                        f"vor dem Rollback nicht gestoppt werden: {error}"
                    ) from deployment_error

            rollback_errors: list[str] = []
            if runtime_backups:
                try:
                    restore_release_runtime(runtime_backups)
                except Exception as error:
                    rollback_errors.append(f"runtime-files:{error}")
                if runtime_unit_changed:
                    try:
                        run_command(
                            ["systemctl", "--user", "daemon-reload"],
                            timeout=30,
                        )
                    except Exception as error:
                        rollback_errors.append(f"daemon-reload:{error}")
                if timer_updated:
                    try:
                        run_command(
                            [
                                "systemctl",
                                "--user",
                                "restart",
                                "audio-control-deploy.timer",
                            ],
                            timeout=30,
                        )
                    except Exception as error:
                        rollback_errors.append(f"deploy-timer:{error}")
            try:
                restore_runtime_environment(runtime_environment_backup)
            except Exception as error:
                rollback_errors.append(f"runtime-environment:{error}")
            rollback_release: pathlib.Path | None = None
            rollback_ui_available = False
            rollback_recovery_required = qobuz_recovery_candidate_exposed
            rollback_qbzd_qconnect_recovery_required = (
                qbzd_qconnect_recovery_candidate_exposed
            )
            if changed:
                if previous:
                    try:
                        switch_current(deploy_root, previous)
                        rollback_release = previous_release
                    except Exception as error:
                        rollback_errors.append(f"release-pointer:{error}")
                    if rollback_release is not None:
                        try:
                            activate_service(args.unit)
                            rollback_ui_available = True
                            rollback_recovery_required = True
                            rollback_qbzd_qconnect_recovery_required = True
                        except Exception as error:
                            rollback_errors.append(f"ui-service:{error}")
                else:
                    try:
                        remove_current(deploy_root)
                        stop_service(args.unit)
                    except Exception as error:
                        rollback_errors.append(f"ui-removal:{error}")
            elif runtime_environment_backup is not None or service_activation_attempted:
                try:
                    activate_service(args.unit)
                    rollback_release = release
                    rollback_ui_available = True
                    rollback_recovery_required = True
                    rollback_qbzd_qconnect_recovery_required = True
                except Exception as error:
                    rollback_errors.append(f"ui-service:{error}")
            else:
                rollback_release = release
                rollback_ui_available = True
            if (
                rollback_ui_available
                and rollback_recovery_required
                and rollback_release is not None
                and release_supports_qobuz_recovery(rollback_release)
            ):
                try:
                    converge_qobuz_recovery(rollback_release)
                except Exception as error:
                    rollback_errors.append(f"qobuz-recovery:{error}")
            if (
                rollback_ui_available
                and rollback_qbzd_qconnect_recovery_required
                and rollback_release is not None
                and release_supports_qbzd_qconnect_recovery(rollback_release)
            ):
                try:
                    converge_qbzd_qconnect_recovery(rollback_release)
                except Exception as error:
                    rollback_errors.append(f"qbzd-qconnect-recovery:{error}")
            if bridge_before["active"] and bridge_activation_attempted:
                try:
                    activate_service(REMOTE_BRIDGE_UNIT)
                except Exception as error:
                    rollback_errors.append(f"remote-bridge:{error}")
            if rollback_errors:
                raise DeployError(
                    "Deployment fehlgeschlagen und Rollback war unvollständig: "
                    + "; ".join(rollback_errors)
                ) from deployment_error
            raise
        deployed_at = int(time.time())
        receipt = {
            "schema_version": 1,
            "kind": "audio_control_deploy_receipt",
            "source_repo": str(source_repo),
            "deployment_repository": str(repository),
            "remote_ref": f"{args.remote}/{args.branch}",
            "commit": commit,
            "previous_commit": previous,
            "changed": changed,
            "release_created": created,
            "deployed_at_unix": deployed_at,
            "unit": args.unit,
            "git": git_receipts,
            "validation": validation_receipts,
            "release_marker_upgrade": marker_upgrade,
            "runtime_updates": runtime_updates,
            "runtime_environment": runtime_environment,
            "runtime_activation": runtime_activation,
            "h2_legacy_manifest_migration": h2_legacy_manifest_migration,
            "service_commands": service_receipts,
            "qobuz_recovery": qobuz_recovery,
            "qbzd_qconnect_recovery": qbzd_qconnect_recovery,
            "remote_bridge": {
                "before": bridge_before,
                "restart_required": bridge_restart_required,
                "activation": bridge_activation_receipts,
                "after": bridge_activity_after,
                "health": bridge_health,
            },
            "release_retention": retention,
            "service": service,
        }
        receipt_dir = state_root / "receipts"
        atomic_write_json(receipt_dir / f"{deployed_at}-{commit}.json", receipt)
        atomic_write_json(state_root / "latest.json", receipt)
        return receipt


def status(args: argparse.Namespace) -> dict[str, Any]:
    args.deploy_root, args.state_root = validate_runtime_roots(
        args.deploy_root, args.state_root
    )
    deploy_root = inspect_private_directory(args.deploy_root)
    state_root = inspect_private_directory(args.state_root)
    current = (
        read_current_commit(args.deploy_root) if deploy_root["trusted"] else None
    )
    service = run_command(
        [
            "systemctl",
            "--user",
            "show",
            args.unit,
            "--property=LoadState",
            "--property=ActiveState",
            "--property=SubState",
            "--property=UnitFileState",
            "--property=FragmentPath",
        ],
        timeout=15,
        check=False,
    )
    latest: dict[str, Any] | None = None
    if state_root["trusted"]:
        latest_path = args.state_root / "latest.json"
        if latest_path.is_file() and not latest_path.is_symlink():
            with latest_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict):
                latest = payload
    values: dict[str, str] = {}
    for line in service.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return {
        "schema_version": 1,
        "kind": "audio_control_deploy_status",
        "current_commit": current,
        "unit": args.unit,
        "service": values,
        "runtime_roots": {
            "deploy": deploy_root,
            "state": state_root,
        },
        "latest_receipt": latest,
    }


def parse_path(value: str) -> pathlib.Path:
    return pathlib.Path(value).expanduser()


def normalized_absolute_path(path: pathlib.Path, *, label: str) -> pathlib.Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        raise DeployError(f"{label} muss absolut sein.")
    return pathlib.Path(os.path.normpath(str(expanded)))


def validate_runtime_roots(
    deploy_root: pathlib.Path, state_root: pathlib.Path
) -> tuple[pathlib.Path, pathlib.Path]:
    deploy = normalized_absolute_path(deploy_root, label="Deploy-Root")
    state = normalized_absolute_path(state_root, label="State-Root")
    if deploy != DEFAULT_DEPLOY_ROOT:
        raise DeployError(
            f"Version 1 unterstützt nur den Deploy-Root {DEFAULT_DEPLOY_ROOT}."
        )
    if state != DEFAULT_STATE_ROOT:
        raise DeployError(
            f"Version 1 unterstützt nur den State-Root {DEFAULT_STATE_ROOT}."
        )
    return deploy, state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-repo",
        type=parse_path,
        default=parse_path(os.environ.get("AUDIO_CONTROL_SOURCE_REPO", str(DEFAULT_SOURCE_REPO))),
    )
    parser.add_argument(
        "--deploy-root",
        type=parse_path,
        default=parse_path(os.environ.get("AUDIO_CONTROL_DEPLOY_ROOT", str(DEFAULT_DEPLOY_ROOT))),
        help=f"V1 ist fest auf {DEFAULT_DEPLOY_ROOT} gebunden",
    )
    parser.add_argument(
        "--state-root",
        type=parse_path,
        default=parse_path(os.environ.get("AUDIO_CONTROL_STATE_ROOT", str(DEFAULT_STATE_ROOT))),
        help=f"V1 ist fest auf {DEFAULT_STATE_ROOT} gebunden",
    )
    parser.add_argument(
        "--remote", default=os.environ.get("AUDIO_CONTROL_REMOTE", DEFAULT_REMOTE)
    )
    parser.add_argument(
        "--branch", default=os.environ.get("AUDIO_CONTROL_BRANCH", DEFAULT_BRANCH)
    )
    parser.add_argument("--unit", default=os.environ.get("AUDIO_CONTROL_UNIT", DEFAULT_UNIT))
    parser.add_argument("--host", default=os.environ.get("AUDIO_CONTROL_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("AUDIO_CONTROL_PORT", str(DEFAULT_PORT))),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    sync_parser = subparsers.add_parser("sync", help="origin/main atomar ausrollen")
    sync_parser.add_argument("--expected-commit", default="")
    subparsers.add_parser("status", help="Deploymentzustand lesen")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.deploy_root, args.state_root = validate_runtime_roots(
            args.deploy_root, args.state_root
        )
        if args.command == "sync":
            report = sync(args)
        elif args.command == "status":
            report = status(args)
        else:
            parser.error(f"Unbekannter Befehl: {args.command}")
            return 2
    except (DeployError, OSError, ValueError, json.JSONDecodeError) as error:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": "audio_control_deploy_error",
                    "error": str(error),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
