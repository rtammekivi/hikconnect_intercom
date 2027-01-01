<p align="center">
  <img src="custom_components/hikconnect_intercom/brand/icon.png" width="128" alt="Hik-Connect Intercom"/>
</p>

# Hik-Connect Intercom

Home Assistant integration for **Hikvision video intercoms / indoor stations**
(e.g. `DS-KH6320-WTE1`) that you **can't administer locally** — the common case
in **apartments and managed buildings**, where an installer or property-management
/ security company keeps the device admin password and the local ISAPI/SDK port
(8000). You only have the **Hik-Connect app account**, not the admin credentials —
so the usual local Hikvision integrations (which need that password) don't work.

This one needs only that account — **no admin password, no phone, no port-8000
access**:

- **Video is local.** The live stream is pulled **directly from the station over
  your LAN** (CPD7 protocol, ports 9010/9020), decrypted/de-framed in pure Python
  and served to HA. Only if that fails does it fall back to the
  [cloud relay](#cloud-relay-fallback) the app uses away from home.
- **Everything else is cloud**, using the same calls the app makes with your
  account session: device discovery + LAN IP, the per-device stream key (CAS),
  door unlock, answer/hang-up/cancel, call status, volumes, Do-Not-Disturb, time,
  and telemetry — via the Hik-Connect cloud and its ISAPI passthrough.

> ⚠️ **Hybrid, not local-only.** Only the *video* is local (pulled from the station
> over your LAN whenever it can be); device discovery and all controls go through
> the Hik-Connect cloud.

This started as a fork of
[Bobsilvio/ezviz_hp7](https://github.com/Bobsilvio/ezviz_hp7) (the EZVIZ HP7
CPD7 work — thank you). The CPD7 `lan_client`, ECDH/ChaCha20 `crypto`, and the
`pylocalapi` CAS client are vendored under `custom_components/hikconnect_intercom/lib/`.
Hik-Connect indoor stations send the local media **unencrypted** (Hikvision RTP).
Supported NVRs can send **AES-encrypted H.264/H.265** instead. A dedicated decoder
(`lib/hik_decoder.py`) handles both paths, replacing the HP7 ChaCha20 path.

## How it works

**Video (local):**

```
Hik-Connect login ──► device list + LAN IP        (cloud, once)
                └────► CAS getDevOperationCode ──► 16-byte AES control key
Cpd7LanClient (9010 INIT/INVITE/PLAY, AES-128-CBC control) ──► 9020 stream
   └─► HikStreamDecoder: nested RTP + optional AES decryption ──► H.264/H.265
        └─► ffmpeg ─► MJPEG ─► Home Assistant camera
```

**Controls / config / status (cloud):** relayed through the Hik-Connect cloud with
your account session — `/api/device/isapi` tunnels **standard Hikvision ISAPI** to
the device (volumes, time), `/v3/devconfig/.../remote/unlock` and
`/call/.../operation` handle door + call ops, and `configTimeZone` + `nodisturb`
cover DST + Do-Not-Disturb.

## Install (HACS)

1. HACS → ⋮ → **Custom repositories** → add
   `https://github.com/rtammekivi/hikconnect_intercom`, type **Integration**.
2. Install **Hik-Connect Intercom**, restart Home Assistant.
3. **Settings → Devices & Services → Add Integration → Hik-Connect Intercom**,
   enter your Hik-Connect account + password.

A camera entity is created for each real camera channel. Live view uses MJPEG
(codec-agnostic, low-latency, no go2rtc required); snapshots work too.

The integration's **Configure** button sets the call-status poll interval
(default 10 s, 3–60 s). Realtime push normally reports rings right away; a
shorter interval only matters when push is unavailable.

H.264 cameras also expose the station's own stream (muxed to MPEG-TS, never
re-encoded) as the camera's stream source, so the dashboard uses WebRTC/HLS and
HomeKit Bridge can pass it through with `video_codec: copy` instead of
transcoding MJPEG. H.265 channels stay on MJPEG by default, since most browsers
and HomeKit can't play HEVC. Snapshots always come from the MJPEG encoder.
**Configure → Live video stream** switches between MJPEG only, native H.264
(default), and native H.264 and H.265.

## Cloud relay fallback

When the station has no known LAN address, can't be reached, or refuses the LAN
stream, video comes through the Hik-Connect relay servers instead, as it does in
the app away from home. The LAN is tried again after 5 minutes, or as soon as the
station's address changes.

Relayed video leaves your network, and the relay connection itself is not
encrypted (the app's isn't either); only a device with its own video encryption
turned on sends encrypted pictures. Turn off **Configure → Use the cloud relay
when the LAN stream fails** to keep video on the LAN only. Devices without a LAN
address then get no camera.

## Recorder video

The local decoder also supports encrypted H.264/H.265 recorder channels, tested
with a DS-7608NI-I2/8P alongside a DS-KH8350-WTE1 intercom. The integration retrieves
the existing stream verification code through the account's read-only ISAPI
passthrough (`GET /ISAPI/System/Network/EZVIZ`). It does not change encryption or
require the recorder's local administrator password. The code stays in memory;
it is neither logged nor saved. Accounts/devices that return a masked or missing
verification code cannot decode an encrypted feed through this path.

Codec detection selects the appropriate ffmpeg input. RTP extensions, padding,
fragmentation, and the recorder's AES block limit are handled before decoding.
This is support for the observed stream format, not a guarantee that every
Hikvision recorder or firmware uses it. The EZVIZ HP7 ChaCha20 format is unchanged.

A device still has a two-upstream limit. Idle pipelines release their slots after
one second, and live requests can wait up to 25 seconds while previews finish.
Cancellation during startup or while opening the HTTP response releases the
connection rather than leaving a slot occupied. Two continuously active channels
can still prevent a third channel from opening.

## Entities

- **Camera** — one per real door-station channel (local CPD7 video, cloud relay fallback).
- **Lock** — one per unlock-capable channel; opens the door latch (momentary,
  auto-relocks after a few seconds). Uses the cloud remote-unlock endpoint.
- **Buttons** — *Answer call* and *Hang up call* (cloud call ops; hang up
  rejects a ringing call and ends an answered one; stations that support it get
  the ISAPI `callSignal` command the app uses),
  *Unlock all doors* (opens every lock-capable channel at once), *Unlock calling
  door* (opens the door of the current call, or of a call that ended in the last
  5 minutes; uses the exact channel from the long-link ring message once that
  door has rung, otherwise assumes channel `devNo + 1`), and *Sync time*
  (config; sets the station clock to HA's DST-aware local time via ISAPI).
- **Call status sensor** — `idle` / `ringing` / `call in progress`. State comes
  from the authoritative cloud poll; a realtime push event (the EZVIZ MQTT
  push, or the Hik-Connect app's channel-99 long link where the region's push
  host no longer serves MQTT registration, e.g. EU) triggers an immediate
  re-poll so ringing shows in near real time. A long-link ring or hang-up
  message sets `ringing` / `idle` directly, without a poll. Its attributes hold
  the latest caller's `callerInfo` (`buildingNo`, `floorNo`,
  `zoneNo`, `unitNo`, `devNo`, `devType`, `lockNum`).
- **Doorbell event** — fires `ring` when the call status turns to ringing, with
  the same `callerInfo` fields as event attributes, so rings can be routed per
  door. On a single-unit setup `devNo` is `0` for the main door station and `1`+
  for sub stations; in a multi-door building, ring each door once and check
  which fields differ. Rings that arrive over the long link fire straight from
  the push and also carry `channelno`, the calling door's camera/lock channel,
  and `caller`:

  ```yaml
  triggers:
    - trigger: state
      entity_id: event.indoor_station_doorbell
  conditions:
    - condition: template
      value_template: "{{ trigger.to_state.attributes.devNo == 1 }}"
  ```
- **Last ring sensor** — timestamp of the latest ring from the account's
  message history (`/v3/unifiedmsg/list`).
- **Volume numbers** — Ringtone / Two-way audio / Microphone (0-10), via the
  Hik-Connect cloud **ISAPI passthrough** (`/api/device/isapi`).
- **Do Not Disturb switch** — account-level; when on, calls from the device are
  silenced (`/v3/unifiedmsg/notify/nodisturb`).
- **Daylight-saving switch** — device time config (`/api/device/configTimeZone`).
- **Diagnostics** — connectivity, door-station link, firmware-update, storage
  health binary sensors; WiFi signal, LAN IP, WAN IP, connection type, storage
  capacity, last-offline, SD card, and the station's ring / monitoring /
  call-forwarding timeouts.
- **Stream quality select** — HD (main) / SD (sub) per camera.

All controls, config, and status go through the Hik-Connect **cloud** — the same
operations the app performs. Only the **video** is pulled locally over the LAN,
with the cloud relay as fallback.

## Status / limits

- Verified on `DS-KH6320-WTE1` (H.264 Baseline 720p25, 2 door-station channels).
- Local video requires HA on the **same LAN** as the station (routed subnets fine
  as long as ports 9010/9020 are reachable); otherwise the cloud relay is used.
  Controls/status use the cloud.
- The device allows a limited number of concurrent local streams; close the
  phone app's live view if a stream won't start.

See `RESEARCH.md` for the full protocol reverse-engineering notes.

## Credits & prior work

Built on the shoulders of others — thank you:

- **[Bobsilvio/ezviz_hp7](https://github.com/Bobsilvio/ezviz_hp7)** — the EZVIZ HP7
  CPD7 integration this project started as a fork of; the local `lan_client` and
  ECDH/ChaCha20 `crypto` are vendored from it.
- **[albrzmr/ezviz_hp7](https://github.com/albrzmr/ezviz_hp7)** — original
  reverse-engineering of the CPD7 LAN streaming protocol.
- **[RenierM26/pyEzvizApi](https://github.com/RenierM26/pyEzvizApi)** — the EZVIZ
  CAS client (vendored as `lib/cas.py`), the channel-99 long-link push client
  (vendored as `lib/longlink/`), the VTM/VTDU cloud relay protocol
  (`lib/vtm_client.py` is based on it) and the EZVIZ MQTT push protocol used for
  realtime call events.
- **[tomasbedrich/home-assistant-hikconnect](https://github.com/tomasbedrich/home-assistant-hikconnect)**
  and its `hikconnect` library — the original Hik-Connect HA integration; the
  door-unlock and answer/hang-up/cancel call endpoints and entity patterns come
  from there.

What's new here (this project): the Hik-Connect account auth path, the unencrypted
Hik-Connect media decoder (`lib/hik_decoder.py`), and the cloud **ISAPI passthrough**
(`/api/device/isapi`) that drives volumes, time, and other settings. See
`THIRD_PARTY_LICENSES.md` for the exact vendored files and their licenses.

## Running the offline regression tests

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -t . -v
```

Tests use synthetic RTP packets and dummy verification codes. They exercise the
actual modules with Home Assistant import interfaces and network/process
boundaries stubbed; no account, camera, recording, or running HA server is needed.
Hardware validation still matters for firmware-specific stream formats.
