"""O18-O25 fixture regressions. Loopback assets only; no HA or cameras."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / 'custom_components/tuya_recordings/frontend'


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/':
            body, kind = b'<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body></body></html>', 'text/html'
        else:
            source = FRONTEND / path.removeprefix('/tuya_recordings_static/')
            if not source.is_file():
                self.send_error(404)
                return
            body, kind = source.read_bytes(), 'text/javascript'
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def main():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(f'http://127.0.0.1:{server.server_port}/')
            report = page.evaluate("""async () => {
              await import('/tuya_recordings_static/panel.js');
              const check = (v, message) => {if (!v) throw Error(message)};
              const sleep = ms => new Promise(r => setTimeout(r, ms));
              const start = Date.parse('2026-12-01T00:00:00Z') / 1000;
              const clip = n => ({dev_id:'c', date:'2026-12-01',start:start+n,end:start+n+30,duration:30,cached:true,playback_url:'/unused'});
              const base = {entry_id:'a',selected_date:'2026-12-01',time_zone:'UTC',cameras:[{dev_id:'c',clips:[clip(100),clip(200)],dates:['2026-12-01']}]};
              const make = data => {
                sessionStorage.clear();
                const p = document.createElement('tuya-recordings-panel');
                p.afterRender = () => {};
                p.data = structuredClone(data);p.selectedCamera='c';p.selectedDate='2026-12-01';p.selectedAccount='a';
                p._hass = {states:{},callApi:async () => structuredClone(data),connection:{sendMessagePromise:async m => ({path:m.path})}};
                document.body.append(p);return p;
              };
              const idle = make(base);
              await idle.loadData({quiet:true});
              const card = idle.shadowRoot.querySelector('.clip');
              card.focus();
              await idle.loadData({quiet:true});
              check(card === idle.shadowRoot.querySelector('.clip'), 'unchanged card replaced');
              check(idle.shadowRoot.activeElement === card, 'unchanged poll lost focus');
              const stats=document.createElement('template');
              stats.innerHTML=idle.renderStats({cache_only:true,total_bytes:null,storage_stats:{status:'unavailable'}});
              check(stats.content.querySelector('[data-storage-status=unavailable] strong').textContent==='Unavailable','unavailable global storage displayed as zero');
              stats.innerHTML=idle.renderStats({cache_only:true,total_bytes:0,storage_stats:{status:'current'}});
              check(stats.content.querySelector('div[data-storage-status] strong').textContent===idle.formatBytes(0),'real zero storage lost');
              stats.innerHTML=idle.renderStats({cache_only:true,total_bytes:1024,storage_stats:{status:'snapshot',captured_at:'2026-12-01T12:00:00Z'}});
              check(stats.content.querySelector('[data-storage-status=snapshot]').title==='2026-12-01T12:00:00Z' && stats.content.textContent.includes('local storage (snapshot)'),'snapshot status or capture time lost');
              idle.remove();
              const detached = make(base);detached.data=null;
              let finish;let calls=0;
              detached._hass.callApi=async () => {calls++;await new Promise(r => finish=r);return {...structuredClone(base),on_demand:true}};
              const pending=detached.loadData();detached.loadData();detached.remove();finish();await pending;await sleep(20);
              check(calls===1,'detached follow-up');
              const reconnect=make(base);reconnect.data=null;
              let oldFinish;
              reconnect._hass.callApi=()=>new Promise(r=>oldFinish=r);
              const oldLoad=reconnect.loadData();reconnect.remove();
              reconnect._hass.callApi=async()=>structuredClone(base);document.body.append(reconnect);
              await reconnect.loadData();const fresh=reconnect.data;
              oldFinish({...structuredClone(base),entry_id:'obsolete'});await oldLoad;
              check(reconnect.data===fresh && reconnect.selectedAccount==='a','old connection overwrote reconnect');reconnect.remove();
              const markers=make({...base,on_demand:true,day_start:start,day_end:start+86400,cameras:[{...base.cameras[0],playback_mode:'timeline',recording_ranges:[clip(100)],ai_detections:[{start:start+120,ai_code:'person'}]}]});
              markers.afterRender=()=>markers.setupTimeline();markers.selectedClip=clip(100);markers.timelineZoom=64;markers.render();
              markers.updateTimelinePlayhead(start+300);
              const ruler=markers.shadowRoot.querySelector('#recording-timeline');
              const marker=markers.shadowRoot.querySelector('.person-detection-marker');
              markers._hass.callApi=async()=>structuredClone(markers.data);
              await markers.refreshActiveMarkers();
              check(ruler===markers.shadowRoot.querySelector('#recording-timeline') && marker===markers.shadowRoot.querySelector('.person-detection-marker'),'unchanged markers rebuilt');
              markers.shadowRoot.getElementById('timeline-zoom-out').focus();
              markers._hass.callApi=async()=>({...structuredClone(markers.data),cameras:[{...structuredClone(markers.camera),ai_detections:[{start:start+120,ai_code:'person'},{start:start+180,ai_code:'person'}]}]});
              await markers.refreshActiveMarkers();
              check(ruler===markers.shadowRoot.querySelector('#recording-timeline') && markers.shadowRoot.querySelectorAll('.person-detection-marker').length===2,'changed marker rebuilt ruler');
              check(markers.shadowRoot.activeElement?.id==='timeline-zoom-out','marker update lost focus');
              markers.render();check(Math.abs(markers.timeline.getTime()-start-300)<1,'follow reset');
              markers.timeline.expectPlaybackAt(start+500);markers.render();markers.updateTimelinePlayhead(start+150);
              check(Math.abs(markers.timeline.getTime()-start-300)<1,'expected seek lost');markers.remove();
              const route=make({...base,cameras:[{...base.cameras[0],clips:base.cameras[0].clips.map(c=>({...c,cached:false,stream_transport:'native'}))}]});
              route.selectedClip=route.clips[0];await route.signClip(route.selectedClip);route.render();
              const {attachCameraPlayer}=await import('/tuya_recordings_static/camera-player.js');
              const oldVideo=route.shadowRoot.querySelector('video');
              route.disposePlayer=attachCameraPlayer(oldVideo,route.selectedClip,async path=>path,{autoplay:false});
              route.playerVideo=oldVideo;route.playerRevision=route.playbackRevision;
              const previousRevision=route.playbackRevision;
              history.replaceState(null,'','#clip=c:'+ (start+200)+':'+(start+230));
              await route.handleRouteChange();
              await Object.getPrototypeOf(route).afterRender.call(route);
              check(route.selectedClip.start===start+200 && route.playbackRevision>previousRevision
                && route.disposePlayer.snapshot().time===start+200 && route.shadowRoot.querySelector('video')!==oldVideo,'wrong route player');
              route.remove();history.replaceState(null,'','/');
              const scoped=make({...base,scoped:true,cameras:[{...base.cameras[0],clips:[]},{dev_id:'other',clips:[],dates:['2026-12-01']}]});
              const scopeCalls=[];
              scoped._hass.callApi=async(method,path)=>{
                if(method!=='GET') return {};
                scopeCalls.push(path);
                const camera=new URLSearchParams(path.split('?')[1]).get('camera');
                return {...structuredClone(base),scoped:true,cameras:[{dev_id:'c',clips:[],dates:['2026-12-01']},{dev_id:'other',clips:[{...clip(200),dev_id:'other'}],dates:['2026-12-01']}]};
              };
              history.replaceState(null,'','#clip=other:'+(start+200)+':'+(start+230));
              await scoped.handleRouteChange();
              check(scopeCalls.some(path=>path.includes('camera=other') && path.includes('date=2026-12-01')) && scoped.selectedClip?.dev_id==='other','scoped route not fetched');
              scoped.remove();history.replaceState(null,'','/');
              const rapid=make(base);let release;
              rapid._hass.connection.sendMessagePromise=async m=>{if(m.path==='/unused') await new Promise(r=>release=r);return {path:m.path}};
              const first=rapid.openClip(rapid.clips[0],false);await sleep(0);
              rapid.clips[1].playback_url='/second';await rapid.openClip(rapid.clips[1],false);release();await first;
              check(rapid.selectedClip.start===start+200,'late signing replaced newer route');rapid.remove();
              const large=make({...base,cameras:[{...base.cameras[0],clips:Array.from({length:1000},(_,i)=>({...clip(i),thumbnail_url:'/thumb/'+i}))}]});
              let count=0,active=0,peak=0;
              large._hass.connection.sendMessagePromise=async m=>{count++;active++;peak=Math.max(peak,active);await sleep(5);active--;return {path:m.path}};
              await large.signVisibleClips();await sleep(150);
              while (large.pendingSigns.size) await sleep(20);
              check(count>0 && count<100,'whole-day signing: '+count);
              const before=count;await Promise.all(Array.from({length:20},()=>large.signPath('/shared')));
              check(count===before+1,'missing singleflight');
              await Promise.all(Array.from({length:20},(_,i)=>large.signPath('/bounded/'+i)));
              check(peak<=4,'unbounded signing: '+peak);
              large.signedPaths.get(JSON.stringify(['a','/shared'])).expires=0;
              const expired=count;await large.signPath('/shared');check(count===expired+1,'expired path reused');
              large.remove();
              const sizes=[];
              for(const size of [100,1000,10000]) {
                const data={...base,cameras:[{...base.cameras[0],clips:Array.from({length:size},(_,i)=>clip(i))}]};
                const p=make(data);await p.loadData({quiet:true});
                const node=p.shadowRoot.querySelector('.clip');
                const t=performance.now();await p.loadData({quiet:true});
                check(node===p.shadowRoot.querySelector('.clip'),'size '+size+' rebuilt');
                sizes.push({clips:size,unchangedMs:Math.round((performance.now()-t)*100)/100,payloadBytes:JSON.stringify(data).length});p.remove();
              }
              return {unchangedCards:true,focus:true,detachedCalls:calls,reconnect:true,markerIdentity:true,followAndSeek:true,routeTransition:true,scopedRoute:true,rapidSigning:true,viewportSigns:before,peakSigns:peak,singleflight:true,expiry:true,sizes};
            }""")
            requests = []
            page.on('request', lambda req: requests.append(req.url))
            page.evaluate("""async () => {
              await import('/tuya_recordings_static/player-controls.js?v=revision-one');
              await import('/tuya_recordings_static/player-controls.js?v=revision-two');
            }""")
            assert any('videojs.js?v=revision-one' in url for url in requests)
            assert any('videojs.js?v=revision-two' in url for url in requests)
            report['vendorRevisions'] = 2
            for cached in (False, True):
                context = browser.new_context(viewport={'width': 320, 'height': 700}, is_mobile=True, has_touch=True)
                touch = context.new_page()
                touch.goto(f'http://127.0.0.1:{server.server_port}/')
                geometry = touch.evaluate("""async cached => {
                  const {createPlayerControls}=await import('/tuya_recordings_static/player-controls.js');
                  const host=document.createElement('div');host.style.cssText='width:286px;height:180px;position:relative';
                  host.innerHTML='<video></video>';document.body.append(host);
                  const p=createPlayerControls(host.firstChild,{continuous:false,cached,duration:99999,toggle:()=>{},seek:()=>{}});
                  p.updatePosition(60000);await new Promise(r=>setTimeout(r,100));
                  const box=p.querySelector('.videojs-controls').getBoundingClientRect();
                  const children=[...p.querySelector('.videojs-controls').children].filter(n=>getComputedStyle(n).display!=='none').map(n=>n.getBoundingClientRect());
                  if(children.some(r=>r.left<box.left-1 || r.right>box.right+1 || r.bottom>box.bottom+1)) throw Error('touch control clipped');
                  if([...p.querySelectorAll('[role=button]')].some(n=>n.getBoundingClientRect().width<44)) throw Error('small touch target');
                  return {width:box.width,scroll:p.querySelector('.videojs-controls').scrollWidth,coarse:matchMedia('(pointer:coarse)').matches};
                }""", cached)
                assert geometry['coarse'] and geometry['scroll'] <= 287, geometry
                if os.environ.get('TUYA_TEST_ARTIFACTS'):
                    artifacts = Path(os.environ['TUYA_TEST_ARTIFACTS'])
                    artifacts.mkdir(parents=True, exist_ok=True)
                    touch.screenshot(path=str(artifacts / f'touch-cached-{cached}.png'))
                context.close()
            print(json.dumps(report, sort_keys=True))
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == '__main__':
    main()
