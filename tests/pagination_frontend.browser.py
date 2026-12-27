"""Bounded clip DOM and same-document vendor reload; local generated media only."""
import json
import os
import re
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / 'custom_components/tuya_recordings/frontend'


def main():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = Path(temporary) / 'fixture.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=160x90:rate=10:duration=60', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-y', str(fixture)], check=True, timeout=30)
        media = fixture.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split('?')[0]
                content_range = None
                if path == '/fixture.mp4':
                    body, mime = media, 'video/mp4'
                    requested = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers.get('Range', ''))
                    if requested:
                        first = int(requested[1])
                        last = min(len(media) - 1, int(requested[2]) if requested[2] else len(media) - 1)
                        body = media[first:last + 1]
                        content_range = f'bytes {first}-{last}/{len(media)}'
                elif path.startswith('/thumb/'):
                    self.send_response(204)
                    self.end_headers()
                    return
                elif path.startswith('/tuya_recordings_static/'):
                    source = FRONTEND / path.removeprefix('/tuya_recordings_static/')
                    body, mime = source.read_bytes(), 'text/javascript'
                else:
                    body, mime = b'<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body></body></html>', 'text/html'
                self.send_response(206 if content_range else 200)
                if path == '/fixture.mp4':
                    self.send_header('Accept-Ranges', 'bytes')
                if content_range:
                    self.send_header('Content-Range', content_range)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                report = page.evaluate("""async () => {
                  await import('/tuya_recordings_static/panel.js');
                  const check=(v,m)=>{if(!v)throw Error(m)};
                  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
                  const wait=async predicate=>{const end=performance.now()+8000;while(!predicate()){if(performance.now()>end)throw Error('wait timeout');await sleep(10)}};
                  const day='2026-12-01',secondDay='2026-12-02',start=Date.parse(day+'T00:00:00Z')/1000;
                  const clip=(i,camera='c',date=day)=>({dev_id:camera,date,start:Date.parse(date+'T00:00:00Z')/1000+i*2,end:Date.parse(date+'T00:00:00Z')/1000+i*2+60,duration:60,cached:true,playback_url:'/fixture.mp4',thumbnail_url:'/thumb/'+camera+'/'+date+'/'+i});
                  let activeSigns=0,peakSigns=0,signs=0;
                  const make=size=>{
                    sessionStorage.clear();const p=document.createElement('tuya-recordings-panel');
                    const catalog=[{dev_id:'c',dates:[secondDay,day],clips:[...Array.from({length:size},(_,i)=>clip(i)),...Array.from({length:120},(_,i)=>clip(i,'c',secondDay))]},
                      {dev_id:'other',dates:[secondDay,day],clips:[...Array.from({length:120},(_,i)=>clip(i,'other',day)),...Array.from({length:120},(_,i)=>clip(i,'other',secondDay))]}];
                    const response=(camera,date)=>({entry_id:'a',time_zone:'UTC',scoped:true,scope:{camera,date},selected_date:date,cameras:catalog.map(c=>({...c,clips:c.dev_id===camera?c.clips.filter(v=>v.date===date):[]}))});
                    p.data=response('c',day);p.selectedAccount='a';p.selectedCamera='c';p.selectedDate=day;
                    p._hass={states:{},callApi:async(method,path)=>{if(method!=='GET')return {};const q=new URLSearchParams(path.split('?')[1]);return response(q.get('camera'),q.get('date'))},connection:{sendMessagePromise:async m=>{signs++;activeSigns++;peakSigns=Math.max(peakSigns,activeSigns);await sleep(5);activeSigns--;return {path:m.path}}}};
                    document.body.append(p);return p;
                  };
                  const bounds=p=>{
                    const pageCards=[...p.shadowRoot.querySelectorAll('[data-clip-page] > .clip')];
                    check(pageCards.length<=100 && p.shadowRoot.querySelectorAll('.clip').length<=101,'unbounded DOM');
                    return pageCards;
                  };
                  const cases=[];
                  for(const size of [1000,10000]){
                    const p=make(size),seen=new Set();
                    const pages=size/100;
                    for(let i=0;i<pages;i++){
                      check(p.clipPage()===i,'page mismatch');
                      bounds(p).forEach(n=>seen.add(n.dataset.start));
                      const next=p.shadowRoot.querySelector('[data-pagination=top] [data-clip-page-action=next]');
                      check(next.disabled===(i===pages-1),'next boundary');
                      if(i<pages-1)next.click();
                    }
                    check(seen.size===size,'inaccessible recordings');
                    const last=p.clips.at(-1);p.shadowRoot.querySelector('[data-clip-page] > .clip:last-child').click();
                    await wait(()=>p.disposePlayer && p.selectedClip?.start===last.start && !p.playerVideo.paused && p.playerVideo.currentTime>0);
                    const video=p.playerVideo,controller=p.disposePlayer,selected=p.selectedClip;
                    let disconnected=0;const player=video.cameraPlayer;const disconnect=player.disconnectedCallback?.bind(player);
                    player.disconnectedCallback=()=>{disconnected++;disconnect?.()};
                    const retained=()=>{bounds(p);check(p.playerVideo===video && p.disposePlayer===controller && p.selectedClip===selected && video.isConnected && !video.paused && disconnected===0,'playback not retained')};
                    p.shadowRoot.querySelector('[data-pagination=top] [data-clip-page-action=first]').click();retained();
                    const input=p.shadowRoot.querySelector('[data-clip-page-number]');input.value='3';input.dispatchEvent(new Event('change'));retained();check(p.clipPage()===2,'page input');
                    p.shadowRoot.getElementById('refresh').click();await wait(()=>!p.loading);retained();check(p.clipPage()===2,'refresh reset page');
                    const change=(id,value)=>{const c=p.shadowRoot.getElementById(id);c.value=value;c.dispatchEvent(new Event('change'))};
                    change('date',secondDay);await wait(()=>!p.loading);retained();check(p.clipPage()===0,'date inherited old page');
                    change('date',day);await wait(()=>!p.loading);retained();check(p.clipPage()===2,'date page not restored');
                    change('camera','other');await wait(()=>!p.loading);retained();check(p.clipPage()===0,'camera inherited old page');
                    change('camera','c');await wait(()=>!p.loading);change('date',day);await wait(()=>!p.loading);retained();check(p.clipPage()===2,'camera page not restored');
                    history.replaceState(null,'','#clip=c:'+last.start+':'+last.end);await p.handleRouteChange();
                    check(p.clipPage()===pages-1 && bounds(p).some(n=>Number(n.dataset.start)===last.start),'route did not reveal later page');
                    history.replaceState(null,'','/');
                    await wait(()=>p.pendingSigns.size===0);check(peakSigns<=4,'signing exceeds four');
                    cases.push({clips:size,pages,accessible:seen.size,pageCards:bounds(p).length,maxTotalCards:101,retainedPlayer:true});p.remove();
                  }
                  const duplicates=[],originalDefine=customElements.define;
                  customElements.define=function(name,...args){if(this.get(name))duplicates.push(name);return originalDefine.call(this,name,...args)};
                  const revisions=[];
                  try{
                    for(const revision of ['hot-one','hot-two']){
                      const {createPlayerControls}=await import('/tuya_recordings_static/player-controls.js?v='+revision);
                      for(const cached of [true,false]){
                        const host=document.createElement('div');host.style.cssText='width:360px;height:240px;position:relative';
                        const video=document.createElement('video');video.src='/fixture.mp4';video.muted=true;host.append(video);document.body.append(host);
                        let toggles=0,seeks=0;
                        const controls=createPlayerControls(video,{cached,continuous:false,duration:60,toggle:event=>{event.preventDefault();event.stopPropagation();toggles++;video.paused?video.play():video.pause()},seek:value=>{seeks++;video.currentTime=value}});
                        await wait(()=>video.readyState>=1);await sleep(30);
                        controls.querySelector('media-play-button').click();await wait(()=>!video.paused && video.currentTime>0);
                        controls.querySelector('media-play-button').click();await wait(()=>video.paused);
                        const muted=video.muted;controls.querySelector('media-mute-button').click();await wait(()=>video.muted!==muted);
                        if(cached){
                          const slider=controls.querySelector('media-time-slider media-slider-thumb');slider.focus();slider.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',code:'ArrowRight',bubbles:true,composed:true}));
                          await sleep(100);check(video.currentTime>=1,JSON.stringify({revision,time:video.currentTime,duration:video.duration,seekable:video.seekable.length,seekEnd:video.seekable.length?video.seekable.end(0):null,slider:slider.parentElement.outerHTML}));
                        }else{
                          const range=controls.querySelector('.camera-seek');range.value='2';range.dispatchEvent(new Event('change'));await wait(()=>video.currentTime>=2);check(toggles===2 && seeks===1,'native callbacks broken');
                        }
                        controls.destroy();check(video.isConnected && !host.querySelector('video-player'),'control teardown');video.removeAttribute('src');video.load();host.remove();
                      }
                      revisions.push(revision);
                    }
                  }finally{customElements.define=originalDefine}
                  check(duplicates.length===0,'duplicate component registration: '+duplicates);
                  return {pagination:cases,peakSigns,signs,sameDocumentRevisions:revisions,instances:4,duplicateDefinitions:duplicates.length,playPauseMuteSeek:true};
                }""")
                assert not errors, errors
                if os.environ.get('TUYA_TEST_ARTIFACTS'):
                    target = Path(os.environ['TUYA_TEST_ARTIFACTS'])
                    target.mkdir(parents=True, exist_ok=True)
                    (target / 'pagination-hot-revision.json').write_text(json.dumps(report, indent=2))
                print(json.dumps(report, sort_keys=True))
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    main()
