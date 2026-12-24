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

## Home Assistant Container And LAN Discovery

Tuya Recordings needs a reachable local camera network for LAN discovery,
SD-status queries on some camera models, and local video delivery. For Linux
Home Assistant Container installations, use `network_mode: host` in Compose
or `--network=host`, as in the
[official installation guide](https://www.home-assistant.io/installation/linux#install-home-assistant-container).
Publishing only TCP port 8123 on a Docker bridge does not forward discovery
broadcasts. UDP port mappings alone are not a guaranteed substitute for LAN
broadcast reachability or the negotiated media path.

If discovery still receives no response with host networking, check camera
power, Wi-Fi/client isolation, VLAN routing, and firewall rules. A sleeping
battery camera may not answer discovery even when cloud inventory says online.
Host networking addresses container isolation; it does not prove the camera is
awake or reachable.

Some legacy cameras initially select LAN-only SD-status queries. When LAN
dispatch fails, supported MQTT versions use the APK's fallback command and
legacy payload format where required. Playback still requires a valid SD-status
report; a broker acknowledgment alone does not satisfy the safety check.
`lan=not_selected_by_policy` describes the signaling route; inspect
`sd_status_send_route` and LAN connection diagnostics for the SD-status route.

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
