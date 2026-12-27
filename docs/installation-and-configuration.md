# Installation And Configuration

[Back to README](../README.md)

For the normal Marketplace installation, follow the
[README installation steps](../README.md#installation). Tuya Recordings is in
the default catalog; no custom repository is required.

## Pre-releases

To receive newer prereleases, go to **Settings > Devices & services >
Marketplace** and open the **Tuya Recordings** repository device. Find its
disabled **Pre-release** entity, enable the entity, then turn on the switch.
The Marketplace will then offer newer prereleases for Tuya Recordings.

## Manual Installation

Copy this repository's `custom_components/tuya_recordings` directory to:

```text
/config/custom_components/tuya_recordings
```

Alternatively, extract the release ZIP directly into that directory.
`manifest.json` must be directly inside `tuya_recordings`, not inside another
`custom_components` directory.

Restart Home Assistant, then add **Tuya Recordings** from **Settings > Devices
& services > Add integration**.

## Account Setup

The setup flow asks for:

- **Account region**
- **Account app**: **Smart Life** or **Tuya Smart**. Choose the app and account
  that actually owns the cameras.
- **Private video storage path**, normally `/media/tuya_recordings`
- **Recording order**
- **Pre-cache recordings**
- **Download window in hours** when pre-caching is enabled
- **Keep local recordings for (hours)**
- **Detection reset time** (default: 60 seconds)

The flow then displays one QR code. Scan it with the selected account app,
approve the login, and submit the Home Assistant step. The code is not polled
or refreshed in the background. If it expires, restart setup to create a new
one.

Use a private `/media` location for cached files. Do not use `/config/www`.

The official Home Assistant Tuya integration and LocalTuya may coexist for
other controls, but neither is required for SD playback or discovery.
Tuya Developer OpenAPI services and Tuya Cloud video storage are not required.
Notification entities have [additional requirements](entities-and-services.md).

## Options

After setup, **Configure** on the Tuya Recordings integration provides:

- **Pause camera activity and hide panel**: stop recording refreshes, camera
  sessions and Sync while keeping notification sensors available. The sidebar
  panel is hidden when all accounts are paused. Turn this option off in
  **Configure** to bring it back. Frigate and the cameras' own SD recording
  settings are not changed. The existing configuration switch remains available
  for automations.
- **Days to check**: `0` scans up to 31 days and stops after 7 consecutive
  empty days. It does not enumerate the entire SD card. A higher value limits
  the scan to that number of days, up to 31.
- **Background catalog interval**: 15 minutes to 24 hours for timeline mode.
- **Pre-cache recordings** and **Download window in hours** for local MP4
  caching. The download window is measured backwards from the current time;
  `0` includes every discovered recording.
- **Keep local recordings for (hours)**: expire local videos and thumbnails by
  the recording's end time, measured from the current time. `0` keeps them
  indefinitely. This is separate from the download window.
- **Private video storage path** and **Recording order**.
- **Camera order**: arrange the full list using **Reorder cameras** in the panel
  toolbar. The saved order applies to that account across browsers; its first
  camera is selected when opening the panel. New cameras follow the saved
  list, while removed cameras are ignored. Changing cameras during use is
  respected; refreshes do not switch you back. Clearing the Camera order in
  Configure restores automatic selection of an available camera.
- **Detection reset time** for the motion and person binary sensors.

Changing the storage path takes effect immediately and does not move existing
files. Move the old `videos` and `thumbs` folders before confirming a new path
if those cached clips should remain available.

See [playback and caching](playback-and-caching.md) for retention, deletion
history, and camera safety behavior.
