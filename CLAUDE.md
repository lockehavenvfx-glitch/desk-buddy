# desk-buddy (Windows port)

Fork of joebentham/desk-buddy. Upstream is macOS-only on the host side; this branch adds a
Windows host and a deer character. Read `docs/PORT_PLAN.md` first, then `docs/PROTOCOL.md`.

## Ground rules

- **Do not edit upstream files.** That is everything under `tools/`, `design/`, `enclosure/`,
  `tests/test_bridge.py`, `tests/test_lumpbar_frames.py`, `README.md`. The single exception is
  `firmware/src/main.cpp` (work package H only). New code goes in `deskbuddy/`, `config/`,
  `art/deer/`, `docs/`, `tests/contracts/`, `tests/port/`.
- **Contracts are fixed.** `deskbuddy/contracts.py`, `deskbuddy/errors.py`, `config/*.yaml`
  key names and everything in `tests/contracts/` are owned by the main session. If a contract
  looks wrong or unclear, stop and report it. Do not change it and do not work around it.
- **No display or shot values in code.** Width, height, pixel count, fps, byte budgets,
  partition sizes and offsets, crop and safe-area numbers, colours, palette sizes: all come
  from `config/display.yaml`, `config/states.yaml` or an art manifest, through
  `deskbuddy.config`. `tests/port/test_no_hardcoded_display.py` scans for literals. A literal
  that only looks like one gets a trailing `# not-display: <reason>` comment.
- **Windows first.** Nothing that runs on the PC may need bash, zsh, jq, or any Unix tool.
  `bash` on this machine's PATH is the WSL launcher; never call it.
- Nothing outside the repo is written, except by the installers the user runs
  (`%USERPROFILE%\.desk-buddy`, `~/.claude/settings.json` with backup, one scheduled task).
- Lump's drawings and sounds are CC BY-NC 4.0. Never copy them into `art/deer/`.

## Conventions

### Python

- Python **3.10** compatible. No `tomllib`, `typing.Self`, `StrEnum`, `ExceptionGroup`,
  `except*`. Every module starts with `from __future__ import annotations`.
- Standard library first. Allowed third-party: `pyserial`, `PyYAML`, `Pillow`, `numpy`
  (art only), `esptool` (flash only). Anything else needs approval. Import `serial`,
  `PIL`, `numpy`, `winsound`, `esptool` **inside** the function or class that needs them, so
  contracts, config and fakes import on a bare interpreter and on non-Windows CI.
- Style: 4 spaces, 100 columns, double quotes, one statement per line. (Upstream's dense
  style is not the model.) No wildcard imports. No mutable default arguments.
- Naming: modules and functions `snake_case`, classes `PascalCase`, constants
  `UPPER_SNAKE`. Protocol names are the plain noun (`SoundPlayer`); implementations are
  prefixed by what they are (`WinsoundPlayer`, `FakeTransport`, `NullWatcher`).
  Private helpers start with `_`.
- Types: everything public is annotated. `pyright` strict must pass on `deskbuddy/`.
  Data carriers are `@dataclass(frozen=True)`. No bare `dict` across a module boundary when
  a dataclass exists for it. No `Any` except at JSON boundaries, narrowed immediately.
- Docstrings: one line saying what it does, then only what a caller cannot guess (units,
  ownership, thread it runs on). No restating the signature.

### Errors

- Raise the types in `deskbuddy/errors.py`. All derive from `DeskBuddyError`.
  Messages are for the user: say what happened, the value involved, and what to do next.
- Never `except Exception: pass`. Catch the narrowest type. A broad catch is allowed only at
  a thread's top level or a callback boundary, and must log with `log.exception`.
- Long-running loops (the board link, the bridge) never die from one bad input: catch, log,
  continue. Command-line tools are the opposite: fail fast with exit code 1 and one clear line.
- Budget and validation failures state the numbers: actual, limit, and by how much.
- No retry loops on hardware. Try once (twice where the contract says so), then raise
  `HardwareAttentionNeeded` with the exact instruction for the person.

### Logging

- `log = logging.getLogger("deskbuddy.<module>")` at module top. Library code never calls
  `logging.basicConfig` and never prints. Only `__main__` entry points print.
- Levels: `info` for state changes a user would want in `bridge.log`, `debug` for per-line
  traffic, `warning` for degraded-but-working, `exception` in broad catches.
- Never log secrets: Wi-Fi password, pairing token, Slack token, calendar URL.
- Repeating failures are logged once per distinct message, not once per retry.

### Windows paths

- `pathlib.Path` everywhere inside the code. Convert to `str` only at an API that needs it.
- Never build a path with string concatenation or a hardcoded separator. Never assume a path
  has no spaces (the user's prompt folder is `F:\Unreal Projects\gamedev 5.7 - 5.8\prompts`).
- Subprocesses: always an argument **list**, never `shell=True`, never a joined string.
- Paths written into files other programs read (settings.json, Task Scheduler XML) are
  absolute and use forward slashes where the consumer accepts them; where a command string is
  unavoidable it must survive a path with spaces, and a test proves it with such a path.
- The home directory comes from `PathProvider`, never from `~` expansion in new code.
- Text files: `encoding="utf-8"` and `newline="\n"` on every `open` for writing. JSON files
  the upstream bridge reads keep upstream's format (2-space indent, trailing newline).
- Atomic writes for anything another process reads: write `name.tmp`, then `os.replace`.

### Tests

- `unittest`, discovered with `python -m unittest discover -s tests -t .` (upstream uses
  unittest; no pytest dependency).
- `tests/contracts/`: one file per contract. Each defines a mixin with the contract's
  checks and applies it to the reference fake. Implementations add a subclass of the same
  mixin in `tests/port/`. Do not edit the mixins.
- `tests/port/`: implementation tests. File name `test_<module>.py`.
- No test touches the real board, the real speakers, the real Task Scheduler, the real
  `~/.claude` or the real `~/.desk-buddy`. Use `FakeTransport`, the null platform classes,
  `tempfile.TemporaryDirectory()` and `DESKBUDDY_HOME`. Tests that need Windows APIs are
  decorated `@unittest.skipUnless(sys.platform == "win32", ...)` and still must not have side
  effects outside a temp directory.
- At least one test per module uses a directory whose name contains a space.
- A work package is done when: its contract mixin passes against the implementation, its own
  tests pass, the whole suite passes, and `pyright` reports 0 errors. Report the exact
  command lines and their output tails.

### Commands

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v     # whole suite
.\.venv\Scripts\python.exe -m unittest tests.contracts -v            # contracts only
.\.venv\Scripts\pyright.exe deskbuddy                                # type check
```
