"""Install or remove the background bridge: runtime venv, editable install, scheduled task.

    python -m deskbuddy.service_install [--uninstall] [--status] [--dry-run]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Optional, Sequence

from deskbuddy.config import load_app_config, repo_root
from deskbuddy.contracts import PathProvider, ServiceState
from deskbuddy.errors import DeskBuddyError, ServiceError
from deskbuddy.paths import RuntimePaths
from deskbuddy.platform.windows.service import TaskSchedulerService

__all__ = ["main", "bridge_command"]

BRIDGE_MODULE = "deskbuddy.bridge_main"


def bridge_command(paths: PathProvider) -> list[str]:
    """What the scheduled task runs: the runtime venv's pythonw with the bridge launcher."""
    return [str(paths.pythonw), "-m", BRIDGE_MODULE]


def _show(command: Sequence[str]) -> str:
    return subprocess.list2cmdline(list(command))


def _run_step(command: Sequence[str], dry_run: bool) -> None:
    print(f"  run: {_show(command)}")
    if dry_run:
        return
    try:
        completed = subprocess.run(list(command), check=False)
    except OSError as exc:
        raise ServiceError(f"could not run {command[0]} ({exc})") from exc
    if completed.returncode != 0:
        raise ServiceError(
            f"{_show(command)} failed with exit code {completed.returncode}; see the output above"
        )


def _install(service: TaskSchedulerService, paths: PathProvider, dry_run: bool) -> None:
    root = repo_root()
    prefix = "[dry run] " if dry_run else ""
    print(f"{prefix}1. create runtime folder {paths.home}")
    if not dry_run:
        paths.ensure()
    if paths.python.exists():
        print(f"{prefix}2. runtime venv already exists at {paths.venv_dir}")
    else:
        print(f"{prefix}2. create runtime venv at {paths.venv_dir}")
        _run_step([sys.executable, "-m", "venv", str(paths.venv_dir)], dry_run)
    print(f"{prefix}3. install {root} into the venv (editable)")
    _run_step([str(paths.python), "-m", "pip", "install", "-e", str(root)], dry_run)
    command = bridge_command(paths)
    print(f"{prefix}4. register scheduled task {service.name}")
    print(f"  command: {_show(command)}")
    print(f"  working dir: {root}")
    xml = service.task_xml(command, root)
    if dry_run:
        print("  task XML:")
        print(xml)
    else:
        if service.status().state is ServiceState.RUNNING:
            print(f"  stopping the running {service.name} first")
            service.stop()
        service.install(command, root)
    print(f"{prefix}5. start scheduled task {service.name}")
    if not dry_run:
        service.start()
        print(f"done: {service.status().detail}")


def _uninstall(service: TaskSchedulerService, paths: PathProvider, dry_run: bool) -> None:
    prefix = "[dry run] " if dry_run else ""
    print(f"{prefix}stop and remove scheduled task {service.name}")
    if not dry_run:
        service.uninstall()
    print(f"{prefix}left in place: {paths.home}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m deskbuddy.service_install",
        description="Run the desk-buddy bridge in the background from logon (Task Scheduler).",
    )
    parser.add_argument("--uninstall", action="store_true", help="stop and remove the task")
    parser.add_argument("--status", action="store_true", help="show the task's state and exit")
    parser.add_argument("--dry-run", action="store_true", help="print every step, change nothing")
    args = parser.parse_args(argv)
    try:
        bridge = load_app_config().bridge
        service = TaskSchedulerService.from_config(bridge)
        paths = RuntimePaths()
        if args.status:
            current = service.status()
            print(f"{service.name}: {current.state.value} ({current.detail})")
        elif args.uninstall:
            _uninstall(service, paths, args.dry_run)
        else:
            _install(service, paths, args.dry_run)
    except DeskBuddyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
