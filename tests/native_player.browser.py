"""Exercise the real browser player with local TRS3 streams, never a camera."""

from __future__ import annotations

import json
import io
import argparse
import base64
import struct
import subprocess
import tempfile
import threading
import time
import av
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

from custom_components.tuya_recordings.lib.native_frames import (
    NATIVE_PLAYBACK_EVENT_VERSION,
    NativePlaybackFrame,
    NativePlaybackFrameType,
    playback_frame_event,
)
from custom_components.tuya_recordings.lib.native_mux import (
    BROWSER_STREAM_END,
    BROWSER_STREAM_VIDEO_CODEC,
    NativePlaybackBrowserStreamMuxer,
    browser_stream_header,
)


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components" / "tuya_recordings" / "frontend"
HEADER = struct.Struct(">BQI")


def native_browser_stream(path: Path, audio_codec: str = "pcm_s16le") -> bytes:
    """Build the same fMP4 record stream the native camera path emits."""
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=640x360:rate=15:duration=3",
            "-an",
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            "-f",
            "h264",
            "-y",
            str(path),
        ],
        check=True,
        timeout=30,
    )
    def event(frame_type, payload=b"", info=None):
        return playback_frame_event(
            NativePlaybackFrame(frame_type, payload, info or {}),
            protocol=NATIVE_PLAYBACK_EVENT_VERSION,
        )

    chunks: list[bytes] = []
    # Keep native audio alive beyond the deliberate browser-stall regression
    # below. A short fixture can end naturally before the 1.5-second stall
    # detector runs, which would hide a broken audio-stop path.
    audio_payload = (b"\xff\x80\x00\x7f" * 8_000 if audio_codec == "g711u"
                     else struct.pack("<hhhh", 0, 8192, -8192, 16384) * 16_000)
    with NativePlaybackBrowserStreamMuxer(chunks.append) as muxer:
        muxer.handle_event(event(NativePlaybackFrameType.STARTED))
        with av.open(str(path), format="h264") as source:
            packets = [bytes(packet) for packet in source.demux(video=0) if packet.size]
        for index, packet in enumerate(packets):
            muxer.handle_event(event(
                NativePlaybackFrameType.MEDIA_CODEC,
                packet,
                {
                "avChannel": 0,
                "frameNo": index + 1,
                "codecId": 27,
                "codecName": "h264",
                "isKeyFrame": index % 15 == 0,
                "timestamp": 90000 + index * 6000,
                "timestampScale": 90000,
                "frameInfoBase64": "",
                },
            ))
        if audio_codec == "opus":
            ogg = subprocess.check_output([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-t", "3", "-c:a", "libopus", "-f", "ogg", "pipe:1",
            ], timeout=15)
            with av.open(io.BytesIO(ogg)) as source:
                for index, packet in enumerate(packet for packet in source.demux(audio=0) if packet.size):
                    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, bytes(packet), {
                        "avChannel": 1, "frameNo": index, "codecId": 86076,
                        "isKeyFrame": False, "timestamp": 90000 + index * 1800,
                        "timestampScale": 90000, "frameInfoBase64": "", "sampleRate": 48000, "channels": 1,
                    }))
        else:
            muxer.handle_event(event(
            NativePlaybackFrameType.MEDIA_CODEC,
            audio_payload,
            {
                "avChannel": 1,
                "frameNo": 2,
                "codecId": 133 if audio_codec == "g711u" else 0xFFFE,
                "codecName": audio_codec,
                "isKeyFrame": False,
                "timestamp": 90000,
                "timestampScale": 90000,
                "sampleRate": 8000 if audio_codec == "g711u" else 16000,
                "channels": 1,
                "frameInfoBase64": "",
            },
        ))
    return b"".join(chunks)


def record(kind: int, timestamp: int, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, timestamp, len(payload)) + payload


def check_videojs_controls(page):
    page.locator("media-mute-button").click()
    page.wait_for_function("document.querySelector('video').muted")
    page.locator("media-mute-button").click()
    page.wait_for_function("!document.querySelector('video').muted")
    page.get_by_role("slider", name="Volume", exact=True).focus()
    page.keyboard.press("Home")
    page.wait_for_function("document.querySelector('video').volume === 0")
    page.keyboard.press("End")
    page.wait_for_function("document.querySelector('video').volume === 1")
    if page.locator(".videojs-fullwindow").count():
        before = page.evaluate("document.querySelector('video').currentTime")
        page.evaluate("window.fullWindowSource = document.querySelector('video').src")
        page.locator(".videojs-fullwindow").click()
        page.wait_for_selector("dialog[open]")
        page.wait_for_function("before => document.querySelector('video').currentTime > before + 0.1", arg=before)
        page.keyboard.press("Escape")
        page.wait_for_selector("dialog", state="detached")
        assert page.evaluate("document.querySelector('video').src === window.fullWindowSource")
    else:
        page.locator("media-fullscreen-button").click()
        page.wait_for_function("document.fullscreenElement?.tagName === 'MEDIA-CONTAINER'")
        page.evaluate("document.exitFullscreen()")
        page.wait_for_function("!document.fullscreenElement")


def main(audio_codec: str = "pcm_s16le", fullscreen_fallback: bool = False) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        stream = native_browser_stream(Path(temporary) / "fixture.h264", audio_codec)
        # Deliver enough fragments to start Chromium, then withhold the rest
        # until the test has observed a genuine buffered-media starvation.
        stall_resume = threading.Event()
        stall_split = len(browser_stream_header())
        video_records = 0
        while video_records < 30:
            kind, _timestamp, size = HEADER.unpack_from(stream, stall_split)
            stall_split += HEADER.size + size
            video_records += kind == 1
        record_bytes = stream[len(browser_stream_header()) : -len(record(BROWSER_STREAM_END, 0))]
        timeline_streams = {
            "initial": browser_stream_header(1, 400) + record(9, 0, struct.pack(">dd", 0.5, 60)) + record_bytes,
            # This arrives after the final seek was accepted. It must be
            # ignored wholesale, including its audio records.
            "stale": (
                browser_stream_header(1, 501)
                # If stale records reach the parser, this would fail the test.
                + record(5, 0, b"\\0")
                + record_bytes
            ),
            "fresh": browser_stream_header(2, 502) + record_bytes,
            "later": browser_stream_header(3, 501) + record_bytes,
            "rapid_old": browser_stream_header(4, 500) + record_bytes,
            "rapid_final": browser_stream_header(5, 502) + record_bytes,
            "paused_seek": browser_stream_header(6, 501) + record_bytes,
        }
        requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/":
                    body = b"<html><body><div id='player'><video playsinline></video><div role='status'></div></div></body></html>"
                    content_type = "text/html"
                elif path in ("/stream", "/stallstream"):
                    requests.append(self.path)
                    body = stream
                    content_type = "application/vnd.tuya-recordings.stream"
                elif path.startswith("/frontend/"):
                    source = (FRONTEND / path.removeprefix("/frontend/")).resolve()
                    if not source.is_relative_to(FRONTEND) or not source.is_file():
                        self.send_error(404)
                        return
                    body = source.read_bytes()
                    content_type = {
                        ".js": "text/javascript",
                        ".svg": "image/svg+xml",
                        ".css": "text/css",
                    }.get(source.suffix, "application/octet-stream")
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if path == "/stream":
                    time.sleep(0.5)
                if path == "/stallstream":
                    self.wfile.write(body[:stall_split])
                    self.wfile.flush()
                    if not stall_resume.wait(12):
                        return
                    self.wfile.write(body[stall_split:])
                else:
                    self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=True,
                    args=["--autoplay-policy=no-user-gesture-required"],
                )
                page = browser.new_page(viewport={"width": 390, "height": 844})
                if fullscreen_fallback:
                    page.add_init_script("""
                      Object.defineProperty(document, 'fullscreenEnabled', {value:false});
                      delete Element.prototype.moveBefore;
                      delete DocumentFragment.prototype.moveBefore;
                    """)
                errors: list[str] = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                listener_cleanup = page.evaluate(
                    """async () => {
                      const text = await (await fetch('/frontend/camera-player.js')).text();
                      const helpers = new Function(text.slice(text.indexOf('function once('),
                        text.indexOf('function concatBytes(')) + ';return {once, appendBuffer};')();
                      const tracked = target => {
                        const listeners = new Map();
                        const add = target.addEventListener.bind(target);
                        const remove = target.removeEventListener.bind(target);
                        target.addEventListener = (type, fn, ...args) => {
                          if (!listeners.has(type)) listeners.set(type, new Set());
                          listeners.get(type).add(fn);
                          add(type, fn, ...args);
                        };
                        target.removeEventListener = (type, fn, ...args) => {
                          listeners.get(type)?.delete(fn);
                          remove(type, fn, ...args);
                        };
                        target.count = () => [...listeners.values()].reduce((n, set) => n + set.size, 0);
                        return target;
                      };
                      const controller = new AbortController();
                      const signal = tracked(controller.signal);
                      const buffer = tracked(new EventTarget());
                      buffer.appendBuffer = () => queueMicrotask(() => buffer.dispatchEvent(new Event('updateend')));
                      const counts = [];
                      for (let i = 0; i < 100; i++) {
                        await helpers.appendBuffer(buffer, new Uint8Array(1), signal);
                        const opened = helpers.once(buffer, 'sourceopen', signal);
                        buffer.dispatchEvent(new Event('sourceopen'));
                        await opened;
                        counts.push(buffer.count() + signal.count());
                      }
                      buffer.appendBuffer = () => { throw new Error('fixture sync error'); };
                      await helpers.appendBuffer(buffer, new Uint8Array(1), signal).catch(() => {});
                      counts.push(buffer.count() + signal.count());
                      buffer.appendBuffer = () => queueMicrotask(() => buffer.dispatchEvent(new Event('error')));
                      await helpers.appendBuffer(buffer, new Uint8Array(1), signal).catch(() => {});
                      counts.push(buffer.count() + signal.count());
                      buffer.appendBuffer = () => {};
                      const pending = helpers.appendBuffer(buffer, new Uint8Array(1), signal);
                      controller.abort();
                      const abortName = await pending.catch(error => error.name);
                      counts.push(buffer.count() + signal.count());
                      const alreadyAborted = await helpers.appendBuffer(buffer, new Uint8Array(1), signal).catch(error => error.name);
                      return {maxRetained: Math.max(...counts), abortName, alreadyAborted};
                    }"""
                )
                assert listener_cleanup == {
                    "maxRetained": 0, "abortName": "AbortError", "alreadyAborted": "AbortError",
                }, listener_cleanup
                result = page.evaluate(
                    """async () => {
                      window.audioStarts = 0;
                      window.audioStops = 0;
                      window.audioSuspends = 0;
                      window.audioResumes = 0;
                      window.firstAudioSamples = null;
                      window.audioSampleRates = [];
                      window.audioChannelCounts = [];
                      const originalStart = AudioBufferSourceNode.prototype.start;
                      AudioBufferSourceNode.prototype.start = function(...args) {
                        window.audioStarts += 1;
                        window.audioSampleRates.push(this.buffer.sampleRate);
                        window.audioChannelCounts.push(this.buffer.numberOfChannels);
                        if (!window.firstAudioSamples) {
                          window.firstAudioSamples = Array.from(this.buffer.getChannelData(0).slice(0, 4));
                        }
                        return originalStart.apply(this, args);
                      };
                      const originalStop = AudioBufferSourceNode.prototype.stop;
                      AudioBufferSourceNode.prototype.stop = function(...args) {
                        window.audioStops += 1;
                        return originalStop.apply(this, args);
                      };
                      const originalSuspend = AudioContext.prototype.suspend;
                      AudioContext.prototype.suspend = function(...args) {
                        window.audioSuspends += 1;
                        return originalSuspend.apply(this, args);
                      };
                      const originalResume = AudioContext.prototype.resume;
                      AudioContext.prototype.resume = function(...args) {
                        window.audioResumes += 1;
                        return originalResume.apply(this, args);
                      };
                      const { attachCameraPlayer } = await import('/frontend/camera-player.js');
                      const video = document.querySelector('video');
                      window.videoFrameCallbacks = 0;
                      if (typeof video.requestVideoFrameCallback === 'function') {
                        const nativeRequestVideoFrameCallback = video.requestVideoFrameCallback.bind(video);
                        video.requestVideoFrameCallback = callback => {
                          window.videoFrameCallbacks += 1;
                          return nativeRequestVideoFrameCallback(callback);
                        };
                      }
                      window.playerDebug = [];
                      window.disposePlayer = attachCameraPlayer(video, {
                        cached: false,
                        duration: 3,
                        start: 100,
                        end: 103,
                        playback_url: '/stream',
                        stream_transport: 'native',
                      }, async path => path, { autoplay: true, debug: event => window.playerDebug.push(event) });
                      return true;
                    }"""
                )
                assert result is True
                page.wait_for_function(
                    "document.querySelector('.videojs-player')?.classList.contains('videojs-loading')",
                    timeout=2_000,
                )
                loading_seen = True
                switching_seen = page.evaluate(
                    "document.querySelector('video').parentElement.classList.contains('camera-player--switching')"
                )
                try:
                    page.wait_for_function(
                        "document.querySelector('video').currentTime > 0.2 && window.audioStarts > 0",
                        timeout=15_000,
                    )
                except Exception:
                    print(page.evaluate("""() => ({
                      debug: window.playerDebug,
                      status: document.querySelector('[role=status]').textContent,
                      time: document.querySelector('video').currentTime,
                      readyState: document.querySelector('video').readyState,
                      networkState: document.querySelector('video').networkState,
                      audioStarts: window.audioStarts,
                    })"""))
                    raise
                page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      window.initialPlayer = video.cameraPlayer;
                      const range = video.cameraPlayer.querySelector('.camera-seek');
                      range.focus();
                      video.cameraPlayer.updatePosition(0.5);
                      if (Number(range.value) !== 0.5) throw new Error('Focused clip position stopped updating');
                      range.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
                      video.cameraPlayer.updatePosition(1.5);
                      if (Number(range.value) !== 0.5) throw new Error('Playback moved an active clip drag');
                      window.dispatchEvent(new PointerEvent('pointerup'));
                      video.cameraPlayer.updatePosition(1.5);
                      if (Number(range.value) !== 1.5) throw new Error('Clip position stayed frozen after drag');
                      range.blur();
                      window.disposePlayer.playClip({
                        cached: false,
                        duration: 3,
                        start: 200,
                        end: 203,
                        playback_url: '/stream',
                        stream_transport: 'native',
                      }, 0);
                    }"""
                )
                page.wait_for_function(
                    "document.querySelector('video').currentTime > 0.2 && window.audioStarts > 1",
                    timeout=15_000,
                )
                report = page.evaluate(
                    """() => {
                      const video = document.querySelector('video');
                      return {
                        time: video.currentTime,
                        paused: video.paused,
                        audioStarts: window.audioStarts,
                        firstAudioSamples: window.firstAudioSamples,
                        audioSampleRates: window.audioSampleRates,
                        audioChannelCounts: window.audioChannelCounts,
                        videoFrameCallbacks: window.videoFrameCallbacks,
                        status: document.querySelector('[role=status]').textContent,
                        videojs: Boolean(video.cameraPlayer),
                        samePlayer: video.cameraPlayer === window.initialPlayer,
                        controls: document.querySelectorAll('.videojs-controls [role=button]').length,
                        loading: document.querySelector('.videojs-player').classList.contains('videojs-loading'),
                        switching: video.parentElement.classList.contains('camera-player--switching'),
                        playingEvents: window.playerDebug.filter(event => event.phase === 'playing').length,
                      };
                    }"""
                )
                page.evaluate(
                    """async () => {
                      window.disposePlayer();
                      const { attachCameraPlayer } = await import('/frontend/camera-player.js');
                      const video = document.querySelector('video');
                      window.disposePlayer = attachCameraPlayer(video, {
                        cached: false,
                        duration: 2.5,
                        start: 300,
                        end: 303,
                        playback_url: '/stallstream',
                        stream_transport: 'native',
                      }, async path => path, { autoplay: true });
                    }"""
                )
                page.wait_for_function(
                    "document.querySelector('video').currentTime > 0.2",
                    timeout=5_000,
                )
                # Seek the actual element into the withheld portion: Chromium
                # must wait for those bytes, without a mocked media clock.
                page.evaluate("document.querySelector('video').currentTime = 2")
                page.wait_for_function(
                    """() => document.querySelector('video').currentTime > 0.2
                      && document.querySelector('video').readyState <= 2
                      && !document.querySelector('video').paused""",
                    timeout=5_000,
                )
                finite_stall = page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      const before = video.currentTime;
                      await new Promise(resolve => setTimeout(resolve, 2800));
                      const retained = Boolean(video.getAttribute('src'));
                      const status = document.querySelector('[role=status]').textContent;
                      const after = video.currentTime;
                      return {retained, status, before, after};
                    }"""
                )
                assert finite_stall["retained"], finite_stall
                assert finite_stall["status"] != "Finished", finite_stall
                assert abs(finite_stall["after"] - finite_stall["before"]) < 0.05
                stall_resume.set()
                page.wait_for_function(
                    "document.querySelector('[role=status]').textContent === 'Finished'",
                    timeout=15_000,
                )
                ended = page.evaluate(
                    """() => ({
                      status: document.querySelector('[role=status]').textContent,
                      hasSource: Boolean(document.querySelector('video').getAttribute('src')),
                    })"""
                )
                page.evaluate(
                    """async encodedStreams => {
                      const decode = encoded => Uint8Array.from(atob(encoded), value => value.charCodeAt(0));
                      const initial = decode(encodedStreams.initial);
                      const stale = decode(encodedStreams.stale);
                      const fresh = decode(encodedStreams.fresh);
                      const later = decode(encodedStreams.later);
                      const rapidOld = decode(encodedStreams.rapid_old);
                      const rapidFinal = decode(encodedStreams.rapid_final);
                      const pausedSeek = decode(encodedStreams.paused_seek);
                      window.timelineResponses = [
                        {data: fresh, delay: 20},
                        {data: later, delay: 20, position: 501},
                        // The camera can finish the first seek after a newer
                        // scrub position was already requested.
                        {data: rapidOld, delay: 200},
                        {data: rapidFinal, delay: 20},
                        {data: pausedSeek, delay: 20},
                      ];
                      window.timelineSockets = [];
                      window.timelineActions = [];
                      window.timelineDebug = [];
                      window.WebSocket = class FakeTimelineSocket extends EventTarget {
                        static OPEN = 1;
                        constructor(url) {
                          super();
                          this.url = url;
                          this.readyState = 0;
                          window.timelineSockets.push(this);
                          queueMicrotask(() => {
                            this.readyState = FakeTimelineSocket.OPEN;
                            this.dispatchEvent(new Event('open'));
                            // WebSocket framing is arbitrary: prove the
                            // browser preserves a split segment header.
                            this.dispatchEvent(new MessageEvent('message', { data: initial.buffer.slice(0, 7) }));
                            setTimeout(() => this.dispatchEvent(new MessageEvent('message', {
                              data: initial.buffer.slice(7),
                            })), 1);
                          });
                        }
                        send(payload) {
                          const command = JSON.parse(payload);
                          window.timelineActions.push(command);
                          if (command.action === 'seek') {
                            const response = window.timelineResponses.shift();
                            queueMicrotask(() => {
                              this.dispatchEvent(new MessageEvent('message', {
                                data: JSON.stringify({ type: 'seeking', position: response?.position ?? command.position, seek_id: command.seek_id }),
                              }));
                              this.dispatchEvent(new MessageEvent('message', {
                                data: JSON.stringify({ type: 'seeking', position: command.position - 1, seek_id: command.seek_id - 1 }),
                              }));
                              // A seek can have one old native segment queued.
                              // It must not touch the fresh media pipeline.
                              setTimeout(() => this.dispatchEvent(new MessageEvent('message', {
                                data: stale.buffer.slice(0),
                              })), 5);
                              if (response) {
                                setTimeout(() => this.dispatchEvent(new MessageEvent('message', {
                                  data: response.data.buffer.slice(0),
                                })), response.delay);
                              }
                            });
                          }
                        }
                        close() {
                          if (this.readyState !== 3) {
                            this.readyState = 3;
                            this.dispatchEvent(new CloseEvent('close'));
                          }
                        }
                      };
                      window.disposePlayer();
                      window.timelinePosition = 0;
                      window.finalSignCalls = 0;
                      const { attachCameraPlayer } = await import('/frontend/camera-player.js');
                      const video = document.querySelector('video');
                      window.disposePlayer = attachCameraPlayer(video, {
                        cached: false,
                        duration: 0.4,
                        start: 400,
                        end: 401,
                        playback_url: '/timeline/camera',
                        stream_transport: 'native',
                      }, async path => { window.finalSignCalls += 1; return path; }, {
                        autoplay: true,
                        mode: 'timeline',
                        onPosition: position => { window.timelinePosition = position; },
                        debug: event => window.timelineDebug.push(event),
                      });
                      window.timelinePlayer = video.cameraPlayer;
                    }""",
                    {name: base64.b64encode(value).decode() for name, value in timeline_streams.items()},
                )
                try:
                    page.wait_for_function(
                        "window.timelinePosition > 460.1",
                        timeout=15_000,
                    )
                except Exception:
                    print(page.evaluate("""() => ({
                      debug: window.playerDebug,
                      status: document.querySelector('[role=status]').textContent,
                      time: document.querySelector('video').currentTime,
                      readyState: document.querySelector('video').readyState,
                      networkState: document.querySelector('video').networkState,
                      position: window.timelinePosition,
                      socketCount: window.timelineSockets.length,
                      actions: window.timelineActions,
                    })"""))
                    raise
                timeline = page.evaluate(
                    """() => ({
                      status: document.querySelector('[role=status]').textContent,
                      hasSource: Boolean(document.querySelector('video').getAttribute('src')),
                      position: window.timelinePosition,
                      progress: Boolean(document.querySelector('media-time-slider')),
                    })"""
                )
                page.evaluate(
                    """() => {
                      const clip = {
                        cached: false,
                        duration: 3,
                        start: 500,
                        end: 503,
                        playback_url: '/timeline',
                        stream_transport: 'native',
                      };
                      window.disposePlayer.playClip(clip, 0);
                      window.disposePlayer.playClip(clip, 1);
                      window.disposePlayer.playClip(clip, 2);
                      // A detached MediaSource can deliver a late ended event
                      // after the seek has begun. It must not pause the fresh
                      // pipeline before its first video frame.
                      const seekVideo = document.querySelector('video');
                      Object.defineProperty(seekVideo, 'ended', { value: true, configurable: true });
                      seekVideo.dispatchEvent(new Event('ended'));
                      delete seekVideo.ended;
                    }"""
                )
                page.wait_for_function(
                    "window.timelineActions.some(item => item.action === 'seek' && item.position === 502) && window.audioStarts > 3",
                    timeout=15_000,
                )
                # A seek is not successful merely because the camera accepted
                # it: the rebuilt MediaSource must advance at the new epoch.
                page.wait_for_function(
                    "window.timelinePosition > 502.2 && document.querySelector('video').currentTime > 0.2",
                    timeout=15_000,
                )
                assert page.evaluate("window.timelinePosition < 504"), "Seek retained the previous fragment's clock mapping"
                page.wait_for_function(
                    "document.querySelector('video').buffered.length && document.querySelector('video').buffered.start(0) < 0.1",
                    timeout=5_000,
                )
                page.evaluate(
                    """() => {
                      window.disposePlayer.playClip({
                        cached: false,
                        duration: 3,
                        start: 500,
                        end: 503,
                        playback_url: '/timeline',
                        stream_transport: 'native',
                      }, 0);
                    }"""
                )
                page.wait_for_function(
                    """() => window.timelineActions.at(-1)?.position === 500
                      && window.timelineDebug.some(event => event.phase === 'stream-header'
                        && event.generation === 3 && event.position === 501)
                      && document.querySelector('video').currentTime > 0.2""",
                    timeout=15_000,
                )
                page.evaluate(
                    """() => {
                      const clip = {
                        cached: false,
                        duration: 3,
                        start: 500,
                        end: 503,
                        playback_url: '/timeline',
                        stream_transport: 'native',
                      };
                      // Let the first delayed request leave the debounce queue,
                      // then scrub again before its native segment arrives.
                      window.disposePlayer.playClip(clip, 0);
                      setTimeout(() => window.disposePlayer.playClip(clip, 2), 80);
                    }"""
                )
                page.wait_for_function(
                    """() => window.timelineActions.at(-1)?.position === 502
                      && window.timelineDebug.some(event => event.phase === 'segment-discarded'
                        && event.generation === 4 && event.position === 500)
                      && window.timelineDebug.some(event => event.phase === 'stream-header'
                        && event.generation === 5 && event.position === 502)
                      && document.querySelector('video').currentTime > 0.2""",
                    timeout=15_000,
                )
                timeline.update(page.evaluate(
                    """() => ({
                      socketCount: window.timelineSockets.length,
                      actions: window.timelineActions,
                      samePlayerAfterSeek: document.querySelector('video').cameraPlayer === window.timelinePlayer,
                      debug: window.timelineDebug,
                    })"""
                ))
                post_seek_error = page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      video.dispatchEvent(new Event('error'));
                      await new Promise(resolve => setTimeout(resolve, 50));
                      return {
                        source: Boolean(video.getAttribute('src')),
                        paused: video.paused,
                        status: document.querySelector('[role=status]').textContent,
                        ignored: window.timelineDebug.some(event => event.phase === 'stale-media-error-ignored'),
                      };
                    }"""
                )
                stalled_audio = page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      // Capture-phase suppression freezes the player's
                      // observed video clock without pausing the element.
                      // That models a decoder stall while a separately
                      // scheduled audio buffer still has data to play.
                      window.suppressProgress = event => event.stopImmediatePropagation();
                      window.addEventListener('timeupdate', window.suppressProgress, true);
                      Object.defineProperty(video, 'readyState', { value: 1, configurable: true });
                      const stopsBefore = window.audioStops;
                      const suspendsBefore = window.audioSuspends;
                      const resumesBefore = window.audioResumes;
                      video.dispatchEvent(new Event('waiting'));
                      await new Promise(resolve => setTimeout(resolve, 1700));
                      const stalledStatus = document.querySelector('[role=status]').textContent;
                      const stalledLoading = document.querySelector('.videojs-player').classList.contains('videojs-loading');
                      video.dispatchEvent(new Event('playing'));
                      await new Promise(resolve => setTimeout(resolve, 20));
                      return {
                        stalledStatus,
                        stalledLoading,
                        stops: window.audioStops - stopsBefore,
                        suspends: window.audioSuspends - suspendsBefore,
                        resumes: window.audioResumes - resumesBefore,
                        recoveredStatus: document.querySelector('[role=status]').textContent,
                        stalled: window.timelineDebug.some(event => event.phase === 'audio-stalled'),
                      };
                    }"""
                )
                page.evaluate("""() => {
                  window.removeEventListener('timeupdate', window.suppressProgress, true);
                  delete document.querySelector('video').readyState;
                }""")
                page.evaluate(
                    """() => {
                      window.disposePlayer.pause();
                      window.disposePlayer.playClip({
                        cached: false,
                        duration: 3,
                        start: 500,
                        end: 503,
                        playback_url: '/timeline',
                        stream_transport: 'native',
                      }, 1);
                    }"""
                )
                page.wait_for_function(
                    """() => {
                      const actions = window.timelineActions;
                      const seek = actions.findLastIndex(item => item.action === 'seek' && item.position === 501);
                      return seek >= 0 && actions[seek + 1]?.action === 'resume';
                    }""",
                    timeout=15_000,
                )
                paused_seek_actions = page.evaluate("window.timelineActions.slice(-3)")
                page.wait_for_function(
                    """() => window.timelineDebug.some(e => e.phase === 'stream-header' && e.generation === 6)
                      && document.querySelector('video').currentTime > 0.2
                      && !document.querySelector('video').paused""",
                    timeout=5_000,
                )
                plain_resume = page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      const before = video.cameraPlayer.currentTime;
                      const mediaBefore = video.currentTime;
                      const src = video.src;
                      const actionCount = window.timelineActions.length;
                      video.cameraPlayer.querySelector('media-play-button').click();
                      const pausedPosition = video.cameraPlayer.currentTime;
                      await new Promise(resolve => setTimeout(resolve, 100));
                      video.cameraPlayer.querySelector('media-play-button').dispatchEvent(
                        new KeyboardEvent('keydown', {key: ' ', bubbles: true}));
                      await new Promise(resolve => setTimeout(resolve, 250));
                      return {before, mediaBefore, pausedPosition,
                        after: video.cameraPlayer.currentTime, mediaAfter: video.currentTime,
                        sameSource: src === video.src,
                        samePlayer: video.cameraPlayer === window.timelinePlayer,
                        sockets: window.timelineSockets.length,
                        actions: window.timelineActions.slice(actionCount)};
                    }"""
                )
                assert abs(plain_resume["pausedPosition"] - plain_resume["before"]) < 0.05, plain_resume
                assert plain_resume["mediaAfter"] > plain_resume["mediaBefore"], plain_resume
                assert abs((plain_resume["after"] - plain_resume["mediaAfter"]) - 1) < 0.05, plain_resume
                assert plain_resume["sameSource"] and plain_resume["samePlayer"], plain_resume
                assert plain_resume["sockets"] == 1, plain_resume
                assert plain_resume["actions"] == [{"action": "pause"}, {"action": "resume"}], plain_resume
                check_videojs_controls(page)
                stale_restart = page.evaluate(
                    """async () => {
                      const video = document.querySelector('video');
                      const videojs = video.cameraPlayer;
                      const originalDestroy = videojs.destroy.bind(videojs);
                      videojs.destroy = () => {
                        video.removeAttribute('src');
                        video.dispatchEvent(new Event('play'));
                        originalDestroy();
                      };
                      const before = window.finalSignCalls;
                      const audioStopsBefore = window.audioStops;
                      window.disposePlayer();
                      await new Promise(resolve => setTimeout(resolve, 100));
                      return {
                        unexpectedSignCalls: window.finalSignCalls - before,
                        audioStops: window.audioStops - audioStopsBefore,
                        socketClosed: window.timelineSockets.at(-1)?.readyState === 3,
                      };
                    }"""
                )
                page.screenshot(path=str(Path(temporary) / "native-player.png"))
                gestures = browser.new_page()
                gestures.goto(f"http://127.0.0.1:{server.server_port}/")
                hevc = b"hvc1.1.6.L30.90"
                gestures.route("**/unsupported?*", lambda route: route.fulfill(
                    body=browser_stream_header(0, 100) + HEADER.pack(BROWSER_STREAM_VIDEO_CODEC, 0, len(hevc)) + hevc,
                ))
                gesture_results = gestures.evaluate("""async () => {
                  const { attachCameraPlayer } = await import('/frontend/camera-player.js');
                  const video = document.querySelector('video');
                  const seen = [];
                  window.MediaSource.isTypeSupported = mime => { seen.push(mime); return false; };
                  const dispose = attachCameraPlayer(video, {
                    cached:false, start:100, end:103, duration:3, playback_url:'/unsupported',
                    stream_transport:'native',
                  }, async path => path, {autoplay:true});
                  const target = video.closest('.videojs-surface');
                  const wheel = deltaY => target.dispatchEvent(new WheelEvent('wheel', {
                    ctrlKey:true, deltaY, clientX:300, clientY:150, cancelable:true,
                  }));
                  const point = (type, id, x, pointerType = 'touch') => target.dispatchEvent(
                    new PointerEvent(type, {pointerId:id, pointerType, clientX:x,
                      clientY:150, button:0, bubbles:true}));
                  wheel(-150);
                  const zoomed = video.style.transform;
                  point('pointerdown', 1, 300, 'mouse');
                  point('pointermove', 1, 350, 'mouse');
                  point('pointerup', 1, 350, 'mouse');
                  const dragged = video.style.transform;
                  const clickAccepted = target.dispatchEvent(new MouseEvent('click', {cancelable:true}));
                  wheel(1000);
                  const reset = video.style.transform === '';
                  point('pointerdown', 2, 300);
                  point('pointerdown', 3, 400);
                  point('pointermove', 3, 460);
                  point('pointerup', 3, 460);
                  point('pointerup', 2, 300);
                  const pinched = video.style.transform.includes('scale(1.6)');
                  window.fixtureDispose = dispose;
                  window.fixtureMimes = seen;
                  return {zoomed:zoomed !== '', dragged:dragged !== zoomed, clickAccepted, reset, pinched};
                }""")
                assert gesture_results == {
                    "zoomed": True, "dragged": True, "clickAccepted": False, "reset": True, "pinched": True,
                }, gesture_results
                gestures.wait_for_function(
                    "() => document.querySelector('[role=status]').textContent.includes('cannot play this HEVC')",
                    timeout=5000,
                )
                assert gestures.evaluate("fixtureMimes") == ['video/mp4; codecs="hvc1.1.6.L30.90"']
                assert gestures.evaluate("""() => {
                  const video = document.querySelector('video');
                  fixtureDispose();
                  return video.style.transform === '';
                }""")
                if audio_codec == "pcm_s16le":
                    opus_stream = native_browser_stream(Path(temporary) / "opus-fixture.h264", "opus")
                    opus_page = browser.new_page()
                    opus_page.route("**/opus-stream?*", lambda route: route.fulfill(body=opus_stream))
                    opus_page.goto(f"http://127.0.0.1:{server.server_port}/")
                    opus_page.evaluate("""async () => {
                      const {attachCameraPlayer} = await import('/frontend/camera-player.js');
                      const original = AudioContext.prototype.createMediaElementSource;
                      AudioContext.prototype.createMediaElementSource = function(element) {
                        const node = original.call(this, element);
                        window.opusAnalyser = this.createAnalyser();
                        node.connect(window.opusAnalyser);
                        return node;
                      };
                      window.opusDispose = attachCameraPlayer(document.querySelector('video'), {
                        start:100, end:103, duration:3, playback_url:'/opus-stream',
                        stream_transport:'native', cached:false,
                      }, async path => path, {autoplay:true});
                    }""")
                    opus_page.wait_for_function("""() => {
                      if (!window.opusAnalyser || document.querySelector('video').currentTime < 0.1) return false;
                      const waveform = new Float32Array(window.opusAnalyser.fftSize);
                      window.opusAnalyser.getFloatTimeDomainData(waveform);
                      return waveform.some(value => Math.abs(value) > 0.001);
                    }""", timeout=10000)
                    opus_page.evaluate("window.opusDispose()")
                browser.close()
        finally:
            stall_resume.set()
            server.shutdown()
            server.server_close()
            thread.join()

    assert requests == [
        "/stream?position=100&transport=native",
        "/stream?position=200&transport=native",
        "/stallstream?position=300&transport=native",
    ]
    assert not errors
    assert report["videojs"] and report["controls"] >= 3
    assert report["samePlayer"] is True
    assert loading_seen is True
    assert switching_seen is True
    assert report["loading"] is False
    assert report["switching"] is False
    assert report["audioStarts"] == 2
    assert report["playingEvents"] == 2
    expected_samples = [0, 32124 / 32768, -32124 / 32768, 0] if audio_codec == "g711u" else [0, 0.25, -0.25, 0.5]
    assert report["firstAudioSamples"] == expected_samples
    expected_rate = 8000 if audio_codec == "g711u" else 16000
    assert report["audioSampleRates"] == [expected_rate, expected_rate]
    assert report["audioChannelCounts"] == [1, 1]
    assert report["videoFrameCallbacks"] >= 2
    assert report["time"] > 0.2
    assert not report["paused"]
    assert report["status"] == ""
    assert ended == {"status": "Finished", "hasSource": False}
    assert timeline["position"] > 460.1
    assert timeline["status"] != "Finished"
    assert timeline["hasSource"] is True
    assert timeline["progress"] is False
    assert timeline["socketCount"] == 1
    assert timeline["samePlayerAfterSeek"] is True
    seeks = [item for item in timeline["actions"] if item["action"] == "seek"]
    seek_ids = [item["seek_id"] for item in seeks]
    assert seek_ids == sorted(set(seek_ids))
    assert [{k: v for k, v in item.items() if k != "seek_id"} for item in seeks] == [
        {"action": "seek", "position": 502},
        {"action": "seek", "position": 500},
        {"action": "seek", "position": 500},
        {"action": "seek", "position": 502},
    ]
    assert paused_seek_actions[-2:] == [
        {"action": "seek", "position": 501, "seek_id": paused_seek_actions[-2]["seek_id"]},
        {"action": "resume"},
    ]
    assert paused_seek_actions[-2]["seek_id"] > seek_ids[-1]
    assert any(event["phase"] == "seek-requested" and event["position"] == 502 for event in timeline["debug"])
    assert any(event["phase"] == "segment-discarded" and event["position"] == 501 for event in timeline["debug"])
    assert any(event["phase"] == "stream-header" and event["generation"] == 2 and event["position"] == 502 for event in timeline["debug"])
    assert any(event["phase"] == "stream-header" and event["generation"] == 3 and event["position"] == 501 for event in timeline["debug"])
    assert any(event["phase"] == "segment-discarded" and event["generation"] == 4 and event["position"] == 500 for event in timeline["debug"])
    assert any(event["phase"] == "stream-header" and event["generation"] == 5 and event["position"] == 502 for event in timeline["debug"])
    assert post_seek_error == {"source": True, "paused": False, "status": "", "ignored": True}
    assert stalled_audio["stalledStatus"] == "Waiting for video"
    assert stalled_audio["stalledLoading"] is True
    assert stalled_audio["stops"] > 0
    assert stalled_audio["suspends"] == 1
    assert stalled_audio["resumes"] == 1
    assert stalled_audio["recoveredStatus"] == ""
    assert stalled_audio["stalled"] is True
    assert stale_restart["unexpectedSignCalls"] == 0, stale_restart
    assert stale_restart["audioStops"] > 0, stale_restart
    assert stale_restart["socketClosed"] is True, stale_restart
    print(json.dumps({
        "requests": requests, **report,
        "finiteStall": finite_stall,
        "listenerCleanup": listener_cleanup,
        "plainResume": plain_resume,
        "pausedSeekGeneration": 6,
    }, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--audio-codec", choices=("all", "pcm_s16le", "g711u"), default="all")
    parser.add_argument("--fullscreen-fallback", action="store_true")
    arguments = parser.parse_args()
    selected = arguments.audio_codec
    for codec in ("pcm_s16le", "g711u") if selected == "all" else (selected,):
        main(codec, arguments.fullscreen_fallback)
