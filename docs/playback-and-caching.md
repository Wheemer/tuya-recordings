# Playback And Caching

[Back to README](../README.md)

## Codec Compatibility

Tuya Recordings supports H.264 and HEVC (H.265) video, with AAC, Opus, G.711,
and PCM audio. Browser playback requires support for the recording's
codec/profile; HEVC and Opus-in-MP4 support varies by browser and operating
system.

Encoded streams are remuxed for playback without video re-encoding.
Thumbnails and MP4 finalization use Home Assistant's configured FFmpeg binary,
including a custom `ffmpeg_bin`. No media transcoding is performed.

## Direct SD-Card Timeline

With **Pre-cache recordings** off, the panel requests the camera's recording
catalog and plays the selected time directly from the SD card. It does not
download or retain video or thumbnails locally.

Playback follows the selected account app's native camera protocol rather
than Tuya Cloud video storage or a separate camera bridge. Camera discovery
and SD playback use the integration's own QR-authorized account session.

There is one active camera session at a time. Selecting a new time stops the
prior playback before the next one begins. Catalog refresh is serialized with
playback, and a playback request takes priority over a background catalog
refresh. The default catalog interval is 15 minutes.

Pinch or Ctrl/Cmd-scroll to zoom the video, then drag to pan independently
of the recording timeline.

## Detection Markers

Detection markers use camera-provided AI intervals or explicit native event
timestamps matched to SD-card recording ranges. Cameras advertising separate
event history are queried on the same serialized metadata connection after
the recording ranges, using their advertised event-catalog version. Inline
AI data remains available independently of that route.

No Home Assistant event entities, sensor state-change times, or inferred clip
start times are used to position markers. Timestamp-only events stay point
markers rather than receiving invented durations. Unnamed native events retain
their camera event IDs rather than being guessed to mean person detection.
Recording ranges without detection metadata do not establish that no detection
occurred. A failed event-history query preserves playable ranges and previously
confirmed detections for the same recordings.

Home Assistant's [notification entities](entities-and-services.md) are a
separate feature, not the timeline's timestamp source.

## Local MP4 Cache

Background Sync is off by default and must be explicitly enabled. For
battery-powered cameras, leave it off unless you accept the battery cost of
repeated wake-ups and background downloads. Cameras on SD-status cooldown are
deferred until a later normal Sync pass; cooldown does not count as a failed
recording download.

With **Pre-cache recordings** on, Tuya Recordings downloads the selected
SD-card recordings into the configured private storage path. Cached clips
appear in the panel and Home Assistant Media Browser. Thumbnails are rendered
locally from the cached MP4 files; no separate camera thumbnail request is made.

## Retention

Set the download window and retention to `0` only when the storage location
has enough free space for every discovered recording. If both limits are set,
Sync downloads only recordings inside both limits. Older recordings already
saved are kept until the retention limit expires, regardless of the download
window.

Local retention runs every 15 minutes, including when Sync is off, camera
activity is paused, or camera downloads fail. It does not contact cameras or
delete anything from their SD cards. Cleanup yields to active work and defers
recently served videos so normal playback is not interrupted.

Existing installs without a separate retention setting inherit their previous
Sync window; explicit retention choices, including unlimited (`0`), are
preserved. New installs default to seven days. Retention is measured from the
current time, not the newest recording.

## Free Space And Repairs

Downloads defer when less than 1 GiB is free on the cache filesystem. Active
transfers check this reserve at most once per second and discard partial files
when space runs low. Finalization also requires room for another copy of the
downloaded file above that reserve. This is a safety margin, not a disk quota;
other applications can still consume space. Cleanup continues independently.

Low disk space and unavailable or unwritable cache storage also appear under
**Settings > System > Repairs**. Checks run locally after Sync and retention
maintenance, on option changes, and every 15 minutes, even when camera activity
is paused. Warnings clear automatically when storage recovers. These checks
do not contact cameras or delete recordings.

## Deleting Local Recordings

Use the trash icon on a cached recording to delete its local video and thumbnail.
The catalog entry remains marked **Deleted locally**, and Sync will not download
it again. **Allow download again** clears its deletion marker, making it eligible
for a later Sync pass. Bulk **Clear video cache** also remembers deletions, but
retains thumbnails. Deletion requires the current Sync pass to finish; retry if
the action reports that Sync is busy.

Files removed outside the integration are remembered as deletions after the
integration has first tracked them. Deletion history survives restarts and
catalog refreshes; it is stored separately from the recording index, per
account and storage path. Changing the storage path starts separate deletion
history; moving video files alone does not migrate it.

Automatic retention expiry is not a manual deletion: increasing retention can
make those recordings eligible to download again if they remain on the SD card
and are within the download window.

## Pausing Camera Activity

Camera work is serialized across Tuya Recordings; it never opens parallel
recording sessions for the same camera. Interactive playback takes priority
over background catalog and cache work.

**Pause camera activity** stops every camera-facing action: catalog refresh,
uncached SD playback, caching, and thumbnail work. The panel can still show its
existing metadata, and locally cached MP4 files remain playable. Turn it on
while a camera is recovering or whenever Tuya Recordings should be quiet.
