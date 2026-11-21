# desk-buddy (Windows port)

Fork of joebentham/desk-buddy. Upstream is macOS-only on the host side; this branch
(`windows-port`) adds a Windows host, a deer character, and "the herd": one deer per Claude Code
session on the prism display.

Read in this order: `docs/README_WINDOWS.md` (how to run it, and the status table of what has
been proven on real hardware), `docs/PORT_PLAN.md` (design, and section 9 for what bring-up
taught us), `docs/PROTOCOL.md` (every message between hooks, bridge and board; section 8 is the
herd).

## Where things stand

- Working end to end on the owner's PC since 2026-11-20: firmware and deer art on the board,
  the bridge as scheduled task `DeskBuddyBridge`, hooks in `~/.claude/settings.json`.
- A deer runs while its session has work in flight (subagents, a long tool call, background
  shell commands), not only while hook events arrive: `deskbuddy/herd.py`, PROTOCOL.md
  section 8. Fifteen hook events are installed, including `SubagentStart`/`SubagentStop`.
- On hold by the owner's choice, do not build: showing CPU / RAM / GPU / VRAM on the cube, and
  per-deer scale or speed.
- On a new machine: `setup_windows.ps1`, then README_WINDOWS.md section 0.
- Since 2026-11-21 the board runs on a USB charger and the bridge reaches it over Wi-Fi
  (`lump.local:4210`), not COM3. `flash` needs it plugged back into the PC.
- Not yet tried on hardware: OTA, `flash --restore`, sounds (installed muted),
  start-at-logon after a reboot.
- Stubbed on purpose: the Claude desktop app watcher (`NullWatcher`), tap gags and `/play`
  animations (deer art has no events), `meeting` and `letter` art.

## The live system (read before running anything)

- A bridge may be running from this very folder (editable install), on `127.0.0.1:47823`, holding
  the board's COM port, driven by the owner's real Claude Code sessions, including yours: your
  own hooks fire as you work. Check with `Invoke-RestMethod http://127.0.0.1:47823/status`.
- Python edits under `deskbuddy/` reach the live bridge only when the task restarts.
  `python -m deskbuddy.flash` stops and restarts it; nothing else should.
- Never open the COM port, bind port 47823, or touch `%USERPROFILE%\.desk-buddy` or
  `%USERPROFILE%\.claude` from tests or experiments. Use `python -m deskbuddy.dry_run`
  (fake board, temp folders, free port).
- Flashing is the owner's call. `--dry-run` first; one attempt; no retry loops.
- After changing art, `config/herd.yaml` layers/slots/states, or `config/states.yaml`: re-bake
  and `flash --art-only`. After changing firmware or `display.orientation`: full flash.

## Ground rules

- **Do not edit upstream files.** That is everything under `tools/`, `design/`, `enclosure/`,
  `tests/test_bridge.py`, `tests/test_lumpbar_frames.py`, `README.md`. The single exception is
  `firmware/src/main.cpp` (work package H only). New code goes in `deskbuddy/`, `config/`,
  `art/deer/`, `docs/`, `tests/contracts/`, `tests/port/`.
- **Contracts are fixed.** `deskbuddy/contracts.py`, `deskbuddy/errors.py`, `deskbuddy/config.py`,
  `deskbuddy/fakes.py`, the two format oracles `deskbuddy/art/lumpbin.py` and
  `deskbuddy/art/herdbin.py`, `config/*.yaml` key names and everything in `tests/contracts/`
  are owned by the main session. If a contract
  looks wrong or unclear, stop and report it. Do not change it and do not work around it.
- **No display or shot values in code.** Width, height, pixel count, fps, byte budgets,
  partition sizes and offsets, crop and safe-area numbers, colours, palette sizes: all come
  from `config/display.yaml`, `config/states.yaml`, `config/herd.yaml` or an art manifest,
  through `deskbuddy.config`. `tests/contracts/test_no_hardcoded_display.py` scans for literals.
  The firmware gets them from `firmware/include/display_config.h`, generated at build time. A literal
  that only looks like one gets a trailing `# not-display: <reason>` comment.
- **The YAML values are the owner's to change.** They edit mood mappings, herd layout and
  brightness freely. Tests must not depend on what the real files currently say: bake and
  bridge tests use the frozen copies in `tests/contracts/fixtures/`. Only tests about the real
  files being valid may read them.
- **The firmware is one upstream file.** Keep port changes to `main.cpp` small and delimited
  (the herd is one marked block plus one-line hooks). `HERD_MAX_*` must match
  `deskbuddy/art/herdbin.py` and `deskbuddy/config.py`.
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
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .        # whole suite (about 2 min)
.\.venv\Scripts\python.exe -m unittest discover -s tests\contracts -t .   # contracts only
.\.venv\Scripts\pyright.exe deskbuddy                                # type check, strict
.\.venv\Scripts\python.exe -m deskbuddy.dry_run                      # whole stack, fake board
.\.venv\Scripts\python.exe -m deskbuddy.art.bake                     # art -> build\art\deer.bin
.\.venv\Scripts\python.exe -m deskbuddy.art.preview --herd           # look before flashing
.\.venv\Scripts\python.exe -m deskbuddy.flash --dry-run              # what a flash would do
```

Run the suite with exactly that discover command: it is the one that runs upstream's bridge
tests through the Windows wrapper. `python -m unittest tests.test_bridge` fails on Windows by
design of upstream's test, not of the bridge.

### Things that bit us (details in docs/PORT_PLAN.md section 9)

- PowerShell 5.1 turns a native program's stderr into errors; pipe through `cmd /c "... 2>&1"`
  when you need unittest's output. It also cannot capture output from `pythonw.exe`.
- Editing tools may write CRLF. `firmware/src/main.cpp` and `platformio.ini` must stay LF
  (`git diff --stat` should show only real changes). `core.autocrlf` is false in this repo.
- An HTTP client must read the bridge's whole reply before closing, or Windows resets the
  connection and the bridge drops the request.
- PlatformIO needs `PLATFORMIO_CORE_DIR=<repo>\.platformio`; `deskbuddy.flash` and
  `deskbuddy.ota` set it themselves.
- Hook payloads carry more than Claude Code's docs list (`background_tasks` on `Stop` and
  `SubagentStop`). To learn a payload's shape, log field names only, never values: prompts and
  commands pass through there.
- Two tests that start real subprocesses (`tests.port.test_hooks` status line, and
  `tests.port.test_end_to_end`) each failed once in a full run while the PC was busy and passed
  alone and on the next full run. Cause not found; rerun before believing a single failure.
- Commit locally at milestones on `windows-port`; push to `origin` (the owner's private repo)
  when the owner asks. `upstream` is joebentham's repo: never push there.
