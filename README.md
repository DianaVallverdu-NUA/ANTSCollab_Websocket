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

## Cues and triggers

The GUI sends `load_cues` followed by the same binary asset frames as
`play_scene`. Each cue contains its saved scene and either a complete trigger
or `null`, plus a `type` of `sequential`, `easter_egg`, or `background` (omitted means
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

Background cues contain optional `backgroundSound` and `backgroundLight`
asset IDs, optional `endTrigger`, and optional `endCueId`. They apply in cue
order, independently of scenes, and immediately allow subsequent cues to arm.
Each specified kind replaces only that kind; omitted kinds are unchanged.
An end trigger, or the start of the named end cue, stops only assets still
owned by that background cue. Scene audio can play over background audio;
scene light temporarily takes over and background light resumes afterwards.
State actions in a scene run for their scene duration and are not persistent
backgrounds. Loaded Easter Eggs and ongoing backgrounds remain active until
playback is replaced, ended, or the server stops, so their uploaded assets are
retained for that period.

Button triggers use BCM GPIO numbers and gpiozero's default pull-up wiring:
connect the button between the selected GPIO and ground. Do not select RGB
light pins. Fax and phone triggers need a dedicated Asterisk dialplan:

1. Copy `asterisk-cues.conf` into `/etc/asterisk/asterisk-cues.conf`, add
   `#include asterisk-cues.conf` to `/etc/asterisk/extensions_custom.conf`,
   and reload the Asterisk dialplan.
2. Set the fax endpoint's Asterisk context to `ants-cues`. This routes its
   dialled numbers to the cue service instead of the legacy call handling.
3. Ensure Asterisk has `res_fax`, a fax technology provider, and fax detection
   support. The server exposes a FastAGI listener on localhost port 4573.
   The endpoint must use PJSIP and match `ASTERISK_FAX_ENDPOINT_ID`.

The dialplan answers the call and listens for fax CNG/T.38 for eight seconds.
A detected fax triggers the fax cue immediately and is received into `/tmp`;
otherwise the phone cue triggers after the listening period. Test these
settings with the actual ATA and fax machine; a fax that starts signalling
after the listening window will be classified as a phone call. This dialplan
answers calls rather than routing them to an external telephone network.

## Phone call actions

A scene `call` action with `sub_type: "phone"` rings the handset and, once it is
answered, runs its steps over FastAGI: play a sound, a keypad menu (the prompt
repeats up to three times, a pressed key plays its response sound) and voice
recording. This needs the `[ants-phone]` context from `asterisk-cues.conf`.
A call with `direction: "outgoing"` instead runs on the call the audience
dialled: the cue's trigger must be an outgoing phone call, and the dialplan call
is kept open until the cue's scene ends instead of hanging up straight away.
Sounds must be 8000Hz mono 16-bit `.wav` files (the GUI enforces this).
Asterisk must be able to read the upload directory and write to the recordings
directory, `/fax/recordings` (or `recordings` beside `serve.py`), which can be
changed with `ANTS_RECORDINGS_DIR`. Not yet tested against real Asterisk
hardware.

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
