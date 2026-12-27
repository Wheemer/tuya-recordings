const assetRevision = new URL(import.meta.url).pathname.match(/camera-player-([a-f0-9]+)\.js$/)?.[1];
const { createPlayerControls } = await import(assetRevision
  ? `./player-controls-${assetRevision}.js`
  : './player-controls.js?v=20261212-videojs');

export const CAMERA_PLAYER_BUILD = '20261212-videojs';

// Video.js owns presentation; camera seeks remain signed, serialized server requests.
export function attachCameraPlayer(video, initialClip, signPath, options = {}) {
  if (video.cameraPlayerCleanup) {
    video.cameraPlayerCleanup();
  }
  let offset = 0;
  let paused = false;
  let revision = 0;
  let disposed = false;
  let releasing = false;
  let streamStarting = false;
  let streamController = null;
  let timelineSocket = null;
  let timelineSeekTimer = null;
  let pendingTimelineSeek = null;
  let timelineSeekDeadline = null;
  let nextSeekId = 0;
  let activeSeekId = null;
  let recoveredSeekId = null;
  let streamObjectUrl = '';
  let audioContext = null;
  let audioGain = null;
  let audioNextTime = 0;
  let audioReady = null;
  let audioSampleRate = 8000;
  let audioChannels = 1;
  let audioTimestampScale = null;
  let audioTimestampScaleHint = null;
  let firstVideoTimestamp = null;
  let videoTimestampScaleHint = null;
  let cameraClockMappings = [];
  let aacElement = null;
  let aacObjectUrl = '';
  let aacNode = null;
  let firstAacTimestamp = null;
  let videoAudioStartTime = 0;
  const audioSources = new Set();
  let audioStalled = false;
  let activeSegmentGeneration = -1;
  let expectedTimelinePosition = null;
  let discardSegment = false;
  let waitingTimer = null;
  let lastPlaybackProgress = 0;
  let playingReportedRevision = -1;
  let progressReportedRevision = -1;
  let player = null;
  let clip = initialClip;
  // A config-entry reload does not replace already imported Python modules.
  // Only use the WebSocket player when the backend actually supplied its
  // timeline endpoint; an older in-memory backend still supplies clip URLs.
  const continuous = options.mode === 'timeline' && initialClip.playback_url.includes('/timeline/');
  const initialOffset = Math.max(0, Number(options.initialOffset) || 0);
  if (!clip.cached) {
    offset = initialOffset;
    paused = !options.autoplay;
  }
  const debug = (phase, detail = null) => options.debug?.({ phase, ...(detail || {}) });
  debug('initialize', {player_build: CAMERA_PLAYER_BUILD, cached: Boolean(clip.cached),
    readyState: video.readyState, hasSource: Boolean(video.getAttribute('src'))});
  let streamTransport = clip.cached ? 'file' : (clip.stream_transport || 'native');
  let isControlledStream = streamTransport === 'native' && !clip.cached;
  const selectClip = nextClip => {
    if (continuous && timelineSocket?.readyState === WebSocket.OPEN) offset += clip.start - nextClip.start;
    clip = nextClip;
    streamTransport = clip.cached ? 'file' : (clip.stream_transport || 'native');
    isControlledStream = streamTransport === 'native' && !clip.cached;
  };
  const active = () => Boolean(video.getAttribute('src') || video.srcObject);
  const messageFor = error => error?.message || String(error || 'unknown error');
  const toggleRemotePlayback = event => {
    if (disposed || !isControlledStream) return true;
    event?.preventDefault?.();
    event?.stopPropagation?.();
    paused || !active() ? resume(!continuous && offset >= clip.duration ? 0 : offset) : pause();
    return false;
  };
  const status = video.parentElement.querySelector('[role="status"]');
  const setLoading = loading => {
    player?.classList.toggle('videojs-loading', Boolean(loading));
  };
  const position = () => {
    const time = Number(video.currentTime) || 0;
    if (continuous) {
      const anchor = cameraClockMappings.findLast(item => item.mediaTime <= time);
      return offset + (anchor ? anchor.cameraTime + time - anchor.mediaTime : time);
    }
    return Math.min(clip.duration, offset + time);
  };
  const clearScheduledAudio = () => {
    for (const source of audioSources) {
      try { source.stop(); } catch (_error) {}
    }
    audioSources.clear();
    audioNextTime = 0;
    firstVideoTimestamp = null;
    videoAudioStartTime = 0;
    audioTimestampScale = null;
  };
  const clearAac = () => {
    if (aacElement) {
      aacElement.pause();
      aacElement.removeAttribute('src');
      aacElement.load();
      aacElement = null;
    }
    aacNode?.disconnect();
    aacNode = null;
    if (aacObjectUrl) URL.revokeObjectURL(aacObjectUrl);
    aacObjectUrl = '';
    firstAacTimestamp = null;
  };
  const syncAac = () => {
    if (!aacElement || firstAacTimestamp === null || firstVideoTimestamp === null) return;
    const scale = audioTimestampScaleHint;
    if (!scale) return;
    const wanted = video.currentTime + firstVideoTimestamp / (videoTimestampScaleHint || scale) - firstAacTimestamp / scale;
    if (streamStarting || video.paused || video.readyState < 3 || wanted < 0 || audioStalled) {
      aacElement.pause();
      return;
    }
    if (aacElement.readyState < 1) return;
    if (Math.abs(aacElement.currentTime - wanted) > 0.15) aacElement.currentTime = wanted;
    aacElement.playbackRate = video.playbackRate;
    if (aacElement.paused) aacElement.play().catch(error => {
      debug('aac-play-error', { message: messageFor(error) });
      status.textContent = 'Audio playback failed: ' + messageFor(error);
    });
  };
  const clearTimelineSeekDeadline = () => {
    if (timelineSeekDeadline !== null) clearTimeout(timelineSeekDeadline);
    timelineSeekDeadline = null;
  };
  const release = () => {
    releasing = true;
    cameraClockMappings = [];
    setLoading(false);
    if (waitingTimer !== null) clearTimeout(waitingTimer);
    waitingTimer = null;
    streamController?.abort();
    streamController = null;
    if (timelineSeekTimer !== null) clearTimeout(timelineSeekTimer);
    timelineSeekTimer = null;
    pendingTimelineSeek = null;
    activeSeekId = null;
    clearTimelineSeekDeadline();
    if (timelineSocket) {
      timelineSocket.close();
      timelineSocket = null;
    }
    clearScheduledAudio();
    clearAac();
    audioContext?.close().catch(() => {});
    audioContext = null;
    audioGain = null;
    audioReady = null;
    audioStalled = false;
    audioSampleRate = 8000;
    audioChannels = 1;
    audioTimestampScaleHint = null;
    videoTimestampScaleHint = null;
    audioTimestampScale = null;
    firstVideoTimestamp = null;
    videoAudioStartTime = 0;
    const hadSource = Boolean(video.getAttribute('src') || video.srcObject);
    video.removeAttribute('src');
    if (video.srcObject) video.srcObject = null;
    video.pause();
    if (hadSource) video.load();
    if (streamObjectUrl) URL.revokeObjectURL(streamObjectUrl);
    streamObjectUrl = '';
    releasing = false;
  };
  const expectTimelineSeek = wanted => {
    activeSeekId = ++nextSeekId;
    expectedTimelinePosition = wanted;
    streamStarting = true;
    clearTimelineSeekDeadline();
    // Leave room for stop, catalog refresh, native start, and first video.
    timelineSeekDeadline = setTimeout(() => {
      if (disposed) return;
      paused = true;
      revision++;
      release();
      streamStarting = false;
      video.parentElement.classList.remove('camera-player--switching');
      status.textContent = 'Camera did not resume playback. Try seeking again.';
      debug('seek-timeout', { position: wanted });
    }, 75000);
  };
  const queueTimelineSeek = wanted => {
    // Scrubbing can generate a large burst of positions. The camera only
    // needs the final one, so collapse them before they leave the browser.
    pendingTimelineSeek = wanted;
    if (timelineSeekTimer !== null) return;
    timelineSeekTimer = setTimeout(() => {
      timelineSeekTimer = null;
      const position = pendingTimelineSeek;
      pendingTimelineSeek = null;
      if (disposed || paused || !Number.isFinite(position)) return;
      if (timelineSocket?.readyState !== WebSocket.OPEN) return;
      debug('seek-requested', { position });
      timelineSocket.send(JSON.stringify({ action: 'seek', position, seek_id: activeSeekId }));
    }, 60);
  };
  const pause = () => {
    if (disposed || releasing || !active()) return;
    if (continuous && paused) return;
    paused = true;
    if (continuous && isControlledStream && timelineSocket?.readyState === WebSocket.OPEN) {
      // Retain both the reader revision and its media-time origin. Only a
      // replacement stream owns a new revision and a rebased offset.
      timelineSocket.send(JSON.stringify({ action: 'pause' }));
      video.pause();
      audioContext?.suspend().catch(() => {});
      status.textContent = 'Paused';
      return;
    }
    offset = position();
    revision++;
    release();
    status.textContent = 'Paused';
  };
  const finishPlayback = () => {
    if (disposed || releasing || paused) return;
    offset = clip.duration;
    paused = true;
    revision++;
    release();
    status.textContent = 'Finished';
    debug('finished');
  };
  const resume = async (time, preferredTransport = null, forceTimelineSeek = false) => {
    if (disposed) return;
    if (continuous && isControlledStream && timelineSocket?.readyState === WebSocket.OPEN) {
      const wanted = clip.start + Math.max(0, Math.floor(time));
      video.parentElement.classList.add('camera-player--switching');
      status.textContent = paused ? 'Resuming camera stream' : 'Seeking camera recording';
      setLoading(true);
      aacElement?.pause();
      if (paused) {
        // A timeline card selection may choose a different recording while
        // the camera session is paused. Seek first, then resume, so the
        // camera never emits old-position frames into the fresh UI state.
        if (forceTimelineSeek) {
          if (timelineSeekTimer !== null) clearTimeout(timelineSeekTimer);
          timelineSeekTimer = null;
          pendingTimelineSeek = null;
          expectTimelineSeek(wanted);
          debug('seek-requested', { position: wanted });
          timelineSocket.send(JSON.stringify({ action: 'seek', position: wanted, seek_id: activeSeekId }));
        }
        paused = false;
        audioContext?.resume().catch(() => {});
        timelineSocket.send(JSON.stringify({ action: 'resume' }));
        video.play().catch(() => {});
      } else {
        expectTimelineSeek(wanted);
        // Keep the media element playing while its hidden buffer is replaced.
        // Pausing here makes a successful timeline seek stop at its new point.
        queueTimelineSeek(wanted);
      }
      return;
    }
    const request = ++revision;
    release();
    // A direct clip opens a distinct HTTP stream, so its protocol generation
    // restarts at zero. Timeline seeks stay within one WebSocket and retain
    // their generation for stale-frame rejection.
    activeSegmentGeneration = -1;
    expectedTimelinePosition = null;
    discardSegment = false;
    video.parentElement.classList.add('camera-player--switching');
    streamStarting = true;
    if (isControlledStream) prepareAudio();
    offset = continuous
      ? Math.max(0, Math.floor(time))
      : Math.max(0, Math.min(clip.duration - 1, Math.floor(time)));
    paused = false;
    status.textContent = 'Connecting to camera...';
    setLoading(true);
    try {
      debug('sign-start', { offset });
      const separator = clip.playback_url.includes('?') ? '&' : '?';
      const transport = preferredTransport || (isControlledStream ? streamTransport : '');
      const url = await signPath(`${clip.playback_url}${separator}position=${clip.start + offset}${transport ? `&transport=${transport}` : ''}`);
      debug('signed', { offset });
      if (disposed || request !== revision) return;
      if (isControlledStream) {
        if (continuous) await startTimelineStream(url, request);
        else await startNativeStream(url, request);
      } else {
        video.src = url;
        video.load();
        await video.play();
      }
    } catch (error) {
      if (disposed || request !== revision) return;
      streamStarting = false;
      paused = true;
      release();
      status.textContent = error?.name === 'NotAllowedError' ? 'Tap play to start' : `Playback unavailable: ${messageFor(error)}`;
      debug('error', { name: error?.name || 'Error', message: messageFor(error) });
    }
  };
  const startTimelineStream = async (signedUrl, request) => {
    // Timeline playback has no fetch() controller of its own. Give the
    // WebSocket path the same lifecycle controller as direct clip playback so
    // MediaSource setup and disposal share one valid cancellation signal.
    const controller = new AbortController();
    streamController = controller;
    const socketUrl = new URL(signedUrl, window.location.href);
    socketUrl.protocol = socketUrl.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(socketUrl);
    socket.binaryType = 'arraybuffer';
    timelineSocket = socket;
    let bodySettled = false;
    const body = new ReadableStream({
      start(controller) {
        const fail = error => {
          if (bodySettled) return;
          bodySettled = true;
          controller.error(error);
          if (socket.readyState < WebSocket.CLOSING) socket.close();
        };
        const close = () => {
          if (bodySettled) return;
          bodySettled = true;
          controller.close();
        };
        socket.addEventListener('message', event => {
          if (bodySettled) return;
          if (typeof event.data === 'string') {
            try {
              const message = JSON.parse(event.data);
              if (message.type === 'seeking' || message.type === 'seek-recovered') {
                if (message.type === 'seeking' && message.seek_id != null && message.seek_id === recoveredSeekId) return;
                const position = Number(message.position);
                if (expectedTimelinePosition !== null && Number.isFinite(position) && (message.seek_id == null
                  ? position === expectedTimelinePosition : message.seek_id === activeSeekId)) {
                  expectedTimelinePosition = position;
                  if (message.type === 'seek-recovered') {
                    recoveredSeekId = activeSeekId;
                    status.textContent = 'No recording at that time. Resuming previous recording.';
                  }
                  options.onSeekResolved?.(position);
                  debug(message.type === 'seek-recovered' ? 'seek-recovered' : 'seek-accepted', { position });
                }
                return;
              }
              if (message.type === 'command-rejected') {
                if (message.action === 'seek' && message.seek_id !== activeSeekId) return;
                if (message.action === 'seek' && message.seek_id === activeSeekId) {
                  expectedTimelinePosition = null;
                  activeSeekId = null;
                  clearTimelineSeekDeadline();
                  streamStarting = false;
                  setLoading(false);
                  video.parentElement.classList.remove('camera-player--switching');
                  if (!paused) aacElement?.play().catch(() => {});
                  const resumedAt = clip.start + position();
                  options.onSeekResolved?.(resumedAt);
                  options.onPosition?.(resumedAt);
                }
                status.textContent = message.message || 'Camera command was not accepted';
                return;
              }
              if (message.type === 'error') fail(new Error(message.message || 'Timeline playback failed'));
            } catch (error) {
              fail(error);
            }
            return;
          }
          try {
            if (event.data.byteLength > 8 * 1024 * 1024 || controller.desiredSize < event.data.byteLength) {
              fail(new Error('Playback receiver exceeded its media buffer limit'));
              return;
            }
            controller.enqueue(new Uint8Array(event.data));
          } catch (error) {
            fail(error);
          }
        });
        socket.addEventListener('close', close);
        socket.addEventListener('error', () => fail(new Error('Timeline connection failed')));
      },
      cancel() {
        bodySettled = true;
        if (socket.readyState < WebSocket.CLOSING) socket.close();
      },
    }, { highWaterMark: 8 * 1024 * 1024, size: chunk => chunk.byteLength });
    // Register the media listener before awaiting `open`. The server may send
    // its stream header immediately after the upgrade completes; attaching
    // afterward can lose those first bytes and leave the player connecting
    // forever with an otherwise healthy camera session.
    await openWebSocket(socket, controller.signal);
    if (disposed || request !== revision) {
      await body.cancel();
      return;
    }
    await consumeNativeStream(new Response(body, { status: 200 }), request);
  };
  const startNativeStream = async (url, request) => {
    const controller = new AbortController();
    streamController = controller;
    const response = await fetch(url, {
      credentials: 'same-origin',
      signal: controller.signal,
    });
    debug('response', { status: response.status, ok: response.ok });
    if (!response.ok || !response.body) {
      throw new Error(response.statusText || `HTTP ${response.status}`);
    }
    await consumeNativeStream(response, request);
  };
  const consumeNativeStream = async (response, request) => {
    const signal = streamController?.signal;
    if (!signal) throw new Error('Camera stream was not initialized');
    const MediaSourceType = window.MediaSource || window.ManagedMediaSource;
    const avcMime = () => [
      'video/mp4; codecs="avc1.64001f"',
      'video/mp4; codecs="avc1.4d401f"',
      'video/mp4; codecs="avc1.42e01e"',
    ].find(candidate => MediaSourceType.isTypeSupported(candidate));
    if (!MediaSourceType) throw new Error('Media Source playback is unavailable');
    await audioReady;

    let mediaSource = null;
    let sourceBuffer = null;
    let aacSourceBuffer = null;
    let aacMediaSource = null;
    let mediaEpoch = 0;
    let frameConfirmationEpoch = -1;
    let frameConfirmationTimer = null;
    let frameConfirmationCallback = null;
    const cancelFrameConfirmation = () => {
      if (frameConfirmationCallback !== null) video.cancelVideoFrameCallback?.(frameConfirmationCallback);
      frameConfirmationCallback = null;
    };
    let frameConfirmationTimerEpoch = -1;
    signal.addEventListener('abort', () => {
      cancelFrameConfirmation();
      if (frameConfirmationTimer !== null) {
        clearTimeout(frameConfirmationTimer);
        frameConfirmationTimer = null;
      }
      frameConfirmationTimerEpoch = -1;
      frameConfirmationEpoch = -1;
    }, { once: true });
    const resetAudioTimeline = () => {
      clearScheduledAudio();
    };
    const createMediaPipeline = async (mime) => {
      cancelFrameConfirmation();
      if (frameConfirmationTimer !== null) clearTimeout(frameConfirmationTimer);
      frameConfirmationTimer = null;
      frameConfirmationTimerEpoch = -1;
      const epoch = ++mediaEpoch;
      const nextMediaSource = new MediaSourceType();
      const nextUrl = URL.createObjectURL(nextMediaSource);
      const previousUrl = streamObjectUrl;
      // A SourceBuffer reset leaves Chromium's decode clock alive. Replacing
      // the MediaSource gives a timeline seek a clean video epoch while the
      // camera WebSocket remains the one active transport.
      streamObjectUrl = nextUrl;
      try {
        video.src = nextUrl;
        video.load();
        await once(nextMediaSource, 'sourceopen', signal);
        if (disposed || request !== revision) {
          URL.revokeObjectURL(nextUrl);
          if (streamObjectUrl === nextUrl) streamObjectUrl = '';
          return false;
        }
        const nextSourceBuffer = nextMediaSource.addSourceBuffer(mime);
        nextSourceBuffer.mode = 'sequence';
        mediaSource = nextMediaSource;
        sourceBuffer = nextSourceBuffer;
        return epoch;
      } catch (error) {
        if (streamObjectUrl === nextUrl) {
          streamObjectUrl = '';
          URL.revokeObjectURL(nextUrl);
        }
        throw error;
      } finally {
        if (previousUrl) URL.revokeObjectURL(previousUrl);
      }
    };
    const reader = response.body.getReader();
    let bytes = new Uint8Array();
    let magicRead = false;
    let videoStarted = false;
    let videoPlaybackConfirmed = false;
    let videoRecords = 0;
    let videoPresentationOffset = 0;
    let streamComplete = false;
    let segmentPosition = 0;
    let playbackError = null;
    let playbackPromise = null;
    let activeMediaEpoch = 0;
    const queuedAudio = [];
    const confirmVideoPlayback = (epoch = activeMediaEpoch) => {
      if (
        epoch !== mediaEpoch
        || !videoStarted
        || videoPlaybackConfirmed
        || video.paused
      ) return;
      videoPlaybackConfirmed = true;
      videoAudioStartTime = audioContext.currentTime + 0.08;
      audioTimestampScale = audioTimestampScaleHint || inferTimestampScale(queuedAudio, audioSampleRate, audioChannels);
      for (const item of queuedAudio.splice(0)) {
        if (!firstVideoTimestamp || !item.timestamp || item.timestamp / audioTimestampScale >= firstVideoTimestamp / (videoTimestampScaleHint || audioTimestampScale)) {
          scheduleAudio(item.kind, item.payload, item.timestamp);
        }
      }
      debug('video-confirmed', { position: Math.round(video.currentTime * 100) / 100 });
    };
    const requestVideoConfirmation = () => {
      const epoch = activeMediaEpoch;
      if (
        epoch !== mediaEpoch
        || videoPlaybackConfirmed
        || frameConfirmationEpoch === epoch
      ) return;
      frameConfirmationEpoch = epoch;
      const finish = () => {
        cancelFrameConfirmation();
        if (frameConfirmationEpoch === epoch) frameConfirmationEpoch = -1;
        if (frameConfirmationTimer !== null && frameConfirmationTimerEpoch === epoch) {
          clearTimeout(frameConfirmationTimer);
          frameConfirmationTimer = null;
          frameConfirmationTimerEpoch = -1;
        }
        confirmVideoPlayback(epoch);
      };
      if (typeof video.requestVideoFrameCallback === 'function') {
        frameConfirmationCallback = video.requestVideoFrameCallback(finish);
        // Keep older Chromium/WebView builds from withholding audio forever
        // if they expose the API but never invoke its callback for MSE.
        frameConfirmationTimer = setTimeout(finish, 750);
        frameConfirmationTimerEpoch = epoch;
      } else {
        finish();
      }
    };
    // The browser can resolve video.play() before it has rendered a frame
    // after replacing a MediaSource. Audio must wait for a real frame/time
    // update instead of treating that promise as playback confirmation.
    video.addEventListener('playing', requestVideoConfirmation, { signal });
    video.addEventListener('timeupdate', requestVideoConfirmation, { signal });
    const startVideoPlayback = () => {
      if (videoStarted) return;
      videoStarted = true;
      debug('first-video');
      playbackPromise = video.play()
        .then(() => {
          debug('play-request-accepted');
          requestVideoConfirmation();
        })
        .catch(error => {
          debug('play-failed', { name: error?.name || 'Error', message: messageFor(error) });
          playbackError = error;
        });
    };
    while (true) {
      while ((audioContext && audioNextTime - audioContext.currentTime > 5)
        || (sourceBuffer?.buffered.length && sourceBuffer.buffered.end(sourceBuffer.buffered.length - 1) - video.currentTime > 30)) {
        if (signal.aborted) throw new DOMException('Playback cancelled', 'AbortError');
        await new Promise(resolve => setTimeout(resolve, 25));
      }
      const { value, done } = await reader.read();
      if (playbackError) throw playbackError;
      if (done) break;
      bytes = concatBytes(bytes, value);
      parseRecords: while (true) {
      if (bytes.length >= 4 && String.fromCharCode(...bytes.subarray(0, 4)) === 'TRS3' && bytes.length < 16) break;
      while (bytes.length >= 4 && String.fromCharCode(...bytes.subarray(0, 4)) === 'TRS3') {
        if (bytes.length < 16) break;
        const segmentView = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const generation = segmentView.getUint32(4);
        const position = Number(segmentView.getBigUint64(8));
        bytes = bytes.subarray(16);
        const staleGeneration = generation <= activeSegmentGeneration;
        const wrongPosition = continuous
          && expectedTimelinePosition !== null
          && position !== expectedTimelinePosition;
        discardSegment = staleGeneration || wrongPosition;
        if (discardSegment) {
          debug('segment-discarded', {
            generation,
            position,
            activeGeneration: activeSegmentGeneration,
            expectedPosition: expectedTimelinePosition,
          });
          continue;
        }
        activeSegmentGeneration = generation;
        cameraClockMappings = [];
        segmentPosition = position;
        expectedTimelinePosition = null;
        if (magicRead) {
          video.parentElement.classList.add('camera-player--switching');
          videoStarted = false;
          videoPlaybackConfirmed = false;
          videoRecords = 0;
          queuedAudio.splice(0);
          audioTimestampScaleHint = null;
          videoTimestampScaleHint = null;
          videoPresentationOffset = 0;
          resetAudioTimeline();
          activeMediaEpoch = 0;
          sourceBuffer = null;
          mediaSource = null;
          clearAac();
          aacSourceBuffer = null;
          aacMediaSource = null;
          debug('stream-reset');
        }
        if (continuous) offset = segmentPosition - clip.start;
        magicRead = true;
        debug('stream-header', { generation, position: segmentPosition });
      }
      if (!magicRead) {
        if (bytes.length < 4) break;
        if (String.fromCharCode(...bytes.subarray(0, 4)) !== 'TRS3') {
          throw new Error('Camera stream header is invalid');
        }
        break;
      }
      while (bytes.length >= 13) {
        if (String.fromCharCode(...bytes.subarray(0, 4)) === 'TRS3') continue parseRecords;
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const kind = view.getUint8(0);
        const timestamp = Number(view.getBigUint64(1));
        const size = view.getUint32(9);
        if (size > 16 * 1024 * 1024) throw new Error('Camera stream record is too large');
        if (bytes.length < 13 + size) break;
        const payload = bytes.slice(13, 13 + size);
        bytes = bytes.subarray(13 + size);
        if (discardSegment) continue;
        if (kind === 1) {
          if (!sourceBuffer) {
            const mime = avcMime();
            if (!mime) throw new Error('H.264 Media Source playback is unavailable');
            activeMediaEpoch = await createMediaPipeline(mime);
            if (!activeMediaEpoch) return;
          }
          if (firstVideoTimestamp === null) firstVideoTimestamp = timestamp;
          if (!videoRecords && videoPresentationOffset) {
            sourceBuffer.mode = 'segments';
            sourceBuffer.timestampOffset = -videoPresentationOffset;
          }
          if (video.currentTime > 60 && sourceBuffer.buffered.length && sourceBuffer.buffered.start(0) < video.currentTime - 60) {
            const removed = once(sourceBuffer, 'updateend', signal);
            sourceBuffer.remove(0, video.currentTime - 60);
            await removed;
          }
          await appendBuffer(sourceBuffer, payload, signal);
          videoRecords += 1;
          const bufferedSeconds = sourceBuffer.buffered.length
            ? sourceBuffer.buffered.end(sourceBuffer.buffered.length - 1) - sourceBuffer.buffered.start(0)
            : 0;
          if (!videoStarted && (bufferedSeconds >= 2 || videoRecords >= 12)) {
            startVideoPlayback();
          }
        } else if (kind === 2 || kind === 4 || kind === 6) {
          if (!queuedAudio.length && !audioNextTime) debug('first-audio', { kind });
          if (videoPlaybackConfirmed && !playbackError && !video.paused) scheduleAudio(kind, payload, timestamp);
          else {
            if (queuedAudio.length >= 256) throw new Error('Camera audio arrived without playable video');
            queuedAudio.push({ kind, payload, timestamp });
          }
        } else if (kind === 5) {
          if (payload.length !== 5 && payload.length !== 9) throw new Error('Camera audio format is invalid');
          const format = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
          audioSampleRate = format.getUint32(0);
          audioChannels = format.getUint8(4);
          audioTimestampScaleHint = payload.length === 9 ? format.getUint32(5) : null;
          if (audioTimestampScaleHint) audioTimestampScale = audioTimestampScaleHint;
          if (!audioSampleRate || !audioChannels) throw new Error('Camera audio format is invalid');
          debug('audio-format', { sampleRate: audioSampleRate, channels: audioChannels });
        } else if (kind === 7 || kind === 11) {
          const format = kind === 11 ? 'Opus' : 'AAC';
          if (!audioTimestampScaleHint) throw new Error(format + ' camera clock is unavailable');
          if (!aacSourceBuffer) {
            const audioMime = kind === 11 ? 'audio/mp4; codecs="opus"' : 'audio/mp4; codecs="mp4a.40.2"';
            if (!MediaSourceType.isTypeSupported(audioMime)) throw new Error(format + ' Media Source playback is unavailable');
            firstAacTimestamp = timestamp;
            aacMediaSource = new MediaSourceType();
            aacObjectUrl = URL.createObjectURL(aacMediaSource);
            aacElement = new Audio();
            aacElement.disableRemotePlayback = true;
            aacElement.preload = 'auto';
            aacElement.src = aacObjectUrl;
            aacNode = audioContext.createMediaElementSource(aacElement);
            aacNode.connect(audioGain);
            const audioElement = aacElement;
            aacElement.addEventListener('canplay', () => {
              if (aacElement === audioElement && !disposed) syncAac();
            });
            aacElement.addEventListener('error', () => {
              if (aacElement !== audioElement || disposed) return;
              status.textContent = 'Audio playback failed';
              debug('aac-media-error', { code: aacElement?.error?.code });
            });
            aacElement.load();
            await once(aacMediaSource, 'sourceopen', signal);
            aacSourceBuffer = aacMediaSource.addSourceBuffer(audioMime);
            aacSourceBuffer.mode = 'segments';
          }
          if (aacElement.currentTime > 60 && aacSourceBuffer.buffered.length &&
              aacSourceBuffer.buffered.start(0) < aacElement.currentTime - 60) {
            const removed = once(aacSourceBuffer, 'updateend', signal);
            aacSourceBuffer.remove(0, aacElement.currentTime - 60);
            await removed;
          }
          try {
            await appendBuffer(aacSourceBuffer, payload, signal);
          } catch (error) {
            throw new Error('Browser rejected the ' + format + ' stream', { cause: error });
          }
          if (aacSourceBuffer.buffered.length &&
              aacSourceBuffer.buffered.end(aacSourceBuffer.buffered.length - 1) - aacElement.currentTime > 15) {
            throw new Error('Camera ' + format + ' exceeded its buffered audio limit');
          }
          syncAac();
        } else if (kind === 12) {
          if (payload.length !== 8 || videoRecords) throw new Error('Camera video offset is invalid');
          videoPresentationOffset = new DataView(payload.buffer, payload.byteOffset, payload.byteLength).getFloat64(0);
          if (!Number.isFinite(videoPresentationOffset) || videoPresentationOffset < 0 || videoPresentationOffset > 60) {
            throw new Error('Camera video offset is invalid');
          }
        } else if (kind === 8) {
          if (payload.length !== 4) throw new Error('Camera video format is invalid');
          videoTimestampScaleHint = new DataView(payload.buffer, payload.byteOffset, payload.byteLength).getUint32(0);
          if (!videoTimestampScaleHint || videoTimestampScaleHint > 1000000) throw new Error('Camera video clock is invalid');
        } else if (kind === 9) {
          if (payload.length !== 16) throw new Error('Camera recording clock is invalid');
          const clock = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
          const mediaTime = clock.getFloat64(0), cameraTime = clock.getFloat64(8);
          const previous = cameraClockMappings.at(-1);
          if (!Number.isFinite(mediaTime) || !Number.isFinite(cameraTime) || mediaTime < 0
              || cameraTime < 0 || (previous && mediaTime <= previous.mediaTime)) {
            throw new Error('Camera recording clock is invalid');
          }
          cameraClockMappings.push({ mediaTime, cameraTime });
          // Retain the current anchor and bounded future fragment mappings.
          while (cameraClockMappings.length > 1 && cameraClockMappings[1].mediaTime <= video.currentTime) {
            cameraClockMappings.shift();
          }
          if (cameraClockMappings.length > 256) throw new Error('Camera recording clock exceeded its buffer limit');
        } else if (kind === 10) {
          const codec = new TextDecoder().decode(payload);
          if (sourceBuffer || !/^hvc1\.[ABC]?\d{1,2}\.[0-9A-F]{1,8}\.[LH]\d{1,3}(\.[0-9A-F]{2}){0,6}$/.test(codec)) {
            throw new Error('Camera video codec metadata is invalid');
          }
          const mime = `video/mp4; codecs="${codec}"`;
          if (!MediaSourceType.isTypeSupported(mime)) {
            throw new Error('This browser cannot play this HEVC (H.265) recording');
          }
          activeMediaEpoch = await createMediaPipeline(mime);
          if (!activeMediaEpoch) return;
        } else if (kind === 3) {
          streamComplete = true;
          debug('stream-complete', {
            videoStarted,
            videoConfirmed: videoPlaybackConfirmed,
            currentTime: Math.round(video.currentTime * 100) / 100,
            readyState: video.readyState,
          });
          if (mediaSource?.readyState === 'open' && !sourceBuffer.updating) {
            mediaSource.endOfStream();
          }
          if (aacMediaSource?.readyState === 'open' && !aacSourceBuffer.updating) {
            aacMediaSource.endOfStream();
          }
          if (!videoStarted && videoRecords > 0) startVideoPlayback();
          if (playbackPromise) await playbackPromise;
          if (playbackError) throw playbackError;
          return;
        } else {
          throw new Error(`Unknown camera stream record ${kind}`);
        }
      }
      break;
      }
    }
    if (!streamComplete) throw new Error('Camera stream ended before completion');
  };
  const prepareAudio = () => {
    if (audioContext && audioGain && audioReady) return audioReady;
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) throw new Error('Web Audio is unavailable');
    audioContext = new AudioContextClass();
    audioGain = audioContext.createGain();
    audioGain.connect(audioContext.destination);
    syncAudioVolume();
    audioReady = audioContext.resume();
    return audioReady;
  };
  const syncAudioVolume = () => {
    if (audioGain) audioGain.gain.value = video.muted ? 0 : video.volume;
  };
  const scheduleAudio = (kind, payload, timestamp) => {
    const sampleBytes = kind === 2 ? 2 : 1;
    if (payload.length > sampleBytes * audioChannels * audioSampleRate * 10) {
      throw new Error('Camera audio packet exceeds the scheduling limit');
    }
    if (kind === 2) schedulePcm16le(payload, timestamp);
    else scheduleCompanded(payload, timestamp, kind === 6 ? decodeAlaw : decodeMulaw);
  };
  const schedulePcm16le = (payload, timestamp) => {
    if (!audioContext || !audioGain || payload.length < 2) return;
    const samples = Math.floor(payload.length / (2 * audioChannels));
    if (!samples) return;
    const buffer = audioContext.createBuffer(audioChannels, samples, audioSampleRate);
    const view = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
    for (let channelIndex = 0; channelIndex < audioChannels; channelIndex++) {
      const channel = buffer.getChannelData(channelIndex);
      for (let index = 0; index < samples; index++) {
        channel[index] = view.getInt16((index * audioChannels + channelIndex) * 2, true) / 32768;
      }
    }
    scheduleAudioBuffer(buffer, timestamp);
  };
  const scheduleCompanded = (payload, timestamp, decode) => {
    if (!audioContext || !audioGain || !payload.length) return;
    const samples = Math.floor(payload.length / audioChannels);
    if (!samples) return;
    const buffer = audioContext.createBuffer(audioChannels, samples, audioSampleRate);
    for (let channelIndex = 0; channelIndex < audioChannels; channelIndex++) {
      const channel = buffer.getChannelData(channelIndex);
      for (let index = 0; index < samples; index++) {
        channel[index] = decode(payload[index * audioChannels + channelIndex]);
      }
    }
    scheduleAudioBuffer(buffer, timestamp);
  };
  const scheduleAudioBuffer = (buffer, timestamp) => {
    if (audioStalled) return;
    const contiguousTime = Math.max(audioNextTime, audioContext.currentTime + 0.02);
    const timestampTime = audioTimestampScale && firstVideoTimestamp !== null && timestamp
      ? videoAudioStartTime + timestamp / audioTimestampScale - firstVideoTimestamp / (videoTimestampScaleHint || audioTimestampScale)
      : contiguousTime;
    const startTime = Math.max(contiguousTime, timestampTime);
    if (audioSources.size >= 512 || startTime + buffer.duration - audioContext.currentTime > 15) {
      throw new Error('Camera audio exceeded its scheduled buffer limit');
    }
    const source = audioContext.createBufferSource();
    source.buffer = buffer;
    source.connect(audioGain);
    audioSources.add(source);
    source.addEventListener('ended', () => audioSources.delete(source), { once: true });
    source.start(startTime);
    audioNextTime = startTime + buffer.duration;
  };
  debug('controls-create');
  player = createPlayerControls(video, {
    continuous, cached: clip.cached, duration: clip.duration,
    toggle: toggleRemotePlayback, seek: time => resume(time),
  });
  debug('controls-ready', {enhanced: Boolean(player)});
  const controller = new AbortController();
  attachVideoZoom(video, controller.signal);
  const on = (target, event, callback, settings) =>
    target.addEventListener(event, callback, { ...settings, signal: controller.signal });
  on(video, 'loadedmetadata', () => debug('metadata', {
    transport: streamTransport, duration: Number.isFinite(video.duration) ? video.duration : null,
    width: video.videoWidth, height: video.videoHeight, readyState: video.readyState,
  }));
  on(video, 'timeupdate', syncAac);
  on(video, 'playing', syncAac);
  on(video, 'pause', syncAac);
  on(video, 'waiting', () => aacElement?.pause());
  if (isControlledStream) {
    Object.defineProperty(player, 'currentTime', { get: position, set: time => resume(time), configurable: true });
    on(video, 'pause', () => {
      if (!streamStarting) pause();
    });
    on(video, 'ended', () => {
      // video.load() during an in-place timeline seek can emit a late ended
      // event from the detached MediaSource. It must not pause the new stream.
      if (streamStarting || !video.ended) return;
      if (!continuous) offset = clip.duration;
      paused = true;
      release();
      status.textContent = continuous ? 'End of available recording' : 'Finished';
    });
    on(video, 'click', toggleRemotePlayback);
  }
  const clearWaitingStatus = () => {
    if (waitingTimer !== null) clearTimeout(waitingTimer);
    waitingTimer = null;
    if (status.textContent === 'Waiting for video') {
      setLoading(false);
      status.textContent = '';
    }
  };
  on(video, 'playing', () => {
    if (timelineSeekDeadline !== null && expectedTimelinePosition !== null) return;
    clearTimelineSeekDeadline();
    if (audioStalled) {
      audioStalled = false;
      audioContext?.resume().catch(() => {});
    }
    streamStarting = false;
    paused = false;
    lastPlaybackProgress = performance.now();
    clearWaitingStatus();
    setLoading(false);
    status.textContent = '';
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (!disposed) video.parentElement.classList.remove('camera-player--switching');
    }));
    if (playingReportedRevision !== revision) {
      playingReportedRevision = revision;
      debug('playing');
    }
  });
  on(video, 'timeupdate', () => {
    lastPlaybackProgress = performance.now();
    clearWaitingStatus();
    if (progressReportedRevision !== revision) {
      progressReportedRevision = revision;
      debug('progress', {
        position: Math.round(position() * 100) / 100,
        readyState: video.readyState,
        transport: streamTransport,
      });
    }
    // The old MediaSource can emit one last timeupdate after a timeline seek.
    // Do not let that stale position pull the ruler away from the user's drop.
    if (streamStarting || video.parentElement.classList.contains('camera-player--switching')) return;
    player.updatePosition(position());
    options.onPosition?.(clip.start + position());
    if (isControlledStream && !continuous && !paused && offset + (Number(video.currentTime) || 0) >= clip.duration) {
      finishPlayback();
    }
  });
  on(video, 'volumechange', syncAudioVolume);
  on(video, 'tuya-recordings-playblocked', () => { paused = true; status.textContent = 'Tap play to start'; });
  on(video, 'waiting', () => {
    // MediaSource emits brief waiting events at normal fragment boundaries.
    // Only surface a real stall: no video-time progress for 1.5 seconds.
    if (
      !video.getAttribute('src')
      || streamStarting
      || video.parentElement.classList.contains('camera-player--switching')
      || waitingTimer !== null
    ) return;
    const progressAtWait = lastPlaybackProgress || performance.now();
    waitingTimer = setTimeout(() => {
      waitingTimer = null;
      if (
        !disposed
        && !paused
        && !streamStarting
        && video.getAttribute('src')
        && video.readyState < HTMLMediaElement.HAVE_FUTURE_DATA
        && lastPlaybackProgress <= progressAtWait
      ) {
        // Audio is carried separately. Once video has genuinely stalled,
        // discard scheduled audio rather than letting sound run ahead of a
        // frozen frame.
        clearScheduledAudio();
        audioStalled = true;
        audioContext?.suspend().catch(() => {});
        debug('audio-stalled');
        setLoading(true);
        status.textContent = 'Waiting for video';
      }
    }, 1500);
  });
  on(video, 'error', () => {
    if (continuous && isControlledStream && !video.error) {
      // A detached MediaSource can still dispatch its terminal error through
      // the shared video element after a newer segment is playing. Native
      // transport and SourceBuffer errors reject at their origin above; this
      // anonymous event cannot safely identify the failed segment.
      debug('stale-media-error-ignored');
      return;
    }
    // Loading the fresh MediaSource during a timeline seek can emit a stale
    // error from the detached buffer. The current stream is still valid.
    if (!video.getAttribute('src') || (streamStarting && !video.error)) return;
    debug('media-error', {
      transport: streamTransport,
      code: video.error?.code || null,
      readyState: video.readyState,
      networkState: video.networkState,
    });
    paused = true;
    release();
    status.textContent = 'Playback unavailable: ' + (video.error?.message || 'video error');
  });
  if (clip.cached) {
    const startCached = () => {
      if (initialOffset) video.currentTime = Math.min(initialOffset, video.duration);
      if (!options.autoplay) {
        status.textContent = 'Paused';
        return;
      }
      debug('cached-play-request');
      video.play().catch(error => {
        if (disposed) return;
        const blocked = error?.name === 'NotAllowedError';
        debug(blocked ? 'play-blocked' : 'play-failed', {
          transport: 'file', name: error?.name || 'Error', code: video.error?.code || null,
        });
        status.textContent = blocked ? 'Tap play to start' : 'Playback unavailable: ' + messageFor(error);
      });
    };
    if (initialOffset && video.readyState < 1) on(video, 'loadedmetadata', startCached, { once: true });
    else startCached();
  } else if (options.autoplay) {
    resume(initialOffset);
  }
  const dispose = () => {
    disposed = true;
    revision++;
    controller.abort();
    release();
    if (video.cameraPlayer === player) {
      player.destroy();
    }
    if (video.cameraPlayerCleanup === dispose) delete video.cameraPlayerCleanup;
  };
  video.cameraPlayerCleanup = dispose;
  dispose.pause = pause;
  dispose.snapshot = () => ({
    time: clip.start + (clip.cached && video.readyState < 1 ? initialOffset : position()),
    playing: !video.ended && (isControlledStream ? !paused : !video.paused),
  });
  dispose.playClip = (nextClip, time = 0) => {
    if (disposed) return;
    selectClip(nextClip);
    // Keep the actual session state. A paused timeline selection needs its
    // own seek followed by resume; forcing paused false loses that seek.
    void resume(Math.max(0, Number(time) || 0), null, continuous);
  };
  return dispose;
}

function attachVideoZoom(video, signal) {
  const surface = video.closest('.videojs-surface');
  if (!surface) return;
  const pointers = new Map();
  let scale = 1;
  let x = 0;
  let y = 0;
  let moved = false;
  const oldTouchAction = surface.style.touchAction;
  surface.style.touchAction = 'none';
  const on = (type, handler, settings) => surface.addEventListener(type, handler, { ...settings, signal });
  const paint = () => {
    const bounds = surface.getBoundingClientRect();
    const clamp = (value, size) => Math.max(-size * (scale - 1) / 2, Math.min(size * (scale - 1) / 2, value));
    x = clamp(x, bounds.width);
    y = clamp(y, bounds.height);
    video.style.transform = scale === 1 ? '' : `translate(${x}px, ${y}px) scale(${scale})`;
    surface.style.cursor = scale === 1 ? '' : pointers.size ? 'grabbing' : 'grab';
  };
  const zoom = (next, clientX, clientY) => {
    const bounds = surface.getBoundingClientRect();
    const ratio = next / scale;
    const px = clientX - bounds.left - bounds.width / 2;
    const py = clientY - bounds.top - bounds.height / 2;
    x = px + (x - px) * ratio;
    y = py + (y - py) * ratio;
    scale = next;
    paint();
  };
  const limit = value => Math.min(4, Math.max(1, value));
  on('wheel', event => {
    if (!event.ctrlKey && !event.metaKey) return;
    event.preventDefault();
    zoom(limit(scale * Math.exp(-event.deltaY * 0.005)), event.clientX, event.clientY);
  }, { passive: false });
  on('pointerdown', event => {
    if (event.button !== 0) return;
    if (!pointers.size) moved = false;
    if (scale === 1 && event.pointerType === 'mouse') return;
    pointers.set(event.pointerId, [event.clientX, event.clientY]);
    if (scale > 1 || pointers.size > 1) {
      try { surface.setPointerCapture(event.pointerId); } catch (_error) {}
    }
    paint();
  });
  on('pointermove', event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) return;
    const point = [event.clientX, event.clientY];
    const other = [...pointers].find(([id]) => id !== event.pointerId)?.[1];
    if (other) {
      const before = Math.hypot(previous[0] - other[0], previous[1] - other[1]);
      const after = Math.hypot(point[0] - other[0], point[1] - other[1]);
      if (before > 0 && after > 0) zoom(limit(scale * after / before), (point[0] + other[0]) / 2, (point[1] + other[1]) / 2);
      moved = true;
    } else if (scale > 1) {
      x += point[0] - previous[0];
      y += point[1] - previous[1];
      moved = moved || point[0] !== previous[0] || point[1] !== previous[1];
    }
    pointers.set(event.pointerId, point);
    paint();
  });
  const end = event => {
    if (pointers.delete(event.pointerId)) paint();
  };
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) on(event, end);
  on('click', event => {
    if (!moved) return;
    moved = false;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, { capture: true });
  signal.addEventListener('abort', () => {
    surface.style.touchAction = oldTouchAction;
    surface.style.cursor = '';
    video.style.transform = '';
  }, { once: true });
}

function inferTimestampScale(items, sampleRate, channels) {
  const candidates = [1, 1000, 90000, 1000000];
  let best = null;
  for (let index = 1; index < items.length; index++) {
    const previous = items[index - 1];
    const current = items[index];
    const delta = current.timestamp - previous.timestamp;
    const bytesPerSample = previous.kind === 2 ? 2 : 1;
    const duration = previous.payload.length / (bytesPerSample * channels * sampleRate);
    if (delta <= 0 || duration <= 0) continue;
    for (const candidate of candidates) {
      const error = Math.abs(Math.log((delta / candidate) / duration));
      if (!best || error < best.error) best = { scale: candidate, error };
    }
  }
  return best && best.error < 1 ? best.scale : null;
}

function once(target, event, signal) {
  return waitForMediaEvent(target, event, signal);
}

function openWebSocket(socket, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => reject(new DOMException('Playback cancelled', 'AbortError'));
    const failed = () => reject(new Error('Timeline connection failed'));
    socket.addEventListener('open', resolve, { once: true, signal });
    socket.addEventListener('error', failed, { once: true, signal });
    socket.addEventListener('close', failed, { once: true, signal });
    signal.addEventListener('abort', abort, { once: true });
  });
}

function appendBuffer(sourceBuffer, payload, signal) {
  return waitForMediaEvent(sourceBuffer, 'updateend', signal, () => sourceBuffer.appendBuffer(payload));
}

function waitForMediaEvent(target, event, signal, start = null) {
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      target.removeEventListener(event, done);
      target.removeEventListener('error', failed);
      signal?.removeEventListener('abort', abort);
    };
    const done = value => { cleanup(); resolve(value); };
    const failed = () => { cleanup(); reject(new Error('Browser rejected the media stream')); };
    const abort = () => { cleanup(); reject(new DOMException('Playback cancelled', 'AbortError')); };
    if (signal?.aborted) { abort(); return; }
    target.addEventListener(event, done);
    target.addEventListener('error', failed);
    signal?.addEventListener('abort', abort);
    try { start?.(); } catch (error) { cleanup(); reject(error); }
  });
}

function concatBytes(left, right) {
  if (!left.length) return right.slice();
  const joined = new Uint8Array(left.length + right.length);
  joined.set(left);
  joined.set(right, left.length);
  return joined;
}

function decodeMulaw(value) {
  const sample = (~value) & 0xff;
  const sign = sample & 0x80;
  const exponent = (sample >> 4) & 0x07;
  const mantissa = sample & 0x0f;
  const magnitude = (((mantissa << 3) + 0x84) << exponent) - 0x84;
  return Math.max(-1, Math.min(1, (sign ? -magnitude : magnitude) / 32768));
}

function decodeAlaw(value) {
  const sample = value ^ 0x55;
  const exponent = (sample >> 4) & 7;
  let magnitude = ((sample & 15) << 4) + (exponent ? 0x108 : 8);
  if (exponent > 1) magnitude <<= exponent - 1;
  return (sample & 0x80 ? magnitude : -magnitude) / 32768;
}
