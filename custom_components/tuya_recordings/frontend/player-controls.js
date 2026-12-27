const controlsUrl = new URL(import.meta.url);
const revision = controlsUrl.pathname.match(/player-controls-([a-f0-9]+)\.js$/)?.[1]
  || controlsUrl.searchParams.get('v') || '10.10.0';
await import(`./vendor/videojs/videojs.js?v=${encodeURIComponent(revision)}`);

// Video.js owns accessible controls; the native camera protocol retains seeks.
export function createPlayerControls(video, { continuous, cached, duration, toggle, seek }) {
  const player = document.createElement('video-player');
  player.className = 'videojs-player';
  const slider = tag => `<${tag}><media-slider-track><media-slider-fill></media-slider-fill></media-slider-track><media-slider-thumb></media-slider-thumb></${tag}>`;
  const icon = name => `<media-icon family="neutral" name="${name}"></media-icon>`;
  player.innerHTML = `<style>
    .videojs-player{display:block;position:relative;width:100%;height:100%;min-height:0;color:#fff;font:13px sans-serif}
    .videojs-player media-container{display:block;position:relative;width:100%;height:100%;background:#000}
    .videojs-surface{position:absolute;inset:0;overflow:hidden}
    .videojs-surface video{display:block;width:100%;height:100%;object-fit:contain}
    .videojs-surface.camera-player--switching video{visibility:hidden}
    .videojs-controls{position:absolute;inset:auto 0 0;display:flex;align-items:center;gap:4px;padding:4px 8px;background:#101010dc;box-sizing:border-box;min-height:48px}
    .videojs-controls [role=button]{display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;flex:none;border:0;border-radius:4px;color:inherit;cursor:pointer;background:transparent;touch-action:manipulation}
    .videojs-controls [role=button]:hover{background:#ffffff25}
    .videojs-controls [role=button]:focus-visible,.videojs-controls [role=slider]:focus-visible{outline:2px solid #fff;outline-offset:-2px}
    .videojs-controls media-icon{display:block;width:22px;height:22px}
    media-play-button [name=pause],media-mute-button [name=volume-off],media-fullscreen-button [name=fullscreen-exit]{display:none}
    media-play-button:not([data-paused]) [name=play]{display:none}
    media-play-button:not([data-paused]) [name=pause]{display:block}
    media-mute-button[data-muted] [name=volume-high],media-fullscreen-button[data-fullscreen] [name=fullscreen-enter]{display:none}
    media-mute-button[data-muted] [name=volume-off],media-fullscreen-button[data-fullscreen] [name=fullscreen-exit]{display:block}
    .videojs-controls media-time-slider,.videojs-controls input[type=range]{flex:1;min-width:24px}
    .videojs-controls media-volume-slider{width:70px;flex:none}
    .videojs-controls media-time-slider,.videojs-controls media-volume-slider{position:relative;display:flex;align-items:center;height:36px;cursor:pointer;touch-action:none}
    .videojs-controls media-slider-track{position:absolute;top:50%;transform:translateY(-50%);display:block;width:100%;height:4px;background:#ffffff55;border-radius:2px}
    .videojs-controls media-slider-fill{display:block;width:var(--media-slider-fill,0%);height:100%;background:#e85b24;border-radius:2px}
    .videojs-controls media-slider-thumb{position:absolute;top:50%;left:var(--media-slider-fill,0%);width:10px;height:10px;background:#fff;border-radius:50%;transform:translate(-50%,-50%)}
    .videojs-controls input{accent-color:#e85b24}
    .videojs-controls .spacer{flex:1}
    .videojs-controls [hidden]{display:none!important}
    @media(pointer:coarse){.videojs-controls [role=button]{width:44px;height:44px}}
    .videojs-player{container-type:inline-size}
    @media(pointer:coarse){@container(max-width:400px){.videojs-controls{flex-wrap:wrap}.videojs-controls media-volume-slider{width:calc(100% - 16px);margin:0 8px;height:44px;order:2}.videojs-controls .camera-time{font-variant-numeric:tabular-nums}.videojs-controls media-time-slider,.videojs-controls input[type=range]{min-width:0;width:0}}}
  </style><media-container><div class="videojs-surface"></div>
    <media-controls visibility="always" class="videojs-controls">
      <media-play-button title="Play / pause">${icon('play')}${icon('pause')}</media-play-button>
      ${continuous ? '<span class="spacer"></span>' : cached ? slider('media-time-slider') : '<input class="camera-seek" type="range" min="0" step="0.1" aria-label="Recording position">'}
      ${continuous ? '' : '<output class="camera-time"></output>'}
      <media-mute-button title="Mute / unmute">${icon('volume-high')}${icon('volume-off')}</media-mute-button>
      ${slider('media-volume-slider')}
      <media-fullscreen-button title="Fullscreen">${icon('fullscreen-enter')}${icon('fullscreen-exit')}</media-fullscreen-button>
    </media-controls></media-container>`;
  video.before(player);
  player.querySelector('.videojs-surface').append(video);
  video.controls = false;
  const abort = new AbortController();
  const on = (target, type, callback, extra = {}) => target.addEventListener(type, callback, { ...extra, signal: abort.signal });
  let closeFullWindow = () => {};
  if (!document.fullscreenEnabled && !document.webkitFullscreenEnabled) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = 'videojs-fullwindow';
    control.setAttribute('role', 'button');
    control.setAttribute('aria-label', 'Fullscreen');
    control.title = 'Fullscreen';
    control.innerHTML = icon('fullscreen-enter');
    player.querySelector('media-fullscreen-button').replaceWith(control);
    const dialog = document.createElement('dialog');
    dialog.style.cssText = 'position:fixed;inset:0;margin:0;padding:0;border:0;width:100vw;height:100dvh;max-width:none;max-height:none;background:#000';
    let anchor = null;
    closeFullWindow = () => {
      if (!dialog.open) return;
      if (anchor.parentNode.moveBefore) anchor.parentNode.moveBefore(player, anchor);
      else anchor.before(player);
      anchor.remove();
      dialog.close();
      dialog.remove();
      anchor = null;
      control.setAttribute('aria-label', 'Fullscreen');
      control.title = 'Fullscreen';
      control.innerHTML = icon('fullscreen-enter');
      control.focus();
    };
    on(dialog, 'cancel', event => { event.preventDefault(); closeFullWindow(); });
    on(control, 'click', () => {
      if (dialog.open) return closeFullWindow();
      anchor = document.createComment('camera-player-fullwindow');
      player.before(anchor);
      document.body.append(dialog);
      if (dialog.moveBefore) dialog.moveBefore(player, null);
      else dialog.append(player);
      dialog.showModal();
      control.setAttribute('aria-label', 'Exit fullscreen');
      control.title = 'Exit fullscreen';
      control.innerHTML = icon('fullscreen-exit');
    });
  }
  if (!cached) {
    const intercept = event => {
      if (event.target.closest?.('media-play-button') && (event.type === 'click' || [' ', 'Enter'].includes(event.key))) toggle(event);
    };
    on(player, 'click', intercept, { capture: true });
    on(player, 'keydown', intercept, { capture: true });
  }
  const range = player.querySelector('.camera-seek');
  let dragging = false;
  if (range) {
    range.max = duration;
    on(range, 'pointerdown', () => { dragging = true; });
    on(window, 'pointerup', () => { dragging = false; });
    on(window, 'pointercancel', () => { dragging = false; });
    on(window, 'blur', () => { dragging = false; });
    on(range, 'change', () => seek(Number(range.value)));
  }
  player.updatePosition = time => {
    if (range && !dragging) range.value = time;
    const output = player.querySelector('.camera-time');
    if (output) output.textContent = `${Math.floor(time / 60)}:${String(Math.floor(time % 60)).padStart(2, '0')}`;
  };
  const destroy = player.destroy.bind(player);
  player.destroy = () => {
    closeFullWindow();
    abort.abort();
    destroy();
    player.before(video);
    player.remove();
    if (video.cameraPlayer === player) delete video.cameraPlayer;
  };
  video.cameraPlayer = player;
  return player;
}
