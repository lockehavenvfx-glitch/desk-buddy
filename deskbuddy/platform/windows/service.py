"""TaskSchedulerService: runs the bridge at logon through Windows Task Scheduler (schtasks.exe)."""
from __future__ import annotations

import csv
import logging
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence
from xml.sax.saxutils import escape

from deskbuddy.config import BridgeConfig
from deskbuddy.contracts import ServiceState, ServiceStatus
from deskbuddy.errors import ServiceError

__all__ = [
    "SchtasksResult",
    "SchtasksRunner",
    "TaskSchedulerService",
    "run_schtasks",
    "schtasks_exe",
    "current_user",
]

log = logging.getLogger("deskbuddy.platform.windows.service")

_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_NOT_FOUND_MARKERS = ("cannot find", "does not exist")
_STATUS_RUNNING = "Running"
_WAIT_SECONDS = 5.0
_POLL_SECONDS = 0.1
_END_SETTLE_SECONDS = 1.5


@dataclass(frozen=True)
class SchtasksResult:
    """What one schtasks.exe call returned."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def message(self) -> str:
        """The tool's own words, stderr first, on one line."""
        text = " ".join(part.strip() for part in (self.stderr, self.stdout) if part.strip())
        return " ".join(text.split()) or f"exit code {self.returncode}"


SchtasksRunner = Callable[[Sequence[str]], SchtasksResult]
"""Runs schtasks.exe with the given arguments (not including the program itself)."""


def schtasks_exe() -> Path:
    """Absolute path of schtasks.exe under %SystemRoot%."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or "C:\\Windows"
    return Path(root) / "System32" / "schtasks.exe"


def run_schtasks(args: Sequence[str]) -> SchtasksResult:
    """The real runner: calls schtasks.exe without a console window. Raises OSError if it
    cannot be started."""
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW
    completed = subprocess.run(
        [str(schtasks_exe()), *args],
        capture_output=True,
        encoding="oem" if sys.platform == "win32" else "utf-8",
        errors="replace",
        creationflags=flags,
        check=False,
    )
    return SchtasksResult(completed.returncode, completed.stdout or "", completed.stderr or "")


def current_user() -> str:
    """DOMAIN\\user of the person running this, as Task Scheduler names them."""
    user = os.environ.get("USERNAME") or ""
    if not user:
        import getpass

        user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN") or ""
    return f"{domain}\\{user}" if domain else user


def _iso_duration(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    text = "PT"
    if hours:
        text += f"{hours}H"
    if minutes:
        text += f"{minutes}M"
    if secs or text == "PT":
        text += f"{secs}S"
    return text


def _quote_program(path: str) -> str:
    return f'"{path}"' if " " in path and not path.startswith('"') else path


class TaskSchedulerService:
    """ServiceManager backed by one Task Scheduler task for the current user.

    The task starts at the user's logon, runs only while they are logged on (no stored
    password, no elevation), restarts on failure `restart_count` times `restart_interval_seconds`
    apart, never times out, ignores battery state and is hidden. `runner` replaces schtasks.exe
    in tests; `sleep` and `clock` drive the short wait after start and stop. `stop` returns
    only after `end_settle_seconds` more, so the ended processes have released their files.
    """

    def __init__(
        self,
        task_name: str,
        restart_count: int,
        restart_interval_seconds: int,
        runner: Optional[SchtasksRunner] = None,
        user: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        end_settle_seconds: float = _END_SETTLE_SECONDS,
    ) -> None:
        if not task_name.strip():
            raise ServiceError("the scheduled task needs a name; set bridge.task_name in display.yaml")
        self._name = task_name
        self._restart_count = restart_count
        self._restart_interval = restart_interval_seconds
        self._runner: SchtasksRunner = runner if runner is not None else run_schtasks
        self._user = user if user is not None else current_user()
        self._sleep = sleep
        self._clock = clock
        self._end_settle = end_settle_seconds

    @classmethod
    def from_config(
        cls,
        bridge: BridgeConfig,
        runner: Optional[SchtasksRunner] = None,
    ) -> "TaskSchedulerService":
        """The service named and tuned by display.yaml's bridge section."""
        return cls(bridge.task_name, bridge.restart_count, bridge.restart_interval_seconds, runner)

    @property
    def name(self) -> str:
        return self._name

    # ------------------------------------------------------------ task definition

    def task_xml(self, command: Sequence[str], working_dir: Path) -> str:
        """The task definition schtasks /Create /XML receives. Validates `command` first."""
        program = self._check_command(command)
        arguments = subprocess.list2cmdline(list(command[1:]))
        user = escape(self._user)
        exec_parts = [f"      <Command>{escape(_quote_program(program))}</Command>"]
        if arguments:
            exec_parts.append(f"      <Arguments>{escape(arguments)}</Arguments>")
        exec_parts.append(
            f"      <WorkingDirectory>{escape(str(working_dir.absolute()))}</WorkingDirectory>"
        )
        lines = [
            '<?xml version="1.0" encoding="UTF-16"?>',
            f'<Task version="1.2" xmlns="{_TASK_NAMESPACE}">',
            "  <RegistrationInfo>",
            "    <Description>desk-buddy bridge: started at logon, restarted if it stops.</Description>",
            "  </RegistrationInfo>",
            "  <Triggers>",
            "    <LogonTrigger>",
            "      <Enabled>true</Enabled>",
            f"      <UserId>{user}</UserId>",
            "    </LogonTrigger>",
            "  </Triggers>",
            "  <Principals>",
            '    <Principal id="Author">',
            f"      <UserId>{user}</UserId>",
            "      <LogonType>InteractiveToken</LogonType>",
            "      <RunLevel>LeastPrivilege</RunLevel>",
            "    </Principal>",
            "  </Principals>",
            "  <Settings>",
            "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
            "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
            "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
            "    <AllowHardTerminate>true</AllowHardTerminate>",
            "    <StartWhenAvailable>false</StartWhenAvailable>",
            "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>",
            "    <IdleSettings>",
            "      <StopOnIdleEnd>false</StopOnIdleEnd>",
            "      <RestartOnIdle>false</RestartOnIdle>",
            "    </IdleSettings>",
            "    <AllowStartOnDemand>true</AllowStartOnDemand>",
            "    <Enabled>true</Enabled>",
            "    <Hidden>true</Hidden>",
            "    <RunOnlyIfIdle>false</RunOnlyIfIdle>",
            "    <WakeToRun>false</WakeToRun>",
            "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>",
            "    <Priority>7</Priority>",
            "    <RestartOnFailure>",
            f"      <Interval>{_iso_duration(self._restart_interval)}</Interval>",
            f"      <Count>{self._restart_count}</Count>",
            "    </RestartOnFailure>",
            "  </Settings>",
            '  <Actions Context="Author">',
            "    <Exec>",
            *exec_parts,
            "    </Exec>",
            "  </Actions>",
            "</Task>",
            "",
        ]
        return "\n".join(lines)

    def _check_command(self, command: Sequence[str]) -> str:
        if not command:
            raise ServiceError(
                f"cannot install {self._name}: the command is empty; it must start with the "
                "absolute path of a program"
            )
        program = command[0]
        if not Path(program).is_absolute():
            raise ServiceError(
                f"cannot install {self._name}: the command's first item {program!r} is not an "
                "absolute path; give the full path of the program"
            )
        return program

    # ------------------------------------------------------------ schtasks calls

    def _run(self, args: Sequence[str]) -> SchtasksResult:
        try:
            return self._runner(args)
        except OSError as exc:
            raise ServiceError(
                f"could not run schtasks.exe for {self._name} ({exc}); check that "
                f"{schtasks_exe()} exists"
            ) from exc

    def _run_ok(self, args: Sequence[str], action: str) -> SchtasksResult:
        result = self._run(args)
        if result.returncode != 0:
            raise ServiceError(f"could not {action} scheduled task {self._name}: {result.message}")
        return result

    def install(self, command: Sequence[str], working_dir: Path) -> None:
        xml = self.task_xml(command, working_dir)
        with tempfile.TemporaryDirectory(prefix="deskbuddy-task-") as folder:
            xml_path = Path(folder) / "task.xml"
            with open(xml_path, "w", encoding="utf-16", newline="\n") as handle:
                handle.write(xml)
            self._run_ok(["/Create", "/TN", self._name, "/XML", str(xml_path), "/F"], "register")
        log.info("registered scheduled task %s", self._name)

    def uninstall(self) -> None:
        if self.status().state is ServiceState.NOT_INSTALLED:
            return
        self.stop()
        self._run_ok(["/Delete", "/TN", self._name, "/F"], "remove")
        log.info("removed scheduled task %s", self._name)

    def start(self) -> None:
        if self._require_installed().state is ServiceState.RUNNING:
            return
        self._run_ok(["/Run", "/TN", self._name], "start")
        self._wait_for(running=True)
        log.info("started scheduled task %s", self._name)

    def stop(self) -> None:
        if self._require_installed().state is not ServiceState.RUNNING:
            return
        self._run_ok(["/End", "/TN", self._name], "stop")
        self._wait_for(running=False)
        # The task reports Ready a few hundred ms before its processes (a venv's pythonw
        # launcher and its child) have exited and let go of files and the COM port.
        self._sleep(self._end_settle)
        log.info("stopped scheduled task %s", self._name)

    def _require_installed(self) -> ServiceStatus:
        current = self.status()
        if current.state is ServiceState.NOT_INSTALLED:
            raise ServiceError(
                f"scheduled task {self._name} is not installed ({current.detail}); run "
                "python -m deskbuddy.service_install first"
            )
        return current

    def _wait_for(self, running: bool) -> None:
        """Give Task Scheduler a moment to report the change; returns either way."""
        deadline = self._clock() + _WAIT_SECONDS
        while True:
            is_running = self.status().state is ServiceState.RUNNING
            if is_running == running or self._clock() >= deadline:
                return
            self._sleep(_POLL_SECONDS)

    def status(self) -> ServiceStatus:
        try:
            result = self._runner(["/Query", "/TN", self._name, "/FO", "CSV", "/NH", "/V"])
        except OSError as exc:
            return ServiceStatus(ServiceState.NOT_INSTALLED, f"could not run schtasks.exe: {exc}")
        if result.returncode != 0:
            message = result.message
            if any(marker in message.lower() for marker in _NOT_FOUND_MARKERS):
                return ServiceStatus(ServiceState.NOT_INSTALLED, "not installed")
            return ServiceStatus(ServiceState.STOPPED, f"Task Scheduler said: {message}")
        rows = [row for row in csv.reader(result.stdout.splitlines()) if row]
        if not rows:
            return ServiceStatus(ServiceState.STOPPED, "installed; Task Scheduler gave no status")
        row = rows[0]
        task_status = row[3].strip() if len(row) > 3 else ""
        last_result = row[6].strip() if len(row) > 6 else ""
        detail = task_status or "unknown status"
        if last_result:
            detail += f", last result {last_result}"
        if task_status == _STATUS_RUNNING:
            return ServiceStatus(ServiceState.RUNNING, detail)
        return ServiceStatus(ServiceState.STOPPED, detail)
