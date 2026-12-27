import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

// Execute the production replacement function against controlled MSE boundaries.
const source = await readFile(new URL('../custom_components/tuya_recordings/frontend/camera-player.js', import.meta.url), 'utf8');
const body = source.slice(source.indexOf('    const createMediaPipeline = async (mime) => {'), source.indexOf('    const reader = response.body.getReader();'));
for (const mode of ['success', 'abort', 'buffer-error', 'stale']) {
  const allocated = new Set(['old']);
  const revoked = new Set();
  let next = 0;
  const URL = {createObjectURL: () => {const url = `new-${++next}`; allocated.add(url); return url;}, revokeObjectURL: url => revoked.add(url)};
  class MediaSourceType {
    addSourceBuffer() {if (mode === 'buffer-error') throw Error('buffer'); return {};}
  }
  const factory = new Function('URL', 'MediaSourceType', 'once', 'video', 'mode', `
    let frameConfirmationTimer=null, frameConfirmationTimerEpoch=-1,mediaEpoch=0;
    const cancelFrameConfirmation=()=>{};
    let streamObjectUrl='old',disposed=false,request=1,revision=mode==='stale'?2:1;
    let mediaSource,sourceBuffer;const signal={};
    ${body}
    return {run:createMediaPipeline,release:()=>{if(streamObjectUrl)URL.revokeObjectURL(streamObjectUrl);streamObjectUrl='';}};
  `);
  const pipeline = factory(URL, MediaSourceType, async () => {if (mode === 'abort') throw Error('abort');}, {load() {}}, mode);
  for (let i=0;i<100;i++) {
    if (mode === 'abort' || mode === 'buffer-error') await assert.rejects(pipeline.run('video/mp4'));
    else await pipeline.run('video/mp4');
  }
  pipeline.release();
  assert.deepEqual(revoked, allocated, `${mode}: every allocated URL must be released`);
}
console.log('MSE URL accounting: success/abort/addSourceBuffer-error/stale x100 passed');

globalThis.HTMLElement = class {};
let Panel;
globalThis.customElements = {get: () => undefined, define: (_name, klass) => {Panel=klass;}};
const panelSource = await readFile(new URL('../custom_components/tuya_recordings/frontend/panel.js', import.meta.url));
await import(`data:text/javascript;base64,${panelSource.toString('base64')}`);
const panel = Object.assign(Object.create(Panel.prototype), {
  selectedAccount:'a',signedPaths:new Map(),pendingSigns:new Map(),signWaiters:[],activeSigns:0,
  isConnected:true,connectionGeneration:1,
});
const completions=[];
let requests=0;
panel._hass={connection:{sendMessagePromise: () => {requests++; return new Promise(resolve=>completions.push(resolve));}}};
const originalTimeout=globalThis.setTimeout, originalClear=globalThis.clearTimeout;
const timers=[];
globalThis.setTimeout = callback => {timers.push(callback);return timers.length;};
globalThis.clearTimeout = () => {};
try {
  const tasks=Array.from({length:5},(_,i)=>panel.signPath('/timeout/'+i).catch(error=>error.message));
  assert.equal(requests,4);
  timers.splice(0).forEach(callback=>callback());
  await Promise.all(tasks.slice(0,4));
  assert.equal(requests,4,'timeouts must not release still-active HA request slots');
  panel.isConnected=false;panel.connectionGeneration++;
  completions.splice(0).forEach(resolve=>resolve({path:'/signed'}));
  await Promise.all(tasks);
  assert.equal(requests,4,'queued work must not start after disconnect');
  assert.equal(panel.activeSigns,0);
} finally {
  globalThis.setTimeout=originalTimeout;globalThis.clearTimeout=originalClear;
}
console.log('Signing timeout slots and detached queued work passed');
