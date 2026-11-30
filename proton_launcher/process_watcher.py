# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
import shlex
from pathlib import Path

COMPAT_DATA_VARIABLE = b"STEAM_COMPAT_DATA_PATH="

# Linux truncates /proc/<pid>/comm to TASK_COMM_LEN - 1 characters.
COMM_LENGTH = 15

# A script run through one of these shows the interpreter as argv[0] and the
# script as the first non-option argument.
SCRIPT_INTERPRETERS = frozenset(
    {"sh", "bash", "dash", "zsh", "ksh", "mksh", "csh", "tcsh", "fish", "perl"}
)


def executable_name(value: str) -> str:
    return value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold()


def primary_executable_name(mode: str, executable: str, command: str) -> str:
    if mode == "executable":
        raw = executable.strip().strip("\"'")
        return raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    parts = shlex.split(command)
    if parts and parts[0].casefold() in {"wine", "wine64"}:
        parts = parts[1:]
    if not parts:
        return ""
    return parts[0].replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _is_interpreter(name: str) -> bool:
    if name in SCRIPT_INTERPRETERS:
        return True
    # python, python3, python3.13
    return name.startswith("python") and all(
        character.isdigit() or character == "." for character in name[6:]
    )


def _argv0_names(argv0: str) -> set[str]:
    names = {executable_name(argv0.strip().strip("\"'"))}
    folded = argv0.casefold()
    if "\\" in argv0 and ".exe" in folded:
        # Some Windows programs rewrite their command line into argv[0] as one
        # string, e.g. 'C:\Program Files\Game\Game.exe -flag'.
        end = folded.index(".exe") + len(".exe")
        names.add(executable_name(argv0[:end].strip().strip("\"'")))
    return names


def command_matches(cmdline: bytes, comm: str, target: str, exe: str = "") -> bool:
    """True when the process itself is the target program.

    Only the process's own name is considered: comm, argv[0], and the
    executable it runs. Launchers and wrappers mention the target later in
    their arguments (Proton's 'proton run /games/Game.exe', the Steam Linux
    Runtime's '_v2-entry-point -- /games/game', gamescope), and must not count
    as the game having started. A script run through an interpreter is matched
    by the script name.
    """
    wanted = executable_name(target)
    if not wanted:
        return False
    process_name = executable_name(comm.strip())
    if process_name == wanted or (
        len(process_name) == COMM_LENGTH and wanted.startswith(process_name)
    ):
        return True
    if exe and executable_name(exe.removesuffix(" (deleted)")) == wanted:
        return True
    arguments = [part.decode(errors="replace") for part in cmdline.split(b"\0")]
    while arguments and not arguments[-1]:
        arguments.pop()
    if not arguments:
        return False
    if wanted in _argv0_names(arguments[0]):
        return True
    if _is_interpreter(executable_name(arguments[0])):
        script = next(
            (item for item in arguments[1:] if item and not item.startswith("-")), ""
        )
        return bool(script) and executable_name(script) == wanted
    return False


def resolved_path(value: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(value))


class PrefixMatcher:
    """Compares STEAM_COMPAT_DATA_PATH values after resolving symlinks.

    Steam writes the library path as configured in libraryfolders.vdf, which
    can reach the prefix through a different symlink than the launcher uses.
    """

    def __init__(self, prefix: Path):
        self.expected = resolved_path(prefix)
        self._cache: dict[bytes, bool] = {}

    def matches(self, environment: list[bytes]) -> bool:
        for item in environment:
            if item.startswith(COMPAT_DATA_VARIABLE):
                value = item[len(COMPAT_DATA_VARIABLE) :]
                if value not in self._cache:
                    self._cache[value] = (
                        bool(value)
                        and resolved_path(os.fsdecode(value)) == self.expected
                    )
                return self._cache[value]
        return False


def find_matching_pids(
    target: str,
    prefix: Path | None,
    proc_root: Path = Path("/proc"),
    session_id: str = "",
) -> set[int]:
    result: set[int] = set()
    prefix_matcher = PrefixMatcher(prefix) if prefix is not None else None
    expected_session = (
        os.fsencode(f"PROTON_LAUNCHER_SESSION_ID={session_id}") if session_id else None
    )
    if prefix is None and expected_session is None:
        raise ValueError("Process matching requires a prefix or session ID")
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            environment = (entry / "environ").read_bytes().split(b"\0")
            if prefix_matcher is not None and not prefix_matcher.matches(environment):
                continue
            if expected_session is not None and expected_session not in environment:
                continue
            cmdline = (entry / "cmdline").read_bytes()
            comm = (entry / "comm").read_text(errors="replace")
        except OSError:
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            exe = ""
        if command_matches(cmdline, comm, target, exe):
            result.add(int(entry.name))
    return result
