const PANEL_BUILD = "20261202-wide-timeline";
const ASSET_REVISION = new URL(import.meta.url).pathname.match(/\/panel-([a-f0-9]{16})\.js$/)?.[1];
const NAVIGATION_KEY = "tuya-recordings.navigation.v1";
const CLIPS_PER_PAGE = 100;

class TuyaRecordingsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.data = null;
    this.selectedCamera = "";
    this.selectedAccount = "";
    this.selectedDate = "";
    this.selectedClip = null;
    this.clipPages = new Map();
    this.loading = false;
    this.dataLoadRevision = 0;
    this.pendingDataLoad = false;
    this.error = "";
    this.signedPaths = new Map();
    this.pendingSigns = new Map();
    this.signWaiters = [];
    this.activeSigns = 0;
    this.connectionGeneration = 0;
    this.playbackRevision = 0;
    this.playbackOffset = 0;
    this.playbackPaused = false;
    this.autoplaySelectedClip = false;
    this.pauseToggling = false;
    this.pauseStateOverride = null;
    this.idleRefreshTimer = null;
    this.catalogRefreshTimer = null;
    this.calendarOpen = false;
    this.calendarMonth = "";
    this.cameraOrderDraft = null;
    this.cameraOrderSaving = false;
    this.cameraOrderError = "";
    this.timeline = null;
    this.pendingTimelineRender = false;
    this.timelineDays = new Map();
    this.dismissCalendarOnOutsideClick = (event) => {
      if (!this.calendarOpen) return;
      const path = event.composedPath();
      const boundary = path.indexOf(this.shadowRoot);
      if (boundary >= 0 && path.slice(0, boundary).some(node =>
        node instanceof Element && node.matches("#date, .calendar-popover"))) return;
      this.calendarOpen = false;
      this.render();
    };
    this.saveNavigation = () => {
      if (!this.data || !this.selectedCamera || !this.selectedDate) return;
      const time = this.timeline?.getTime?.();
      const clip = this.selectedClip;
      const state = clip?.dev_id === this.selectedCamera && clip.date === this.selectedDate
        ? this.disposePlayer?.snapshot?.() : null;
      try {
        sessionStorage.setItem(NAVIGATION_KEY, JSON.stringify({
          account: this.selectedAccount, camera: this.selectedCamera, date: this.selectedDate,
          time: Number.isFinite(time) ? Math.floor(time) : null,
          zoom: this.timelineZoom || 1,
          playback: state && { ...state, start: clip.start, end: clip.end },
        }));
      } catch {
        // Storage can be disabled without affecting playback.
      }
    };
    try {
      const saved = JSON.parse(sessionStorage.getItem(NAVIGATION_KEY) || "null");
      if (saved && typeof saved.camera === "string" && /^\d{4}-\d{2}-\d{2}$/.test(saved.date)) {
        this.selectedAccount = typeof saved.account === "string" ? saved.account : "";
        this.selectedCamera = saved.camera;
        this.selectedDate = saved.date;
        this.timelineZoom = [1, 2, 4, 8, 16, 32, 64].includes(saved.zoom) ? saved.zoom : 1;
        this.restoredNavigation = true;
        this.savedPlayback = saved.playback && { ...saved.playback, camera: saved.camera,
          date: saved.date, account: this.selectedAccount };
        if (Number.isFinite(saved.time)) {
          this.timelineAnchor = {camera: saved.camera, date: saved.date, time: saved.time};
        }
      }
    } catch {
      // A missing or unreadable session must not block the panel.
    }
    this.handleRouteChange = async () => {
      const routeRevision = this.routeRevision = (this.routeRevision || 0) + 1;
      const route = new URLSearchParams(window.location.hash.slice(1)).get('clip');
      const camera = route?.split(':')[0];
      const [, routeStart, routeEnd] = route?.split(':') || [];
      if (camera && this.data?.scoped && (camera !== this.selectedCamera
        || !this.findClip(camera, Number(routeStart), Number(routeEnd)))) {
        this.selectedCamera = camera;
        if (Number.isFinite(Number(routeStart))) this.selectedDate = this.dateAtEpoch(Number(routeStart));
        await this.loadData();
        if (routeRevision !== this.routeRevision || route !== new URLSearchParams(window.location.hash.slice(1)).get('clip')) return;
      }
      const previous = this.selectedClip;
      const previousPage = this.clipPage();
      const previousScope = this.clipPageKey();
      this.syncRouteFromHash();
      if (previous === this.selectedClip) {
        if (!this.timelineMode && (previousPage !== this.clipPage() || previousScope !== this.clipPageKey())) this.render();
        return;
      }
      if (this.selectedClip) return this.openClip(this.selectedClip, false);
      this.stopPlayback();
      this.autoplaySelectedClip = false;
      this.render();
    };
  }

  set hass(value) {
    const previousPauseState = this._hass?.states?.[this.pauseEntityId]?.state;
    this._hass = value;
    const nextPauseState = this._hass?.states?.[this.pauseEntityId]?.state;
    if (this.pauseStateOverride !== null && nextPauseState === this.pauseStateOverride) {
      this.pauseStateOverride = null;
    }
    if (!this.data && !this.loading) {
      this.loadData();
      return;
    }
    if (this.data && previousPauseState !== nextPauseState) {
      this.render();
    }
  }

  connectedCallback() {
    this.connectionGeneration += 1;
    window.addEventListener("hashchange", this.handleRouteChange);
    window.addEventListener("popstate", this.handleRouteChange);
    window.addEventListener("pagehide", this.saveNavigation);
    document.addEventListener("click", this.dismissCalendarOnOutsideClick);
    this.syncRouteFromHash();
    this.startIdleRefresh();
    this.render();
    queueMicrotask(() => {
      if (this.isConnected && this._hass && !this.data && !this.loading) void this.loadData();
    });
  }

  disconnectedCallback() {
    this.connectionGeneration += 1;
    this.dataLoadRevision += 1;
    this.pendingDataLoad = false;
    this.loading = false;
    this.thumbnailObserver?.disconnect();
    this.pendingSigns.clear();
    this.saveNavigation();
    window.removeEventListener("hashchange", this.handleRouteChange);
    window.removeEventListener("popstate", this.handleRouteChange);
    window.removeEventListener("pagehide", this.saveNavigation);
    document.removeEventListener("click", this.dismissCalendarOnOutsideClick);
    this.stopIdleRefresh();
    this.stopCatalogRefresh();
    this.stopPlayback();
  }

  startIdleRefresh() {
    this.stopIdleRefresh();
    this.idleRefreshTimer = window.setInterval(() => this.refreshIdleData(), 30_000);
  }

  stopIdleRefresh() {
    if (this.idleRefreshTimer !== null) {
      window.clearInterval(this.idleRefreshTimer);
      this.idleRefreshTimer = null;
    }
  }

  stopCatalogRefresh() {
    if (this.catalogRefreshTimer !== null) {
      window.clearTimeout(this.catalogRefreshTimer);
      this.catalogRefreshTimer = null;
    }
  }

  scheduleCatalogRefresh() {
    this.stopCatalogRefresh();
    if (!this.data?.catalog_refresh_pending || !this.isConnected) return;
    if (this.selectedClip && !this.data.notification_refresh_pending) return;
    this.catalogRefreshTimer = window.setTimeout(async () => {
      this.catalogRefreshTimer = null;
      if (this.selectedClip) await this.refreshActiveMarkers();
      else await this.loadData({ quiet: true });
    }, 1000);
  }

  async refreshActiveMarkers() {
    const account = this.selectedAccount, camera = this.selectedCamera, date = this.selectedDate;
    const revision = this.dataLoadRevision;
    const currentData = this.data;
    const params = new URLSearchParams({entry_id: account, camera, date});
    try {
      const data = await this.requestPanelData(params);
      if (!this.isConnected || !this.selectedClip || revision !== this.dataLoadRevision || currentData !== this.data
        || account !== this.selectedAccount || camera !== this.selectedCamera || date !== this.selectedDate) return;
      const updated = data.cameras?.find(item => item.dev_id === camera);
      const changed = Array.isArray(updated?.ai_detections) && this.camera
        && JSON.stringify(this.camera.ai_detections || []) !== JSON.stringify(updated.ai_detections);
      if (changed) {
        const previousLabels = new Set(), nextLabels = new Set();
        this.renderAIDetectionMarkers(this.camera.ai_detections || [], previousLabels);
        this.renderAIDetectionMarkers(updated.ai_detections, nextLabels);
        this.camera.ai_detections = updated.ai_detections;
        const saved = this.timelineDay(date);
        if (saved) saved.ai_detections = updated.ai_detections;
        for (const lane of this.shadowRoot.querySelectorAll('.detection-lane')) {
          const laneDate = lane.dataset.date || date;
          if (laneDate === date) lane.innerHTML = this.renderAIDetectionMarkers(updated.ai_detections, new Set(), this.timelineDayBounds(laneDate));
        }
        // Only a change in available navigation controls requires a rebuild.
        if (JSON.stringify([...previousLabels].sort()) !== JSON.stringify([...nextLabels].sort())) this.render();
      }
      this.data.notification_refresh_pending = data.notification_refresh_pending;
      this.data.catalog_refresh_pending = data.catalog_refresh_pending;
      const status = this.shadowRoot.querySelector('.status');
      if (status) status.textContent = this.statusText(this.camera, this.recordingRanges.length);
    } catch {
      this.debugPlayback("marker-refresh-error", this.selectedClip);
    } finally {
      if (this.isConnected && this.selectedClip && revision === this.dataLoadRevision && currentData === this.data
        && account === this.selectedAccount && camera === this.selectedCamera && date === this.selectedDate) {
        this.scheduleCatalogRefresh();
      }
    }
  }

  async refreshIdleData() {
    if (
      !this.isConnected ||
      document.visibilityState === "hidden" ||
      this.loading ||
      this.selectedClip ||
      this.timeline?.isDragging?.() ||
      !this.data ||
      this.data.catalog_refresh_pending
    ) return;
    await this.loadData({ quiet: true, cacheOnly: Boolean(this.data.on_demand) });
  }

  stopPlayback() {
    this.playbackRevision += 1;
    this.disposePlayer?.();
    this.disposePlayer = null;
    this.timeline?.destroy?.();
    this.timeline = null;
    for (const video of this.shadowRoot.querySelectorAll("video")) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
  }

  async requestPanelData(params) {
    if (!this.isConnected) throw new Error('Panel disconnected');
    let timer;
    try {
      return await Promise.race([
        this._hass.callApi("GET", `tuya_recordings/panel?${params}`),
        new Promise((_, reject) => {
          timer = window.setTimeout(() => reject(new Error("The recordings request timed out.")), 8000);
        }),
      ]);
    } finally {
      window.clearTimeout(timer);
    }
  }

  async loadData({ quiet = false, cacheOnly = false, preservePlayback = false } = {}) {
    if (!this._hass || !this.isConnected) return;
    const generation = this.connectionGeneration;
    const current = () => this.isConnected && generation === this.connectionGeneration;
    let unchanged = false;
    if (quiet && this.selectedClip) return;
    if (this.loading) {
      if (!quiet) {
        this.dataLoadRevision += 1;
        this.pendingDataLoad = true;
        this.pendingDataLoadOptions = {preservePlayback};
      }
      return;
    }
    const revision = ++this.dataLoadRevision;
    if (!quiet && !preservePlayback) {
      this.stopPlayback();
      this.selectedClip = null;
    }
    const playbackRevision = this.playbackRevision;
    this.loading = true;
    this.error = "";
    if (!quiet) this.render();
    try {
      const params = new URLSearchParams();
      const initialLoad = !this.data;
      if (initialLoad || cacheOnly) params.set("cache_only", "1");
      if (this.selectedAccount) params.set("entry_id", this.selectedAccount);
      if (this.selectedCamera) params.set("camera", this.selectedCamera);
      if (this.selectedDate) params.set("date", this.selectedDate);
      else if (initialLoad) params.set('date', this.localDateString(new Date()));
      if (this.calendarOpen && this.calendarMonth) params.set("month", this.calendarMonth);
      let response;
      try {
        response = await this.requestPanelData(params);
      } catch (error) {
        if (!current()) return;
        if (!this.restoredNavigation || (error?.status ?? error?.status_code) !== 404
          || revision !== this.dataLoadRevision) throw error;
        this.selectedAccount = this.selectedCamera = this.selectedDate = "";
        this.timelineAnchor = null;
        for (const key of ["entry_id", "camera", "date"]) params.delete(key);
        response = await this.requestPanelData(params);
      } finally {
        this.restoredNavigation = false;
      }
      if (!current() || revision !== this.dataLoadRevision) return;
      const fingerprint = this.panelFingerprint(response);
      const scope = JSON.stringify([this.selectedAccount, this.selectedCamera, this.selectedDate, this.calendarMonth]);
      if (quiet && scope === this.responseScope && fingerprint === this.responseFingerprint) {
        unchanged = true;
        return;
      }
      let data = this.preparePanelData(response);
      if (revision !== this.dataLoadRevision || playbackRevision !== this.playbackRevision) return;
      if (quiet && params.has("date") && params.get("date") !== this.selectedDate) return;
      this.rememberTimelineDay(data);
      this.data = data;
      this.selectedAccount = data.entry_id || this.selectedAccount;
      if (this.selectedAccount) params.set("entry_id", this.selectedAccount);
      const cameras = data.cameras || [];
      if (!this.selectedCamera || !cameras.some((camera) => camera.dev_id === this.selectedCamera)) {
        const available = cameras.filter((camera) => camera.online !== false);
        const initial = cameras.find(camera => camera.dev_id === data.camera_order?.[0]) || available.find((camera) =>
          camera.recording_ranges?.length || camera.clips?.length || camera.dates?.length
        ) || available[0] || cameras[0];
        this.selectedCamera = initial?.dev_id || "";
      }
      if (data.on_demand) this.selectedDate = data.selected_date;
      if (!this.selectedDate) this.selectedDate = this.camera?.dates?.[0] || data.selected_date || '';
      if (initialLoad) {
        const route = new URLSearchParams(window.location.hash.slice(1)).get('clip');
        const [camera, start] = route?.split(':') || [];
        if (camera && Number.isFinite(Number(start)) && cameras.some(item => item.dev_id === camera)) {
          this.selectedCamera = camera;
          this.selectedDate = this.dateAtEpoch(Number(start));
        }
      }
      if (initialLoad && this.selectedCamera && this.selectedDate
        && (data.on_demand || params.get('camera') !== this.selectedCamera || params.get('date') !== this.selectedDate)) {
        if (data.on_demand) params.delete("cache_only");
        params.set("camera", this.selectedCamera);
        params.set("date", this.selectedDate);
        this.render();
        data = this.preparePanelData(await this.requestPanelData(params));
        if (!current()) return;
        if (revision !== this.dataLoadRevision || playbackRevision !== this.playbackRevision) return;
        this.rememberTimelineDay(data);
        this.data = data;
      }
      const camera = this.camera;
      if (!this.selectedDate) {
        this.selectedDate = data.selected_date || camera?.dates?.[0] || "";
      }
      if (!preservePlayback) this.syncRouteFromHash();
      this.responseFingerprint = this.panelFingerprint(data);
      this.responseScope = JSON.stringify([this.selectedAccount, this.selectedCamera, this.selectedDate, this.calendarMonth]);
      await this.signVisibleClips();
      if (this.selectedClip && (!preservePlayback || !this.disposePlayer)) {
        await this.signClip(this.selectedClip);
      }
      if (!current()) return;
      if (initialLoad && revision === this.dataLoadRevision && playbackRevision === this.playbackRevision) {
        const saved = this.savedPlayback;
        this.savedPlayback = null;
        if (!this.selectedClip && saved && saved.camera === this.selectedCamera
          && saved.date === this.selectedDate && saved.account === this.selectedAccount
          && Number.isFinite(saved.time) && typeof saved.playing === "boolean") {
          const range = this.timelineMode
            ? this.recordingRanges.find(item => item.start <= saved.time && saved.time < item.end)
            : this.findClip(saved.camera, saved.start, saved.end);
          if (range?.playback_url && saved.time >= range.start && saved.time < range.end) {
            this.timelineAnchor = {camera: saved.camera, date: saved.date, time: saved.time};
            await this.openClip({ ...range, date: saved.date, play_time: saved.time }, saved.playing);
          }
        }
      }
    } catch (err) {
      if (revision === this.dataLoadRevision && playbackRevision === this.playbackRevision) {
        this.error = err?.message || String(err);
      }
    } finally {
      if (!current()) return;
      this.loading = false;
      if (this.pendingDataLoad) {
        this.pendingDataLoad = false;
        const options = this.pendingDataLoadOptions;
        this.pendingDataLoadOptions = null;
        void this.loadData(options);
        return;
      }
      if (!unchanged) this.render();
      this.scheduleCatalogRefresh();
    }
  }

  get camera() {
    return (this.data?.cameras || []).find((camera) => camera.dev_id === this.selectedCamera);
  }

  get clips() {
    const camera = this.camera;
    if (!camera) return [];
    return (camera.clips || []).filter((clip) => clip.date === this.selectedDate);
  }

  get recordingRanges() {
    const camera = this.camera;
    if (!camera) return [];
    const {start, end} = this.timelineDayBounds();
    const saved = this.timelineDay(this.selectedDate);
    const ranges = saved?.recording_ranges || camera.recording_ranges || [];
    return ranges.filter(item => item.start < end && item.end > start);
  }

  get timelineMode() {
    return this.camera?.playback_mode === "timeline";
  }

  render() {
    this.thumbnailObserver?.disconnect();
    // Rebuilding the shadow DOM during a held scrub destroys the active
    // window-level pointer listener. Defer that rebuild until mouse-up.
    if (this.timeline?.isDragging?.()) {
      this.pendingTimelineRender = true;
      return;
    }
    this.pendingTimelineRender = false;
    const retainedPlayer = this.selectedClip && this.playerRevision === this.playbackRevision
      ? this.shadowRoot.querySelector(".camera-player") : null;
    if (!retainedPlayer) {
      this.disposePlayer?.();
      this.disposePlayer = null;
    }
    const time = this.timeline?.getTime?.();
    if (Number.isFinite(time)) this.timelineAnchor = {camera: this.selectedCamera, date: this.selectedDate, time};
    this.timeline?.destroy?.();
    this.timeline = null;
    const cameras = this.data?.cameras || [];
    const camera = this.camera;
    const clips = this.clips;
    const clipCount = this.timelineMode ? this.recordingRanges.length : clips.length;
    const markup = `
      <style>
        .camera-player { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; overflow: hidden; background: #000; contain: layout paint; }
        .camera-player .videojs-player { position: absolute; inset: 0; width: 100%; height: 100%; min-width: 0; min-height: 0; }
        .camera-player--switching video { visibility: hidden; }
        .camera-player .player-status { position: absolute; z-index: 4; top: 10px; left: 50%; translate: -50% 0; max-width: calc(100% - 24px); border-radius: 4px; background: #101010d9; color: #eee; font-size: 12px; line-height: 1.25; text-align: center; pointer-events: none; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .camera-player .player-status:not(:empty) { padding: 6px 9px; }
        .clip[playing] .thumb:has(.camera-player) { aspect-ratio: 16 / 9; }
        .timeline-view { display: grid; grid-template-columns: minmax(0, 760px); justify-content: center; align-items: start; gap: 8px; padding-block: 4px; background: var(--card-background-color); }
        .timeline-player { position: relative; width: 100%; box-sizing: border-box; aspect-ratio: 16 / 9; justify-self: center; margin: 0; background: #101010; border: 1px solid var(--divider-color); border-radius: 6px; overflow: hidden; contain: layout paint; }
        .timeline-player > * { position: absolute; inset: 0; }
        .timeline-player .camera-player, .timeline-player .timeline-poster { width: 100%; height: 100%; min-height: 0; }
        .timeline-player .camera-player { display: flex; flex-direction: column; }
        .timeline-player .camera-player .videojs-player { flex: 1 1 auto; min-height: 0; }
        .timeline-poster { position: relative; width: 100%; border: 0; padding: 0; display: grid; place-items: center; overflow: hidden; background: #161616; color: #fff; cursor: pointer; }
        .timeline-poster img { width: 100%; height: 100%; object-fit: contain; }
        .timeline-poster > ha-icon { --mdc-icon-size: 58px; color: #777; }
        .timeline-poster .play-mark { position: absolute; inset: 0; display: grid; place-items: center; }
        .timeline-poster .play-mark ha-icon { --mdc-icon-size: 62px; color: var(--recordings-accent); filter: drop-shadow(0 2px 4px #0008); }
        .timeline-empty-player { cursor: default; grid-template-rows: auto auto; align-content: center; gap: 10px; color: #aaa; font-size: 13px; }
        .timeline-shell { --marker-radius: 2px; --person-marker-color: #c92338; margin: 0; width: 100%; padding-block-start: 8px; background: var(--card-background-color); overflow: hidden; }
        .timeline-heading { display: grid; justify-items: center; gap: 2px; padding: 0 12px 6px; }
        .timeline-heading strong { font-size: 13px; font-weight: 500; color: var(--secondary-text-color); }
        .timeline-heading span { font-size: 18px; line-height: 1.2; font-variant-numeric: tabular-nums; color: var(--primary-text-color); }
        .time-ruler-wrap { position: relative; height: 68px; border-block: 1px solid var(--divider-color); background: var(--secondary-background-color, #f3f4f6); overflow: hidden; }
        .time-ruler { width: 100%; height: 100%; overflow-x: auto; overflow-y: hidden; overscroll-behavior-x: contain; scrollbar-width: none; touch-action: none; cursor: grab; user-select: none; }
        .time-ruler:active, .time-ruler[data-dragging="true"] { cursor: grabbing; user-select: none; }
        .time-ruler::-webkit-scrollbar { display: none; }
        .time-ruler-content { position: relative; width: 2880px; height: 100%; margin-inline: calc(50% - 1px); background-image: repeating-linear-gradient(to right, transparent 0, transparent 19px, color-mix(in srgb, var(--secondary-text-color) 28%, transparent) 19px, color-mix(in srgb, var(--secondary-text-color) 28%, transparent) 20px); background-size: 120px 8px; background-position: 0 24px; background-repeat: repeat-x; }
        .timeline-hour { position: absolute; top: 5px; translate: -50% 0; font-size: 11px; color: var(--secondary-text-color); font-variant-numeric: tabular-nums; white-space: nowrap; }
        .timeline-hour::after { content: ""; position: absolute; left: 50%; top: 15px; width: 1px; height: 12px; background: color-mix(in srgb, var(--secondary-text-color) 60%, transparent); }
        .recording-lane { position: absolute; inset: 53px 0 auto; height: 10px; background: color-mix(in srgb, var(--divider-color) 55%, transparent); }
        .recording-segment { pointer-events: none; position: absolute; height: 100%; border: 0; padding: 0; background: transparent; }
        .recording-segment::before { content: ""; position: absolute; inset-block: 0; left: 50%; translate: -50% 0; width: max(6px, 100%); border-radius: var(--marker-radius); background: var(--secondary-text-color, #656d78); }
        .recording-segment:hover, .recording-segment:focus-visible { filter: brightness(1.08); outline: 2px solid var(--primary-text-color); outline-offset: 1px; }
        .detection-lane { position: absolute; inset: 34px 0 auto; height: 18px; }
        .person-detection-marker { pointer-events: none; position: absolute; top: 3px; width: 5px; height: 12px; translate: -50% 0; border-radius: var(--marker-radius); background: var(--person-marker-color); }
        .person-navigation { display: flex; justify-content: center; align-items: center; flex-wrap: wrap; gap: 5px; margin-block: 6px; }
        .timeline-control-group { display: grid; justify-items: center; gap: 4px; }
        .timeline-control-group + .timeline-control-group { border-inline-start: 1px solid var(--divider-color); padding-inline-start: 12px; margin-inline-start: 7px; }
        .timeline-heading .timeline-control-label { font-size: 12px; color: var(--secondary-text-color); }
        .timeline-control-buttons { display: flex; gap: 5px; }
        .timeline-shell .timeline-heading { display: flex; flex-direction: row; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 4px 8px; padding: 3px 0 0; }
        .timeline-heading .person-navigation { margin: 0; gap: 8px; }
        .timeline-heading #timeline-clock { font-size: 16px; white-space: nowrap; }
        .person-navigation button { width: 36px; height: 36px; display: grid; place-items: center; color: var(--primary-text-color); background: var(--card-background-color); border: 1px solid transparent; border-radius: 6px; cursor: pointer; }
        .person-navigation button:enabled:hover, .person-navigation button:enabled:active { background: color-mix(in srgb, currentColor 10%, transparent); }
        .person-navigation button:focus-visible { outline: 2px solid var(--primary-color, currentColor); outline-offset: -2px; }
        .person-navigation button:disabled { opacity: .4; cursor: default; }
        .timeline-legend b { width: 5px; height: 12px; border-radius: var(--marker-radius); background: var(--person-marker-color); }
        .timeline-playhead { pointer-events: none; position: absolute; z-index: 3; left: 50%; top: 0; bottom: 0; width: 2px; translate: -1px 0; background: #ff592a; box-shadow: 0 0 0 1px color-mix(in srgb, var(--card-background-color) 70%, transparent); }
        .timeline-playhead::before { content: ""; position: absolute; top: 0; left: 50%; translate: -50% 0; width: 0; height: 0; border-left: 7px solid transparent; border-right: 7px solid transparent; border-top: 9px solid #ff592a; }
        .timeline-legend { display: flex; flex-wrap: wrap; justify-content: center; align-items: center; gap: 4px 8px; font-size: 12px; color: var(--secondary-text-color); }
        .timeline-heading .timeline-legend span { font-size: inherit; color: inherit; }
        .timeline-legend i { width: 13px; height: 5px; border-radius: var(--marker-radius); background: var(--secondary-text-color, #656d78); }
        :host {
          --recordings-accent: #e85b24;
          display: block;
          min-height: 100vh;
          color: var(--primary-text-color);
          background: var(--primary-background-color);
          box-sizing: border-box;
          font-family: var(--paper-font-body1_-_font-family, Roboto, Arial, sans-serif);
        }
        * { box-sizing: border-box; }
        .page {
          max-width: 1600px;
          margin: 0 auto;
          padding: 12px 20px;
        }
        .page-heading { display: flex; align-items: center; gap: 10px; margin: 0 0 10px; }
        .heading-row {
          display: flex;
          align-items: flex-start;
          justify-content: space-between;
          gap: 16px;
          margin-bottom: 10px;
        }
        .heading-row .page-heading { margin: 0; }
        .page-heading > ha-icon { color: var(--recordings-accent); --mdc-icon-size: 26px; }
        h1 { font-size: 20px; line-height: 1.2; font-weight: 600; margin: 0; letter-spacing: 0; }
        .page-heading p { margin: 1px 0 0; font-size: 12px; color: var(--secondary-text-color); }
        .pause-toggle {
          height: 44px;
          flex: 0 0 auto;
          border: 1px solid var(--recordings-accent);
          background: var(--card-background-color);
          color: var(--recordings-accent);
          font-weight: 500;
          white-space: nowrap;
        }
        .pause-toggle[aria-pressed="true"],
        .pause-toggle:hover {
          background: var(--recordings-accent);
          color: #fff;
        }
        .pause-toggle ha-icon {
          color: currentColor;
          --mdc-icon-size: 20px;
        }
        .toolbar {
          display: grid;
          grid-template-columns: minmax(180px, 260px) minmax(150px, 220px) 1fr auto;
          gap: 12px;
          align-items: end;
          padding-bottom: 10px;
          margin-bottom: 10px;
          border-bottom: 1px solid var(--divider-color);
        }
        label, .field {
          display: grid;
          gap: 6px;
          color: var(--secondary-text-color);
          font-size: 13px;
        }
        .date-field { position: relative; }
        .date-button {
          width: 100%;
          justify-content: space-between;
          padding-inline: 12px 8px;
          color: var(--primary-text-color);
        }
        .date-button ha-icon { --mdc-icon-size: 20px; color: var(--secondary-text-color); }
        .date-button[aria-expanded="true"] ha-icon { transform: rotate(180deg); }
        .calendar-popover {
          position: absolute;
          z-index: 20;
          top: calc(100% + 6px);
          left: 0;
          width: min(310px, calc(100vw - 32px));
          padding: 10px;
          border: 1px solid var(--divider-color);
          border-radius: 6px;
          background: var(--card-background-color);
          box-shadow: 0 8px 24px #0004;
          color: var(--primary-text-color);
        }
        .calendar-header { display: grid; grid-template-columns: 40px 1fr 40px; align-items: center; margin-bottom: 6px; }
        .calendar-header strong { text-align: center; font-size: 14px; font-weight: 600; }
        .calendar-header button { width: 40px; height: 40px; padding: 0; border: 0; }
        .calendar-header ha-icon { --mdc-icon-size: 20px; }
        .calendar-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 3px; }
        .calendar-weekday { min-height: 24px; display: grid; place-items: center; color: var(--secondary-text-color); font-size: 11px; }
        .calendar-day {
          position: relative;
          width: 100%;
          min-width: 0;
          height: 36px;
          padding: 0;
          border: 0;
          border-radius: 4px;
          color: var(--secondary-text-color);
          background: transparent;
          font-variant-numeric: tabular-nums;
        }
        .calendar-day.has-recordings { color: var(--primary-text-color); font-weight: 600; }
        .calendar-day.has-recordings::after {
          content: "";
          position: absolute;
          left: 50%;
          bottom: 3px;
          width: 5px;
          height: 5px;
          translate: -50% 0;
          border-radius: 50%;
          background: var(--recordings-accent);
        }
        .calendar-day.selected { background: var(--recordings-accent); color: #fff; }
        .calendar-day.selected::after { background: #fff; }
        .calendar-day:disabled { cursor: default; opacity: 0.3; }
        .calendar-blank { min-height: 36px; }
        select, button, input[type=date] {
          height: 44px;
          min-width: 0;
          border: 1px solid var(--divider-color);
          border-radius: 6px;
          background: var(--card-background-color);
          color: var(--primary-text-color);
          font: inherit;
        }
        select, input[type=date] { padding: 0 12px; width: 100%; color-scheme: light dark; }
        button:focus-visible, .clip:focus-visible, select:focus-visible, input:focus-visible {
          outline: 2px solid var(--recordings-accent); outline-offset: 3px;
        }
        .icon-button { width: 44px; padding: 0; }
        .active-playback { margin-bottom: 16px; }
        .clip-pagination { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 4px; padding-block: 12px; }
        .clip-pagination input { box-sizing: border-box; width: 64px; min-width: 0; height: 44px; padding: 4px; text-align: center; color: var(--primary-text-color); background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 4px; font: inherit; }
        .clip-pagination span { font-variant-numeric: tabular-nums; }
        .cache-summary { display: flex; flex-wrap: wrap; gap: 16px 28px; padding: 14px 0; margin-bottom: 20px; border-block: 1px solid var(--divider-color); }
        .cache-summary > div { display: flex; align-items: center; gap: 8px; font-size: 13px; }
        .cache-summary ha-icon { color: var(--secondary-text-color); --mdc-icon-size: 20px; }
        .cache-summary strong { font-weight: 600; }
        .cache-summary span { color: var(--secondary-text-color); }
        button {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          gap: 8px;
          padding: 0 14px;
          cursor: pointer;
        }
        button:hover { background: var(--secondary-background-color); }
        .stats-grid {
          display: grid;
          grid-template-columns: repeat(4, minmax(150px, 1fr));
          gap: 10px;
          margin-bottom: 14px;
        }
        .stat-card {
          min-height: 78px;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--card-background-color);
          padding: 10px 12px;
          display: grid;
          align-content: center;
          gap: 5px;
        }
        .stat-label {
          color: var(--secondary-text-color);
          font-size: 12px;
          text-transform: uppercase;
          letter-spacing: 0;
        }
        .stat-value {
          color: var(--primary-text-color);
          font-size: 22px;
          line-height: 1.1;
          font-weight: 500;
        }
        .stat-sub {
          color: var(--secondary-text-color);
          font-size: 12px;
          line-height: 1.3;
          overflow-wrap: anywhere;
        }
        .status {
          min-height: 40px;
          display: flex;
          align-items: center;
          color: var(--secondary-text-color);
          font-size: 14px;
        }
        .clips {
          display: grid;
          grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
          gap: 24px;
        }
        .clip {
          display: grid;
          grid-template-rows: auto 1fr;
          min-height: 0;
          overflow: hidden;
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          background: var(--card-background-color);
          cursor: pointer;
          text-align: left;
          padding: 0;
          font: inherit;
        }
        .clip[role="button"]:hover { border-color: var(--recordings-accent); }
        .clip.pending { cursor: default; }
        .clip[playing] {
          border-color: var(--recordings-accent);
        }
        .clip .play-mark { position: absolute; inset: 0; display: grid; place-items: center; pointer-events: none; }
        .play-mark ha-icon { --mdc-icon-size: 42px; color: var(--recordings-accent); filter: drop-shadow(0 1px 4px #000); opacity: 0.95; }
        .clip:hover .play-mark ha-icon { opacity: 1; }
        .thumb {
          position: relative;
          aspect-ratio: 16 / 9;
          background: var(--secondary-background-color);
          overflow: hidden;
        }
        .thumb img {
          width: 100%;
          height: 100%;
          object-fit: cover;
          display: block;
        }
        .missing-thumb {
          width: 100%;
          height: 100%;
          display: grid;
          place-items: center;
          color: var(--secondary-text-color);
          font-size: 13px;
        }
        .badge {
          position: absolute;
          right: 8px;
          bottom: 8px;
          padding: 3px 7px;
          border-radius: 5px;
          background: rgba(0, 0, 0, 0.72);
          color: #fff;
          font-size: 12px;
        }
        .meta {
          position: relative;
          display: grid;
          gap: 4px;
          padding: 12px 64px 12px 14px;
        }
        .local-delete { position: absolute; right: 8px; top: 50%; transform: translateY(-50%); display: grid; place-items: center; }
        .toolbar-actions { display: flex; gap: 8px; }
        .toolbar-actions .icon-button { flex: 0 0 44px; }
        .camera-order-dialog { box-sizing: border-box; width: min(420px, calc(100vw - 32px)); max-height: 80dvh; border: 1px solid var(--divider-color); border-radius: 8px; padding: 20px; background: var(--card-background-color, white); color: var(--primary-text-color); }
        .camera-order-dialog::backdrop { background: rgb(0 0 0 / 45%); }
        .camera-order-dialog h2 { margin: 0 0 16px; font-size: 20px; }
        .camera-order-dialog ol { box-sizing: border-box; margin: -6px; padding: 6px; list-style: none; max-height: 50dvh; overflow-y: auto; }
        .camera-order-dialog li { display: grid; grid-template-columns: minmax(0, 1fr) 44px 44px; align-items: center; gap: 6px; padding: 6px 0; border-bottom: 1px solid var(--divider-color); }
        .camera-order-dialog .camera-name { overflow-wrap: anywhere; }
        .camera-order-dialog footer { display: flex; justify-content: flex-end; gap: 8px; margin-top: 16px; }
        .title {
          font-size: 15px;
          font-weight: 500;
          line-height: 1.25;
          color: var(--primary-text-color);
          overflow-wrap: anywhere;
        }
        .sub {
          font-size: 12px;
          color: var(--secondary-text-color);
        }
        .clip-player {
          width: 100%;
          height: 100%;
          min-height: 0;
          background: #000;
          display: block;
        }
        video {
          width: 100%;
          aspect-ratio: 16 / 9;
          background: #000;
          display: block;
        }
        .no-video {
          width: 100%;
          aspect-ratio: 16 / 9;
          display: grid;
          place-items: center;
          background: #000;
          color: #fff;
        }
        .empty, .error {
          border: 1px solid var(--divider-color);
          border-radius: 8px;
          padding: 18px;
          color: var(--secondary-text-color);
          background: var(--card-background-color);
        }
        .error { color: var(--error-color); }
        @media (min-width: 901px) {
          .timeline-player { max-height: clamp(225px, calc(100vh - 370px), 427.5px); }
        }
        @media (max-width: 900px) {
          .page {
            padding: 16px;
          }
          .heading-row {
            align-items: stretch;
            gap: 12px;
          }
          .pause-toggle {
            width: 44px;
            padding: 0;
          }
          .pause-toggle .pause-label {
            display: none;
          }
          .toolbar {
            grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
            gap: 12px 8px;
          }
          .toolbar .status { grid-column: 1 / -1; grid-row: 2; min-height: 20px; }
          .toolbar .toolbar-actions { grid-column: 3; grid-row: 1; }
          .page-heading { margin-bottom: 20px; }
          h1 { font-size: 21px; }
          .timeline-view { grid-template-columns: 1fr; gap: 0; padding-block: 12px; }
          .timeline-player { width: 100%; }
          .timeline-shell { padding-block-start: 14px; }
          .timeline-heading { gap: 3px; padding: 0 16px 10px; }
          .timeline-heading span { font-size: 16px; }
          .person-navigation button { width: 44px; height: 44px; border-color: var(--divider-color); }
          .stats-grid {
            grid-template-columns: repeat(2, minmax(0, 1fr));
          }
          .stat-value {
            font-size: 19px;
          }
          .clips {
            grid-template-columns: 1fr;
          }
          .clip {
            grid-template-rows: auto auto;
            min-height: 0;
            height: auto;
            overflow: visible;
          }
          .meta {
            min-height: 54px;
            padding-bottom: 14px;
          }
          .clip[playing] {
            border-color: var(--recordings-accent);
          }
          video, .no-video {
            min-height: min(58vw, 360px);
          }
        }
      </style>
      <div class="page">
        <div class="heading-row">
          <header class="page-heading"><ha-icon icon="mdi:cctv"></ha-icon><div><h1>Tuya Recordings</h1><p>SD card recordings</p></div></header>
          ${this.renderPauseToggle()}
        </div>
        ${this.renderStats(this.data?.stats)}<div class="toolbar">
          ${(this.data?.accounts?.length || 0) > 1 ? `<label>Account<select id="account">${this.data.accounts.map(account => `<option value="${this.escape(account.entry_id)}" ${account.entry_id === this.selectedAccount ? "selected" : ""}>${this.escape(account.name)}</option>`).join("")}</select></label>` : ""}
          <label>
            Camera
            <select id="camera" ${cameras.length === 0 || this.loading ? "disabled" : ""}>
              ${cameras.map((item) => `<option value="${this.escape(item.dev_id)}" ${item.dev_id === this.selectedCamera ? "selected" : ""}>${this.escape(item.name)}${this.cameraAvailability(item) === "offline" ? " (Offline)" : this.cameraAvailability(item) === "not_responding" ? " (Not responding)" : ""}</option>`).join("")}
            </select>
          </label>
          ${this.data?.on_demand ? `<div class="field date-field">
            <span>Date</span>
            <button id="date" class="date-button" type="button" aria-haspopup="dialog" aria-expanded="${this.calendarOpen ? "true" : "false"}">
              <span>${this.escape(this.formatDisplayDate(this.selectedDate))}</span><ha-icon icon="mdi:chevron-down" aria-hidden="true"></ha-icon>
            </button>
            ${this.renderCalendar(camera)}
          </div>` : `<label>
            Date
            <select id="date" ${!camera?.dates?.length ? "disabled" : ""}>
              ${(camera?.dates || []).map((date) => `<option value="${this.escape(date)}" ${date === this.selectedDate ? "selected" : ""}>${this.escape(date)}</option>`).join("")}
            </select>
          </label>`}
          <div class="status">${this.escape(this.statusText(camera, clipCount))}</div>
          <div class="toolbar-actions"><button id="camera-order" class="icon-button" type="button" title="Reorder cameras" aria-label="Reorder cameras" ${cameras.length < 2 || this.loading ? "disabled" : ""}><ha-icon icon="mdi:sort"></ha-icon></button>
          <button id="refresh" class="icon-button" type="button" title="Refresh recordings" aria-label="Refresh recordings" ${this.loading ? "disabled" : ""}><ha-icon icon="mdi:refresh"></ha-icon></button></div>
        </div>
        ${this.error ? `<div class="error">${this.escape(this.error)}</div>` : ""}
        ${!this.error || this.selectedClip ? this.renderBody(clips) : ""}
        ${this.renderCameraOrderDialog()}
      </div>
    `;
    if (retainedPlayer) {
      const template = document.createElement("template");
      template.innerHTML = markup;
      this.replaceAroundPlayer(this.shadowRoot, template.content, retainedPlayer);
    } else {
      this.shadowRoot.innerHTML = markup;
    }
    this.bindEvents();
    this.afterRender();
    void this.signVisibleClips().catch(() => {});
  }

  replaceAroundPlayer(current, fresh, player) {
    const branch = [...current.children].find(node => node === player || node.contains(player));
    const nextBranch = [...fresh.children].find(node => node.matches?.(".camera-player") || node.querySelector?.(".camera-player"));
    if (!branch || !nextBranch) {
      this.disposePlayer?.();
      this.disposePlayer = null;
      current.replaceChildren(...fresh.childNodes);
      return;
    }
    // Keep the player and all its ancestors connected. Detaching and restoring
    // the same video node can still pause it in a browser/WebView.
    for (const node of [...current.childNodes]) if (node !== branch) node.remove();
    let before = true;
    for (const node of [...fresh.childNodes]) {
      if (node === nextBranch) { before = false; continue; }
      if (before) current.insertBefore(node, branch);
      else current.append(node);
    }
    if (branch === player) return;
    for (const attribute of [...branch.attributes]) branch.removeAttribute(attribute.name);
    for (const attribute of nextBranch.attributes) branch.setAttribute(attribute.name, attribute.value);
    this.replaceAroundPlayer(branch, nextBranch, player);
  }

  renderCalendar(camera) {
    if (!this.calendarOpen) return "";
    const selected = this.parseLocalDate(this.selectedDate) || new Date();
    const monthMatch = /^(\d{4})-(\d{2})$/.exec(this.calendarMonth);
    const year = monthMatch ? Number(monthMatch[1]) : selected.getFullYear();
    const month = monthMatch ? Number(monthMatch[2]) - 1 : selected.getMonth();
    const firstWeekday = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const available = new Set(camera?.dates || []);
    const todayKey = this.localDateString(new Date());
    const weekdays = Array.from({ length: 7 }, (_, index) => new Intl.DateTimeFormat(
      this._hass?.locale?.language || undefined,
      { weekday: "narrow" },
    ).format(new Date(2026, 7, 2 + index)));
    const cells = Array.from({ length: 42 }, (_, index) => {
      const day = index - firstWeekday + 1;
      if (day < 1 || day > daysInMonth) return '<span class="calendar-blank"></span>';
      const key = this.localDateString(new Date(year, month, day));
      const classes = ["calendar-day"];
      if (available.has(key)) classes.push("has-recordings");
      if (key === this.selectedDate) classes.push("selected");
      return `<button class="${classes.join(" ")}" type="button" data-date="${key}" ${key > todayKey ? "disabled" : ""} aria-label="${this.escape(this.formatDisplayDate(key))}">${day}</button>`;
    }).join("");
    const title = new Intl.DateTimeFormat(this._hass?.locale?.language || undefined, {
      month: "long",
      year: "numeric",
    }).format(new Date(year, month, 1));
    return `<div class="calendar-popover" role="dialog" aria-label="Choose recording date">
      <div class="calendar-header">
        <button id="calendar-previous" type="button" title="Previous month" aria-label="Previous month"><ha-icon icon="mdi:chevron-left"></ha-icon></button>
        <strong>${this.escape(title)}</strong>
        <button id="calendar-next" type="button" title="Next month" aria-label="Next month"><ha-icon icon="mdi:chevron-right"></ha-icon></button>
      </div>
      <div class="calendar-grid">${weekdays.map(day => `<span class="calendar-weekday">${this.escape(day)}</span>`).join("")}${cells}</div>
    </div>`;
  }

  renderBody(clips) {
    if (this.loading && !this.data) {
      return `<div class="empty">Loading recordings...</div>`;
    }
    if (!this.data?.cameras?.length) {
      return `<div class="empty">No cameras found.</div>`;
    }
    if (this.timelineMode) {
      return this.renderTimelineBody(this.recordingRanges);
    }
    const page = this.clipPage(clips);
    const visible = clips.slice(page * CLIPS_PER_PAGE, (page + 1) * CLIPS_PER_PAGE);
    const pinned = this.selectedClip && !visible.some(clip => this.sameClip(clip, this.selectedClip));
    const active = pinned ? `<div class="clips active-playback">${this.renderClip(this.selectedClip)}</div>` : '';
    if (!clips.length) return `${active}<div class="empty">No recordings for this date.</div>`;
    return `
      ${active}
      ${this.renderClipPagination(clips, page, 'top')}
      <div class="clips" data-clip-page>
        ${visible.map((clip) => this.renderClip(clip)).join("")}
      </div>
      ${this.renderClipPagination(clips, page, 'bottom')}
    `;
  }

  sameClip(left, right) {
    return left?.dev_id === right?.dev_id && left?.start === right?.start && left?.end === right?.end;
  }

  clipPageKey() {
    return JSON.stringify([this.selectedAccount, this.selectedCamera, this.selectedDate]);
  }

  clipPage(clips = this.clips) {
    const page = this.clipPages.get(this.clipPageKey()) || 0;
    return Math.min(page, Math.max(0, Math.ceil(clips.length / CLIPS_PER_PAGE) - 1));
  }

  rememberClipPage(page) {
    const key = this.clipPageKey();
    this.clipPages.delete(key);
    this.clipPages.set(key, page);
    while (this.clipPages.size > 24) this.clipPages.delete(this.clipPages.keys().next().value);
  }

  revealClipPage(clip) {
    if (this.timelineMode) return;
    const index = this.clips.findIndex(item => this.sameClip(item, clip));
    if (index >= 0) this.rememberClipPage(Math.floor(index / CLIPS_PER_PAGE));
  }

  renderClipPagination(clips, page, position) {
    const pages = Math.ceil(clips.length / CLIPS_PER_PAGE);
    if (pages <= 1) return '';
    const button = (action, icon, label, disabled) => `<button type="button" class="icon-button" data-clip-page-action="${action}" title="${label}" aria-label="${label}" ${disabled ? 'disabled' : ''}><ha-icon icon="mdi:${icon}"></ha-icon></button>`;
    return `<nav class="clip-pagination" data-pagination="${position}" aria-label="Recording pages (${position})">
      ${button('first', 'page-first', 'First page', page === 0)}
      ${button('previous', 'chevron-left', 'Previous page', page === 0)}
      <input type="number" data-clip-page-number aria-label="Page" min="1" max="${pages}" step="1" value="${page + 1}"><span>/ ${pages}</span>
      ${button('next', 'chevron-right', 'Next page', page === pages - 1)}
      ${button('last', 'page-last', 'Last page', page === pages - 1)}
    </nav>`;
  }

  changeClipPage(page) {
    const pages = Math.max(1, Math.ceil(this.clips.length / CLIPS_PER_PAGE));
    if (!Number.isFinite(page)) return;
    this.rememberClipPage(Math.max(0, Math.min(pages - 1, Math.floor(page))));
    this.render();
    const nav = this.shadowRoot.querySelector('.clip-pagination');
    nav?.querySelector('input')?.focus({preventScroll: true});
    nav?.scrollIntoView({block: 'start'});
  }

  renderedClip(element) {
    const devId = element.closest('.clip')?.dataset.devId;
    return this.clips.find(clip => clip.dev_id === devId
      && clip.start === Number(element.dataset.start) && clip.end === Number(element.dataset.end))
      || (this.selectedClip?.dev_id === devId
        && this.selectedClip.start === Number(element.dataset.start) && this.selectedClip.end === Number(element.dataset.end)
        ? this.selectedClip : null);
  }

  timelineDay(date) {
    return this.timelineDays.get(JSON.stringify([this.selectedAccount, this.selectedCamera, date]));
  }

  rememberTimelineDay(data) {
    if (!data.on_demand || !data.selected_date || !data.time_zone) return;
    const account = data.entry_id || this.selectedAccount;
    for (const camera of data.cameras || []) {
      const key = JSON.stringify([account, camera.dev_id, data.selected_date]);
      this.timelineDays.delete(key);
      this.timelineDays.set(key, camera);
    }
    while (this.timelineDays.size > 24) this.timelineDays.delete(this.timelineDays.keys().next().value);
  }

  dateAtEpoch(epoch) {
    const zone = this.data?.time_zone;
    if (!zone) return this.localDateString(new Date(epoch * 1000));
    if (this.timelineFormatterZone !== zone) {
      this.timelineDateFormatter = new Intl.DateTimeFormat("en-CA", {timeZone: zone,
        year: "numeric", month: "2-digit", day: "2-digit"});
      this.timelineOffsetFormatter = new Intl.DateTimeFormat("en", {timeZone: zone, timeZoneName: "longOffset"});
      this.timelineFormatterZone = zone;
      this.timelineBoundsCache = new Map();
    }
    return this.timelineDateFormatter.format(new Date(epoch * 1000));
  }

  adjacentDate(date, delta) {
    const utc = new Date(`${date}T00:00:00Z`);
    utc.setUTCDate(utc.getUTCDate() + delta);
    return utc.toISOString().slice(0, 10);
  }

  timelineDayBounds(date = this.selectedDate) {
    const local = new Date(`${date}T00:00:00`);
    const next = new Date(local);
    next.setDate(next.getDate() + 1);
    const fromServer = this.data?.selected_date === date
      && Number.isFinite(this.data?.day_start) && this.data.day_end > this.data.day_start;
    const zone = this.data?.time_zone;
    if (!fromServer && zone && Number.isFinite(+local)) {
      this.dateAtEpoch(+local / 1000);
      const cached = this.timelineBoundsCache.get(date);
      if (cached) return cached;
    }
    const midnight = (key) => {
      const expected = Date.parse(`${key}T00:00:00Z`);
      let result = expected;
      for (let i = 0; i < 3; i++) {
        const offset = this.timelineOffsetFormatter.formatToParts(result).find(part => part.type === "timeZoneName")?.value;
        const match = offset?.match(/^GMT([+-])(\d\d):(\d\d)(?::(\d\d))?$/);
        result = expected - (match ? (match[1] === "-" ? -1 : 1) *
          (+match[2] * 3600 + +match[3] * 60 + +(match[4] || 0)) * 1000 : 0);
      }
      return result / 1000;
    };
    const start = fromServer ? this.data.day_start : zone && Number.isFinite(+local) ? midnight(date) : local.getTime() / 1000;
    const end = fromServer ? this.data.day_end : zone && Number.isFinite(+local) ? midnight(this.adjacentDate(date, 1)) : next.getTime() / 1000;
    const bounds = { start, end, duration: end - start };
    if (!fromServer && zone && Number.isFinite(start)) {
      if (this.timelineBoundsCache.size >= 32) this.timelineBoundsCache.clear();
      this.timelineBoundsCache.set(date, bounds);
    }
    return bounds;
  }

  renderTimelineBody(ranges) {
    const selected = this.selectedClip
      && this.selectedClip.dev_id === this.selectedCamera
      && ranges.some(range => range.start === this.selectedClip.start && range.end === this.selectedClip.end)
      ? this.selectedClip
      : null;
    const { start: dayStart, duration: dayDuration } = this.timelineDayBounds();
    const selectedTime = this.timelineInitialTime(ranges, dayStart);
    const preview = selected || this.rangeForTime(selectedTime, ranges);
    const emptyMessage = this.loading || this.data?.catalog_refresh_pending
      ? "Checking for recordings…" : "No recordings for this date";
    const detectionLabels = new Set();
    const detections = this.timelineDay(this.selectedDate)?.ai_detections || this.camera?.ai_detections || [];
    const markers = this.renderAIDetectionMarkers(detections, detectionLabels);
    const detectionLegend = [...detectionLabels].map((label) => `<b></b><span>${this.escape(label)}</span>`).join("");
    const hasPeople = detectionLabels.has("Person detection");
    const player = selected?.signed_playback_url
      ? this.renderPlayer(selected, "timeline-video")
      : preview
        ? `<button id="timeline-play" class="timeline-poster" type="button" aria-label="Play from ${this.escape(this.formatClipTime(preview))}" ${preview.playback_url ? "" : "disabled"}>
            ${preview.signed_thumbnail_url ? `<img src="${this.escape(preview.signed_thumbnail_url)}" alt="">` : '<ha-icon icon="mdi:cctv"></ha-icon>'}
            <span class="play-mark"><ha-icon icon="mdi:play-circle"></ha-icon></span>
          </button>`
        : `<div class="timeline-poster timeline-empty-player" role="status"><ha-icon icon="mdi:cctv-off"></ha-icon><span>${emptyMessage}</span></div>`;
    return `<section class="timeline-view" aria-label="SD card timeline">
      <div class="timeline-player">${player}</div>
      <div class="timeline-shell">
        <div class="time-ruler-wrap">
          <div id="recording-timeline" class="time-ruler" role="slider" tabindex="0" aria-label="Recording timeline" aria-valuemin="0" aria-valuemax="${dayDuration}">
            <div class="time-ruler-content" style="width:${this.timelineWidth}px">
              ${this.renderTimelineHours()}
              <div class="recording-lane" aria-label="Recordings">${this.renderRecordingSegments(ranges)}</div>
              <div class="detection-lane" aria-label="${hasPeople ? "Person detection" : "Detections"}">${markers}</div>
            </div>
          </div>
          <div class="timeline-playhead" aria-hidden="true"></div>
        </div>
        <div class="timeline-heading">
          <span id="timeline-clock">${this.escape(this.formatTime(selectedTime))}</span>
          <div class="timeline-legend">${ranges.length ? `<i></i><span>Recorded video</span>${detectionLegend}` : '<span>No recorded video on this day</span>'}</div>
          <div class="person-navigation">
            ${hasPeople ? `<div class="timeline-control-group" role="group" aria-labelledby="person-control-label">
              <span id="person-control-label" class="timeline-control-label">Person detection</span>
              <div class="timeline-control-buttons">
                <button id="previous-person" type="button" aria-label="Previous person detection" title="Previous person detection"><ha-icon icon="mdi:chevron-left"></ha-icon></button>
                <button id="next-person" type="button" aria-label="Next person detection" title="Next person detection"><ha-icon icon="mdi:chevron-right"></ha-icon></button>
              </div>
            </div>` : ""}
            <div class="timeline-control-group" role="group" aria-labelledby="zoom-control-label">
              <span id="zoom-control-label" class="timeline-control-label">Timeline zoom</span>
              <div class="timeline-control-buttons">
                <button id="timeline-zoom-out" type="button" aria-label="Zoom out" title="Zoom out"><ha-icon icon="mdi:minus"></ha-icon></button>
                <button id="timeline-zoom-in" type="button" aria-label="Zoom in" title="Zoom in"><ha-icon icon="mdi:plus"></ha-icon></button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>`;
  }

  timelineInitialTime(ranges, dayStart) {
    // A panel refresh must preserve the exact point under the fixed playhead.
    // Without this, any render during an active scrub jumps back to a default.
    const anchor = this.timelineAnchor;
    if (
      anchor?.camera === this.selectedCamera
      && anchor.date === this.selectedDate
      && Number.isFinite(anchor.time)
    ) {
      return Math.max(dayStart, Math.min(this.timelineDayBounds().end - 1, anchor.time));
    }
    const selected = this.selectedClip
      && this.selectedClip.dev_id === this.selectedCamera
      && this.selectedClip.date === this.selectedDate
      ? this.selectedClip
      : null;
    if (selected?.play_time) return selected.play_time;
    const latest = ranges.reduce(
      (current, range) => !current || range.end > current.end ? range : current,
      null,
    );
    if (latest) return Math.max(dayStart, latest.start);
    if (this.selectedDate !== this.dateAtEpoch(Date.now() / 1000)) return dayStart + 43200;
    const now = Math.min(Date.now() / 1000, this.timelineDayBounds().end - 1);
    return Math.max(dayStart, now);
  }

  renderTimelineHours(bounds = this.timelineDayBounds()) {
    const { start, duration } = bounds;
    return Array.from({ length: Math.floor(duration / 3600) + 1 }, (_, hour) => {
      const label = new Intl.DateTimeFormat(this._hass?.locale?.language || undefined, {
        hour: "numeric",
        hour12: this._hass?.locale?.time_format !== "24",
        timeZone: this.data?.time_zone || undefined,
      }).format(new Date((start + hour * 3600) * 1000));
      return `<span class="timeline-hour" style="left:${(hour * 3600 / duration) * 100}%">${this.escape(label)}</span>`;
    }).join("");
  }

  renderRecordingSegments(ranges, bounds = this.timelineDayBounds()) {
    const { start: dayStart, end: dayEnd, duration } = bounds;
    return ranges.map((range) => {
      const start = Math.max(dayStart, Number(range.start));
      const end = Math.min(dayEnd, Number(range.end));
      const left = ((start - dayStart) / duration) * 100;
      const width = ((end - start) / duration) * 100;
      return `<button class="recording-segment" type="button" data-start="${range.start}" data-end="${range.end}" style="left:${left}%;width:${width}%" aria-label="Play recording at ${this.escape(this.formatTime(range.start))}"></button>`;
    }).join("");
  }

  get timelineWidth() { return 2880 * (this.timelineZoom || 1); }

  renderAIDetectionMarkers(detections, legend = new Set(), bounds = this.timelineDayBounds()) {
    const { start: dayStart, end: dayEnd, duration } = bounds;
    const markers = [];
    for (const detection of [...detections].sort((a, b) => a.start - b.start)) {
      const detectedAt = Number(detection?.start);
      const point = detection?.end === undefined;
      const detectedEnd = point ? detectedAt : Number(detection.end);
      if (!Number.isFinite(detectedAt) || !Number.isFinite(detectedEnd) || (!point && detectedEnd <= detectedAt) || detectedAt < dayStart || detectedAt >= dayEnd) continue;
      const left = ((detectedAt - dayStart) / duration) * 100;
      const rawCode = typeof detection?.ai_code === "string" ? detection.ai_code : "AI";
      const code = rawCode.startsWith("camera_event_") ? `Camera event ${rawCode.slice(13)}` : rawCode;
      const category = rawCode === "person" ? "Person detection" : rawCode.startsWith("camera_event_") ? "Camera event" : "AI detection";
      legend.add(category);
      const text = this.escape(`${rawCode === "person" ? category : code} at ${this.formatTime(detectedAt)}`);
      markers.push(`<span class="person-detection-marker" style="left:${left}%" title="${text}" aria-label="${text}"></span>`);
    }
    return markers.join("");
  }

  renderStats(stats) {
    if (!stats?.cache_only) return "";
    const sync = stats.sync || {};
    const ready = Number(stats.ready_clips) || 0;
    const pending = Math.max(0, Number(stats.pending_clips) || 0);
    const storage = Number(stats.total_bytes) || 0;
    const storageStatus = stats.storage_stats?.status || 'current';
    const storageText = storageStatus === 'unavailable' || stats.total_bytes === null ? 'Unavailable' : this.formatBytes(storage);
    const snapshot = storageStatus === 'snapshot';
    const storageTitle = snapshot && stats.storage_stats?.captured_at
      ? ` title="${this.escape(stats.storage_stats.captured_at)}"` : '';
    const syncState = this.friendlySyncState(sync, pending);
    return `<section class="cache-summary" aria-label="Local video cache">
      <div><ha-icon icon="mdi:download-box-outline"></ha-icon><strong>${this.escape(this.formatNumber(ready))}</strong><span>${this.data?.scoped ? 'saved clips (selected day)' : 'saved clips'}</span></div>
      <div data-storage-status="${this.escape(storageStatus)}"${storageTitle}><ha-icon icon="mdi:harddisk"></ha-icon><strong>${this.escape(storageText)}</strong><span>${snapshot ? 'local storage (snapshot)' : 'local storage'}</span></div>
      <div><ha-icon icon="mdi:sync"></ha-icon><span>${this.escape(syncState)}</span></div>
    </section>`;
  }

  preparePanelData(data) {
    for (const camera of data?.cameras || []) {
      if (camera.playback_mode === "timeline") {
        camera.recording_ranges = camera.recording_ranges || [];
        camera.dates = [...new Set([
          ...(camera.dates || []),
          ...camera.recording_ranges.map((item) => item.date).filter(Boolean),
        ])].sort().reverse();
        continue;
      }
      camera.clips = camera.clips || [];
      camera.dates = [...new Set([...(camera.dates || []), ...camera.clips.map((clip) => clip.date).filter(Boolean)])].sort().reverse();
    }
    return data;
  }

  renderPauseToggle() {
    if (!this.data?.stats?.cache_only) return "";
    const paused = this.cameraActivityPaused;
    const available = this.pauseEntityAvailable;
    const label = paused ? "Resume" : "Pause";
    const title = paused ? "Resume Tuya Recordings camera activity" : "Pause Tuya Recordings camera activity";
    return `<button id="pause-toggle" class="pause-toggle" type="button" title="${this.escape(title)}" aria-label="${this.escape(title)}" aria-pressed="${paused ? "true" : "false"}" ${!available || this.pauseToggling ? "disabled" : ""}>
      <ha-icon icon="${paused ? "mdi:camera-off-outline" : "mdi:camera-outline"}"></ha-icon>
      <span class="pause-label">${this.escape(label)}</span>
    </button>`;
  }

  renderClip(clip) {
    const blocked = {deleted: "Deleted locally", expired: "Outside retention period", outside_download_window: "Outside download window", download_failed: "Download failed; retry scheduled", deferred: "Download deferred: camera cooldown"}[clip.local_status];
    const pending = Boolean(this.data?.stats?.cache_only && !clip.cached && !blocked);
    const playable = !pending && !blocked && Boolean(clip.playback_url);
    const isPlaying = this.selectedClip && this.selectedClip.dev_id === clip.dev_id && this.selectedClip.start === clip.start && this.selectedClip.end === clip.end;
    return `
      <div class="clip${pending || blocked ? " pending" : ""}" role="${playable ? "button" : "article"}" aria-label="${blocked || (pending ? "Awaiting download: recording" : "Play recording")} at ${this.escape(this.formatClipTime(clip))}" ${playable ? 'tabindex="0"' : clip.local_status === "deleted" ? '' : 'aria-disabled="true"'} data-dev-id="${this.escape(clip.dev_id)}" data-start="${clip.start}" data-end="${clip.end}" ${isPlaying ? "playing" : ""}>
        <div class="thumb">
          ${
            isPlaying
              ? (this.selectedClip.signed_playback_url ? this.renderPlayer(this.selectedClip, "clip-video") : '<div class="no-video">Preparing playback...</div>')
              : `${clip.signed_thumbnail_url ? `<img src="${this.escape(clip.signed_thumbnail_url)}" loading="lazy" alt="">` : `<div class="missing-thumb"><ha-icon icon="${pending ? "mdi:clock-outline" : "mdi:cctv"}"></ha-icon></div>`}${playable ? '<span class="play-mark"><ha-icon icon="mdi:play-circle"></ha-icon></span>' : ''}<span class="badge">${this.escape(this.formatDuration(clip.duration))}</span>`
          }
        </div>
        <div class="meta">
          <div class="title">${this.escape(this.formatClipTime(clip))}</div>
          <div class="sub">${isPlaying ? "Now playing" : blocked || (pending ? "Awaiting download" : this.data?.stats?.cache_only && clip.cached ? "Saved locally" : this.escape(this.cameraName(clip.dev_id)))}</div>
          ${this.data?.stats?.cache_only && (clip.cached || clip.local_status === "deleted") ? `<button class="icon-button local-delete" type="button" title="${clip.cached ? "Delete local recording" : "Allow download again"}" aria-label="${clip.cached ? "Delete local recording" : "Allow download again"}" data-local-action="${clip.cached ? "delete_local_recording" : "allow_local_recording_downloads"}" data-start="${clip.start}" data-end="${clip.end}"><ha-icon icon="${clip.cached ? "mdi:trash-can-outline" : "mdi:download"}"></ha-icon></button>` : ""}
        </div>
      </div>
    `;
  }

  renderCameraOrderDialog() {
    if (!this.cameraOrderDraft) return "";
    return `<dialog id="camera-order-dialog" class="camera-order-dialog" aria-labelledby="camera-order-title">
      <h2 id="camera-order-title">Camera order</h2><ol>${this.cameraOrderDraft.map((id, index) => `
        <li><span class="camera-name">${this.escape(this.cameraName(id))}</span>
          <button class="icon-button" type="button" data-order-index="${index}" data-order-direction="-1" title="Move up" aria-label="Move ${this.escape(this.cameraName(id))} up" ${index === 0 || this.cameraOrderSaving ? "disabled" : ""}><ha-icon icon="mdi:arrow-up"></ha-icon></button>
          <button class="icon-button" type="button" data-order-index="${index}" data-order-direction="1" title="Move down" aria-label="Move ${this.escape(this.cameraName(id))} down" ${index === this.cameraOrderDraft.length - 1 || this.cameraOrderSaving ? "disabled" : ""}><ha-icon icon="mdi:arrow-down"></ha-icon></button></li>`).join("")}</ol>
      ${this.cameraOrderError ? `<p role="alert">${this.escape(this.cameraOrderError)}</p>` : ""}
      <footer><button id="camera-order-cancel" type="button" ${this.cameraOrderSaving ? "disabled" : ""}>Cancel</button>
      <button id="camera-order-save" type="button" ${this.cameraOrderSaving ? "disabled" : ""}>Save</button></footer></dialog>`;
  }

  closeCameraOrder() {
    if (this.cameraOrderSaving) return;
    this.cameraOrderDraft = null;
    this.cameraOrderError = "";
    this.render();
    this.shadowRoot.getElementById("camera-order")?.focus();
  }

  async saveCameraOrder() {
    if (this.cameraOrderSaving || !this.cameraOrderDraft) return;
    const order = [...this.cameraOrderDraft];
    this.cameraOrderSaving = true;
    this.cameraOrderError = "";
    this.render();
    try {
      await this._hass.callService("tuya_recordings", "set_camera_order", {entry_id: this.selectedAccount, camera_order: order});
      this.data.camera_order = order;
      const ranks = new Map(order.map((id, index) => [id, index]));
      this.data.cameras.sort((a, b) => (ranks.get(a.dev_id) ?? order.length) - (ranks.get(b.dev_id) ?? order.length));
      this.cameraOrderDraft = null;
    } catch (error) {
      this.cameraOrderError = error?.message || "Could not save camera order";
    } finally {
      this.cameraOrderSaving = false;
      this.render();
      this.shadowRoot.getElementById(this.cameraOrderDraft ? "camera-order-save" : "camera-order")?.focus();
    }
  }

  bindEvents() {
    this.shadowRoot.querySelectorAll('[data-clip-page-action]').forEach(button => {
      button.addEventListener('click', () => {
        const page = this.clipPage();
        const last = Math.max(0, Math.ceil(this.clips.length / CLIPS_PER_PAGE) - 1);
        this.changeClipPage({first: 0, previous: page - 1, next: page + 1, last}[button.dataset.clipPageAction]);
      });
    });
    this.shadowRoot.querySelectorAll('[data-clip-page-number]').forEach(input => {
      input.addEventListener('change', () => {
        if (!input.value || !Number.isFinite(input.valueAsNumber)) input.value = String(this.clipPage() + 1);
        else this.changeClipPage(input.valueAsNumber - 1);
      });
    });
    this.shadowRoot.getElementById("camera-order")?.addEventListener("click", () => {
      this.cameraOrderDraft = (this.data?.cameras || []).map(camera => camera.dev_id);
      this.cameraOrderError = "";
      this.render();
    });
    this.shadowRoot.getElementById("camera-order-cancel")?.addEventListener("click", () => this.closeCameraOrder());
    this.shadowRoot.getElementById("camera-order-save")?.addEventListener("click", () => this.saveCameraOrder());
    this.shadowRoot.getElementById("camera-order-dialog")?.addEventListener("cancel", event => {
      event.preventDefault();
      this.closeCameraOrder();
    });
    this.shadowRoot.querySelectorAll("[data-order-index]").forEach(button => button.addEventListener("click", () => {
      const index = Number(button.dataset.orderIndex);
      const next = index + Number(button.dataset.orderDirection);
      if (this.cameraOrderSaving || !this.cameraOrderDraft || next < 0 || next >= this.cameraOrderDraft.length) return;
      [this.cameraOrderDraft[index], this.cameraOrderDraft[next]] = [this.cameraOrderDraft[next], this.cameraOrderDraft[index]];
      this.render();
      const controls = this.shadowRoot.querySelectorAll(`[data-order-index="${next}"]`);
      [...controls].find(control => !control.disabled)?.focus();
    }));
    this.shadowRoot.getElementById("account")?.addEventListener("change", event => {
      this.stopPlayback();
      this.selectedClip = null;
      this.selectedCamera = "";
      this.selectedDate = "";
      this.selectedAccount = event.target.value;
      this.loadData();
    });
    this.shadowRoot.getElementById("camera")?.addEventListener("change", async (event) => {
      const preservePlayback = !this.timelineMode && Boolean(this.selectedClip);
      if (!preservePlayback) this.stopPlayback();
      this.selectedCamera = event.target.value;
      this.calendarOpen = false;
      this.calendarMonth = "";
      if (!this.data?.on_demand) this.selectedDate = this.camera?.dates?.[0] || "";
      if (!preservePlayback) this.selectedClip = null;
      if (this.data?.on_demand || this.data?.scoped) return this.loadData({preservePlayback});
      await this.signVisibleClips();
      this.render();
    });
    const dateControl = this.shadowRoot.getElementById("date");
    if (this.data?.on_demand) {
      dateControl?.addEventListener("click", () => {
        this.calendarOpen = !this.calendarOpen;
        if (this.calendarOpen && !this.calendarMonth) {
          this.calendarMonth = this.selectedDate.slice(0, 7);
        }
        this.render();
        if (this.calendarOpen) void this.loadData({quiet: true});
      });
      this.shadowRoot.getElementById("calendar-previous")?.addEventListener("click", () => this.shiftCalendarMonth(-1));
      this.shadowRoot.getElementById("calendar-next")?.addEventListener("click", () => this.shiftCalendarMonth(1));
      this.shadowRoot.querySelectorAll(".calendar-day[data-date]").forEach((button) => {
        button.addEventListener("click", async () => {
          this.stopPlayback();
          this.selectedDate = button.dataset.date;
          this.selectedClip = null;
          this.calendarOpen = false;
          this.calendarMonth = this.selectedDate.slice(0, 7);
          await this.loadData();
        });
      });
    } else {
      dateControl?.addEventListener("change", async (event) => {
        const preservePlayback = Boolean(this.selectedClip);
        if (!preservePlayback) this.stopPlayback();
        const selectedDate = event.target.value;
        if (!/^\d{4}-\d{2}-\d{2}$/.test(selectedDate)) return;
        this.selectedDate = selectedDate;
        if (!preservePlayback) this.selectedClip = null;
        if (this.data?.scoped) return this.loadData({preservePlayback});
        await this.signVisibleClips();
        this.render();
      });
    }
    this.shadowRoot.getElementById("refresh")?.addEventListener("click", () => {
      const preservePlayback = !this.timelineMode && Boolean(this.selectedClip);
      if (!preservePlayback) this.stopPlayback();
      this.loadData({preservePlayback});
    });
    this.shadowRoot.getElementById("pause-toggle")?.addEventListener("click", () => this.toggleCameraActivityPause());
    this.shadowRoot.getElementById("timeline-play")?.addEventListener("click", async () => {
      const time = this.timeline?.getTime?.();
      if (!Number.isFinite(time)) return;
      const range = this.rangeForTime(time);
      if (range) await this.openTimelineRange(range, time);
    });
    this.shadowRoot.querySelectorAll('.clip[role="button"]').forEach((button) => {
      this.boundClipButtons ||= new WeakSet();
      if (this.boundClipButtons.has(button)) return;
      this.boundClipButtons.add(button);
      const open = async (event) => {
        if (event?.target?.closest?.("video, .camera-player, .local-delete")) return;
        const clip = this.renderedClip(button);
        if (clip) {
          await this.openClip(clip);
        }
      };
      button.addEventListener("click", open);
      button.addEventListener("keydown", (event) => {
        if (event.target?.closest?.(".local-delete")) return;
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        open(event);
      });
      const image = button.querySelector(".thumb img");
      if (image && !image.dataset.errorBound) {
        image.dataset.errorBound = "true";
        image.addEventListener("error", () => {
          const clip = this.renderedClip(button);
          if (clip) this.debugPlayback("thumbnail-error", clip);
        }, {once: true});
      }
    });
    this.shadowRoot.querySelectorAll("[data-local-action]").forEach(button => {
      this.boundLocalButtons ||= new WeakSet();
      if (this.boundLocalButtons.has(button)) return;
      this.boundLocalButtons.add(button);
      button.addEventListener("click", async event => {
        event.stopPropagation();
        const action = button.dataset.localAction;
        const clip = this.renderedClip(button);
        if (!clip || !window.confirm(action === "delete_local_recording"
          ? "Delete this local recording? The camera's SD recording will not be deleted."
          : "Allow Media Sync to download this recording again?")) return;
        button.disabled = true;
        try {
          if (this.selectedClip?.start === clip.start && this.selectedClip?.dev_id === clip.dev_id) {
            this.stopPlayback(); this.selectedClip = null;
          }
          await this._hass.callService("tuya_recordings", action, {entry_id: this.selectedAccount, dev_id: clip.dev_id, start: clip.start, end: clip.end});
          await this.loadData();
        } catch (error) {
          button.disabled = false;
          window.alert(error?.message || "Local recording action failed");
        }
      });
    });
  }

  async afterRender() {
    const orderDialog = this.shadowRoot.getElementById("camera-order-dialog");
    if (orderDialog && this.isConnected && !orderDialog.open) orderDialog.showModal();
    void this.setupTimeline();
    const video = this.shadowRoot.querySelector(".camera-player video");
    if (!video) return;
    if (this.playerVideo === video && this.disposePlayer) return;
    const revision = this.playbackRevision;
    try {

      this.debugPlayback("player-import", this.selectedClip);
      const playerModule = ASSET_REVISION
        ? `/tuya_recordings_static/camera-player-${ASSET_REVISION}.js`
        : '/tuya_recordings_static/camera-player.js?v=20261212-videojs';
      const { attachCameraPlayer, CAMERA_PLAYER_BUILD } = await import(playerModule);
      if (revision !== this.playbackRevision || !video.isConnected) return;
      this.disposePlayer?.();
      if (revision !== this.playbackRevision || !video.isConnected) return;
      this.disposePlayer?.();
      this.disposePlayer = null;
      const autoplay = this.autoplaySelectedClip;
      this.autoplaySelectedClip = false;
      this.debugPlayback("player-attach", this.selectedClip, { autoplay, player_build: CAMERA_PLAYER_BUILD || "unknown" });
      this.disposePlayer = attachCameraPlayer(video, this.selectedClip, path => this.signPath(path), {
        autoplay,
        mode: this.timelineMode ? "timeline" : "clip",
        initialOffset: Math.max(0, Number(this.selectedClip.play_time ?? this.selectedClip.start) - this.selectedClip.start),
        onPosition: epoch => this.updateTimelinePlayhead(epoch),
        onSeekResolved: epoch => this.timeline?.expectPlaybackAt?.(epoch),
        debug: detail => this.debugPlayback("playback", this.selectedClip, detail),
      });
      this.playerVideo = video;
      this.playerRevision = revision;
      this.debugPlayback("player-ready", this.selectedClip, {player_build: CAMERA_PLAYER_BUILD || "unknown"});
    } catch (error) {
      this.debugPlayback("player-error", this.selectedClip, { message: error?.message || String(error) });
      console.error("Tuya Recordings player could not load", error);
      if (video.isConnected) {
        video.removeAttribute('src');
        video.load();
        video.parentElement.querySelector('[role="status"]').textContent = `Player could not load: ${error?.message || error || 'unknown error'}`;
      }
    }
  }

  renderPlayer(clip, id) {
    if (!clip.signed_playback_url) return '<div class="no-video">Playback unavailable</div>';
    const isControlledStream = clip.stream_transport === "native" && !clip.cached;
    const source = isControlledStream ? "" : ` src="${this.escape(clip.signed_playback_url)}"`;
    const preload = isControlledStream ? "none" : "metadata";
    const video = `<video id="${id}" class="clip-player" ${clip.signed_thumbnail_url ? `poster="${this.escape(clip.signed_thumbnail_url)}"` : ""} playsinline disablepictureinpicture disableremoteplayback controlsList="nodownload noplaybackrate noremoteplayback" preload="${preload}"${source}></video>`;
    return `<div class="camera-player">${video}<div class="player-status" role="status">Tap play to start</div></div>`;

  }

  statusText(camera, clipCount) {
    if (this.loading && !this.data) return "";
    const failed = this.data?.catalog_refresh_failed;
    if (!camera) return failed ? "Could not refresh camera inventory" : "No camera selected";
    const availability = this.cameraAvailability(camera);
    if (availability === "offline" || availability === "not_responding") {
      return `${clipCount} recording${clipCount === 1 ? "" : "s"} • Camera ${availability === "offline" ? "offline" : "not responding"} • Showing last known recordings`;
    }
    const online = camera.online === true ? "online" : "status unknown";
    const refresh = this.data?.catalog_refresh_pending ? " • Updating recordings"
      : failed ? " • Could not refresh recordings" : "";
    return `${clipCount} recording${clipCount === 1 ? "" : "s"} • Camera ${online}${refresh}`;
  }

  cameraAvailability(camera) {
    if (camera?.catalog_status === "ready") return "available";
    if (["offline", "not_responding"].includes(camera?.catalog_status)) return camera.catalog_status;
    return camera?.online === false ? "offline" : "unknown";
  }

  async signVisibleClips() {
    if (!this.isConnected) return;
    this.thumbnailObserver?.disconnect();
    const generation = this.connectionGeneration;
    const clips = this.clips;
    this.thumbnailObserver = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        this.thumbnailObserver.unobserve(entry.target);
        const clip = clips.find(item => item.dev_id === entry.target.dataset.devId && item.start === Number(entry.target.dataset.start) && item.end === Number(entry.target.dataset.end));
        if (!clip?.thumbnail_url) continue;
        void this.signClip(clip, {playback: false, valid: () => entry.target.isConnected && generation === this.connectionGeneration}).then(() => {
          if (!this.isConnected || generation !== this.connectionGeneration || !entry.target.isConnected) return;
          const existingImage = entry.target.querySelector('.thumb img');
          if (existingImage) existingImage.src = clip.signed_thumbnail_url;
          const placeholder = entry.target.querySelector('.missing-thumb');
          if (placeholder) {
            const image = document.createElement('img');
            image.alt = ''; image.loading = 'lazy'; image.src = clip.signed_thumbnail_url;
            placeholder.replaceWith(image);
          }
        }).catch(() => {});
      }
    }, {rootMargin: '200px'});
    this.shadowRoot.querySelectorAll('[data-clip-page] > .clip:not([playing])').forEach(card => this.thumbnailObserver.observe(card));
    const preview = this.timelineMode && this.recordingRanges[0];
    if (preview?.thumbnail_url) {
      await this.signClip(preview, {playback: false});
      const poster = this.shadowRoot.querySelector('.timeline-poster');
      if (poster && !poster.querySelector('img') && generation === this.connectionGeneration && this.isConnected) {
        const image = document.createElement('img'); image.alt = ''; image.src = preview.signed_thumbnail_url;
        poster.prepend(image);
      }
    }
  }

  async signClip(clip, { playback = true, thumbnail = true, valid = () => true } = {}) {
    if (playback && clip.playback_url) {
      if (clip.cached) {
        clip.signed_playback_url = await this.signPath(clip.playback_url);
      } else {
        const separator = clip.playback_url.includes("?") ? "&" : "?";
        const transport = clip.stream_transport || "native";
        const mode = this.timelineMode ? "timeline" : "clip";
        clip.signed_playback_url = await this.signPath(`${clip.playback_url}${separator}transport=${encodeURIComponent(transport)}&mode=${mode}`);
      }
    }
    if (thumbnail && clip.thumbnail_url) {
      clip.signed_thumbnail_url = await this.signPath(clip.thumbnail_url, valid);
    }
  }

  async openClip(clip, autoplay = true) {
    if (!clip.playback_url || (this.data?.stats?.cache_only && !clip.cached)) return;
    this.stopPlayback();
    const revision = this.playbackRevision;
    this.error = "";
    this.autoplaySelectedClip = false;
    this.debugPlayback("click", clip);
    try {
      await this.signClip(clip, { playback: true, thumbnail: true });
      if (revision !== this.playbackRevision || !this.isConnected) return;
      this.selectedClip = clip;
      this.selectedCamera = clip.dev_id;
      this.selectedDate = clip.date || this.selectedDate;
      this.revealClipPage(clip);
      this.autoplaySelectedClip = autoplay;
      this.debugPlayback("signed", clip);
      this.render();
    } catch (error) {
      console.error("Tuya Recordings could not open clip", error);
      this.debugPlayback("sign-error", clip, { message: error?.message || String(error) });
      if (revision !== this.playbackRevision || !this.isConnected) return;
      this.selectedClip = null;
      this.autoplaySelectedClip = false;
      this.error = `Playback setup failed: ${error?.message || error || "unknown error"}`;
      this.render();
    }
  }

  debugPlayback(phase, clip, detail = null) {
    if (!this._hass || !clip || !this.isConnected) return;
    this._hass.callApi("POST", "tuya_recordings/debug", {
      phase,
      dev_id: clip.dev_id,
      start: clip.start,
      end: clip.end,
      detail: {panel_build: PANEL_BUILD, ...(detail || {})},
    }).catch(() => undefined);
  }

  closeViewer() {
    this.stopPlayback();
    this.selectedClip = null;
    this.render();
  }

  syncRouteFromHash() {
    const hash = window.location.hash.replace(/^#/, "");
    const clipParam = new URLSearchParams(hash).get("clip");
    if (!clipParam || !this.data) {
      if (!clipParam) this.selectedClip = null;
      return;
    }
    const [devId, startRaw, endRaw] = clipParam.split(":");
    const clip = this.findClip(devId, Number(startRaw), Number(endRaw));
    if (!clip) { this.selectedClip = null; return; }
    this.selectedClip = clip;
    this.selectedCamera = clip.dev_id;
    this.selectedDate = clip.date || this.selectedDate;
    this.revealClipPage(clip);
  }

  findClip(devId, start, end) {
    for (const camera of this.data?.cameras || []) {
      const clip = (camera.clips || []).find((item) => item.dev_id === devId && item.start === start && item.end === end);
      if (clip) return clip;
    }
    return null;
  }

  cameraName(devId) {
    return (this.data?.cameras || []).find((camera) => camera.dev_id === devId)?.name || devId;
  }

  isMobileViewport() {
    return window.matchMedia?.("(max-width: 900px), (pointer: coarse)")?.matches || false;
  }

  panelFingerprint(data) {
    // Server revisions are optional; legacy payloads still avoid idle DOM churn.
    return JSON.stringify(data, (key, value) => key.startsWith('signed_') ? undefined : value);
  }

  async signPath(path, valid = () => true) {
    const key = JSON.stringify([this.selectedAccount, path]);
    const pending = this.pendingSigns.get(key);
    if (pending) {
      pending.consumers.push(valid);
      return pending.promise;
    }
    const consumers = [valid];
    const task = this.signPathUncached(path, key, () => consumers.some(check => check()));
    this.pendingSigns.set(key, {promise: task, consumers});
    try { return await task; } finally {
      if (this.pendingSigns.get(key)?.promise === task) this.pendingSigns.delete(key);
    }
  }

  async signPathUncached(path, key, valid) {
    const cached = this.signedPaths.get(key);
    if (cached && cached.expires > Date.now()) {
      return cached.path;
    }
    const generation = this.connectionGeneration;
    if (this.activeSigns >= 4) await new Promise(resolve => this.signWaiters.push(resolve));
    else this.activeSigns += 1;
    let request;
    const release = () => {
      const next = this.signWaiters.shift();
      if (next) next();
      else this.activeSigns -= 1;
    };
    try {
      if (!this.isConnected || generation !== this.connectionGeneration || !valid()) throw new Error('Panel disconnected or view replaced');
      request = this._hass.connection.sendMessagePromise({
        type: "auth/sign_path",
        path,
        expires: 3600,
      });
      // A UI timeout cannot cancel HA's request. Keep its slot until it settles.
      request.then(release, release);
      let timer;
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("Timed out signing media path")), 8000);
      });
      let result;
      try {
        result = await Promise.race([request, timeout]);
      } finally {
        clearTimeout(timer);
      }
      if (typeof result?.path !== "string" || !result.path) {
        throw new Error("Home Assistant did not return a signed media path");
      }
      if (this.signedPaths.size >= 512) this.signedPaths.delete(this.signedPaths.keys().next().value);
      this.signedPaths.set(key, { path: result.path, expires: Date.now() + 3500 * 1000 });
      return result.path;
    } finally {
      if (!request) release();
    }
  }

  async openTimelineRange(range, playTime) {
    if (!range.playback_url) {
      this.error = this.cameraActivityPaused
        ? "Camera activity is paused. Resume it to play SD-card recordings."
        : "This camera is not currently available for SD-card playback.";
      this.render();
      return;
    }
    const {start, end} = this.timelineDayBounds();
    const clip = { ...range, date: this.selectedDate,
      play_time: Math.max(start, range.start, Math.min(end - 1, range.end - 1, Math.floor(playTime))) };
    if (this.disposePlayer?.playClip) {
      this.selectedClip = clip;
      this.error = "";
      this.debugPlayback("click", clip);
      this.timeline?.expectPlaybackAt?.(clip.play_time);
      this.disposePlayer.playClip(clip, clip.play_time - clip.start);
      this.timeline?.setTime?.(clip.play_time);
      return;
    }
    await this.openClip(clip);
  }

  async setupTimeline() {
    const container = this.shadowRoot.getElementById("recording-timeline");
    if (!container || !this.timelineMode) return;
    const ranges = this.recordingRanges;
    const content = container.querySelector(".time-ruler-content");
    const { start: dayStart, duration: dayDuration } = this.timelineDayBounds();
    if (!content || !Number.isFinite(dayStart)) return;
    this.timeline?.destroy?.();
    let scrollFrame = 0;
    let dragging = false;
    let dragMoved = false;
    let pointerId = null;
    let dragStartX = 0;
    let dragStartScroll = 0;
    let dragStartEpoch = 0;
    const savedState = this.timelineState;
    const stateCamera = this.selectedCamera, stateDate = this.selectedDate;
    const restoreState = savedState?.camera === this.selectedCamera && savedState.date === this.selectedDate;
    let followPlayback = restoreState ? savedState.followPlayback : true;
    let playbackUpdatesSuspended = restoreState ? savedState.playbackUpdatesSuspended : false;
    let expectedPlaybackTime = restoreState ? savedState.expectedPlaybackTime : null;
    const continuous = this.data?.continuous_timeline === true;
    const lastDay = this.dateAtEpoch(Date.now() / 1000);
    let axisStart = dayStart;
    let axisDuration = dayDuration;
    let axisDate = "";
    let keySettleTimer;
    const pixelsPerSecond = () => this.timelineWidth / 86400;
    const scrollWidth = () => Math.max(1, container.scrollWidth - container.clientWidth);
    const epochAtPlayhead = () => axisStart + (container.scrollLeft / scrollWidth()) * axisDuration;
    const buildAxis = (date) => {
      axisDate = date;
      const days = [-1, 0, 1].map(delta => this.adjacentDate(date, delta)).filter(key => key <= lastDay);
      axisStart = this.timelineDayBounds(days[0]).start;
      axisDuration = this.timelineDayBounds(days.at(-1)).end - axisStart;
      content.style.width = `${axisDuration * pixelsPerSecond()}px`;
      content.innerHTML = days.map(key => {
        const bounds = this.timelineDayBounds(key);
        const camera = this.timelineDay(key) || (key === this.data.selected_date ? this.camera : null);
        const pieces = (camera?.recording_ranges || []).filter(item => item.start < bounds.end && item.end > bounds.start);
        const left = (bounds.start - axisStart) / axisDuration * 100;
        const width = bounds.duration / axisDuration * 100;
        return `<div style="position:absolute;top:0;bottom:0;left:${left}%;width:${width}%">
          ${this.renderTimelineHours(bounds)}
          <div class="recording-lane" aria-label="Recordings">${this.renderRecordingSegments(pieces, bounds)}</div>
          <div class="detection-lane" data-date="${key}" aria-label="Detections">${this.renderAIDetectionMarkers(camera?.ai_detections || [], new Set(), bounds)}</div>
        </div>`;
      }).join("");
    };
    const displayTime = (epoch) => {
      const date = continuous ? this.dateAtEpoch(epoch) : this.selectedDate;
      if (date !== this.selectedDate) {
        this.selectedDate = date;
        const label = this.shadowRoot.querySelector("#date span");
        if (label) label.textContent = this.formatDisplayDate(date);
      }
      const bounds = continuous ? this.timelineDayBounds(date) : {start: dayStart, duration: dayDuration};
      const clock = this.shadowRoot.getElementById("timeline-clock");
      if (clock) clock.textContent = this.formatTime(epoch);
      container.setAttribute("aria-valuemax", String(bounds.duration));
      container.setAttribute("aria-valuenow", String(Math.max(0, Math.min(bounds.duration, Math.round(epoch - bounds.start)))));
    };
    const applyTime = (epoch) => {
      if (continuous) {
        epoch = Math.max(86400, Math.min(this.timelineDayBounds(lastDay).end - 1, epoch));
        const date = this.dateAtEpoch(epoch);
        if (date !== axisDate) buildAxis(date);
      }
      container.scrollLeft = Math.max(0, Math.min(scrollWidth(), ((epoch - axisStart) / axisDuration) * scrollWidth()));
      displayTime(epoch);
    };
    const setTime = (epoch) => {
      if (!dragging && followPlayback) applyTime(epoch);
    };
    const onScroll = () => {
      cancelAnimationFrame(scrollFrame);
      scrollFrame = requestAnimationFrame(() => {
        const epoch = epochAtPlayhead();
        if (dragging) displayTime(epoch);
        else setTime(epoch);
      });
    };
    const onKeyDown = (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown'].includes(event.key)) return;
      event.preventDefault();
      // Keyboard navigation must retain the chosen playhead just like a drag;
      // a residual update from the previous stream cannot pull it back.
      followPlayback = false;
      playbackUpdatesSuspended = true;
      const direction = event.key === 'ArrowLeft' || event.key === 'PageDown' ? -1 : 1;
      const step = event.key.startsWith('Page') ? 3600 : 600;
      const epoch = epochAtPlayhead() + direction * step;
      applyTime(epoch);
      this.timelineAnchor = {
        camera: this.selectedCamera,
        date: this.selectedDate,
        time: epoch,
      };
      if (continuous) {
        window.clearTimeout(keySettleTimer);
        keySettleTimer = window.setTimeout(() => void settleDay(), 250);
      }
    };
    const onWheel = (event) => {
      if (!continuous || dragging || event.ctrlKey || (!event.deltaX && !event.shiftKey)) return;
      event.preventDefault();
      followPlayback = false;
      playbackUpdatesSuspended = true;
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? container.clientWidth : 1;
      applyTime(epochAtPlayhead() + (event.deltaX || event.deltaY) * unit / pixelsPerSecond());
      this.timelineAnchor = {camera: this.selectedCamera, date: this.selectedDate, time: epochAtPlayhead()};
      window.clearTimeout(keySettleTimer);
      keySettleTimer = window.setTimeout(() => void settleDay(), 250);
    };
    const epochAtPointer = (clientX) => {
      const bounds = container.getBoundingClientRect();
      const offsetFromPlayhead = clientX - bounds.left - (bounds.width / 2);
      const scroll = Math.max(0, Math.min(scrollWidth(), container.scrollLeft + offsetFromPlayhead));
      return axisStart + (scroll / scrollWidth()) * axisDuration;
    };
    const settleDay = async () => {
      if (!continuous || this.timelineDay(this.selectedDate) || this.data.selected_date === this.selectedDate) return;
      if (this.loading) {
        keySettleTimer = window.setTimeout(() => void settleDay(), 250);
        return;
      }
      if (this.selectedClip) {
        this.stopPlayback();
        this.selectedClip = null;
      }
      await this.loadData({quiet: true});
    };
    const playAt = async (epoch) => {
      const dayRanges = continuous ? this.recordingRanges : ranges;
      const range = this.rangeForTime(epoch, dayRanges);
      if (!range) {
        this.disposePlayer?.pause?.();
        await settleDay();
        return;
      }
      // The SD catalog naturally contains gaps. Resume from the nearest
      // recording boundary instead of leaving the active player paused.
      const playTime = Math.max(range.start, Math.min(range.end - 1, epoch));
      await this.openTimelineRange(range, playTime);
    };
    const onPointerDown = (event) => {
      if (event.button !== undefined && event.button !== 0) return;
      // The user's hand owns the camera while scrubbing. Relinquish the old
      // stream so its time updates cannot pull the ruler away mid-drag.
      event.preventDefault();
      // Freeze timeline updates while the user scrubs, but leave the
      // continuous stream alive so releasing onto a recording can seek and
      // continue immediately instead of stopping at a paused player.
      playbackUpdatesSuspended = true;
      followPlayback = false;
      dragging = true;
      dragMoved = false;
      pointerId = event.pointerId;
      // Keep receiving the drag when a desktop pointer leaves the visible
      // timeline. Window listeners remain as a fallback for browser quirks.
      try { container.setPointerCapture?.(pointerId); } catch (_error) {}
      dragStartX = event.clientX;
      dragStartScroll = container.scrollLeft;
      dragStartEpoch = epochAtPlayhead();
      this.timelineAnchor = {
        camera: this.selectedCamera,
        date: this.selectedDate,
        time: epochAtPlayhead(),
      };
      container.dataset.dragging = "true";
    };
    const onPointerMove = (event) => {
      if (!dragging || event.pointerId !== pointerId) return;
      const delta = dragStartX - event.clientX;
      if (Math.abs(delta) >= 4) dragMoved = true;
      if (!dragMoved) return;
      event.preventDefault();
      if (continuous) applyTime(dragStartEpoch + delta / pixelsPerSecond());
      else container.scrollLeft = Math.max(0, Math.min(scrollWidth(), dragStartScroll + delta));
      this.timelineAnchor = {
        camera: this.selectedCamera,
        date: this.selectedDate,
        time: epochAtPlayhead(),
      };
    };
    const removeGlobalPointerListeners = () => {
      window.removeEventListener("pointermove", onPointerMove, true);
      window.removeEventListener("pointerup", finishPointer, true);
      window.removeEventListener("pointercancel", cancelPointer, true);
    };
    const finishPointer = async (event) => {
      if (!dragging || event.pointerId !== pointerId) return;
      const moved = dragMoved;
      dragging = false;
      const releasedPointerId = pointerId;
      pointerId = null;
      try {
        if (container.hasPointerCapture?.(releasedPointerId)) {
          container.releasePointerCapture(releasedPointerId);
        }
      } catch (_error) {}
      removeGlobalPointerListeners();
      delete container.dataset.dragging;
      event.preventDefault();
      const epoch = moved ? epochAtPlayhead() : epochAtPointer(event.clientX);
      applyTime(epoch);
      this.timelineAnchor = { camera: this.selectedCamera, date: this.selectedDate, time: epoch };
      await playAt(epoch);
      if (this.pendingTimelineRender) this.render();
    };
    const cancelPointer = (event) => {
      if (!dragging || event.pointerId !== pointerId) return;
      // Losing capture is not a mouse release. Preserve the scrubbed position
      // and do not turn it into an unintended seek.
      dragging = false;
      const releasedPointerId = pointerId;
      pointerId = null;
      try {
        if (container.hasPointerCapture?.(releasedPointerId)) {
          container.releasePointerCapture(releasedPointerId);
        }
      } catch (_error) {}
      removeGlobalPointerListeners();
      delete container.dataset.dragging;
      this.timelineAnchor = {
        camera: this.selectedCamera,
        date: this.selectedDate,
        time: epochAtPlayhead(),
      };
      if (this.pendingTimelineRender) this.render();
    };
    const addGlobalPointerListeners = () => {
      removeGlobalPointerListeners();
      window.addEventListener("pointermove", onPointerMove, { capture: true, passive: false });
      window.addEventListener("pointerup", finishPointer, true);
      window.addEventListener("pointercancel", cancelPointer, true);
    };
    container.addEventListener("scroll", onScroll, { passive: true });
    container.addEventListener("keydown", onKeyDown);
    container.addEventListener("wheel", onWheel, {passive: false});
    container.addEventListener("pointerdown", onPointerDown);
    // The window listener owns the drag after the initial press, including
    // when the pointer leaves the visible ruler.
    container.addEventListener("pointerdown", addGlobalPointerListeners);
    this.timeline = {
      setTime,
      getTime: epochAtPlayhead,
      isDragging: () => dragging,
      expectPlaybackAt: (epoch) => {
        expectedPlaybackTime = epoch;
        playbackUpdatesSuspended = true;
      },
      followPlayback: (epoch) => {
        if (dragging || !this.selectedClip) return;
        if (expectedPlaybackTime !== null) {
          // Ignore residual position events from the old stream until the
          // replacement stream reaches the point the user dropped.
          if (Math.abs(epoch - expectedPlaybackTime) > 15) return;
          expectedPlaybackTime = null;
          playbackUpdatesSuspended = false;
        }
        if (playbackUpdatesSuspended) return;
        followPlayback = true;
        applyTime(epoch);
      },
      destroy: () => {
        this.timelineState = {camera: stateCamera, date: stateDate,
          followPlayback, playbackUpdatesSuspended, expectedPlaybackTime};
        window.clearTimeout(keySettleTimer);
        cancelAnimationFrame(scrollFrame);
        container.removeEventListener("scroll", onScroll);
        container.removeEventListener("keydown", onKeyDown);
        container.removeEventListener("wheel", onWheel);
        container.removeEventListener("pointerdown", onPointerDown);
        container.removeEventListener("pointerdown", addGlobalPointerListeners);
        removeGlobalPointerListeners();
      },
    };
    const personTimes = () => [...new Set((this.timelineDay(this.selectedDate)?.ai_detections || this.camera?.ai_detections || [])
      .filter(item => item.ai_code === "person" && item.start >= dayStart && item.start < dayStart + dayDuration)
      .map(item => item.start))].sort((a, b) => a - b);
    const jump = async (direction) => {
      const anchor = this.timelineAnchor;
      const current = anchor?.camera === this.selectedCamera && anchor?.date === this.selectedDate
        && Math.abs(anchor.time - epochAtPlayhead()) <= dayDuration / scrollWidth()
        ? anchor.time : epochAtPlayhead();
      const target = direction < 0 ? personTimes().findLast(time => time < current) : personTimes().find(time => time > current);
      if (target === undefined) return;
      followPlayback = false;
      playbackUpdatesSuspended = true;
      applyTime(target);
      this.timelineAnchor = { camera: this.selectedCamera, date: this.selectedDate, time: target };
      await playAt(target);
    };
    this.shadowRoot.getElementById("previous-person")?.addEventListener("click", () => void jump(-1));
    this.shadowRoot.getElementById("next-person")?.addEventListener("click", () => void jump(1));
    const zoomIn = this.shadowRoot.getElementById("timeline-zoom-in");
    const zoomOut = this.shadowRoot.getElementById("timeline-zoom-out");
    const updateZoom = () => {
      zoomOut.disabled = (this.timelineZoom || 1) === 1;
      zoomIn.disabled = this.timelineZoom === 64;
    };
    const zoom = (factor) => {
      const epoch = epochAtPlayhead();
      this.timelineZoom = Math.min(64, Math.max(1, (this.timelineZoom || 1) * factor));
      if (continuous) buildAxis(this.selectedDate);
      else {
        content.style.width = `${this.timelineWidth}px`;
        content.querySelector(".detection-lane").innerHTML = this.renderAIDetectionMarkers(this.camera?.ai_detections || []);
      }
      applyTime(epoch);
      updateZoom();
    };
    zoomIn?.addEventListener("click", () => zoom(2));
    zoomOut?.addEventListener("click", () => zoom(.5));
    updateZoom();
    applyTime(this.timelineInitialTime(ranges, dayStart));
  }

  rangeForTime(epoch, ranges = this.recordingRanges) {
    return ranges.find((range) => range.start <= epoch && epoch < range.end)
      || ranges.find((range) => range.start >= epoch)
      || ranges[ranges.length - 1]
      || null;
  }

  updateTimelinePlayhead(epoch) {
    if (!Number.isFinite(epoch) || !this.selectedClip) return;
    const clock = this.shadowRoot.getElementById("timeline-clock");
    if (clock) clock.textContent = this.formatTime(epoch);
    this.timeline?.followPlayback?.(epoch);
  }

  get pauseEntityId() {
    return this.data?.pause_entity_id || "switch.tuya_recordings_pause_camera_activity";
  }

  get pauseEntity() {
    return this._hass?.states?.[this.pauseEntityId];
  }

  get pauseEntityAvailable() {
    const state = this.pauseEntity?.state;
    return state === "on" || state === "off";
  }

  get cameraActivityPaused() {
    return (this.pauseStateOverride || this.pauseEntity?.state) === "on";
  }

  async toggleCameraActivityPause() {
    if (!this._hass || !this.pauseEntityAvailable || this.pauseToggling) return;
    const targetPaused = !this.cameraActivityPaused;
    this.pauseToggling = true;
    this.pauseStateOverride = targetPaused ? "on" : "off";
    this.render();
    try {
      await this._hass.callService("switch", targetPaused ? "turn_on" : "turn_off", {
        entity_id: this.pauseEntityId,
      });
      if (targetPaused) {
        this.stopPlayback();
      }
      await this.loadData();
    } catch (error) {
      this.pauseStateOverride = null;
      this.error = `Could not update camera activity pause: ${error?.message || error || "unknown error"}`;
    } finally {
      this.pauseToggling = false;
      this.render();
    }
  }

  formatClipTime(clip) {
    const start = this.formatTime(clip.start);
    const end = this.formatTime(clip.end);
    return `${start} - ${end}`;
  }

  formatTime(epochSeconds) {
    const locale = this._hass?.locale || {};
    const options = {
      timeZone: this.data?.time_zone || undefined,
      hour: "numeric",
      minute: "2-digit",
      second: "2-digit",
    };
    if (locale.time_format === "12") {
      options.hour12 = true;
    } else if (locale.time_format === "24") {
      options.hour12 = false;
    }
    return new Date(Number(epochSeconds) * 1000).toLocaleTimeString(locale.language || undefined, {
      ...options,
    });
  }

  formatDuration(seconds) {
    const total = Number(seconds) || 0;
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    if (!minutes) return `${rest}s`;
    return `${minutes}m ${String(rest).padStart(2, "0")}s`;
  }

  formatDisplayDate(value) {
    if (!value) return "Recordings";
    const date = new Date(`${value}T12:00:00`);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat(this._hass?.locale?.language || undefined, {
      weekday: "short",
      month: "short",
      day: "numeric",
      year: "numeric",
    }).format(date);
  }

  parseLocalDate(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || "");
    if (!match) return null;
    const result = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    return Number.isNaN(result.getTime()) ? null : result;
  }

  shiftCalendarMonth(offset) {
    const selected = this.parseLocalDate(`${this.calendarMonth || this.selectedDate.slice(0, 7)}-01`) || new Date();
    selected.setMonth(selected.getMonth() + offset);
    this.calendarMonth = this.localDateString(selected).slice(0, 7);
    this.render();
    void this.loadData({quiet: true});
  }

  localDateString(value) {
    const year = value.getFullYear();
    const month = String(value.getMonth() + 1).padStart(2, "0");
    const day = String(value.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  formatNumber(value) {
    return new Intl.NumberFormat(this._hass?.locale?.language || undefined).format(Number(value) || 0);
  }

  formatBytes(bytes) {
    const size = Number(bytes) || 0;
    if (size < 1024) return `${size} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = size / 1024;
    let unit = units[0];
    for (let index = 1; index < units.length && value >= 1024; index += 1) {
      value /= 1024;
      unit = units[index];
    }
    const digits = value >= 10 ? 1 : 2;
    return `${value.toFixed(digits)} ${unit}`;
  }

  friendlySyncState(sync, pending) {
    const state = String(sync?.state || sync?.status || "idle").toLowerCase();
    const failed = Number(sync?.failed) || 0;
    if (failed > 0 && state === "running") return "Syncing other cameras";
    if (failed > 0) return `${this.formatNumber(failed)} clip${failed === 1 ? "" : "s"} need another try`;
    const unavailable = sync?.unavailable_cameras?.length || 0;
    if (unavailable) {
      return state === "running" ? "Syncing available cameras"
        : `Waiting for ${this.formatNumber(unavailable)} unavailable camera${unavailable === 1 ? "" : "s"}`;
    }
    if (state === "running") return "Syncing new videos";
    if (state === "deferred") return "Waiting for camera cooldown";
    if (state === "stalled") return "Sync needs attention";
    if (state === "storage_unavailable") return "Local storage unavailable";
    if (pending > 0) return "Catching up in background";
    if (this.data?.stats?.cache_only && !Number(this.data.stats.ready_clips)) return "No local recordings";
    return "Recordings are ready";
  }

  escape(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }
}

if (!customElements.get("tuya-recordings-panel")) {
  customElements.define("tuya-recordings-panel", TuyaRecordingsPanel);
}
if (!customElements.get("tuya-recordings-panel-v2")) {
  customElements.define("tuya-recordings-panel-v2", class extends TuyaRecordingsPanel {});
}
if (ASSET_REVISION && !customElements.get(`tuya-recordings-panel-v2-${ASSET_REVISION}`)) {
  customElements.define(`tuya-recordings-panel-v2-${ASSET_REVISION}`, class extends TuyaRecordingsPanel {});
}
