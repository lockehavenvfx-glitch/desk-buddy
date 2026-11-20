# desk-buddy on Windows

How to set up, run and fix the Windows port with the deer art. All commands are PowerShell, run
from the repo folder:

```powershell
cd D:\repos\desk-buddy
```

## Status

Checked on the real board on 2026-11-20 (COM3, CH343 bridge, through a USB-A to USB-C adapter):

| Step | Run on the real board? | Result |
|---|---|---|
| Bake deer art | n/a (PC only) | 4 cycles, 2.78 MB of 12 MB, 64 colours |
| Factory image backup | yes | `backups\factory_16MB_COM3_20261120.bin`, read once, not compared against a second read |
| Flash (firmware + art) | yes | plain upload at 921600 worked first try; no BOOT button, no `--paced` |
| Flash `--art-only` | yes | 2.78 MB in about 7 s |
| Flash `--restore` (factory image) | no | |
| Orientation calibration | yes | the default (upstream's setting) reads correctly; the safe-area inset is still an estimate |
| Bridge as a scheduled task | yes, started by hand | connects over USB; start at logon and restart-on-failure not yet observed |
| Hooks driving the board from Claude Code | yes | idle, working, alert, done followed on the board; real sessions drive it |
| Status line | command checked by hand | not yet seen inside a Claude Code session |
| Wi-Fi setup | no | |
| OTA update over Wi-Fi | no | |
| Sounds (winsound) | no | installed muted (`"enabled": false` in `sounds.json`) |

The bridge stack is also exercised with no board by `python -m deskbuddy.dry_run`,
`tests\port\test_end_to_end.py`, and upstream's own bridge tests.

## 1. Prerequisites

- Windows 10 or 11, Python 3.10 (`py -3.10 --version`), Git.
- The board on a USB cable plugged into a **motherboard** USB port (a back-panel USB 2.0 port is
  the safest), not a hub or a front-panel port.
- Nothing else: no WSL, bash, jq or Homebrew. (`bash` on this PC is the WSL launcher; nothing
  here uses it.)

### The repo venv (`.venv`) and PlatformIO

Everything you run by hand uses the repo's own venv, `D:\repos\desk-buddy\.venv`. PlatformIO
keeps its toolchains inside the repo too, in `D:\repos\desk-buddy\.platformio`, so nothing goes
into your user profile.

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[art,flash,dev]"
```

`deskbuddy.flash` sets `PLATFORMIO_CORE_DIR` to the repo's `.platformio` folder by itself. If
you run `pio` by hand, set it first in that PowerShell window:

```powershell
$env:PLATFORMIO_CORE_DIR = "D:\repos\desk-buddy\.platformio"
.\.venv\Scripts\pio.exe run -d firmware
```

The background bridge gets a second, small venv of its own in `%USERPROFILE%\.desk-buddy\venv`
(made by the service installer in step 4). It points at this repo, so moving the repo means
running the service installer again.

## 2. Commands, in order

### 2.1 Bake the deer art

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.art.bake
```

Reads `art\deer\manifest.yaml` and `config\states.yaml`, writes `build\art\deer.bin` and a
contact sheet next to it. It steps down the palette (64, 32, 16, 8 colours) until the blob fits
the budget, and fails with the numbers if even the smallest does not. The report lists moods
still marked `placeholder`.

Options: `--set NAME`, `--manifest PATH`, `--output PATH`, `--preview PATH`, `--no-preview`.

Look at it before flashing:

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.art.preview                 # contact sheet, as seen through the prism
.\.venv\Scripts\python.exe -m deskbuddy.art.preview --mood idle --gif
.\.venv\Scripts\python.exe -m deskbuddy.art.preview --view panel    # what the bare LCD shows
```

No deer renders yet? `python -m deskbuddy.art.standin` draws a plain stand-in animal into
`build\standin` (never into `art\deer`) so the pipeline can be tried.

### 2.2 Flash the board over USB

Check first, change nothing:

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.flash --dry-run
```

Then the real thing (builds the firmware, writes bootloader, partitions, program and art):

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.flash
```

| Option | What it does |
|---|---|
| `--no-build` | flash the existing build outputs |
| `--no-art` | skip the art blob |
| `--art-only` | write only the art blob (after a re-bake) |
| `--art PATH` | write this blob instead of the active set's |
| `--paced` | upstream's slow, robust uploader (for flaky USB) |
| `--port COM5` | use this port instead of finding the board by USB id |
| `--baud N` | flash baud rate (default from `config\display.yaml`) |
| `--restore PATH` | write a full-flash backup image (see Troubleshooting) |

The flash tool pauses the bridge's scheduled task while it owns the COM port. It tries once;
if that fails it tells you what to try and stops.

### 2.3 Install the bridge as a background task

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.service_install --dry-run   # show every step
.\.venv\Scripts\python.exe -m deskbuddy.service_install
.\.venv\Scripts\python.exe -m deskbuddy.service_install --status
```

Creates `%USERPROFILE%\.desk-buddy`, its venv, and a Task Scheduler task `DeskBuddyBridge` that
starts the bridge at logon (`pythonw.exe -m deskbuddy.bridge_main`, no window) and restarts it
if it dies. `--uninstall` stops and removes the task and leaves the folder alone.

### 2.4 Install the Claude Code hooks

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.hooks --dry-run
.\.venv\Scripts\python.exe -m deskbuddy.hooks
```

Adds one hook per event to `%USERPROFILE%\.claude\settings.json` (a backup
`settings.json.bak-YYYYMMDD-HHMMSS` is made first) and a status line that sends your usage to
the bridge. Each hook runs `%USERPROFILE%\.desk-buddy\venv\Scripts\pythonw.exe -m
deskbuddy.hook_client http://127.0.0.1:47823/hook` directly, with no shell. If the bridge is not
running the hook exits silently. Run step 2.3 first: the hooks need that venv. Restart Claude
Code sessions afterwards. Another config folder: `--config-dir PATH`.

### 2.5 Optional: Wi-Fi

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.wifi_setup
```

Asks for the network name and password (2.4 GHz only) and sends them over USB into the board.
The password is not stored on the PC. A pairing token and the board's host name go into
`%USERPROFILE%\.desk-buddy\config.json`; the bridge then falls back to Wi-Fi when there is no
USB cable. Options: `--port COMx`, `--host NAME_OR_IP` (use the IP if `lump.local` does not
resolve), `--forget` (turn the board's Wi-Fi off).

### 2.6 Optional: update over Wi-Fi (OTA)

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.ota          # build, send whatever changed
.\.venv\Scripts\python.exe -m deskbuddy.ota --art    # only the art blob
.\.venv\Scripts\python.exe -m deskbuddy.ota --app    # only the program
```

Also `--force` (send even if unchanged), `--no-build`, `--host NAME_OR_IP`. Needs step 2.5.

### 2.7 Try the whole thing with no board

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.dry_run
```

Starts a private bridge on a free port with a fake board, installs hooks into a temporary
settings.json, plays a Claude Code session through the real hook command, prints what the board
would show after each step, and exits 0 if everything held. It touches nothing outside a temp
folder and uses no real port or board. `--pause 0` runs it without pauses.

## 3. Where things live

| What | Where |
|---|---|
| Display size, fps, orientation, safe area, art budget, palette ladder, USB ids, ports | `config\display.yaml` |
| Which animation each mood plays, placeholder effects | `config\states.yaml` |
| Deer animation list (folders, fps) | `art\deer\manifest.yaml` |
| Deer PNG frames | `art\deer\<animation>\frame_0001.png ...` |
| Baked blob | `build\art\deer.bin` |
| Runtime folder (override: `$env:DESKBUDDY_HOME`) | `%USERPROFILE%\.desk-buddy` |
| Bridge log (rotating, 500 KB x 3) | `%USERPROFILE%\.desk-buddy\bridge.log` |
| Bridge crashes (stdout/stderr) | `%USERPROFILE%\.desk-buddy\bridge.out` |
| Wi-Fi token, calendar, Slack | `%USERPROFILE%\.desk-buddy\config.json` |
| Sounds on/off, volume | `%USERPROFILE%\.desk-buddy\sounds.json` |
| Sessions that survive a restart | `%USERPROFILE%\.desk-buddy\state.json` |
| Factory flash backup | `backups\` |

To force one COM port, set `device.serial.port: "COM5"` in `config\display.yaml`, or
`$env:DESKBUDDY_PORT = "COM5"` for one run.

### The herd

One small deer per Claude Code session, each showing its own session's state (`idle`,
`working`, `alert`, `done` for 8 s after it finishes, and `night` for every deer when the
bridge's mood is night). A session keeps its place until it ends; Chat/Cowork sessions get no
deer, and sessions beyond the number of slots get none until a place frees. With fewer than
`min_deer` sessions the board shows the single large deer exactly as before. The corner counters
still count every session. `GET /status` has a `herd` array: one entry per slot, `null` or
`{session, state}`.

`config\herd.yaml`:

| Field | What it sets |
|---|---|
| `enabled` | `false` turns the herd off: the bridge sends no `g` line and the board keeps the single deer |
| `min_deer` | how many sessions before the herd replaces the single deer |
| `layers` | depth layers, back to front: `name`, `scale` (of the full-size frame), `brightness` |
| `slots` | where deer stand (`layer`, `x` centre, `y` bottom, as fractions of the panel); their count is the most deer shown |
| `states` | which manifest animation each per-deer state plays |

After changing it:

- `slots`, `layers`, `states` (the animations) and `min_deer` are stored in the art, so re-bake
  (2.1) and send the art again (`deskbuddy.flash --art-only`, or `deskbuddy.ota --art`).
- Restart the bridge task so it reads the file again (it reads `enabled` and the slot count):
  `schtasks /End /TN DeskBuddyBridge` then `schtasks /Run /TN DeskBuddyBridge`.
- Look before flashing: `.\.venv\Scripts\python.exe -m deskbuddy.art.preview --herd` (a sheet of
  example line-ups composited the way the board draws them; `--herd-gif "working idle alert"`
  animates one).

## 4. Add a new deer cycle

Example: give `alert` (Claude needs you) its own animation.

1. Render it as described in `docs\DEER_FRAMES_PROMPT.txt` into a new folder, e.g.
   `art\deer\needs_you\frame_0001.png ...` (transparent or black background, same camera and
   scale as the other cycles, no pink/magenta/purple).
2. Add it to `art\deer\manifest.yaml`:
   ```yaml
     - name: needs_you
       source_dir: needs_you
       fps: 24          # the rate you rendered at; leave out to use display.fps
       loop: true
   ```
3. Point the mood at it in `config\states.yaml` and delete its `effect:` and `placeholder:`
   lines (and the TODO comment). `waiting` is alert after 45 s; point it at the same cycle or
   keep a faster pulse on it.
   ```yaml
     alert:
       animation: needs_you
   ```
4. Bake: `.\.venv\Scripts\python.exe -m deskbuddy.art.bake` (check the size and the
   placeholder list in its report).
5. Preview: `.\.venv\Scripts\python.exe -m deskbuddy.art.preview --mood alert --gif`.
6. Send it: `.\.venv\Scripts\python.exe -m deskbuddy.flash --art-only` over USB, or
   `.\.venv\Scripts\python.exe -m deskbuddy.ota --art` over Wi-Fi. No firmware rebuild needed.

## 5. Orientation calibration

The picture is turned and flipped by the panel so it reads correctly through the prism. If the
deer looks upside down or mirrored:

1. Make the pattern and flash it as the art:
   ```powershell
   .\.venv\Scripts\python.exe -m deskbuddy.art.calibrate --preview build\art\calibrate.png
   .\.venv\Scripts\python.exe -m deskbuddy.flash --art-only --art build\art\calibrate.bin
   ```
2. Look through the glass. Correct: a big arrow pointing up with "UP" at its tip, "TOP" along
   the top, cyan "L" on the left, orange "R" on the right, a red triangle top-left only, a yellow
   dot running clockwise. Arrow down: a half turn or the top-bottom flip is wrong. Dot running
   anticlockwise or letters mirrored: exactly one flip too many.
   (`--view panel` on calibrate or preview shows what the bare LCD should display.)
3. Edit `display.orientation` in `config\display.yaml` (`rotation` 0/90/180/270,
   `flip_horizontal`, `flip_vertical`).
4. Orientation is applied by the firmware, so rebuild and flash the program, then put the deer
   art back:
   ```powershell
   .\.venv\Scripts\python.exe -m deskbuddy.flash --no-art
   .\.venv\Scripts\python.exe -m deskbuddy.flash --art-only
   ```
   (or plain `deskbuddy.flash`, which does both).

## 6. Troubleshooting

### Board not found

1. Device Manager > Ports (COM & LPT) should show **USB-Enhanced-SERIAL CH343 (COMn)** (WCH
   driver) or **USB Serial Device (COMn)** (Windows' own driver), USB id `1A86:55D3`. Only
   `COM1` means the PC does not see the board at all.
2. Use a cable you know carries data. Many USB-C cables and USB-A-to-C adapters are
   charge-only: the board lights up but no COM port appears.
3. Plug into a motherboard port (back panel), not a hub, monitor or front-panel port.
4. Still nothing, or flashing stops part way: hold **BOOT**, tap **RESET**, release BOOT, then
   flash again. Try `--paced` if writes keep failing.
5. The CH343 driver from WCH can help if Windows' own driver misbehaves at high baud rates.
6. Something else holding the port (a serial monitor, the bridge): the flash tool pauses the
   bridge task itself; close any serial monitor.

### Put the factory image back

```powershell
.\.venv\Scripts\python.exe -m deskbuddy.flash --restore backups\factory_16MB_COM3_20261120.bin
```

### The bridge

- Logs: `Get-Content $env:USERPROFILE\.desk-buddy\bridge.log -Tail 30 -Wait`. A crash at
  start-up lands in `bridge.out` instead.
- Is it running: `.\.venv\Scripts\python.exe -m deskbuddy.service_install --status`.
- Ask it things (use `curl.exe`, not PowerShell's `curl` alias):

```powershell
curl.exe -s http://127.0.0.1:47823/status
Invoke-RestMethod http://127.0.0.1:47823/status
curl.exe -s -X POST --data "s done" http://127.0.0.1:47823/cmd          # raw board command
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:47823/cmd -Body "s working"
curl.exe -s http://127.0.0.1:47823/play                                  # list animation names
curl.exe -s -X POST --data "tap" http://127.0.0.1:47823/play
curl.exe -s -X POST --data "toggle" http://127.0.0.1:47823/sound
```

`/cmd` and `/play` answer `503 board not connected` when there is no board; `/play` answers
`404` for a name it does not know.

### Hooks

- Remove them: `.\.venv\Scripts\python.exe -m deskbuddy.hooks --uninstall` (removes this
  port's hooks and upstream's shell-form ones, and the status line only if it is ours).
- Put a backup back:
  ```powershell
  Get-ChildItem $env:USERPROFILE\.claude\settings.json.bak-*
  .\.venv\Scripts\python.exe -m deskbuddy.hooks --restore $env:USERPROFILE\.claude\settings.json.bak-20261120-153000
  ```
- If the status line was not installed (the installer says why), hooks still work; only the
  usage colour is missing.

### Mood names

The bridge and firmware use ten names: `idle working alert done waiting longhaul night meeting
awake letter`. "Needs you" is `alert` (it becomes `waiting` on the board after 45 s);
"long job" is `longhaul` (10 min of `working`); "finished, not looked at yet" is `awake`.

### What is stubbed or missing in this version

- **No window watcher.** Claude desktop Chat/Cowork never changes the mood, and the bridge can
  not tell you looked at a finished session: the `awake` sparkle clears on your next prompt, a
  tap on the glass, or after 15 minutes.
- **No events or gags with the deer art.** `hello`, `oops`, tap gags and every `/play` name
  are answered by the board with `err unknown event`; nothing plays. The bridge still says
  `200 ok`.
- **Placeholder moods.** `alert`, `waiting`, `meeting` and `letter` show the idle deer with a
  generated border pulse (or nothing, for `letter`) until they get their own cycles
  (`placeholder: true` in `config\states.yaml`).
- **Body colour.** The deer art turns the firmware's body tint off, so the usage and meeting
  colours change nothing on screen.
- **Sounds** stay off until `sounds.json` and the WAV files exist (upstream's
  `tools\make_sounds.py`); only WAV is played.
- Every session counts as the `personal` account (second accounts are a macOS feature).

## 7. Tests and type check

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .      # whole suite
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v   # with test names
.\.venv\Scripts\python.exe -m unittest tests.port.test_end_to_end  # the no-board end-to-end run
.\.venv\Scripts\pyright.exe deskbuddy                              # type check (strict)
```

Use the `discover` command above for the whole suite. Upstream's `tests\test_bridge.py` is run
through `tests\port\test_upstream_bridge.py`, which lets it delete its temporary log file on
Windows; `python -m unittest tests.test_bridge` on its own fails on Windows for that reason
only.
