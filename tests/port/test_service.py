"""TaskSchedulerService against a fake schtasks.exe, plus one opt-in run on the real one."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional, Sequence

from deskbuddy.config import BridgeConfig
from deskbuddy.contracts import ServiceManager, ServiceState
from deskbuddy.errors import ServiceError
from deskbuddy.platform.windows.service import SchtasksResult, TaskSchedulerService, run_schtasks
from tests.contracts.test_platform import ServiceManagerContract

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
NOT_FOUND = "ERROR: The system cannot find the file specified."


def _arg(args: Sequence[str], flag: str) -> str:
    return args[list(args).index(flag) + 1]


class FakeSchtasks:
    """Emulates schtasks.exe /Create /XML, /Delete, /Run, /End and /Query for one machine."""

    def __init__(self) -> None:
        self.tasks: dict[str, str] = {}           # name -> XML text as registered
        self.running: set[str] = set()
        self.calls: list[list[str]] = []
        self.raw_xml: list[bytes] = []
        self.fail_next: Optional[SchtasksResult] = None

    def __call__(self, args: Sequence[str]) -> SchtasksResult:
        self.calls.append(list(args))
        if self.fail_next is not None:
            result, self.fail_next = self.fail_next, None
            return result
        verb = args[0]
        name = _arg(args, "/TN")
        if verb == "/Create":
            raw = Path(_arg(args, "/XML")).read_bytes()
            self.raw_xml.append(raw)
            text = raw.decode("utf-16")
            ET.fromstring(text.split("?>", 1)[1])          # must parse
            if name in self.tasks and "/F" not in args:
                return SchtasksResult(1, "", "ERROR: Cannot create a file when that file already exists.")
            self.tasks[name] = text
            return SchtasksResult(0, f'SUCCESS: The scheduled task "{name}" has successfully been created.', "")
        if name not in self.tasks:
            return SchtasksResult(1, "", NOT_FOUND)
        if verb == "/Delete":
            del self.tasks[name]
            self.running.discard(name)
            return SchtasksResult(0, "SUCCESS", "")
        if verb == "/Run":
            self.running.add(name)
            return SchtasksResult(0, "SUCCESS: Attempted to run", "")
        if verb == "/End":
            self.running.discard(name)
            return SchtasksResult(0, "SUCCESS: terminated", "")
        if verb == "/Query":
            status = "Running" if name in self.running else "Ready"
            row = f'"HOST","\\{name}","N/A","{status}","Interactive only","N/A","267011","Admin"'
            return SchtasksResult(0, row + "\r\n", "")
        return SchtasksResult(1, "", f"ERROR: Invalid argument/option - '{verb}'.")


def _make(runner: FakeSchtasks, name: str = "DeskBuddyTest") -> TaskSchedulerService:
    return TaskSchedulerService(name, 10, 60, runner=runner, user="PC\\Some User", sleep=lambda _s: None)


class TaskSchedulerServiceFakeContract(ServiceManagerContract, unittest.TestCase):
    def make_manager(self) -> ServiceManager:
        self.fake = FakeSchtasks()
        return _make(self.fake)

    def command(self) -> list[str]:
        return [str(self.work / "python w.exe"), "-m", "deskbuddy.bridge_main"]


class TaskXml(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db task ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "Unreal Projects" / "desk buddy"
        self.program = self.root / "my venv" / "Scripts" / "pythonw.exe"
        self.fake = FakeSchtasks()
        bridge = BridgeConfig("127.0.0.1", 47823, "DeskBuddyXml", 7, 120)
        self.service = TaskSchedulerService.from_config(bridge, runner=self.fake)

    def _installed(self, command: Sequence[str]) -> ET.Element:
        self.service.install(command, self.root)
        raw = self.fake.raw_xml[-1]
        self.assertTrue(raw.startswith(b"\xff\xfe"), "task XML must be UTF-16 with a BOM")
        return ET.fromstring(raw.decode("utf-16").split("?>", 1)[1])

    def _text(self, tree: ET.Element, path: str) -> str:
        node = tree.find(path, NS)
        self.assertIsNotNone(node, path)
        assert node is not None
        return node.text or ""

    def test_settings(self) -> None:
        tree = self._installed([str(self.program), "-m", "deskbuddy.bridge_main"])
        self.assertEqual(self._text(tree, "t:Settings/t:RestartOnFailure/t:Count"), "7")
        self.assertEqual(self._text(tree, "t:Settings/t:RestartOnFailure/t:Interval"), "PT2M")
        self.assertEqual(self._text(tree, "t:Settings/t:ExecutionTimeLimit"), "PT0S")
        self.assertEqual(self._text(tree, "t:Settings/t:DisallowStartIfOnBatteries"), "false")
        self.assertEqual(self._text(tree, "t:Settings/t:StopIfGoingOnBatteries"), "false")
        self.assertEqual(self._text(tree, "t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")
        self.assertEqual(self._text(tree, "t:Settings/t:Hidden"), "true")
        self.assertEqual(self._text(tree, "t:Principals/t:Principal/t:LogonType"), "InteractiveToken")
        self.assertEqual(self._text(tree, "t:Principals/t:Principal/t:RunLevel"), "LeastPrivilege")
        self.assertIsNotNone(tree.find("t:Triggers/t:LogonTrigger", NS))
        self.assertIsNone(tree.find(".//t:Password", NS))

    def test_paths_with_spaces_survive(self) -> None:
        args = ["-c", 'print("a b")', "two words", str(self.root / "x y.txt")]
        tree = self._installed([str(self.program), *args])
        command = self._text(tree, "t:Actions/t:Exec/t:Command")
        self.assertEqual(command, f'"{self.program}"')
        arguments = self._text(tree, "t:Actions/t:Exec/t:Arguments")
        self.assertEqual(arguments, subprocess.list2cmdline(args))
        if sys.platform == "win32":
            self.assertEqual(_split_windows(f"{command} {arguments}"), [str(self.program), *args])
        self.assertEqual(self._text(tree, "t:Actions/t:Exec/t:WorkingDirectory"), str(self.root))

    def test_odd_characters_are_escaped(self) -> None:
        tree = self._installed([str(self.program), "-c", "1 < 2 & 3 > 'x'"])
        self.assertIn("1 < 2 & 3 > 'x'", self._text(tree, "t:Actions/t:Exec/t:Arguments"))

    def test_xml_file_is_removed_after_create(self) -> None:
        self.service.install([str(self.program)], self.root)
        self.assertFalse(Path(_arg(self.fake.calls[-1], "/XML")).exists())


def _split_windows(command_line: str) -> list[str]:
    """Split a command line the way the C runtime does (CommandLineToArgvW)."""
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32")
    kernel32 = ctypes.WinDLL("kernel32")
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command_line, ctypes.byref(count))
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        kernel32.LocalFree(argv)


class Behaviour(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="db svc ")
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name) / "work dir"
        self.program = str(self.work / "python w.exe")
        self.fake = FakeSchtasks()
        self.service = _make(self.fake)

    def test_idempotent_install_uses_force(self) -> None:
        self.service.install([self.program, "-m", "a"], self.work)
        self.service.install([self.program, "-m", "b"], self.work)
        self.assertEqual(list(self.fake.tasks), ["DeskBuddyTest"])
        self.assertIn("<Arguments>-m b</Arguments>", self.fake.tasks["DeskBuddyTest"])
        creates = [call for call in self.fake.calls if call[0] == "/Create"]
        self.assertTrue(all("/F" in call for call in creates))

    def test_relative_or_empty_command_installs_nothing(self) -> None:
        for command in (["pythonw.exe", "-m", "x"], [], ["scripts\\pythonw.exe"]):
            with self.assertRaises(ServiceError):
                self.service.install(command, self.work)
        self.assertEqual(self.fake.calls, [])

    def test_status_mapping(self) -> None:
        self.assertEqual(self.service.status().state, ServiceState.NOT_INSTALLED)
        self.service.install([self.program], self.work)
        status = self.service.status()
        self.assertEqual(status.state, ServiceState.STOPPED)
        self.assertIn("Ready", status.detail)
        self.assertIn("267011", status.detail)
        self.fake.running.add("DeskBuddyTest")
        self.assertEqual(self.service.status().state, ServiceState.RUNNING)
        self.fake.fail_next = SchtasksResult(1, "", "ERROR: Access is denied.")
        status = self.service.status()
        self.assertEqual(status.state, ServiceState.STOPPED)
        self.assertIn("Access is denied", status.detail)

    def test_status_never_raises(self) -> None:
        def broken(_args: Sequence[str]) -> SchtasksResult:
            raise FileNotFoundError("schtasks.exe")

        service = TaskSchedulerService("X", 1, 60, runner=broken, user="u")
        self.assertEqual(service.status().state, ServiceState.NOT_INSTALLED)
        with self.assertRaises(ServiceError):
            service.install([self.program], self.work)

    def test_failures_carry_the_tool_message(self) -> None:
        self.fake.fail_next = SchtasksResult(1, "", "ERROR: The task XML is malformed.")
        with self.assertRaises(ServiceError) as caught:
            self.service.install([self.program], self.work)
        self.assertIn("The task XML is malformed", str(caught.exception))

    def test_uninstall_ends_then_deletes(self) -> None:
        self.service.install([self.program], self.work)
        self.service.start()
        self.service.uninstall()
        verbs = [call[0] for call in self.fake.calls if call[0] != "/Query"]
        self.assertEqual(verbs, ["/Create", "/Run", "/End", "/Delete"])


ENABLE_REAL = sys.platform == "win32" and os.environ.get("DESKBUDDY_TEST_SCHTASKS") == "1"


@unittest.skipUnless(ENABLE_REAL, "real Task Scheduler test: set DESKBUDDY_TEST_SCHTASKS=1 on Windows")
class TaskSchedulerServiceRealContract(ServiceManagerContract, unittest.TestCase):
    """Registers, runs and removes a uniquely named task. Leaves nothing behind."""

    def make_manager(self) -> ServiceManager:
        self.task_name = f"DeskBuddyTest-{uuid.uuid4().hex[:10]}"
        self.addCleanup(self._assert_gone)
        return TaskSchedulerService(self.task_name, 1, 60)

    def command(self) -> list[str]:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        return [str(pythonw), "-c", "import time; time.sleep(30)"]

    def _assert_gone(self) -> None:
        result = run_schtasks(["/Query", "/TN", self.task_name])
        self.assertNotEqual(result.returncode, 0, f"task {self.task_name} was left registered")


if __name__ == "__main__":
    unittest.main()
