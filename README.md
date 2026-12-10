# ANTS Collaboration WebSocket server

On first run, create venv:

```sh
python -m venv .venv --system-site-packages
```
After that:
The server accepts scene playback and fax-time recalculation requests from the
Electron GUI. Run it on the Raspberry Pi with the WebSocket server listening on
port `8765`:

```sh
source .venv/bin/activate
python -m pip install -e .
python serve.py
```

The default upload directory is `/fax/websocket_assets` when `/fax` exists, or
`fax_tests` beside `serve.py` during development. Set
`ANTSCOLLAB_WEBSOCKET_DATA` to override it.

## Play Scene

The GUI sends one JSON text frame followed by one binary frame per asset:

```json
{
  "type": "play_scene",
  "requestId": "UUID",
  "scene": {
    "id": "scene-id",
    "name": "Scene",
    "durationMS": 0,
    "tracks": []
  },
  "assets": [
    { "id": "UUID", "filename": "UUID.wav", "size": 1234 }
  ]
}
```

The scene's action `file` fields reference asset IDs. Once all assets arrive,
the server starts the scene and sends an acceptance message. The GUI does not
wait for that response. Time-based audio, fax, and light actions are executed
by the Raspberry Pi; blank actions only reserve timeline duration.

To stop any running scene and loaded cues, send
`{"type": "stop_scene", "requestId": "UUID"}`; the server replies with
`{"type": "stop_scene", "requestId": "UUID", "status": "stopped"}`.

## Cues and triggers

The GUI sends `load_cues` followed by the same binary asset frames as
`play_scene`. Each cue contains its saved scene and either a complete trigger
or `null`, plus a `type` of `sequential`, `outgoing_phone_call`, `outgoing_fax`,
`easter_egg`, `background_sound`, `background_light`, `background_end`, or
`conditional` (omitted means
sequential). The server validates every scene before accepting the upload.
Testing a cue uses the same command with the selected cue and its descendants
in depth-first order and `test: true`; Easter Egg tests fire only once.
Loading or testing cues replaces the
current playback; playing a scene also replaces loaded cues.

Sequential cues arm after earlier sequential cues finish their
actions. A triggerless sequential cue starts when it reaches the front.
Easter Eggs need a trigger; after preceding sequential cues complete, they stay
armed and each trigger queues another playback. Easter Eggs do not prevent
later sequential cues from arming. Triggered scenes play serially: an Easter
Egg waits for any playing scene, and later triggered scenes wait for it.
Triggers received before a cue is armed are ignored.
Phone and fax cues wait for the audience to dial their configured number.
Phone scripts finish (or the caller hangs up) before the next cue starts.
Fax cues accept multiple dialled numbers and advance after fax reception ends
on any one of them. An optional `speakerSound` contains an uploaded `file`
asset ID and its `durationMS`; it plays on the Pi's speakers when a configured
number is dialled, independently of fax completion. Older single-number cues
remain supported.

Conditional cues use `sourceCueId` to reference an earlier outgoing phone or
fax cue, and `branchNumbers` lists the configured dialled-number branches.
Their descendant runnable cues carry `conditions` entries with the conditional
cue ID and branch number. The runner records the actual number when the
source completes, executes only matching descendants, and resumes after the
conditional. Missing recorded numbers or matching branches report a playback
error. Records are cleared on every new playback. A `testNumber` on a
conditional is used only when `test: true`, allowing the GUI to test a
conditional subtree without rerunning its source.

Scoped backgrounds carry a `backgroundSound` or `backgroundLight` asset ID,
and must be followed by at least one child and a matching `background_end`
marker with `backgroundOwner` set to the opening cue ID. Markers must be
balanced and properly nested. The background stops at its end marker; when a
same-kind inner background ends, the outer one resumes. Easter Eggs armed
inside remain armed independently. Scene audio can play over background audio;
scene light temporarily takes over and background light resumes afterwards.
The legacy `background` type remains supported for older clients.

Light-sequence frames can specify `effect` as `constant` (the default),
`transition`, `blink`, or `twinkle`. Transition and twinkle require
`endColour`. Blink uses 3 seconds on and 1 second in the previous colour;
twinkle alternates on and off colours each second. Each effect is bounded by
its frame duration in milliseconds.

Button triggers use BCM GPIO numbers and gpiozero's default pull-up wiring:
connect the button between the selected GPIO and ground. Do not select RGB
light pins. Fax and phone cues need a dedicated Asterisk dialplan:

1. Copy `asterisk-cues.conf` into `/etc/asterisk/asterisk-cues.conf`, add
   `#include asterisk-cues.conf` to `/etc/asterisk/extensions_custom.conf`,
   and reload the Asterisk dialplan.
2. Set the fax endpoint's Asterisk context to `ants-cues`. This routes its
   dialled numbers to the cue service instead of the legacy call handling.
3. Ensure Asterisk has `res_fax`, a fax technology provider, and fax detection
   support. The server exposes a FastAGI listener on localhost port 4574.
   The endpoint must use PJSIP and match `ASTERISK_FAX_ENDPOINT_ID`.

The dialplan notifies the cue service as soon as the number is dialled, then
answers the call and listens for fax CNG/T.38 for eight seconds.
A detected fax is received into `/var/spool/ants-scans` and notifies the cue service on
hangup; otherwise the phone cue starts after the listening period. Replace
the installed dialplan with the updated `asterisk-cues.conf` and reload it
when upgrading. Test these
settings with the actual ATA and fax machine; a fax that starts signalling
after the listening window will be classified as a phone call. This dialplan
answers calls rather than routing them to an external telephone network.

## Scanning into BernaGUI

Install `tiff2pdf` (on Debian/Raspberry Pi OS, package `libtiff-tools`) and
install and reload the current `asterisk-cues.conf`. Run the WebSocket server
as the Asterisk user or as root so it can read and remove received TIFF files
from `/var/spool/ants-scans`. Copy the updated WebSocket project (including `fax_scan.py`) to
Berna and restart the running server there; updating BernaGUI alone is not
enough. An "Unsupported WebSocket command" error means the server handling the
connection does not support the scan command. In BernaGUI select
**Add Action File > Fax (PDF) > Scan**, wait for the ready message, and send
the fax to number **1**. The server receives it with Asterisk, converts the
multi-page TIFF to PDF, and sends the PDF to the requesting GUI for its normal
performance-folder import. Scans are limited to 100 MiB and time out after ten
minutes. Only one scan is allowed; active cue/scene playback and fax-time
recalculation prevent scanning, and new playback/recalculation is rejected
until the scan finishes or is cancelled. If cancelled during reception, the
server waits for hangup (or timeout) before allowing playback. Number 1 keeps
its normal cue behavior when no scan is armed.

## Phone call actions

A scene `call` action with `sub_type: "phone"` rings the handset and, once it is
answered, runs its steps over FastAGI: play a sound, a keypad menu (the prompt
repeats up to three times, a pressed key plays its response sound) and voice
recording. This needs the `[ants-phone]` context from `asterisk-cues.conf`.
A sequential phone cue carries steps which run on the call the audience
dials. Scenes only contain incoming calls. Each phone step can specify a
repeat key to restart its current sound; repeat keys cannot conflict with a
keypad menu's option prefixes.
Sounds must be 8000Hz mono 16-bit `.wav` files (the GUI enforces this).
Asterisk must be able to read the upload directory and write to the recordings
directory, `/fax/recordings` (or `recordings` beside `serve.py`), which can be
changed with `ANTS_RECORDINGS_DIR`. Not yet tested against real Asterisk
hardware.

New recording steps have stable IDs. Their most recent recordings are kept as
`<step-id>.wav` in the recordings directory and can be referenced by phone
sounds, scene audio actions, background sounds, and fax speaker sounds. The
server resolves the recording when it is played, not when cues are loaded;
missing recordings stop playback with an error. Asterisk must have write
permission to this directory. The GUI and server must both be updated.

## Recalculate fax time

The GUI sends TIFF metadata and then the TIFF bytes:

```json
{
  "type": "recalculate_time",
  "requestId": "UUID",
  "filename": "fax.tif",
  "size": 1234
}
```

The server originates a `SendFax` call through Asterisk's configured fax
endpoint. It sends `call_sent` when the endpoint becomes busy, followed by
`call_ended` with `durationMS` when it returns to idle. The GUI applies its
30-second call-start and 5-minute call-end timeout behavior.

## Raspberry Pi requirements

- Disable power saving by following [these instructions](https://thedigitalpictureframe.com/stay-connected-enhancing-raspberry-pi-wi-fi-stability-by-turning-off-power-management/)
- The Asterisk CLI must be available, with `SendFax` installed and a fax
  endpoint named `1000`. Override the endpoint ID with
  `ASTERISK_FAX_ENDPOINT_ID`; override the channel with `ASTERISK_FAX_CHANNEL`.
- VLC (`cvlc` or `vlc`) is required for audio actions.
- `gpiozero` is required for light actions and button triggers. The default RGB LED pins are 17,
  27, and 22; override them with `GPIO_RED_PIN`, `GPIO_GREEN_PIN`, and
  `GPIO_BLUE_PIN`.
- Scene uploads are limited to 100 MiB total and 256 assets per scene; fax TIFF
  uploads are limited to 100 MiB.
- Stop the legacy step-based `/fax/python/manager.py` while using this runner;
  both processes control the same Asterisk, audio, and light hardware.
