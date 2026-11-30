# SPDX-License-Identifier: GPL-3.0-only
"""Launch history: what each launch actually ran, and how it went.

Every launch from the main window adds a ``LaunchRecord``: a full snapshot of
the resolved profile, the Proton build and its ``version`` file, the prefix
and GPU, the command line and the environment variables the launcher set.
The session's end fills in the end time and, when known, the exit code. The
player can mark a run "Worked" or "Didn't work", compare two runs' settings,
and create a new profile from a run.

Records live in one JSON file per game under
``$XDG_STATE_HOME/proton-launcher/launch-history``, not in ``config.json``:
each record carries a whole profile snapshot and environment, so 50 records
for every game would multiply the size of a file the launcher rewrites on
every autosave. A separate file also means editing or deleting a profile
never touches its history.

Nothing here uses Qt; ``launch_history_dialog`` runs the file work on a
worker thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .dll_overrides import describe_overrides as describe_dll_overrides
from .gpus import GpuDevice, detect_gpus, find_gpu
from .launch_hooks import FIELD_LABELS as HOOK_FIELD_LABELS
from .launch_hooks import configured_commands, describe_commands
from .models import LaunchProfile, LaunchSpec, ProtonInstallation
from .performance import format_fps, format_length
from .profiles import ConfigValidator
from .sessions import state_root
from .upscalers import UPSCALER_SWITCHES

HISTORY_LIMIT = 50
HISTORY_FORMAT = "proton-launcher-launch-history"
HISTORY_VERSION = 1
# A session shorter than this is often a failed start, so the launcher asks
# whether it worked.
SHORT_SESSION_SECONDS = 60.0
# Sessions that ended longer ago than this (for example while the launcher
# was closed) are not asked about.
PROMPT_MAX_AGE_SECONDS = 300.0

METHOD_PROTON = "proton"
METHOD_NATIVE = "native"
METHOD_STEAM = "steam"
METHOD_LABELS = {
    METHOD_PROTON: "Proton",
    METHOD_NATIVE: "Native Linux",
    METHOD_STEAM: "Launch through Steam",
}

RESULT_WORKED = "worked"
RESULT_FAILED = "failed"
RESULTS = ("", RESULT_WORKED, RESULT_FAILED)
RESULT_LABELS = {"": "", RESULT_WORKED: "Worked", RESULT_FAILED: "Didn't work"}

REDACTED = "<redacted>"
SECRET_NAME_PARTS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "AUTH")
# Differ on every launch, so a comparison would always flag them.
VOLATILE_ENVIRONMENT = frozenset({"PROTON_LAUNCHER_SESSION_ID"})
DISCRETE_GPU_CHOICE = "switcheroo"


def history_root() -> Path:
    return state_root() / "launch-history"


# --- Records -------------------------------------------------------------


@dataclass(slots=True)
class LaunchRecord:
    session_id: str
    game_key: str
    game_name: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    duration: float = 0.0
    exit_code: int | None = None
    method: str = METHOD_PROTON
    profile_id: str = ""
    profile_name: str = ""
    # LaunchProfile.to_dict() of the profile as launched, secrets redacted.
    profile: dict[str, Any] = field(default_factory=dict)
    proton_name: str = ""
    proton_path: str = ""
    proton_version: str = ""
    prefix: str = ""
    gpu_device: str = ""
    gpu_name: str = ""
    program: str = ""
    arguments: list[str] = field(default_factory=list)
    working_directory: str = ""
    # Only variables the launcher added or changed; secret values redacted.
    environment: dict[str, str] = field(default_factory=dict)
    log_path: str = ""
    # The performance summary's session ID when "Record performance" was on.
    performance_session_id: str = ""
    # A copy of the summary, kept after performance history drops it.
    performance: dict[str, Any] | None = None
    result: str = ""
    result_marked_at: float = 0.0

    @property
    def finished(self) -> bool:
        return self.ended_at > 0

    @property
    def method_label(self) -> str:
        return METHOD_LABELS.get(self.method, self.method)

    @property
    def result_label(self) -> str:
        return RESULT_LABELS.get(self.result, "")

    @property
    def command_line(self) -> str:
        return shlex.join([self.program, *self.arguments]) if self.program else ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> LaunchRecord | None:
        """Read a stored record; None when it is unusable."""
        if not isinstance(value, Mapping):
            return None
        session_id = value.get("session_id")
        game_key = value.get("game_key")
        if not isinstance(session_id, str) or not session_id:
            return None
        if not isinstance(game_key, str):
            return None
        record = cls(session_id, game_key)
        for name in cls.__dataclass_fields__:
            if name in {"session_id", "game_key"} or name not in value:
                continue
            item = value[name]
            default = getattr(record, name)
            if name == "exit_code":
                if isinstance(item, int) and not isinstance(item, bool):
                    record.exit_code = item
            elif name == "performance":
                record.performance = dict(item) if isinstance(item, Mapping) else None
            elif name == "arguments":
                if isinstance(item, list):
                    record.arguments = [str(part) for part in item]
            elif name in {"profile", "environment"}:
                if isinstance(item, Mapping):
                    converted = {str(key): part for key, part in item.items()}
                    if name == "environment":
                        converted = {key: str(part) for key, part in converted.items()}
                    setattr(record, name, converted)
            elif isinstance(default, float):
                if isinstance(item, int | float) and not isinstance(item, bool):
                    setattr(record, name, float(item))
            elif isinstance(default, str) and isinstance(item, str):
                setattr(record, name, item)
        if record.result not in RESULTS:
            record.result = ""
        return record


def launch_method(profile: LaunchProfile) -> str:
    if profile.launch_through_steam:
        return METHOD_STEAM
    if profile.use_native_runtime:
        return METHOD_NATIVE
    return METHOD_PROTON


def is_secret_name(name: str) -> bool:
    upper = name.upper()
    return any(part in upper for part in SECRET_NAME_PARTS)


def redact_environment(environment: Mapping[str, str]) -> dict[str, str]:
    return {
        name: REDACTED if is_secret_name(name) else str(value)
        for name, value in environment.items()
    }


def launcher_environment(
    environment: Mapping[str, str], base: Mapping[str, str]
) -> dict[str, str]:
    """Variables the launch added or changed compared with ``base``.

    ``base`` is the environment a launch starts from
    (``runner.process_environment()``), so inherited variables are left out.
    """
    return {
        name: value
        for name, value in sorted(environment.items())
        if base.get(name) != value
    }


_ENVIRONMENT_LINE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def redact_environment_text(text: str) -> tuple[str, list[str]]:
    """The profile's environment editor text with secret values replaced.

    Returns the text and the names whose values were removed.
    """
    lines = []
    names: list[str] = []
    for line in text.splitlines():
        match = _ENVIRONMENT_LINE.match(line)
        if match and is_secret_name(match.group(2)):
            names.append(match.group(2))
            line = f"{match.group(1)}{match.group(2)}={REDACTED}"
        lines.append(line)
    return "\n".join(lines), names


def redacted_profile_snapshot(profile: LaunchProfile) -> dict[str, Any]:
    snapshot = profile.to_dict()
    text = snapshot.get("environment_text")
    if isinstance(text, str):
        snapshot["environment_text"] = redact_environment_text(text)[0]
    return snapshot


def find_installation(
    path: str, protons: Iterable[ProtonInstallation]
) -> ProtonInstallation | None:
    if not path:
        return None
    for installation in protons:
        if str(installation.launcher) == path:
            return installation
    return None


def proton_version(root: Path) -> str:
    """The build name from a Proton ``version`` file ("<time> <name>")."""
    try:
        with (root / "version").open(encoding="utf-8", errors="replace") as handle:
            line = handle.readline(256).strip()
    except OSError:
        return ""
    return line.split()[-1] if line else ""


def gpu_choice_name(
    device: str, prefer_discrete: bool, gpus: Sequence[GpuDevice]
) -> str:
    device = device.strip()
    if not device:
        if prefer_discrete:
            return "Discrete GPU (switcheroo-control)"
        return "System default"
    if device == DISCRETE_GPU_CHOICE:
        return "Discrete GPU (switcheroo-control)"
    gpu = find_gpu(device, list(gpus))
    return gpu.name if gpu else f"{device} (not found)"


def build_launch_record(
    *,
    game_key: str,
    game_name: str,
    profile: LaunchProfile,
    spec: LaunchSpec,
    session_id: str,
    started_at: float,
    log_path: str,
    session_prefix: str,
    protons: Iterable[ProtonInstallation],
    base_environment: Mapping[str, str],
    performance_session_id: str = "",
) -> LaunchRecord:
    """Describe a launch from the resolved profile and the built spec.

    ``profile`` is the profile as launched, after the launcher default Proton
    was filled in. The prefix comes from the spec, so a profile with its own
    prefix records that one. ``proton_version`` and ``gpu_name`` read files;
    ``complete_launch_record`` fills them in off the GUI thread.
    """
    method = launch_method(profile)
    environment = launcher_environment(spec.environment, base_environment)
    if method == METHOD_PROTON:
        prefix = spec.environment.get("STEAM_COMPAT_DATA_PATH") or spec.environment.get(
            "WINEPREFIX", ""
        )
    elif method == METHOD_STEAM:
        # Steam always uses its own compatdata folder.
        prefix = session_prefix
    else:
        prefix = ""
    proton_name = proton_path = ""
    if method == METHOD_PROTON:
        proton_path = profile.proton_path
        installation = find_installation(proton_path, protons)
        proton_name = (
            installation.display_name if installation else Path(proton_path).parent.name
        )
    elif method == METHOD_STEAM:
        proton_name = "Chosen by Steam"
    return LaunchRecord(
        session_id=session_id,
        game_key=game_key,
        game_name=game_name,
        started_at=started_at or time.time(),
        method=method,
        profile_id=profile.id,
        profile_name=profile.name,
        profile=redacted_profile_snapshot(profile),
        proton_name=proton_name,
        proton_path=proton_path,
        prefix=str(prefix),
        gpu_device=profile.gpu_device.strip()
        or (DISCRETE_GPU_CHOICE if profile.prefer_discrete_gpu else ""),
        program=spec.program,
        arguments=list(spec.arguments),
        working_directory=spec.working_directory,
        environment=redact_environment(environment),
        log_path=log_path,
        performance_session_id=performance_session_id,
    )


def complete_launch_record(
    record: LaunchRecord,
    *,
    gpus: Sequence[GpuDevice] | None = None,
    read_version: Callable[[Path], str] = proton_version,
) -> LaunchRecord:
    """Fill in the parts that read files: Proton version and GPU name."""
    if record.proton_path and not record.proton_version:
        record.proton_version = read_version(Path(record.proton_path).parent)
    if record.method == METHOD_STEAM:
        record.gpu_name = "Not applied (Steam starts the game)"
    elif not record.gpu_name:
        needs_detection = record.gpu_device not in {"", DISCRETE_GPU_CHOICE}
        detected = (
            list(gpus) if gpus is not None else detect_gpus() if needs_detection else []
        )
        record.gpu_name = gpu_choice_name(
            "" if record.gpu_device == DISCRETE_GPU_CHOICE else record.gpu_device,
            record.gpu_device == DISCRETE_GPU_CHOICE,
            detected,
        )
    return record


# --- Storage -------------------------------------------------------------


class LaunchHistory:
    """Per-game JSON files of launch records; safe to share between threads."""

    def __init__(self, root: Path | None = None, limit: int = HISTORY_LIMIT):
        self.root = root or history_root()
        self.limit = limit
        self._lock = threading.Lock()

    def path(self, game_key: str) -> Path:
        digest = hashlib.sha256(game_key.encode("utf-8")).hexdigest()[:32]
        return self.root / f"{digest}.json"

    def _read(self, game_key: str) -> list[LaunchRecord]:
        try:
            document = json.loads(self.path(game_key).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return []
        if not isinstance(document, dict) or document.get("game_key") != game_key:
            return []
        raw = document.get("records")
        records = [
            record
            for record in (
                LaunchRecord.from_dict(item)
                for item in (raw if isinstance(raw, list) else [])
            )
            if record is not None and record.game_key == game_key
        ]
        records.sort(key=lambda item: item.started_at)
        return records

    def _write(self, game_key: str, records: list[LaunchRecord]) -> None:
        records = sorted(records, key=lambda item: item.started_at)[-self.limit :]
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        document = {
            "format": HISTORY_FORMAT,
            "version": HISTORY_VERSION,
            "game_key": game_key,
            "records": [record.to_dict() for record in records],
        }
        path = self.path(game_key)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=1)
                handle.write("\n")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def load(self, game_key: str) -> list[LaunchRecord]:
        """The game's records, newest first."""
        with self._lock:
            return list(reversed(self._read(game_key)))

    def add(self, record: LaunchRecord) -> None:
        with self._lock:
            records = [
                item
                for item in self._read(record.game_key)
                if item.session_id != record.session_id
            ]
            records.append(record)
            self._write(record.game_key, records)

    def update(
        self, game_key: str, session_id: str, change: Callable[[LaunchRecord], bool]
    ) -> LaunchRecord | None:
        """Apply ``change`` to one record; it returns whether to save."""
        with self._lock:
            records = self._read(game_key)
            for record in records:
                if record.session_id == session_id:
                    if change(record):
                        self._write(game_key, records)
                    return record
        return None

    def finish(
        self,
        game_key: str,
        session_id: str,
        started_at: float,
        ended_at: float,
        exit_code: int | None = None,
    ) -> LaunchRecord | None:
        def change(record: LaunchRecord) -> bool:
            if record.finished:
                return False
            start = started_at or record.started_at
            record.ended_at = max(ended_at, start)
            record.duration = round(record.ended_at - start, 3)
            record.exit_code = exit_code
            return True

        return self.update(game_key, session_id, change)

    def set_result(
        self, game_key: str, session_id: str, result: str, now: float | None = None
    ) -> LaunchRecord | None:
        if result not in RESULTS:
            raise ValueError(f"Unknown launch result: {result}")

        def change(record: LaunchRecord) -> bool:
            record.result = result
            record.result_marked_at = (now or time.time()) if result else 0.0
            return True

        return self.update(game_key, session_id, change)

    def attach_performance(
        self, game_key: str, entries: Iterable[Mapping[str, Any]]
    ) -> list[LaunchRecord]:
        """Copy performance summaries into the records they belong to."""
        by_session = {
            str(entry.get("session_id")): dict(entry)
            for entry in entries
            if entry.get("session_id")
        }
        with self._lock:
            records = self._read(game_key)
            changed = []
            for record in records:
                entry = by_session.get(record.performance_session_id)
                if entry is not None and record.performance != entry:
                    record.performance = entry
                    changed.append(record)
            if changed:
                self._write(game_key, records)
            return changed


# --- Questions and lookups ---------------------------------------------------


def should_ask_result(record: LaunchRecord, now: float | None = None) -> bool:
    """Ask "Did it work?" after a short session that just ended."""
    now = time.time() if now is None else now
    return bool(
        record.finished
        and not record.result
        and record.duration < SHORT_SESSION_SECONDS
        and 0 <= now - record.ended_at <= PROMPT_MAX_AGE_SECONDS
    )


def result_question(record: LaunchRecord) -> str:
    name = record.game_name or "The game"
    return f"{name} exited after {format_length(record.duration)}. Did it work?"


def last_working_run(
    records: Sequence[LaunchRecord], reference: LaunchRecord
) -> LaunchRecord | None:
    """The newest run marked Worked, preferring runs before ``reference``."""
    working = [
        record
        for record in records
        if record.result == RESULT_WORKED and record.session_id != reference.session_id
    ]
    earlier = [item for item in working if item.started_at <= reference.started_at]
    pool = earlier or working
    return max(pool, key=lambda item: item.started_at) if pool else None


def performance_entry(
    record: LaunchRecord, entries: Iterable[Mapping[str, Any]] = ()
) -> dict[str, Any] | None:
    """The record's performance summary, from history or its own copy."""
    if not record.performance_session_id:
        return None
    for entry in entries:
        if entry.get("session_id") == record.performance_session_id:
            return dict(entry)
    return dict(record.performance) if record.performance else None


def format_exit(record: LaunchRecord) -> str:
    if not record.finished:
        return "Running or unknown"
    if record.exit_code is None:
        return "Exit status unknown"
    if record.exit_code < 0:
        return f"Stopped by signal {-record.exit_code}"
    return f"Exit code {record.exit_code}"


def run_label(record: LaunchRecord) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(record.started_at))
    return f"{when} · {record.profile_name or 'Profile'}"


# --- Settings comparison -------------------------------------------------

GROUP_PROFILE = "Profile"
GROUP_PROTON = "Proton"
GROUP_PREFIX = "Prefix"
GROUP_GPU = "GPU"
GROUP_LAUNCH = "Launch options"
GROUP_ENVIRONMENT = "Environment"
GROUP_RUNTIME = "Runtime options"
GROUP_OTHER = "Other"
GROUP_ORDER = (
    GROUP_PROFILE,
    GROUP_PROTON,
    GROUP_PREFIX,
    GROUP_GPU,
    GROUP_LAUNCH,
    GROUP_ENVIRONMENT,
    GROUP_RUNTIME,
    GROUP_OTHER,
)

# Record fields shown in a comparison: field → (group, label).
RECORD_FIELDS: dict[str, tuple[str, str]] = {
    "profile_name": (GROUP_PROFILE, "Profile"),
    "method": (GROUP_PROTON, "Launch method"),
    "proton_name": (GROUP_PROTON, "Proton build"),
    "proton_version": (GROUP_PROTON, "Proton version"),
    "proton_path": (GROUP_PROTON, "Proton path"),
    "prefix": (GROUP_PREFIX, "Prefix"),
    "gpu_name": (GROUP_GPU, "GPU"),
    "gpu_device": (GROUP_GPU, "GPU device"),
    "command_line": (GROUP_LAUNCH, "Command line"),
}

# Profile snapshot fields → (group, label). Labels follow the main window and
# the Launch options dialog.
PROFILE_FIELDS: dict[str, tuple[str, str]] = {
    "use_default_proton": (GROUP_PROTON, "Launcher default Proton"),
    "mode": (GROUP_LAUNCH, "Run"),
    "executable": (GROUP_LAUNCH, "Executable"),
    "command": (GROUP_LAUNCH, "Command"),
    "arguments": (GROUP_LAUNCH, "Arguments"),
    "working_directory": (GROUP_LAUNCH, "Working directory"),
    "run_as_admin": (GROUP_LAUNCH, "Run as administrator"),
    "inject_steam_overlay": (GROUP_LAUNCH, "Inject Steam overlay into direct launch"),
    "overlay_app_id": (GROUP_LAUNCH, "Overlay App ID"),
    "apply_online_fix": (GROUP_LAUNCH, "Apply online-fix overrides"),
    "launch_wemod": (GROUP_LAUNCH, "Launch with WeMod"),
    "enable_gamemode": (GROUP_LAUNCH, "GameMode"),
    "enable_mangohud": (GROUP_LAUNCH, "MangoHud"),
    "enable_gamescope": (GROUP_LAUNCH, "Gamescope"),
    "enable_wayland": (GROUP_LAUNCH, "Native Wayland"),
    "followup_enabled": (GROUP_LAUNCH, "Follow-up launch"),
    "wait_for_executable": (GROUP_LAUNCH, "Follow-up: wait for"),
    "wait_for_primary_executable": (GROUP_LAUNCH, "Follow-up: use first executable"),
    "followup_delay": (GROUP_LAUNCH, "Follow-up: then wait (seconds)"),
    "followup_mode": (GROUP_LAUNCH, "Follow-up: launch type"),
    "followup_executable": (GROUP_LAUNCH, "Follow-up: executable"),
    "followup_command": (GROUP_LAUNCH, "Follow-up: command"),
    "followup_arguments": (GROUP_LAUNCH, "Follow-up: arguments"),
    "followup_run_as_admin": (GROUP_LAUNCH, "Run follow-up as administrator"),
    "environment_text": (GROUP_ENVIRONMENT, "Profile environment"),
    "prefer_discrete_gpu": (GROUP_GPU, "Discrete GPU (switcheroo-control)"),
    **{switch.field: (GROUP_RUNTIME, switch.label) for switch in UPSCALER_SWITCHES},
    "lsfg_mode": (GROUP_RUNTIME, "Frame generation mode (lsfg-vk)"),
    "lsfg_profile": (GROUP_RUNTIME, "Frame generation profile"),
    "lsfg_multiplier": (GROUP_RUNTIME, "Frame generation multiplier"),
    "lsfg_flow_scale": (GROUP_RUNTIME, "Frame generation flow scale"),
    "lsfg_performance_mode": (GROUP_RUNTIME, "Frame generation performance mode"),
    "enable_hdr": (GROUP_RUNTIME, "Enable HDR"),
    "force_nvapi": (GROUP_RUNTIME, "Force NVAPI"),
    "enable_wayland_raw_input": (
        GROUP_RUNTIME,
        "Use unaccelerated mouse input on native Wayland",
    ),
    "prefer_sdl_input": (GROUP_RUNTIME, "Prefer SDL controller input"),
    "dxvk_hud": (GROUP_RUNTIME, "DXVK HUD"),
    "dxvk_frame_rate": (GROUP_RUNTIME, "DXVK/VKD3D FPS cap"),
    "hide_nvidia_gpu": (GROUP_RUNTIME, "Hide NVIDIA GPU"),
    "vkd3d_config": (GROUP_RUNTIME, "VKD3D-Proton flags"),
    "vkd3d_feature_level": (GROUP_RUNTIME, "VKD3D-Proton feature level"),
    "dxvk_conf": (GROUP_RUNTIME, "dxvk.conf"),
    "dll_overrides": (GROUP_RUNTIME, "DLL overrides"),
    "record_performance": (GROUP_RUNTIME, "Record performance"),
    "gamescope_window_mode": (GROUP_RUNTIME, "Gamescope window mode"),
    "gamescope_game_width": (GROUP_RUNTIME, "Gamescope game width"),
    "gamescope_game_height": (GROUP_RUNTIME, "Gamescope game height"),
    "gamescope_output_width": (GROUP_RUNTIME, "Gamescope output width"),
    "gamescope_output_height": (GROUP_RUNTIME, "Gamescope output height"),
    "gamescope_refresh_rate": (GROUP_RUNTIME, "Gamescope refresh rate"),
    "gamescope_fps_limit": (GROUP_RUNTIME, "Gamescope FPS limit"),
    "gamescope_scaler": (GROUP_RUNTIME, "Gamescope scaling"),
    "gamescope_filter": (GROUP_RUNTIME, "Gamescope filter"),
    "gamescope_sharpness": (GROUP_RUNTIME, "Gamescope FSR/NIS sharpness"),
    "gamescope_adaptive_sync": (GROUP_RUNTIME, "Gamescope adaptive sync"),
    "gamescope_extra_arguments": (GROUP_RUNTIME, "Gamescope extra arguments"),
    "disable_esync": (GROUP_RUNTIME, "Disable Esync"),
    "disable_fsync": (GROUP_RUNTIME, "Disable Fsync"),
    "use_wined3d": (GROUP_RUNTIME, "Use WineD3D instead of DXVK"),
    "enable_proton_log": (GROUP_RUNTIME, "Write a Proton log"),
    "force_large_address_aware": (GROUP_RUNTIME, "Force large-address-aware mode"),
    "wine_debug": (GROUP_RUNTIME, "Wine debug channels"),
    # Configure → Commands (launch_hooks.py).
    **{name: (GROUP_LAUNCH, label) for name, label in HOOK_FIELD_LABELS.items()},
}
# Snapshot fields the record fields above already cover, or that identify
# the profile rather than configure it.
SKIPPED_PROFILE_FIELDS = frozenset(
    {
        "id",
        "name",
        "game_key",
        "proton_path",
        "use_native_runtime",
        "launch_through_steam",
        "gpu_device",
    }
)
AUTOMATIC_ZERO_FIELDS = frozenset(
    {
        "gamescope_game_width",
        "gamescope_game_height",
        "gamescope_output_width",
        "gamescope_output_height",
        "gamescope_refresh_rate",
        "gamescope_fps_limit",
    }
)
VALUE_LABELS = {
    "method": METHOD_LABELS,
    "mode": {"executable": "Executable", "command": "Command"},
    "followup_mode": {"executable": "Executable", "command": "Command"},
    "dxvk_hud": {"off": "Off", "fps": "FPS", "1": "GPU and FPS", "full": "Full"},
    "dxvk_frame_rate": {"0": "Off"},
    "lsfg_mode": {
        "auto": "Automatic",
        "off": "Off",
        "profile": "Profile",
        "custom": "Custom",
    },
}
_MANGOHUD_FOLDER = re.compile(r"output_folder=[^,:;]*")


@dataclass(frozen=True, slots=True)
class DiffRow:
    group: str
    label: str
    left: str
    right: str

    @property
    def changed(self) -> bool:
        return self.left != self.right


def _humanize(name: str) -> str:
    return name.replace("_", " ").strip().capitalize()


def _snapshot_group(name: str) -> str:
    if "prefix" in name:
        return GROUP_PREFIX
    if "gpu" in name:
        return GROUP_GPU
    return GROUP_OTHER


def format_value(name: str, value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "On" if value else "Off"
    if name in AUTOMATIC_ZERO_FIELDS and value == 0:
        return "Automatic"
    labels = VALUE_LABELS.get(name)
    if labels and str(value) in labels:
        return labels[str(value)]
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if name == "dll_overrides" and isinstance(value, dict):
        return describe_dll_overrides(value) or "—"
    if isinstance(value, list | dict):
        return json.dumps(value, sort_keys=True)
    return str(value)


def comparable_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Environment without values that change on every launch."""
    result = {}
    for name, value in environment.items():
        if name in VOLATILE_ENVIRONMENT:
            continue
        if name == "MANGOHUD_CONFIG":
            value = _MANGOHUD_FOLDER.sub("output_folder=<session folder>", value)
        result[name] = value
    return result


def diff_records(
    left: LaunchRecord, right: LaunchRecord, *, include_unchanged: bool = False
) -> list[DiffRow]:
    """Labelled rows comparing two launches, grouped in ``GROUP_ORDER``.

    Only rows whose values differ are returned unless ``include_unchanged``.
    Environment variables get a row each; a variable one run did not set
    shows "—" on that side.
    """
    rows: list[DiffRow] = []
    for name, (group, label) in RECORD_FIELDS.items():
        rows.append(
            DiffRow(
                group,
                label,
                format_value(name, getattr(left, name)),
                format_value(name, getattr(right, name)),
            )
        )
    names = list(PROFILE_FIELDS)
    for name in [*left.profile, *right.profile]:
        if (
            name not in PROFILE_FIELDS
            and name not in SKIPPED_PROFILE_FIELDS
            and name not in names
        ):
            names.append(name)
    for name in names:
        if name in SKIPPED_PROFILE_FIELDS:
            continue
        if name not in left.profile and name not in right.profile:
            continue
        group, label = PROFILE_FIELDS.get(name, (_snapshot_group(name), ""))
        rows.append(
            DiffRow(
                group,
                label or _humanize(name),
                format_value(name, left.profile.get(name)),
                format_value(name, right.profile.get(name)),
            )
        )
    left_environment = comparable_environment(left.environment)
    right_environment = comparable_environment(right.environment)
    for name in sorted(set(left_environment) | set(right_environment)):
        rows.append(
            DiffRow(
                GROUP_ENVIRONMENT,
                name,
                format_value(name, left_environment.get(name)),
                format_value(name, right_environment.get(name)),
            )
        )
    order = {group: index for index, group in enumerate(GROUP_ORDER)}
    rows = [row for row in rows if include_unchanged or row.changed]
    # sorted() is stable, so rows keep their order inside a group.
    return sorted(rows, key=lambda row: order.get(row.group, len(order)))


# --- Profiles from runs --------------------------------------------------


# English month names like the rest of the interface; %b follows the locale.
MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def run_profile_name(record: LaunchRecord, existing: Sequence[str]) -> str:
    moment = time.localtime(record.started_at)
    when = f"{moment.tm_mday} {MONTHS[moment.tm_mon - 1]} {moment.tm_hour:02}:{moment.tm_min:02}"
    base = f"{record.profile_name or 'Profile'} (from {when})"
    taken = {item.casefold() for item in existing}
    name = base
    number = 2
    while name.casefold() in taken or name.casefold() == "default":
        name = f"{base} ({number})"
        number += 1
    return name


def map_proton_build(
    record: LaunchRecord,
    protons: Sequence[ProtonInstallation],
    read_version: Callable[[Path], str] = proton_version,
) -> ProtonInstallation | None:
    """An installed build for the run's Proton: exact path, then name/version."""
    exact = find_installation(record.proton_path, protons)
    if exact is not None:
        return exact
    for installation in protons:
        if record.proton_name and installation.display_name == record.proton_name:
            return installation
    if record.proton_version:
        for installation in protons:
            if read_version(installation.root) == record.proton_version:
                return installation
    return None


def profile_from_record(
    record: LaunchRecord,
    game_key: str,
    existing_names: Sequence[str],
    protons: Sequence[ProtonInstallation],
    read_version: Callable[[Path], str] = proton_version,
) -> tuple[LaunchProfile, list[str]]:
    """A new profile with the run's settings; returns it with notes.

    The profile gets a new ID and a new name, so it never replaces an
    existing one. Reads Proton ``version`` files only when the build's path
    and name no longer match an installed build.
    """
    notes: list[str] = []
    profile_id = str(uuid.uuid4())
    defaults = LaunchProfile(profile_id, "", game_key).to_dict()
    data = {
        **defaults,
        **{key: value for key, value in record.profile.items() if key in defaults},
    }
    data["id"] = profile_id
    data["game_key"] = game_key
    data["name"] = run_profile_name(record, existing_names)
    data["launch_through_steam"] = record.method == METHOD_STEAM
    if record.method == METHOD_NATIVE:
        data.update(use_native_runtime=True, use_default_proton=False, proton_path="")
    elif record.method == METHOD_STEAM:
        # Steam chose the build; keep the launcher default for direct launches.
        data.update(use_native_runtime=False, use_default_proton=True, proton_path="")
    else:
        data["use_native_runtime"] = False
        match = map_proton_build(record, protons, read_version)
        if match is not None:
            data.update(proton_path=str(match.launcher), use_default_proton=False)
            if str(match.launcher) != record.proton_path:
                notes.append(
                    f"{record.proton_name or record.proton_path} was found as "
                    f"{match.display_name} at {match.launcher}"
                )
        else:
            data.update(proton_path="", use_default_proton=True)
            wanted = record.proton_name or record.proton_version or "The run's Proton"
            notes.append(f"{wanted} is not installed; the profile uses default Proton")
    text = data.get("environment_text")
    if isinstance(text, str):
        redacted = [
            name
            for name in redact_environment_text(text)[1]
            if f"{name}={REDACTED}" in text
        ]
        if redacted:
            notes.append(
                "Secret values were not stored; enter them again under "
                "Environment: " + ", ".join(redacted)
            )
    # The user's own commands from that run; shown so none come back unseen.
    commands = configured_commands(data)
    if commands:
        notes.append(
            "The profile runs these commands on your computer, as that run did:\n"
            + "\n".join(f"  {line}" for line in describe_commands(commands))
        )
    issues: list = []
    ConfigValidator._validate_profile(data, game_key, profile_id, "$.profile", issues)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        raise ValueError(
            "The run's settings cannot be used as a profile: "
            + "; ".join(f"{issue.path}: {issue.message}" for issue in errors)
        )
    return LaunchProfile.from_dict(data), notes


# --- Performance comparison ------------------------------------------------


@dataclass(frozen=True, slots=True)
class MetricDelta:
    key: str
    label: str
    left: float
    right: float
    # True when a larger value is better, False when smaller is, None if
    # neither (session length).
    higher_is_better: bool | None

    @property
    def delta(self) -> float:
        return self.right - self.left

    @property
    def percent(self) -> float | None:
        return self.delta / self.left * 100 if self.left else None

    @property
    def improved(self) -> bool | None:
        """Whether the right-hand run is better; None if equal or neutral."""
        if self.higher_is_better is None or abs(self.delta) < 1e-9:
            return None
        return (self.delta > 0) == self.higher_is_better


def spikes_per_minute(entry: Mapping[str, Any]) -> float:
    duration = float(entry.get("duration") or 0)
    return float(entry.get("spikes") or 0) / (duration / 60) if duration > 0 else 0.0


def performance_deltas(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> list[MetricDelta]:
    """Side-by-side metrics of two performance summaries (right minus left)."""

    def number(entry: Mapping[str, Any], key: str) -> float:
        value = entry.get(key)
        return float(value) if isinstance(value, int | float) else 0.0

    rows = [
        MetricDelta(key, label, number(left, key), number(right, key), better)
        for key, label, better in (
            ("avg_fps", "Average FPS", True),
            ("low_1_fps", "1% low", True),
            ("low_01_fps", "0.1% low", True),
            ("max_frame_time", "Max frame time", False),
        )
    ]
    rows.append(
        MetricDelta(
            "spikes_per_minute",
            "Spikes per minute",
            spikes_per_minute(left),
            spikes_per_minute(right),
            False,
        )
    )
    rows.append(
        MetricDelta(
            "duration",
            "Duration",
            number(left, "duration"),
            number(right, "duration"),
            None,
        )
    )
    return rows


MINUS = "−"


def _signed(value: float, text: str) -> str:
    if abs(value) < 1e-9:
        return "±0"
    return ("+" if value > 0 else MINUS) + text.lstrip("-")


def format_metric(key: str, value: float) -> str:
    if key in {"avg_fps", "low_1_fps", "low_01_fps"}:
        return format_fps(value)
    if key == "max_frame_time":
        return f"{value:.1f} ms"
    if key == "spikes_per_minute":
        return f"{value:.1f}"
    if key == "duration":
        return format_length(value)
    return f"{value:g}"


def format_delta(metric: MetricDelta) -> str:
    """Change as text: sign, amount, percentage and better/worse."""
    delta = metric.delta
    if metric.key == "duration":
        amount = _signed(delta, format_length(abs(delta)))
    elif metric.key == "max_frame_time":
        amount = _signed(delta, f"{abs(delta):.1f} ms")
    elif metric.key == "spikes_per_minute":
        amount = _signed(delta, f"{abs(delta):.1f}")
    else:
        amount = _signed(delta, f"{abs(delta):.1f}")
    percent = metric.percent
    if percent is not None and abs(delta) >= 1e-9:
        amount += f" ({_signed(percent, f'{abs(percent):.1f}')} %)"
    improved = metric.improved
    if improved is not None:
        amount += ", better" if improved else ", worse"
    return amount
