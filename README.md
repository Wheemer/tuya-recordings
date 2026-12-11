<div align="center">

<img src="https://raw.githubusercontent.com/Wheemer/tuya-recordings/main/assets/forum-logo.png" alt="Tuya Recordings" width="520">

[![Marketplace Default](https://img.shields.io/badge/MARKETPLACE-DEFAULT-41BDF5?style=for-the-badge&logo=home-assistant&logoColor=white&labelColor=555555)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Wheemer&repository=tuya-recordings&category=integration)
[![Home Assistant Integration](https://img.shields.io/badge/HOME%20ASSISTANT-INTEGRATION-41BDF5?style=for-the-badge&logo=home-assistant&logoColor=white&labelColor=555555)](https://www.home-assistant.io/)
[![Latest release](https://img.shields.io/github/v/release/Wheemer/tuya-recordings?include_prereleases&style=for-the-badge&logo=github&logoColor=white&label=RELEASE&labelColor=555555&color=22C55E)](https://github.com/Wheemer/tuya-recordings/releases)
[![Downloads](https://img.shields.io/github/downloads/Wheemer/tuya-recordings/total?style=for-the-badge&logo=github&logoColor=white&label=DOWNLOADS&labelColor=555555&color=8A2BE2)](https://github.com/Wheemer/tuya-recordings/releases)

</div>

## What It Does

Tuya Recordings brings SD-card recordings from compatible Smart Life and Tuya
Smart cameras into Home Assistant. Choose a camera and date, then use the
timeline to find and play a recording with video and audio.

Playback runs directly from the camera by default. Optional local caching
keeps MP4 copies for quick repeat playback and Home Assistant Media Browser.
Caching is off by default.

> [!IMPORTANT]
> This integration is for SD-card recordings. It does not replace camera setup,
> live view, firmware management, or Tuya Cloud video storage.

## Features

- A camera and date picker with a recording timeline, seeking, and fullscreen
  playback.
- Person and other detection markers where the camera supplies matching
  detection history.
- Video zoom and pan, independent of the timeline.
- A saved camera order, with playback position restored when the panel reloads.
- Optional local recordings and thumbnails in Home Assistant Media Browser.
- Motion, person, and camera-event entities when a supported notification
  source is available.
- Local retention controls and storage warnings under Home Assistant Repairs.

## Requirements

- Home Assistant and a compatible camera with an SD card and recordings.
- The Smart Life or Tuya Smart app account that owns the camera, used to
  approve setup by QR code.
- Home Assistant's `ffmpeg` integration.
- A browser that supports the recording's video and audio codecs. See
  [playback compatibility](docs/playback-and-caching.md#codec-compatibility).

The official Tuya integration is not required for SD playback or camera
discovery. Detection entities have
[separate notification requirements](docs/entities-and-services.md#camera-detection-entities).
No Tuya Developer project or separate camera bridge is needed.

## Installation

Tuya Recordings is in the default Marketplace catalog. No custom repository
is needed.

[![Open in Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Wheemer&repository=tuya-recordings&category=integration)

1. Open **Settings > Marketplace** in Home Assistant.
2. Search for **Tuya Recordings** and open its listing.
3. Select **Install**, review the version, and confirm. Accept the community
   content warning if prompted.
4. Restart Home Assistant if the Marketplace asks.
5. If setup does not open automatically, go to
   **Settings > Devices & services > Add integration > Tuya Recordings**.

For manual installation or prereleases, see
[installation and configuration](docs/installation-and-configuration.md).

## Quick Setup

1. Select your account region and the app that contains your cameras.
2. Scan the QR code with that app and approve the login.
3. Open **Tuya Recordings** and choose a camera and date.

Leave **Pre-cache recordings** off for direct SD playback. Enable it only if
you want local copies, using a private storage path such as
`/media/tuya_recordings`, not `/config/www`. Background downloads can affect
battery-powered cameras.

## Documentation

- [Installation and configuration](docs/installation-and-configuration.md):
  QR setup, options, camera order, manual installation, and prereleases.
- [Playback and caching](docs/playback-and-caching.md):
  codec support, detection markers, Sync, retention, deletion, and storage.
- [Entities and services](docs/entities-and-services.md):
  camera notifications, detection sensors, and automation actions.
- [Troubleshooting](docs/troubleshooting.md):
  authorization, playback, missing markers, and storage warnings.
- [Release signatures](docs/release-signatures.md):
  Minisign verification and signing behavior.

## Changelog

Release history is maintained in [CHANGELOG.md](CHANGELOG.md).
