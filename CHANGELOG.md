# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [semantic versioning](https://semver.org/).

## Unreleased

## 0.10.0

### Added

- **Positions from device trackers.** A labelled device tracker, for example a phone with the Companion app,
  becomes *Zone*, *Latitude* and *Longitude* functions on its IoT Open device, so the IoT Open Dashboard's map widget
  can draw its track. A new position is sent when it has moved at least 25 m or every 15 minutes, and imprecise
  fixes are skipped. The zone function replaces the earlier single function of a device tracker.

## 0.9.4

### Documentation

- **Installation is easier to follow:** what you need, two clearly separate ways to install, and a short quick start.
  It covers the Marketplace that replaces HACS from Home Assistant 2026.11, and HACS on older versions. The manual
  install uses the release zip.

## 0.9.3

### Fixes

- **Emoji are left out of what is sent to IoT Open.** IoT Open answers HTTP 500 when a name or another text holds
  most emoji, so for example a speaker's source function was never updated when one of its favourites was called
  "Rainy day 🌧️". Names, source lists and values are now sent without such characters, and a source chosen from
  IoT Open ("Rainy day") is matched to the player's own name again.

## 0.9.2

### Fixes

- **One object IoT Open refuses no longer stops all mirroring.** When IoT Open answered an error (for example
  HTTP 500) for one device or function, every sync failed, and after a restart no values were sent at all, possibly
  for days. Now that object is skipped and retried every minute, and everything else is synced and sends values.
- **Values are sent right after a restart**, from what was mirrored last, even before the first sync with IoT Open
  has worked.
- **Errors say which request failed**, e.g. `HTTP 500: Internal Server Error (POST /api/v2/functionx/1001)`, and
  diagnostics list the objects that could not be synced.
- **A repair message** appears when syncing with IoT Open has failed for 15 minutes, and disappears when it works.
- **A dimming light sends the level it ends at** (about 1 s after the last change) instead of every step, and its
  on/off value only when it changes.

## 0.9.1

### Documentation

- README: IoT Open is in the HACS default list, so installation starts with searching for IoT Open in HACS. The
  custom repository step is gone.

## 0.9.0

### Mirroring (Home Assistant → IoT Open)

- A device whose media player has a *Play* function (*Spela upp*) gets the IoT Open device type `audio` instead of
  `HomeAssistant`. Edge Apps can then tell whether an installation can play sounds, and find the speaker to send
  them to, without any setting of their own. If the player loses *Play*, the device goes back to `HomeAssistant`.
  A device type changed by hand in IoT Open is left alone.

## 0.8.0

### Mirroring (Home Assistant → IoT Open)

- Media players with input selection get a *Source* function (*Källa* in Swedish): the current input as text, and
  `select_source` when an input name is sent to it. The inputs are listed in the metadata key `ha.source_list`.
- Media players that can play media get a *Play* function (*Spela upp* in Swedish). Send a file name from Home
  Assistant's media folder, for example `{"value": "doorbell.mp3"}`, and the player plays it, so many sounds need
  neither one script each nor any change in Home Assistant. `media-source://` ids and http(s) URLs also work.
- *Play* lists the audio files in Home Assistant's media folder in the metadata key `ha.media_list`, so Edge Apps
  and dashboards know which file names they can send. Files copied from IoT Open show up at once, files
  uploaded in Home Assistant's media browser within 5 minutes.
- New option *Copy sound files from IoT Open* (off by default): audio files uploaded to the mirror installation in
  IoT Open are copied to the media folder's `iotopen` sub-folder and play without internet. The copy runs when
  IoT Open announces a change (`evt/file/updated`), at start-up and after an outage, so there is no polling. Files
  deleted in IoT Open are deleted locally; other files in the folder are left alone.
- `pyiotopen`: `IoTOpenClient.files()` and `download_file()` for IoT Open's file storage, and
  `evt/file/updated` as `StructureEvent(kind="file")`.
- Buttons and scenes publish value `1` when pressed or activated, with the time in `msg`, instead of the press
  time as a text value. A restart or reconnect no longer looks like a press.

## 0.7.0

### Local broker without internet

- **Starts without internet.** With *Local broker*, the integration now remembers what it mirrored last. When Home
  Assistant starts while IoT Open cannot be reached (for example after a power cut), it mirrors those entities over the
  edge client's broker straight away, so the local dashboard and Home Assistant keep working together. Before, the
  integration waited for IoT Open and nothing was mirrored. It checks once a minute and reloads itself when IoT Open
  answers, and then starts as usual (imported functions included).
- **Configure opens without internet**, with the saved settings and the installations known so far. Before it
  stopped with *Cannot connect to the IoT Open server*.
- **The options form keeps what you chose after an error.** For example *Local broker* no longer falls back to
  *IoT Open (cloud)* when the form says that the MQTT integration is missing.
- Diagnostics show whether the integration started without IoT Open (`offline`).

## 0.6.1

### Mirroring (Home Assistant → IoT Open)

- `min`, `max` and `step` are only seeded by Home Assistant, like `name` and `unit`. A range changed in IoT Open (for
  example a thermostat's set point 5-25 °C instead of Home Assistant's 7-35) is kept instead of being written back on
  the next sync. Delete the key in IoT Open to get Home Assistant's value back. Home Assistant still checks every
  command against the entity's own limits.

## 0.6.0

### Mirroring (Home Assistant → IoT Open)

- Thermostats (`climate`) are mirrored as up to four functions on the same IoT Open device: the current
  temperature, the target temperature (`setpoint`, controllable), the HVAC mode (controllable, the available modes in
  `ha.hvac_modes`) and the HVAC action, on `obj/ha/climate/<object_id>/<part>`. The IoT Open Dashboard shows them as
  one thermostat widget. A thermostat mirrored by an earlier version (as one function) is replaced
  by the new functions.

### Examples

- `examples/wall-display`: a Home Assistant dashboard for a wall display such as a Shelly Wall Display X2i, made with
  Home Assistant's own cards only, and a table of how its entities are mirrored into IoT Open.

## 0.5.0

### Mirroring (Home Assistant → IoT Open)

- New option *Send values and receive commands via* with *Local broker*. Values and commands then go through Home
  Assistant's MQTT integration and the edge client's broker, whose bridge forwards them to and from IoT Open. The
  local dashboard and Home Assistant keep working together without internet. The default is unchanged (IoT Open's
  cloud MQTT). The option needs Home Assistant's MQTT integration, connected to the edge client's broker.
- When IoT Open answers HTTP 403 (the API key's user may not change devices and functions in the mirror
  installation), Home Assistant now shows a repair under *Settings → Repairs* that explains which access is missing,
  instead of only a warning in the log. The repair disappears by itself when mirroring works again, or when
  mirroring is turned off.

### Other

- The project is now licensed under the MIT License (previously Apache 2.0), as are AutomateIT's other IoT Open
  projects.

## 0.4.0

### Mirroring (Home Assistant → IoT Open)

- Media players are mirrored. A player (for example a Sonos speaker) becomes up to five functions on the same IoT
  Open device: playback, volume, mute, status and power, on `obj/ha/media_player/<object_id>/<part>`. Only the
  functions the player supports are created, and they are removed if the player loses the feature.
- The playback function sends the current track in `msg` (`Artist - Title`), so the IoT Open log shows what was
  played. Media values are only sent when they change, and volume is debounced by about 1 s.
- New option *Mirror diagnostic and configuration entities of labelled devices* (off by default). Without it, a
  labelled device still leaves out entities such as a phone's battery and network sensors.
- Function names of media players are in Swedish when Home Assistant's language is Swedish.

### Tests

- Home Assistant tests for the exporter (media players, commands, debounce, categorized entities).

### Releases

- Running the *Release* workflow manually now creates a draft release (notes and `iotopen.zip` included) that is
  published with one click on GitHub.

## 0.3.2

### Brand images

- Home Assistant 2026.3 and later, and HACS, use the integration's own `brand/` images (icon, logo, dark logo).
  No entry in `home-assistant/brands` is needed. Older Home Assistant versions show a placeholder icon.

### CI

- The HACS action now runs its brands check, which passes with the integration's own `brand/` images.
  The `brands/` folder is removed; the SVG sources moved to `docs/brand/`.

## 0.3.1

First GitHub release. It also contains everything listed under 0.3.0, which was never published as a release.

### Documentation

- README: add the HACS custom repository step, needed until the integration is in the HACS default list.

### Releases

- Pushing a `v*` tag now publishes the GitHub release, with notes from this changelog and `iotopen.zip` attached.
  The workflow can also be run manually on `main`; it then creates the tag from the version in `manifest.json`.
- Dependabot keeps the GitHub Actions in the workflows up to date.

## 0.3.0 – first public release

### Import (IoT Open → Home Assistant)

- Every IoT Open function becomes an entity: `sensor`, `binary_sensor`, `switch` or `light`.
- Live values over MQTT (WebSocket). Devices and functions added, changed or removed in IoT Open show up within
  about a second.
- IoT Open standard function types: `switch`, `dimmer`, `door`, `movement` and `boolean_text`.
- One config subentry per installation. Installations can be added later with *Add installation*.
- `ha.destination` metadata selects what each Home Assistant instance imports. The default import mode is
  *Only tagged*.
- Overrides through function metadata: `ha.platform`, `ha.device_class`, `ha.state_class`, `ha.unit`, `ha.hidden`.

### Mirroring (Home Assistant → IoT Open)

- Entities and devices with the label **IoT Open** are created as devices and functions in a chosen installation.
  The label is created automatically and has an IoT Open icon.
- States are published to `obj/ha/…`. IoT Open can control Home Assistant through `set/obj/ha/…` (can be turned
  off).
- Objects created by Home Assistant are identified by `ha.source_id`. IoT Open stays master for the type, name,
  visibility, unit and texts once they are seeded.

### Other

- Sign in with an API key or with username, password and two-factor code. Re-authentication flow.
- Diagnostics with tokens and personal data redacted.
- English and Swedish translations.
