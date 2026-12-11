# Entities And Services

[Back to README](../README.md)

## Camera Detection Entities

For each supported Tuya camera notification source, Tuya Recordings creates:

- **Camera events**: a point-in-time event entity. It records `detected` or
  `cleared`, the original `tuya_event_code`, and camera-supplied metadata.
- **Motion detected**: turns on for supported IPC motion notifications.
- **Person detected**: turns on for supported IPC person notifications.

These notification entities need a matching camera notification source from
the official Tuya integration. QR-authorized SD playback and discovery work
independently; without an official notification source these entities are not
created. Sources loaded after Tuya Recordings are discovered automatically.

The binary sensors are notification-driven and do not poll the camera. A
matching detection turns the sensor on and restarts its configurable detection
reset timer. An explicit camera clear turns it off immediately; otherwise it
turns off after the configured reset time. A person notification can correctly
turn on both sensors, because a person is also motion.

Use the event entity when an automation needs the original camera event and
metadata. Use the binary sensors for Home Assistant history, dashboard state,
and ordinary motion/person automations.

These entities are not used to position
[timeline detection markers](playback-and-caching.md#detection-markers).

## Services

| Service | Purpose |
| --- | --- |
| `tuya_recordings.refresh_recordings` | Refresh the SD-card recording catalog. |
| `tuya_recordings.set_camera_order` | Save an account's panel camera order without changing playback or download priority. An empty list restores automatic order. |
| `tuya_recordings.sync_media` | Download recordings when pre-cache is enabled. |
| `tuya_recordings.populate_thumbnails` | Populate missing thumbnails for cached recordings. |
| `tuya_recordings.clear_cache` | Clear the recording index. |
| `tuya_recordings.clear_video_cache` | Delete cached videos and remember deletions; keep the index and thumbnails. |
| `tuya_recordings.delete_local_recording` | Delete one local video and thumbnail without deleting its SD-card recording. Requires account entry ID, camera ID, start and end timestamps. |
| `tuya_recordings.allow_local_recording_downloads` | Allow deleted recordings to download again on a later Sync pass. Optionally select an account, camera or exact recording. Does not start camera work. |

See [local deletion behavior](playback-and-caching.md#deleting-local-recordings)
before automating cache cleanup.
