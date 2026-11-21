# Protocol

What the pieces say to each other, written from the code at upstream commit `f8c5750`
(`tools/buddy_bridge.py`, `firmware/src/main.cpp`, `tools/ota.py`, `tools/wifi_setup.py`,
`tools/install_hooks.py`). The Windows port keeps all of it unchanged. Where the port differs,
it says **Port:**.

```
Claude Code hooks ──POST /hook──┐
status line ───────POST /usage──┤
window watcher ────POST /app────┼─▶ bridge 127.0.0.1:47823 ──serial 115200 / TCP 4210──▶ board
you (curl) ────────/cmd /play ──┘                          ◀── tap, gag, resync ────────
```

## 1. Bridge HTTP interface

Listens on `127.0.0.1:47823` only. No authentication. Bodies are read using `Content-Length`.
Unknown paths answer `404` with an empty body.

### POST

| Path | Body | Reply | Effect |
|---|---|---|---|
| `/hook` | Claude Code hook JSON | `204`, sent before the body is processed | Updates that session's state (section 2). A bad body is logged and ignored. |
| `/usage` | Claude Code status line JSON | `204` | Reads `rate_limits.five_hour` and `rate_limits.seven_day` (`used_percentage`, `resets_at`); the account comes from `transcript_path`. Drives the body colour. |
| `/app` | Window watcher snapshot (section 5) | `204` | Chat/Cowork states become sessions named `app:<conversation>`. |
| `/calendar` | ignored | `200` `refreshing` | Re-reads the calendar now. |
| `/cmd` | one raw board command, e.g. `s done` | `200` `ok`, or `503` `board not connected` | Sent to the board as is (after trimming). The bridge will re-assert its own mood on its next change. |
| `/play` | an animation name | `200` `ok`; `503` `board not connected`; `404` `no such animation (GET /play lists them)` | Sends the mapped event (table below). Name is trimmed and lower-cased. |
| `/sound` | `on`, `off`, `toggle`, or `play <moment>` | `200` `on` / `off`; for play `200` `ok` or `404` `no such sound`; otherwise `400` `use: on \| off \| toggle \| play <moment>` | Master switch in `sounds.json`, or play a sound ignoring all quiet rules. `play tap_<gag>_<mood>` plays a gag's sound. |

### GET

| Path | Reply |
|---|---|
| `/status` | `200` JSON, 2-space indent (below) |
| `/sound` | `200` the current `sounds.json` content (`{}` if none) |
| `/play` | `200` JSON array of animation names |

`/status` fields: `mood` (what the bridge wants shown), `sent` (last mood the board accepted,
or null), `counts` `{alert, working, unseen}`, `device` (bool), `link` (`"usb"`, `"wifi"` or
null), `colour` (`RRGGBB`), `usage` (per window: `pct`, `resets`, `t`, `source`), `sound`
(bool), `next_meeting` (object or null), `focus` `{claude_in_front, account, code_session,
app_pages}`, `app_watcher` (null, or `{trusted, last_report_s}`), `slack` `{letters, watch}`,
`sessions` (keyed by the first 8 characters of the session id, or the full `app:` name:
`{state, age_s, cwd, account}`).

**Port:** `focus` is always `{false, null, "", []}` and `app_watcher` is null (NullFocus,
NullWatcher).

### `/play` names

`tap` sends `e tap` (the board picks a gag). Each of `shock moto wolf accordion anvil disco
glass banana balloon sneeze moon bomb` sends `e tap_<name>`. `startle` sends
`e tap_startle_night`, `prep` sends `e tap_prep`. `fidget_toss fidget_twitch fidget_bubble
oops hello` send themselves.

**Port:** with the deer art loaded the board has no events, so every `/play` name is accepted
by the bridge (`200 ok`) and answered by the board with `err unknown event`. Nothing breaks;
nothing plays. This is listed as a gap.

## 2. Hook events to session state

Every hook body must carry `hook_event_name` and `session_id`. `cwd` and `transcript_path`
are used when present. A path containing `/.claude-<name>/` marks the session as account
`<name>`; anything else is `personal`. (**Port:** Windows paths use backslashes, so every
session is `personal`. Second accounts are a macOS Claude Switcher feature.)

| Event | Session state | Also |
|---|---|---|
| `SessionStart` | idle | `source` startup/resume/absent counts as you being active. If nothing happened for 2 h and the mood is idle or night: event `hello`. |
| `UserPromptSubmit` | working | Clears that session's "unseen"; you are active; sound `on_it`. |
| `PreToolUse` | alert if `tool_name` is `AskUserQuestion` or `ExitPlanMode`, else working | |
| `PermissionRequest`, `Elicitation` | alert | |
| `PostToolUse`, `PermissionDenied`, `ElicitationResult` | working | |
| `PostToolUseFailure` | working | Event `oops`, unless `is_interrupt`, at most once per 20 s, and only if the merged state is working. |
| `Notification` | alert if `notification_type` (lower-cased) is `permission_prompt`, `elicitation_dialog`, `elicitation_url_dialog` or `agent_needs_input`; otherwise no change | |
| `Stop`, `StopFailure` | done | |
| `SessionEnd` | session removed | |
| anything else | no change | Still counts as activity for the 2 h "hello" timer. |

Entering alert plays `needs_you`. Alert to working plays `thanks`. Entering done marks the
session unseen (unless you are looking at it), starts a celebration (8 s, or 3.5 s if another
session is alert or working), and plays `finished` or `finished_while_busy`.

Upstream's installer registers eleven events. Its bridge also handles `PermissionDenied` and
`ElicitationResult`. **Port:** the installer registers all thirteen, plus `SubagentStart` and
`SubagentStop` for the herd (section 8): fifteen in all. Upstream's bridge ignores those two.

### Merging sessions into one mood

Per session, effective state: working with no event for 8 min, or alert for 15 min, counts as
idle; alert within 2 min of a tap is "snoozed"; done counts as idle. Sessions silent for 6 h
are dropped.

Mood, first match wins:

1. `meeting`: a meeting started within the last 45 s and was not dismissed by a tap.
2. `done`: a celebration is running.
3. `alert`: any session's effective state is alert.
4. `letter`: an unread Slack VIP message (within its hold time).
5. `working`: any session working.
6. `awake`: any session snoozed, or finished and unseen within 15 min.
7. `night`: local hour 00:00 to 07:59, and at least 5 min since the mood was last anything but
   idle/night and since you were last active.
8. `idle`.

Counts sent to the board: `working` = sessions working; `alert` = alert + snoozed;
`unseen` = sessions finished and unseen.

Colour: `FF7A45` by default. With usage readings, the highest fraction maps through
`0→FF7A45, 0.5→FF7A45, 0.8→FF4B2B, 0.97→C8102E, 1.0→8F7C78` in 2% steps. From 10 min before a
meeting it blends towards `3D8BFF`, and is `3D8BFF` once the meeting has started.
(**Port:** the deer art turns the body tint off, so the board accepts `c` and nothing changes
on screen.)

## 3. Bridge to board

Text lines ending in `\n`, at 115200 baud over USB serial, or over TCP port 4210. The board
accepts `\n` or `\r` as terminator, trims the line, ignores empty lines, and keeps at most
240 characters. The argument is lower-cased by the board (except for `w` and `W`).

A TCP connection must send `k <token>` as its first line; the reply is `ok paired`, or
`err pairing` and the connection is dropped. A new TCP connection replaces the old one.
Replies go to USB and to the paired TCP client. The serial port must be opened with DTR and
RTS low so the board is not reset.

| Command | Meaning | Reply |
|---|---|---|
| `s <mood>` | Head to a mood: `idle working alert done waiting longhaul night meeting awake letter` | `ok mode=... target=... playing=...(loop\|transition\|event) fps=... frames=... seqs=...`, or `err unknown mood`. Repeating the current mood is a no-op; so is sending `alert` while the board shows `waiting`, or `working` while it shows `longhaul`. |
| `s demo` (or `s cycle`) | Showcase loop | status line as above |
| `e <event>` | Play an event once. `tap` picks a gag for the current mood. | status line, or `err unknown event` |
| `o <working> <waiting> <unseen>` | Corner counters | `ok overlay working=N waiting=N unseen=N` |
| `c <RRGGBB>` | Body colour (a leading `#` is allowed) | `ok colour RRGGBB`, or `err bad colour` |
| `p <0\|1>` | Meeting countdown running | `ok prep=0\|1` |
| `h <secs>` | Heartbeat with seconds since local midnight | none |
| `i` | Motion sensor stats | `ok imu=on\|missing peak=..g taps=N threshold=..g` |
| `T <g>` | Tap threshold, 0.05 to 4 | `ok threshold=..g` |
| `?` | Report state | status line |
| `W` | Wi-Fi status | `ok wifi=off`, or `ok wifi=connected\|joining ssid=... ip=... rssi=... clock=internet\|bridge\|none client=paired\|none` |
| `w <ssid>\t<password>\t<token>\t<tz>` | Save Wi-Fi details and restart. USB only. `w` alone forgets them. | `ok wifi saved ssid=..., restarting`, `ok wifi forgotten, restarting`, `err use: ...`, or over TCP `err w is USB only` |
| `X` | Pretend the glass was tapped | none (then `tap`) |
| anything else | | `err unknown command` |

Lines the board prints on its own:

| Line | When | Bridge reaction |
|---|---|---|
| `desk-buddy lump ready: N moods, N sequences, N frames` | boot, art loaded | resend everything |
| `resync` | first command after the board had been offline | resend everything |
| `tap` | the glass was tapped | section 4 |
| `gag tap_<gag>_<mood>` | a gag animation starts | play that gag's sound |
| `err lump art missing or bad (send it: tools/ota.py --art)` | boot, no valid art | logged |
| `imu ready`, `imu not found`, `wifi ...`, `update ...` | boot and Wi-Fi events | logged |

"Resend everything" means: forget what was last sent, send `s`, `c`, `o`, `p`, and a heartbeat
at once. It also plays `waking_up`, at most once a minute.

What the bridge sends and when:

- `s <mood>`, `c <colour>`, `o ...`, `p ...`: each only when its value changes (checked every
  second and after every hook).
- `h <secs>`: every 15 s.
- `e <event>`: for `hello`, `oops`, Slack's `tap_plane`, and `/play`. Eight seconds later the
  bridge re-sends its whole state, because an event may have walked the board to another mood.

What the board does alone: with no line from the bridge for 60 s it goes offline (idle or
night by its own clock, counters cleared, an unplugged-cable mark). `alert` becomes `waiting`
after 45 s; `working` becomes `longhaul` after 10 min; idle fidgets every 40 to 90 s if the art
has them.

## 4. A tap on the glass

The board prints `tap` and tries to play a gag. The bridge then, depending on the mood:
meeting alarm: dismisses it. Any session in alert: snoozes all of them for 2 min (they show as
`awake`, the amber dots stay). `awake`: marks everything as seen. Otherwise nothing.
A tap always counts as you being active.

## 5. Window watcher snapshot (`POST /app`)

**Port:** nothing posts this in v1. This is the extension point for a Windows watcher.

```json
{"trusted": true,
 "copies": [{"account": "personal",
             "pages":   {"<window title>": {"buttons": ["..."], "markers": ["..."], "statuses": ["..."]}},
             "sidebar": [{"row": "<conversation>", "status": "<badge text>"}],
             "tabs":    ["<section>, <status>"],
             "labels":  ["Usage: <window>: <n>%, ..."]}]}
```

A page is alert if a button matches `allow|approve|deny|don't allow|reject|decline` or a
marker says it is awaiting an answer, approval or permission. It is working if a button is
`Stop response` / `Stop generating` or a status is `Claude is responding`, `thinking`,
`running a command...`, and so on. A page that stops being either becomes done. Titles lose a
trailing ` - Claude`.

## 6. Updates over Wi-Fi (board HTTP, port 80)

Every request carries `X-Lump-Token: <token>`. Without it: `401` `pairing token needed`.

| Request | Reply |
|---|---|
| `GET /info?app_len=N&art_len=M` | `200` JSON `{running, app_sha, art_sha, art_ok, art_room, app_room}`. The hashes are SHA-256 of the first N / M bytes of the running program / the art partition (empty string when the length is 0 or too large). |
| `POST /update/app` | Body: `firmware.bin`. Headers `X-Lump-Size`, optional `X-Lump-MD5`. `200` `ok, restarting`, or `500` `err <reason>`. |
| `POST /update/art` | Body: the art blob. Headers `X-Lump-Size` (required), optional `X-Lump-Sha256`. Same replies. |

The board restarts after either upload, successful or not (except a `401`).

## 7. Files in the runtime folder

`%USERPROFILE%\.desk-buddy` (upstream: `~/.desk-buddy`; both honour `DESKBUDDY_HOME`).

| File | Written by | Content |
|---|---|---|
| `config.json` | you, `wifi_setup` | `calendar_ics`, `my_email`, `slack_token`, `slack_vips`, `slack_vip_minutes`, `lump_token`, `lump_host`. Re-read on use; no restart needed. |
| `sounds.json` | `make_sounds.py` (first run), `/sound` | `enabled`, `volume`, `quiet_at_night`, `moments.<name>.{on, pick}` |
| `sounds/<moment>_<pick>.wav`, `sounds/tap_<gag>.wav` | `make_sounds.py`, `make_gag_sounds.py` | |
| `state.json` | bridge, every second if changed | sessions, usage, markers. Survives restarts. |
| `meetings.json` | bridge calendar poller | upcoming meetings |
| `bridge.log` | bridge | rotating, 500 KB, 2 backups |
| `bridge.out` | launchd / **Port:** the launcher | stdout and stderr (crashes) |

The link to the board: USB if a board is found, else Wi-Fi if `config.json` has `lump_token`
(host `lump_host`, default `lump.local`, resolved as IPv4). While on Wi-Fi the bridge checks
for a USB board every 5 s and switches to it. The environment variable `DESKBUDDY_PORT` forces
one port or `socket://host:port` URL. **Port:** `device.serial.port` in `config/display.yaml`
does the same job and `DESKBUDDY_PORT`, when set, overrides it.

## 8. The herd (port only)

**Port:** not in upstream. One deer per Claude Code session, each showing its own session's
state, on depth layers. Configured in `config/herd.yaml`; sprites are a `HERD` v1 section stored
after the art blob (layout in `deskbuddy/art/herdbin.py`). Upstream firmware ignores the section;
upstream's bridge is not modified.

### Board command

| Command | Meaning | Reply |
|---|---|---|
| `g <t0> <t1> ...` | Set every slot at once. Each token is a per-deer state (`idle working alert done night`) or `-` for an empty slot. Slots not named are emptied. | `ok herd n=<deer count>` |
| `g` or `g off` | Empty every slot. | `ok herd n=0` |
| more tokens than slots | nothing changes | `err too many deer` |
| an unknown state name | nothing changes | `err unknown herd state` |
| art has no herd section | | `err no herd art` |

`g` counts as hearing from the bridge, like every command.

### What the board shows

- With at least `minDeer` (from the herd section; `herd.min_deer` in YAML) slots filled, the
  board draws the herd: background colour, then each filled slot back to front, each deer
  looping its own state's animation from the tick its state last changed. A state change cuts.
  Slot s (of n) starts its loop s/n of the way in, so deer playing the same cycle are out of step.
- With fewer, it shows the single full-frame mood exactly as before (`s`, transitions,
  escalation, everything in section 3).
- The corner counters (`o`) are drawn over either view. The offline mark too.
- Going offline (no bridge for 60 s) empties every slot.
- `e` events and the body colour `c` do not apply to the herd view.

### What the bridge sends

The launcher (`deskbuddy.bridge_main`) runs a herd reporter beside upstream's `Buddy`:

- Each session keeps the first free slot from when it is first seen until it is removed
  (`SessionEnd`, or silent for 6 h). A session that arrives when every slot is taken has no
  deer; it is still counted in `o`. `app:` sessions (Chat/Cowork) are not given deer.
- A session's deer state, first match: `alert` if the session's effective state is alert;
  `working` if it is working **or has work in flight**; `night` when the merged mood is `night`;
  `done` for the celebration time after it finished (8 s); otherwise `idle` (including snoozed,
  stale and finished-and-unseen sessions).
- Work in flight is counted from the hook events themselves, because upstream only knows that
  "an event arrived": `SubagentStart` adds one and `SubagentStop` removes it; `PreToolUse` adds
  one and `PostToolUse`, `PostToolUseFailure` or `PermissionDenied` removes it (matched by
  `agent_id` / `tool_use_id` when present, otherwise oldest first). So a session whose main
  reply has ended keeps a running deer while its subagents work, and during one long command.
  Claude Code's `Stop` and `SubagentStop` events carry `background_tasks`, a list of
  `{id, type: "subagent" | "shell", status, ...}`. When present it is authoritative: on `Stop`
  the session's whole count is replaced by the listed tasks whose `status` is `running`; on
  `SubagentStop` the task entries are replaced the same way, leaving out the agent that is
  stopping. Background shell commands are therefore counted too.
  An entry not heard of for `herd.busy_timeout_minutes` (60) is dropped, since an interrupted
  call never reports its end. `SessionEnd` clears the session's entries. The port's hook
  installer registers `SubagentStart` and `SubagentStop` for this (fifteen events in all).
- With `herd.fill_to` set, empty slots are sent as `night` (a deer asleep on the ground) until
  that many deer are shown; a session that starts takes such a slot over.
- `g ...` is sent when the line would differ from the last one sent, checked after every hook
  and at least twice a second, and again whenever the bridge resends everything (`resync`,
  boot banner, reconnect).
- `s`, `c`, `o`, `p`, `h` are sent exactly as before.
- `GET /status` gains a `herd` array (one entry per slot: `null` or `{session, state}` with the
  session id cut to 8 characters). Nothing else in the HTTP interface changes.
