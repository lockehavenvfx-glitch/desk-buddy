# Windows port plan

Port of joebentham/desk-buddy to Windows 10/11, with the Lump character replaced by deer
animation cycles. Written at Phase 0 from upstream commit `f8c5750`. Branch: `windows-port`.

## 1. What recon found

### Machine state (2026-11-20)

| Item | State |
|---|---|
| Python | 3.10.6 (`py -3.10`). All port code must run on 3.10. |
| Installed packages | PyYAML 6.0.1, Pillow 10.0.1, numpy 1.24.2 |
| Missing packages | pyserial, esptool, pyright (or mypy), icalendar, recurring-ical-events |
| PlatformIO | **Not installed** (`pio` not on PATH, no `~/.platformio`) |
| curl | `C:\Windows\System32\curl.exe` present |
| jq | Not installed (upstream status line needs it; the port does not) |
| `bash` on PATH | `C:\Windows\System32\bash.exe`, the WSL launcher, not Git Bash. Nothing in the port may call `bash`. |
| Bonjour service | Running, so `lump.local` has a chance of resolving. Still to be verified with the board. |
| Serial ports | Only `COM1` (motherboard port). The board is not plugged in. |
| `~/.claude/settings.json` | Exists; no `hooks` section and no `statusLine`. |
| `~/.desk-buddy` | Does not exist. |
| Claude Code | 2.1.329 |

### A correction to the brief

The brief says the ESP32-S3 uses native USB and the COM number can change after reset.
Upstream's `platformio.ini` and `paced_esptool.py` say this board talks through a **CH343
USB-serial bridge chip**. With a bridge chip the COM number normally stays the same across
resets, esptool can usually enter download mode by itself over DTR/RTS, and the expected
Device Manager entry is "USB-Enhanced-SERIAL CH343 (COMn)" (WCH driver) or "USB Serial Device
(COMn)" (Windows' built-in driver), VID:PID `1A86:55D3`.

The port handles both cases: port selection matches a list of known VID:PID pairs from YAML
(WCH `1A86:*` and Espressif native `303A:*`), always re-scans after a reset, and never stores
a COM number except as an explicit YAML override. Which one this board really is gets settled
at bring-up, when the port list is printed.

## 2. macOS dependencies and their Windows replacements

| Upstream piece | macOS mechanism | Windows replacement | Module |
|---|---|---|---|
| Bridge autostart | launchd LaunchAgent, `KeepAlive` | Task Scheduler task at logon, restart on failure, `pythonw.exe` from `%USERPROFILE%\.desk-buddy\venv` | `deskbuddy/platform/windows/service.py` |
| Bridge stdout/stderr | launchd `StandardOutPath` | Launcher redirects `sys.stdout`/`sys.stderr` to `bridge.out` before importing the bridge. Under `pythonw` both are `None`, and upstream calls `sys.stderr.isatty()` at import. | `deskbuddy/bridge_main.py` |
| Board discovery | `glob("/dev/cu.usbmodem*")` | pyserial `list_ports`, matched by VID:PID, YAML override | `deskbuddy/device/ports.py` |
| Sounds | `afplay -v <vol> <wav>` via `subprocess.Popen` | `winsound` (WAV only) behind `SoundPlayer` | `deskbuddy/platform/windows/sound.py` |
| Claude app state (Chat/Cowork) | Swift helper reading the accessibility tree, POSTs to `/app` | `NullWatcher` for v1. Extension point: anything that POSTs the same `/app` JSON. | `deskbuddy/platform/null.py` |
| Front app and focused session | `lsappinfo`, `~/Library/Logs/Claude` | `NullFocus` (`front=False`) for v1 | `deskbuddy/platform/null.py` |
| Account of a running app | `ps -o command=` | Not needed while the watcher is null | none |
| Slack "is Slack in front" | `lsappinfo` | Upstream already catches the failure and returns False. Left alone. | none |
| Hook command | `curl ... -o /dev/null -H '...' ... \|\| true` (sh syntax) | A command with no shell-specific syntax (see 5.3) | `deskbuddy/hooks.py` |
| Status line | `statusline.sh` (bash, jq, curl) | `python -m deskbuddy.statusline` | `deskbuddy/statusline.py` |
| Flash | `flash.sh`, `launchctl bootout` to free the port | `python -m deskbuddy.flash`, stops the scheduled task first | `deskbuddy/flash.py` |
| Wi-Fi setup | `/dev/cu.usbmodem*`, `/etc/localtime` footer for POSIX TZ, `ipconfig getsummary en0` | Port scan, Windows time zone mapped to a POSIX TZ rule, `netsh wlan show interfaces` | `deskbuddy/wifi_setup.py` |
| OTA | `pio` on PATH, `~/.desk-buddy/config.json` | Same logic, paths from `PathProvider`, `--host` IP override | `deskbuddy/ota.py` |
| Art bake | Chrome page posting frames to `export_frames.py` | PNG sequence baker (Pillow), no browser. Upstream path untouched for Lump. | `deskbuddy/art/` |
| Mac menu bar Lump | Swift app, `lumpbar/` | Out of scope | none |
| STL export | `export_stl.sh` (OpenSCAD) | Out of scope (STLs are already in the repo) | none |
| Install prerequisites | `brew`, `xcode-select` | pip into a venv; PlatformIO via pip | README_WINDOWS.md |

### Keeping upstream mergeable

Upstream files are **not edited**, with one exception (firmware, see 6). `tools/buddy_bridge.py`
already takes its device, focus and sounds as constructor arguments
(`Buddy(dev=, focus=, sounds=)`), so the Windows launcher imports it unchanged and injects
Windows adapters:

- `dev`: the port's `BoardLink` (replaces upstream `Device`).
- `focus`: `NullFocus`.
- `sounds`: upstream `Sounds` unchanged. It spawns `afplay` through the module's `subprocess`
  name; the launcher replaces that one name with a shim that routes `afplay` calls to the
  `SoundPlayer` and passes everything else through. All of upstream's sound rules (gaps,
  picks, night quiet, gag timing) keep working without a copy.
- HTTP server, hook rules, calendar, Slack, state file: upstream code, untouched.

Everything new lives in `deskbuddy/` (package), `config/`, `art/deer/`, `docs/`, and
`tests/contracts/`, `tests/port/`. Upstream's `tests/test_bridge.py` must keep passing on Windows.

## 3. Existing behaviour the port must preserve

Full detail is in `docs/PROTOCOL.md` (Phase 1). Summary:

### Bridge state machine (per session, then merged)

Hook event to session state:

| Hook event | Session state |
|---|---|
| SessionStart | idle (plays `hello` if nothing happened for 2 h and mood is idle or night) |
| UserPromptSubmit | working (clears "unseen") |
| PreToolUse | alert if tool is AskUserQuestion or ExitPlanMode, otherwise working |
| PermissionRequest, Elicitation | alert |
| PostToolUse, PermissionDenied, ElicitationResult | working |
| PostToolUseFailure | working, plus `oops` event (rate limited, only while working) |
| Notification | alert if `notification_type` is one of permission_prompt, elicitation_dialog, elicitation_url_dialog, agent_needs_input; otherwise ignored |
| Stop, StopFailure | done |
| SessionEnd | session removed |

Merged mood, highest priority first: `meeting` (45 s at meeting start) > `done` (celebration:
8 s, or 3.5 s if other sessions are busy) > `alert` > `letter` (Slack VIP) > `working` >
`awake` (finished and unseen, or snoozed) > `idle` > `night` (00:00 to 08:00, after 5 quiet minutes).

The board adds two moods on its own: `alert` becomes `waiting` after 45 s, `working` becomes
`longhaul` after 10 min. Stale rules: working with no events for 8 min, or alert for 15 min,
counts as idle.

So the ten mood names that exist are: `idle working alert done waiting longhaul night meeting
awake letter`. The brief's "needs_you" is `alert` (and `waiting`).

### Message formats

- HTTP on `127.0.0.1:47823`: `POST /hook /app /usage /calendar /cmd /play /sound`,
  `GET /status /sound /play`.
- Board link: newline-terminated text at 115200 baud over serial, or TCP port 4210 after
  `k <token>`. Commands `s e p o c i T h ? W w X`. Board prints `tap`, `gag <name>`, `resync`,
  `desk-buddy lump ready: ...`.
- OTA: HTTP on port 80 with `X-Lump-Token`: `GET /info`, `POST /update/app`, `POST /update/art`.

## 4. Art format and budget

`lump.bin` version 3, little-endian (from `tools/export_frames.py` and `parseAnim()`):

```
"LUMP"  u16 version=3  u16 nFrames  u8 nMoods  u8 fps
per mood:      u8 base mood index, u8 nameLen, name
u8 nSeqs
per sequence:  u8 kind (0 loop, 1 transition, 2 event), u8 from, u8 to,
               u8 nameLen, name, u16 length, u16 frame index per tick
u32 offset[nFrames]            (from start of frame data)
frame data:    runs of [u8 count 1..255][u16 rgb565 big-endian] until width*height pixels
```

Facts that shape the deer pipeline:

- **Budget.** The `lump` partition is `0xBE0000` = 12,451,840 bytes at offset `0x410000`.
  Upstream's stated budget is 12 MB. Lump today: 10,990,195 bytes, 1,335 unique frames,
  177 sequences, about 8.2 KB per frame.
- **Compression is plain run-length.** Lump's flat cartoon colours compress to 8 KB a frame.
  A rendered deer with gradients and anti-aliasing can cost up to 172.8 KB a frame
  (57,600 pixels x 3 bytes), which would be only 72 frames. The baker must therefore reduce
  colours (palette quantization, no dithering, since dithering destroys runs) and has a
  configured ladder of palette sizes to step down until the blob fits. If the smallest step
  does not fit, it fails with the numbers.
- **Frames are deduplicated** by content, and sequences are lists of frame indices. Mapping
  several moods to the same cycle costs no extra art bytes. Playing a 12 fps source at the
  blob's 24 fps is done by repeating indices, also free.
- **Limits in firmware:** at most 12 moods, 250 sequences, 65,535 frames, names under 256 bytes.
- **All ten moods must exist in the blob, each with a loop.** The firmware looks up `waiting`,
  `longhaul`, `night` and `idle` by name without checking the result; a blob missing one of
  them would index out of bounds. The bridge sends the other six. The baker enforces this.
- **Transitions and events are optional.** With no transition the firmware cuts. With no
  event (`hello`, `oops`, `fidget_*`, `tap_*`) the firmware answers `err unknown event` and
  carries on. Deer v1 ships none.
- **Body tint hazard.** The firmware recolours every pixel that looks like a mix of magenta
  and cream (roughly: red clearly above green, and blue high). That is how Lump changes
  colour. Deer pixels in the pink/magenta/purple range would be recoloured to orange.
  Browns, greys, whites, greens and yellows are not affected. The deer manifest sets
  `body_tint: false`, which turns the recolour off in the generated firmware header, and the
  baker reports how many pixels would be affected if it were on.
- **Display values in the firmware.** `240` is hardcoded upstream in the panel setup, the
  sprite, the decoder and the overlay positions. `fps` comes from the blob.

## 5. Module boundaries

```
config/
  display.yaml        single source of truth: display, art budget, device, bridge port
  states.yaml         mood -> animation mapping (+ placeholder effects)
art/deer/
  manifest.yaml       animations: name, source dir, fps, loop
  <animation>/frame_0001.png ...
deskbuddy/
  config.py           typed loaders for the YAML files (the only place they are parsed)
  contracts.py        Protocols and dataclasses (Phase 1, owned by Fable)
  errors.py           exception types
  paths.py            PathProvider implementation
  device/
    transport.py      SerialTransport, WifiTransport, FakeTransport
    ports.py          port scan and board selection
    link.py           BoardLink: picks a transport, reconnects, callbacks (replaces upstream Device)
  platform/
    null.py           NullWatcher, NullFocus, NullSoundPlayer, NullServiceManager
    windows/service.py   Task Scheduler ServiceManager
    windows/sound.py     winsound SoundPlayer
  art/
    lumpbin.py        read/write/validate the LUMP v3 format
    bake.py           PNG sequences -> blob, budget ladder
    effects.py        placeholder effects (pulse border, brighten, dim)
    preview.py        contact sheet and prism-footprint preview
  firmware_header.py  generates firmware/include/display_config.h from YAML
  bridge_main.py      Windows launcher for upstream tools/buddy_bridge.py
  hooks.py            hook installer / uninstaller
  statusline.py       status line command
  flash.py            build + flash, dry run, paced fallback
  wifi_setup.py, ota.py
tests/
  test_bridge.py      upstream, untouched
  contracts/          contract tests (Phase 1, owned by Fable)
  port/               implementation tests (Phase 2)
```

### 5.1 Parallel work packages for Phase 2

Independent of each other once the contracts exist:

| Package | Scope | Depends on |
|---|---|---|
| A | Task Scheduler `ServiceManager`, install/uninstall | contracts |
| B | winsound `SoundPlayer` + `afplay` shim | contracts |
| C | Hook installer + status line | contracts |
| D | Port scan, `SerialTransport`, `WifiTransport`, `BoardLink` | contracts |
| E | Art: `lumpbin`, baker, effects, preview | contracts |
| F | Flash tool, Wi-Fi setup, OTA | D |
| G | No-hardcode test, upstream test run on Windows, end-to-end FakeTransport test | A to E |
| H | Firmware header generation + the minimal `main.cpp` patch | contracts |

### 5.2 Runtime layout

`%USERPROFILE%\.desk-buddy\` (override: `DESKBUDDY_HOME`, same variable upstream uses):
`venv\`, `bridge.log`, `bridge.out`, `state.json`, `config.json`, `sounds.json`, `sounds\`,
`meetings.json`. The venv gets the repo as an editable install, so the running bridge reads
`config/*.yaml` and `tools/buddy_bridge.py` straight from `D:\repos\desk-buddy`. There are no
copies to go stale. Moving the repo means running the installer again.

### 5.3 Hook command contract

From the Claude Code hooks documentation (checked 2026-11-20): on Windows a hook's `command`
string runs under Git Bash when Git for Windows is installed and under PowerShell otherwise,
unless the hook sets `"shell"`. A hook may instead use **exec form**, a `command` that is a
real `.exe` plus an `args` array, which involves no shell at all. The status line has no exec
form and no `shell` field; it runs under Git Bash or PowerShell, and backslashes in it are
eaten by Git Bash. Stop and UserPromptSubmit take no matcher. What an async hook's non-zero
exit shows the user is not documented.

So the installed hook entry must:

1. use exec form: `command` is an absolute path to an `.exe`, written with forward slashes,
   and everything else is in `args`. No shell syntax can then matter;
2. be recognisable: the bridge URL `http://127.0.0.1:47823/hook` appears as one of the `args`
   (upstream's marker `127.0.0.1:47823/`). The port's uninstaller finds both this form and
   upstream's shell form;
3. exit 0 and print nothing when the bridge is not running, and return within 1 second;
4. keep upstream's `"async": true` and per-event matcher table, except no matcher on Stop and
   UserPromptSubmit (already the case upstream);
5. be tested by actually running `[command, *args]` with hook JSON on stdin, against a fake
   listener and against a closed port, from a directory whose path contains a space.

The status line command is a single string with forward slashes and double quotes only, that
parses the same under Git Bash and PowerShell, and is tested under whichever of the two exists.

## 6. The one upstream edit: firmware

`firmware/src/main.cpp` gets a minimal patch: include a generated `display_config.h` and use
its constants in place of the literal `240`s, the mirror flag, and the tint switch. The header
is generated from `config/display.yaml` and the active art manifest by a PlatformIO pre-build
script, and is not committed. The baked blob is validated against the same YAML before
flashing (every frame must decode to exactly width x height pixels; total size within budget
and within the partition from `partitions_lump.csv`).

## 7. Deer art plan

- Input: `art/deer/<animation>/frame_0001.png ...`, transparent or black background.
- `config/states.yaml` default mapping:

| Mood | Animation | Effect | Status |
|---|---|---|---|
| idle | deer idle | none | real |
| working | deer run | none | real |
| longhaul | deer run | none | alias of working |
| alert | deer idle | amber pulse border | **TODO placeholder** |
| waiting | deer idle | faster amber pulse border | **TODO placeholder** |
| done | deer run | brighten pulse | **TODO placeholder** |
| awake | deer idle | none | alias of idle |
| night | deer idle | dimmed | placeholder |
| meeting | deer idle | blue pulse border | placeholder (only used with a calendar) |
| letter | deer idle | none | placeholder (only used with Slack) |

- Preview tool: contact sheet of baked frames (decoded back from the blob, so it shows what
  the board will show after quantization), masked to the prism footprint from YAML.

## 8. Risks and open questions

1. **First flash through a USB-A to C adapter.** Order of attack is in the brief. Plain
   (unpaced) esptool first; `--paced` fallback uses upstream's `paced_esptool.py` unchanged.
2. **CH343 driver.** Windows 10 may need the WCH CH343SER driver if the built-in one
   misbehaves at 921600 baud.
3. **Deer art size** is unknown until the PNGs exist. The budget ladder handles it or fails loudly.
4. **Lump sounds** are also CC BY-NC. They are generated locally by upstream scripts and never
   committed; they stay a local-use default and can be switched off in `sounds.json`.
5. **"Unseen" sparkle** cannot clear by you looking at the session (no window watcher). It
   clears on your next prompt, on a tap, or after 15 minutes.
6. **Mood names vs. the brief.** `states.yaml` uses the real mood names; the README maps the
   brief's words to them.

## 9. What bring-up taught us (2026-11-20)

Everything above was written before the board was plugged in. What turned out to be true:

**Hardware**
- The board is a CH343 USB-serial bridge (`1A86:55D3`), not native USB. It enumerated through a
  USB-A to USB-C adapter as "USB-Enhanced-SERIAL CH343 (COM3)" with the WCH driver. The COM
  number did not change across resets.
- Plain esptool (v5.6, stub loader, 921600 baud) connects and writes first try. No BOOT button,
  no paced upload. macOS's dropped-bytes problem does not exist here. Full 16 MB read: 3 min 48 s;
  1.1 MB firmware: 9 s; 4 MB art: 12 s.
- Opening the port with DTR and RTS low does not reset the board.
- Upstream's orientation (LovyanGFX rotation 4) is correct for this prism. It is now
  `display.orientation` in YAML and reaches the firmware through the generated header.
- A tinted patch in one corner of the picture was protective tape on the product, not software.
- The factory firmware answers nothing on the command link, so "silent board" before the first
  flash is normal.

**Windows**
- `bash` on PATH is the WSL launcher. Claude Code runs shell-form hooks under Git Bash if
  installed, else PowerShell; the port sidesteps this with exec-form hooks (`command` = an
  `.exe`, `args` = a list), which Claude Code 2.1.329 accepts and which already-open sessions
  picked up without a restart.
- A client that closes a socket with unread reply bytes makes Windows reset the connection.
  Upstream's handler replies before it processes a hook, so that reset made the bridge drop
  about 1 event in 6. `hook_client` now reads the reply to the end. (Two aborted connections
  still appeared in `bridge.out` over an afternoon; not traced.)
- Connecting to a closed localhost port takes about 2 s to be refused on Windows, so the hook
  client caps its connect at 0.25 s.
- `pythonw` has no stdout/stderr (`None`); upstream's bridge calls `sys.stderr.isatty()` at
  import, so the launcher redirects both to `bridge.out` first. PowerShell cannot capture a
  `pythonw` program's output even when it works; test such commands through a pipe from Python
  or Git Bash.
- Windows will not delete an open file. Upstream's bridge tests delete their `bridge.log` in
  `setUp`; `tests/port/test_upstream_bridge.py` runs them unmodified by closing the log handler
  first, and `tests/__init__.py` keeps plain discovery away from `tests/test_bridge.py`.
- Task Scheduler reports a task stopped about 250 ms before its processes exit, so `stop` waits
  1.5 s before the COM port is assumed free. `schtasks` output is parsed in English.
- winsound: purging a playing sound takes 40 to 80 ms, so a new sound simply replaces the old
  one; volume is done by caching a sample-scaled copy of the WAV.

**Art**
- Flat toon-shaded deer bake to about 3 MB for five cycles at the full 64-colour palette; the
  ladder never had to step down. The budget is not the constraint; legibility at 240 px is.
- Renders arrive at 30 fps and the baker resamples them; the manifest must say the real rate.
- Cycles that are each centred on their own extent make the deer jump between states. The
  manifest's per-animation `offset` fixes that; `done` needed `[63, 0]`, found by matching its
  first frame to idle's (99% overlap), not from the renderer's own estimate (85).
- The firmware's body tint would recolour pink/magenta/purple, and counts many browns once they
  are dimmed, so deer art is flashed with `ART_BODY_TINT 0`. The usage-colour feature is
  therefore inert with deer art.
- The firmware needs all ten mood names in the blob; missing transitions and events are safe.

**The herd** (added after bring-up, not in the original brief)
- One deer per Claude Code session on depth layers: `config/herd.yaml`, a `HERD` v1 sprite
  section stored after the LUMP blob, a `g` board command, a compositor in `main.cpp`, and
  `deskbuddy/herd.py` beside the unmodified upstream bridge. PROTOCOL.md section 8.
- This is where the firmware stops being a small patch on upstream: about 170 lines in one
  delimited block plus five one-line hooks.
- Nine sprites at 24 fps drew without complaint on the ESP32-S3.
- Upstream's bridge only knows "an event arrived", so a session whose reply had ended looked
  finished while its subagents or a long command were still going, and its deer stood still.
  `deskbuddy/herd.py` now tracks work in flight itself: start/stop pairs keyed by `agent_id`
  and `tool_use_id`, and the `background_tasks` list Claude Code puts on `Stop` and
  `SubagentStop`, which is authoritative when present and also covers background shell
  commands. Nothing in upstream's bridge changed; the reporter sees each hook payload first.
- That list is not in Claude Code's hook documentation as we read it. Its shape was found by
  logging field names (never values) from real events: `{id, type: "subagent" | "shell",
  status: "running", description, agent_type | command}`. The reporter still logs the field
  names of each new event shape once, so a change in a later Claude Code version shows up in
  `bridge.log`.
- A finished background task re-invokes its session, which then ends a reply with a fresh
  list, so the count corrects itself. The 60-minute `busy_timeout_minutes` only matters for
  work that ends without the session speaking again.

**Process**
- Tests that read the owner-editable YAML (`config/states.yaml`, `config/herd.yaml`) broke every
  time the owner changed a mapping. They now use frozen copies in `tests/contracts/fixtures/`.
  Only tests about the real files' validity may read the real files.
- Contract mixins written before any implementation existed held up; the two contract changes
  made afterwards (orientation, manifest offset) were both small and came from the owner.

## 10. Milestones

| Phase | Output | Review gate |
|---|---|---|
| 0 | this file | done |
| 1 | CLAUDE.md conventions, `deskbuddy/contracts.py`, `config/*.yaml`, `tests/contracts/`, `docs/PROTOCOL.md` | review 1 |
| 2 | packages A to H | review 2 |
| 3 | deer manifest, bake, preview | done: five cycles in `art/deer` |
| 4 | bring-up with the board | done 2026-11-20 (README_WINDOWS.md status table) |
| 5 | the herd | done 2026-11-20 |
