"""Exercise frontend navigation against the real scoped response builder."""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright
from custom_components.tuya_recordings.http import build_panel_data
from test_panel_data import FakeClient


def test_scoped_frontend_initial_camera_date_and_route(tmp_path):
    client = FakeClient(tmp_path)
    start = 1796083200
    index = {'cameras': [
        {'devId': camera, 'name': camera, 'online': True, 'clips': [
            {'start': start + offset, 'end': start + offset + 30, 'date': date}
            for offset, date in [(100, '2026-12-01'), (86500, '2026-12-02')]
        ]} for camera in ['c', 'other']
    ]}
    fixture = tmp_path / 'fixture.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc=size=160x90:rate=10:duration=3', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-y', str(fixture)],
                   check=True, timeout=30)
    for camera in index['cameras']:
        for clip in camera['clips']:
            target = client.clip_path(camera['devId'], clip['start'], clip['end'])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(fixture, target)
    frontend = Path(__file__).resolve().parents[1] / 'custom_components/tuya_recordings/frontend'
    calls = []
    responses = []
    cold_index = deepcopy(index)
    for number in range(10000):
        date = datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=number // 100, seconds=number % 100 * 60)
        first = int(date.timestamp())
        cold_index['cameras'][0]['clips'].append({'start': first, 'end': first + 30, 'date': date.date().isoformat()})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            if path.path in ('/panel', '/cold-panel'):
                params = parse_qs(path.query)
                camera, date = params.get('camera', [None])[0], params.get('date', [None])[0]
                calls.append((camera, date))
                catalog = cold_index if path.path == '/cold-panel' else index
                response_camera = camera or (catalog['cameras'][0]['devId'] if date else None)
                data = build_panel_data(client, catalog, selected_camera=response_camera, selected_date=date)
                data['time_zone'] = 'UTC'
                responses.append({'scoped': data['scoped'], 'scope': data['scope'], 'clips': sum(len(c['clips']) for c in data['cameras'])})
                body, mime = json.dumps(data).encode(), 'application/json'
            elif path.path.startswith('/tuya_recordings_static/'):
                source = frontend / path.path.removeprefix('/tuya_recordings_static/')
                body, mime = source.read_bytes(), 'text/javascript'
            elif path.path.startswith('/api/tuya_recordings/play/'):
                camera, first, last = path.path.split('/')[-3:]
                body, mime = client.clip_path(camera, int(first), int(last)).read_bytes(), 'video/mp4'
            else:
                body, mime = b'<html><body></body></html>', 'text/html'
            self.send_response(200)
            self.send_header('Content-Type', mime)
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

            def wait_player(camera, epoch):
                try:
                    page.wait_for_function(f"!panel.loading && panel.selectedClip?.dev_id==={json.dumps(camera)} && panel.disposePlayer?.snapshot?.().time === {epoch}", timeout=10000)
                except Exception as error:
                    state = page.evaluate("({camera:panel.selectedCamera,date:panel.selectedDate,clip:panel.selectedClip,snapshot:panel.disposePlayer?.snapshot?.(),loading:panel.loading,revision:panel.playbackRevision,playerRevision:panel.playerRevision,pending:panel.pendingDataLoad,error:panel.error,video:panel.playerVideo && {connected:panel.playerVideo.isConnected,src:panel.playerVideo.src,time:panel.playerVideo.currentTime,paused:panel.playerVideo.paused}})")
                    raise AssertionError((state, calls, errors)) from error
            page.goto(f'http://127.0.0.1:{server.server_port}/')
            page.evaluate("""async () => {
              sessionStorage.clear();await import('/tuya_recordings_static/panel.js');
              const p=window.coldPanel=document.createElement('tuya-recordings-panel');
              p._hass={states:{},callApi:async(method,path)=>method==='GET' ? (await fetch('/cold-panel?'+path.split('?')[1])).json() : {},connection:{sendMessagePromise:async m=>({path:m.path})}};
              document.body.append(p);await p.loadData();
            }""")
            assert calls[0][0] is None and calls[0][1], calls
            assert responses[0]['scoped'] and responses[0]['clips'] <= 100, responses
            assert page.evaluate("coldPanel.data.scoped && coldPanel.data.scope.camera==='c' && coldPanel.selectedDate==='2026-12-02'")
            assert page.evaluate('coldPanel.clips.length') == 1
            assert page.evaluate('coldPanel.camera.dates.length') == 102
            page.evaluate('coldPanel.remove();sessionStorage.clear()')
            calls.clear()
            responses.clear()
            page.goto(f'http://127.0.0.1:{server.server_port}/#clip=other:{start+100}:{start+130}')
            page.evaluate("""async () => {
              await import('/tuya_recordings_static/panel.js');
              const p=window.panel=document.createElement('tuya-recordings-panel');
              p._hass={states:{},callApi:async(method,path)=>method==='GET' ? (await fetch('/panel?'+path.split('?')[1])).json() : {},connection:{sendMessagePromise:async m=>({path:m.path})}};
              document.body.append(p);await p.loadData();
            }""")
            assert page.evaluate('panel.data.scoped') is True
            assert len(calls) == 2
            assert calls[-1] == ('other', '2026-12-01')
            wait_player('other', start+100)
            assert page.evaluate("panel.selectedClip.dev_id==='other' && panel.playerVideo.isConnected")
            assert page.evaluate('panel.clips.length') == 1
            assert page.evaluate("panel.data.cameras.find(c=>c.dev_id!==panel.selectedCamera).clips.length") == 0
            assert page.evaluate("panel.data.cameras.every(c=>JSON.stringify(c.dates)===JSON.stringify(['2026-12-02','2026-12-01']))")
            page.evaluate("history.replaceState(null,'','/')")
            page.locator('tuya-recordings-panel #camera').select_option('c')
            page.wait_for_function("!panel.loading && panel.selectedCamera==='c' && panel.data.scope.camera==='c'")
            page.locator('tuya-recordings-panel #date').select_option('2026-12-01')
            page.wait_for_function("!panel.loading && panel.data.scope.date==='2026-12-01'")
            page.evaluate("""start => {
              location.hash='clip=other:'+(start+86500)+':'+(start+86530);
            }""", start)
            wait_player('other', start+86500)
            assert calls[-1] == ('other', '2026-12-02')
            page.evaluate("""start => {
              history.pushState(null,'','#clip=c:'+(start+100)+':'+(start+130));
              window.dispatchEvent(new PopStateEvent('popstate'));
            }""", start)
            wait_player('c', start+100)
            assert calls[-1] == ('c', '2026-12-01')
            state = page.evaluate("({selected:panel.selectedClip,camera:panel.selectedCamera,date:panel.selectedDate,scope:panel.data.scope,error:panel.error,clips:panel.clips})")
            assert state['selected'] and state['selected']['dev_id'] == 'c' and state['selected']['date'] == '2026-12-01', (state, calls)
            assert page.evaluate("panel.shadowRoot.textContent.includes('saved clips (selected day)')")
            assert page.evaluate("panel.data.stats.scope==='camera_day' && panel.data.stats.ready_clips===1 && panel.shadowRoot.textContent.includes('local storage')")
            assert page.evaluate("panel.data.cameras.every(c=>c.dates.length===2)")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
