# Troubleshooting

[Back to README](../README.md)

## No Cameras Or Setup Cannot Continue

- Confirm that the selected Smart Life or Tuya Smart account owns the camera.
- Confirm that the camera has an SD card with recordings in the selected
  Smart Life or Tuya Smart app.

## Camera Authorization Failed Or Expired

- Reconfigure Tuya Recordings and complete a fresh QR authorization with the
  app selected in setup.

## Timeline Playback Is Unavailable

- Confirm the same time is playable in the selected account app.
- Confirm Home Assistant's `ffmpeg` integration is available.
- Confirm **Pause camera activity** is off. This switch intentionally blocks
  camera-backed catalog and timeline work.
- Check [browser codec compatibility](playback-and-caching.md#codec-compatibility).

## Person Marker Is Missing Or Not Expected

The marker requires both an explicit camera person-event time and a matching
SD-card recording range. The integration deliberately does not guess from a
delayed Home Assistant notification time. See
[detection markers](playback-and-caching.md#detection-markers).

## Cached Clips Do Not Appear

- Enable **Pre-cache recordings** and confirm the selected storage path has
  sufficient free space.
- Use `tuya_recordings.sync_media` to request a cache pass.
- Check **Settings > System > Repairs** for storage warnings.
- Review the [download and retention settings](playback-and-caching.md#retention).

## Storage Warnings

Low space, unavailable storage, and unwritable or read-only storage create
Repairs warnings. Check free space, the configured path, mount availability,
and permissions. The warnings clear automatically after successful local
recovery checks. See [storage protection](playback-and-caching.md#free-space-and-repairs).
