# Third-Party Notices

## tuya-ipc-p2p-sdk

Tuya Recordings includes a modified copy of `tuya-ipc-p2p-sdk` for the
clean-room Smart Life native P2P signaling, relay, AES record, and KCP
transport implementation.

- Copyright Rodrigo Roque and contributors
- License: MIT
- Source: https://github.com/roquerodrigo/tuya-ipc-p2p-sdk
- Included license: `custom_components/tuya_recordings/vendor/tuya_ipc_p2p_sdk/LICENSE.txt`

## Video.js

The recordings frontend bundles Video.js HTML 10.9.0 (Apache-2.0).
Source: https://github.com/videojs/video.js
The reproducible local bundle and upstream license are included under
`custom_components/tuya_recordings/frontend/vendor/videojs/`.
Video.js provides playback controls; the integration retains camera-session handling.
The bundled Video.js and Lit dependency licenses are retained in the adjacent
`licenses/` directory, with source license comments preserved in the bundle.

## vis-timeline

The recordings frontend bundles vis-timeline 8.6.0 for the uncached SD-card
wall-clock timeline.

- Copyright vis.js contributors
- License: Apache-2.0 OR MIT
- Source: https://github.com/visjs/vis-timeline
- Included licenses: `custom_components/tuya_recordings/frontend/vendor/vis-timeline/`

## TinyTuya

Tuya Recordings uses TinyTuya 1.21.2 for Tuya LAN discovery, protocol 3.1-3.5
socket negotiation, and frame-32 signaling transport.

- Copyright Jason Cox and contributors
- License: MIT
- Source: https://github.com/jasonacox/tinytuya
