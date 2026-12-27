import yt_dlp
import time
import random
import re
import os
import json
import subprocess
from collections import Counter
from datetime import datetime, timezone

import requests

EXPIRE_RE = re.compile(r'[?&/]expire[=/](\d{10})')
MIN_CARRY_SECONDS = 1800   # carry a previous URL only if it has >=30 min of life left

# Per channel: try android/ios first (what has worked for months), then let yt-dlp pick its
# own default clients (web/tv; needs deno + yt-dlp-ejs installed by the workflow).
CLIENT_CHAIN = [
    ('android,ios', ['android', 'ios']),
    ('yt-dlp default', None),
]

# Retry rounds for channels that failed round 1:
#   round 2 = new Cloudflare WARP IP (only if at least this many look blocked)
#   round 3 = residential proxy from the YT_PROXY secret (if set)
ROTATE_IF_FAILED_AT_LEAST = 3
MAX_RUNTIME = 33 * 60          # don't start more retries after this many seconds
PROXY_TRIES_PER_CHANNEL = 2    # different proxies tried per channel in round 3

# Errors that mean "channel isn't live right now" - retrying from another IP won't help
NOT_LIVE_HINTS = ('not currently live', 'will begin', 'premieres in', 'does not exist',
                  'http error 404', 'has ended', 'is offline')

# Country-locked streams: YouTube locks some channels' links (gcr=XX) to the country it thinks
# the fetching IP is in. Only accept links your viewers can play. Override with GCR_OK env (e.g. "us,ca").
GCR_OK = {c.strip().lower() for c in os.environ.get('GCR_OK', 'us').split(',') if c.strip()}
GCR_RE = re.compile(r'[/&?]gcr[=/]([a-zA-Z]{2})')
GEO_ERR = 'locked to country'
MAX_ROTATIONS = 3              # new WARP IPs to try while channels stay locked to the wrong country

ERRORS_FILE = 'last_errors.json'
HISTORY_FILE = 'error_history.log'
HISTORY_KEEP = 300
NAMES_FILE = 'source_names.json'   # source URL -> channel name (kept so failures show names)

PROXIES = []

# Cloudflare WARP runs as a LOCAL HTTP proxy (wireproxy, started by the workflow's up.sh).
# Only yt-dlp traffic goes through it - the runner's own connection to GitHub is never touched.
WARP_URL = os.environ.get('WARP_PROXY_URL', 'http://127.0.0.1:40001')


def load_proxies():
    """YT_PROXY secret: one or more proxies, separated by newlines/commas.
    Accepts http://user:pass@host:port, socks5://..., or host:port:user:pass."""
    out = []
    for p in re.split(r'[\n,;]+', os.environ.get('YT_PROXY', '')):
        p = p.strip()
        if not p:
            continue
        if '://' not in p:
            parts = p.split(':')
            if len(parts) == 4:
                p = f'http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}'
            elif len(parts) == 2:
                p = f'http://{p}'
        out.append(p)
        # hide from Actions logs (the repo is public)
        print(f'::add-mask::{p}')
        m = re.match(r'^\w+://([^@/]+)@', p)
        if m:
            print(f'::add-mask::{m.group(1)}')
    return out


def sanitize(text):
    """Never let proxy credentials reach logs or committed files."""
    text = str(text)
    for p in PROXIES:
        text = text.replace(p, '<proxy>')
    return re.sub(r'(\w+://)[^/\s@]+@', r'\1<creds>@', text)


def exit_info(proxy=None):
    """Which IP/country YouTube sees us from."""
    try:
        r = requests.get('https://www.cloudflare.com/cdn-cgi/trace', timeout=12,
                         proxies={'http': proxy, 'https': proxy} if proxy else None)
        d = dict(l.split('=', 1) for l in r.text.splitlines() if '=' in l)
        return {'ip': d.get('ip'), 'loc': d.get('loc'), 'warp': d.get('warp')}
    except Exception as e:
        return {'error': sanitize(e)[:150]}


def gcr_of(url):
    m = GCR_RE.search(url or '')
    return m.group(1).lower() if m else None


def handle_of(url):
    m = re.search(r'@([^/]+)', url) or re.search(r'/live/([^/?]+)', url)
    return m.group(1) if m else url


class YouTubePlaylistGenerator:
    def __init__(self, cookies_file='cookies.txt'):
        self.cookies_file = cookies_file
        self.cache_file = '.channel_cache.json'
        self.channels_dir = 'channels'
        self.last_error = ''
        self.load_cache()
        if not os.path.exists(self.channels_dir):
            os.makedirs(self.channels_dir)

    def load_cache(self):
        try:
            with open(self.cache_file, 'r') as f:
                self.cache = json.load(f)
        except:
            self.cache = {'channels': {}}

    def save_cache(self):
        with open(self.cache_file, 'w') as f:
            json.dump(self.cache, f)

    def safe_filename(self, name):
        safe = re.sub(r'[^\w\s-]', '', name).strip()
        safe = re.sub(r'[-\s]+', '_', safe)
        return safe.lower()

    def parse_playlist(self, path):
        """Previous playlist -> {tvg_name: {'extinf','url','expire'}} (live googlevideo links only)."""
        entries = {}
        if not os.path.exists(path):
            return entries
        try:
            with open(path, 'r', encoding='utf-8') as f:
                lines = [l.rstrip('\n') for l in f]
        except Exception:
            return entries
        for i, line in enumerate(lines):
            if line.startswith('#EXTINF') and 'tvg-name="' in line:
                m = re.search(r'tvg-name="([^"]+)"', line)
                if not m:
                    continue
                for j in range(i + 1, min(i + 3, len(lines))):
                    u = lines[j].strip()
                    if u.startswith('http'):
                        # skip video-only links (no audio) - never carry a silent stream forward
                        cc = gcr_of(u)
                        if ('manifest.googlevideo.com' in u and not ('/hls_playlist/' in u and 'sgoap' not in u)
                                and not (cc and cc not in GCR_OK)):
                            em = EXPIRE_RE.search(u)
                            entries[m.group(1)] = {
                                'extinf': line,
                                'url': u,
                                'expire': int(em.group(1)) if em else 0
                            }
                        break
        return entries

    def get_stream_info(self, url, clients=None, proxy=None):
        """clients=None -> yt-dlp's own default client choice (needs deno + yt-dlp-ejs)."""
        self.last_error = ''
        ydl_opts = {
            'quiet': False,
            'no_warnings': False,
            'socket_timeout': 30,
            'playlistreverse': False,
            'playlist_items': '1',
            'retries': 5,
            'extractor_args': {
                'youtube': {
                    'live_from_start': True,
                    'skip': ['webpage', 'configs']
                }
            },
            'geo_bypass': True,
            'headers': {
                'X-Forwarded-For': f'{random.randint(1,255)}.{random.randint(1,255)}.{random.randint(1,255)}.{random.randint(1,255)}',
                'Accept-Language': 'en-US,en;q=0.9',
                'Origin': 'https://www.youtube.com',
                'Referer': 'https://www.youtube.com/',
            },
        }

        if clients:
            ydl_opts['extractor_args']['youtube']['player_client'] = clients
        else:
            # default clients need the webpage/config fetch - don't skip it
            ydl_opts['extractor_args']['youtube'].pop('skip', None)
        if proxy:
            ydl_opts['proxy'] = proxy

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)

                if not info:
                    print(f"  ⚫ No info returned")
                    self.last_error = 'no info returned'
                    return None

                video_id = info.get('id', '')
                channel_id = info.get('channel_id', video_id)
                channel_name = info.get('channel', info.get('uploader', 'Unknown'))
                clean_name = re.sub(r'[^\w\s-]', '', channel_name).strip()
                title = info.get('title', 'Unknown')
                channel_url = info.get('channel_url', url)

                live_status = info.get('live_status', '')
                is_live = live_status in ['is_live', 'is_upcoming', 'live'] or info.get('is_live') or info.get('was_live')

                formats = info.get('formats', [])
                print(f"  ℹ️ live_status={live_status} formats={len(formats)}")

                if formats and not is_live:
                    is_live = True
                    print(f"  ⚠️ Has formats, treating as live")

                hls = [
                    f for f in formats
                    if f.get('height') and f.get('url') and f.get('vcodec') != 'none'
                    and str(f.get('protocol', '')).startswith('m3u8')
                ]
                # Muxed = video WITH audio (android/ios itags 91-96/300/301 carry 'sgoap' = the audio part).
                # Web/tv clients often return video-only HLS (itags 229-232/269-270/311-312) - no sound.
                muxed = [f for f in hls if f.get('acodec') not in (None, 'none') or 'sgoap' in f['url']]
                hls.sort(key=lambda f: (f.get('height', 0), f.get('fps', 0)), reverse=True)
                muxed.sort(key=lambda f: (f.get('height', 0), f.get('fps', 0)), reverse=True)

                streams = {}
                if muxed:
                    print(f"  ✅ Found {len(muxed)} formats with audio, best: {muxed[0].get('height',0)}p")
                    hd = [f for f in muxed if f.get('height', 0) >= 720]
                    if hd:
                        streams['hd'] = {'url': hd[0]['url'], 'height': hd[0].get('height', 0), 'quality_tag': f"{hd[0].get('height',0)}p"}
                    mobile = [f for f in muxed if 0 < f.get('height', 0) <= 480]
                    if mobile:
                        streams['mobile'] = {'url': mobile[0]['url'], 'height': mobile[0].get('height', 0), 'quality_tag': f"{mobile[0].get('height',0)}p"}
                    if not streams:
                        streams['main'] = {'url': muxed[0]['url'], 'height': muxed[0].get('height', 0), 'quality_tag': f"{muxed[0].get('height',0)}p"}
                else:
                    # No muxed stream: use the MASTER playlist - it lists the video variants plus the
                    # separate audio track, and the player joins them (so there IS sound).
                    master = next((f.get('manifest_url') for f in hls if f.get('manifest_url')), None) or info.get('manifest_url')
                    if hls and master and 'manifest.googlevideo.com' in master:
                        h = hls[0].get('height', 0)
                        print(f"  ✅ No muxed stream - using master playlist (video + separate audio), best: {h}p")
                        streams['main'] = {'url': master, 'height': h, 'quality_tag': f"{h}p"}

                bad_cc = {gcr_of(st['url']) for st in streams.values()} - {None} - GCR_OK
                if bad_cc:
                    cc = '/'.join(sorted(bad_cc)).upper()
                    ok = '/'.join(sorted(GCR_OK)).upper()
                    print(f"  🌍 Link {GEO_ERR} {cc} (YouTube places this IP in {cc}) - not playable for {ok} viewers")
                    self.last_error = f'stream {GEO_ERR} {cc} - YouTube placed this IP in {cc}; viewers need {ok}'
                    return {
                        'status': 'offline',
                        'video_id': video_id,
                        'channel_id': channel_id,
                        'name': clean_name,
                        'title': title,
                        'channel_url': channel_url,
                        'is_live': False,
                    }

                if not streams:
                    print(f"  ⚫ No playable formats with audio")
                    self.last_error = (f'only video-only HLS formats, no audio (live_status={live_status or "?"}, formats={len(formats)})'
                                       if hls else f'no HLS formats returned (live_status={live_status or "?"}, formats={len(formats)})')
                    return {
                        'status': 'offline',
                        'video_id': video_id,
                        'channel_id': channel_id,
                        'name': clean_name,
                        'title': title,
                        'channel_url': channel_url,
                        'is_live': False,
                    }

                self.cache['channels'][channel_id] = {
                    'name': channel_name,
                    'video_id': video_id,
                    'last_seen': datetime.now().isoformat()
                }

                return {
                    'status': 'live',
                    'video_id': video_id,
                    'channel_id': channel_id,
                    'name': clean_name,
                    'title': title,
                    'channel_url': channel_url,
                    'streams': streams,
                    'is_live': is_live,
                }

        except Exception as e:
            msg = sanitize(e)
            self.last_error = msg[:300]
            print(f"  ❌ Error: {msg[:200]}")
            return None

    def generate_playlists(self, channels_data, n_sources):
        now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        now_ts = int(time.time())

        files = ['streams.m3u8', 'streams_hd.m3u8', 'streams_mobile.m3u8', 'streams_audio.m3u8']
        # Parse the PREVIOUS playlists before overwriting - this is the carry-forward source
        prev = {fn: self.parse_playlist(fn) for fn in files}

        live_entries = {fn: [] for fn in files}
        live_names = set()
        offline_list = []

        for ch in channels_data:
            name = ch.get('name', 'Unknown')
            channel_id = ch.get('channel_id', '')
            video_id = ch.get('video_id', '')

            if ch.get('status') == 'live':
                streams = ch.get('streams', {})
                main_stream = streams.get('hd') or next(iter(streams.values()), None)
                mobile_stream = streams.get('mobile')

                if not main_stream:
                    offline_list.append((name, channel_id, f"https://www.youtube.com/watch?v={video_id}"))
                    continue

                live_names.add(name)
                qtag = main_stream.get('quality_tag', 'Auto')
                live_entries['streams.m3u8'].append((f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" group-title="Live",{name} [{qtag}] 🔴', main_stream['url']))
                live_entries['streams_hd.m3u8'].append((f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" group-title="HD",{name} [HD]', main_stream['url']))
                live_entries['streams_mobile.m3u8'].append((f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" group-title="Mobile",{name} [Mobile]', (mobile_stream or main_stream)['url']))
                live_entries['streams_audio.m3u8'].append((f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" group-title="Audio",{name} [Audio]', main_stream['url']))

                safe = self.safe_filename(name)
                with open(f"{self.channels_dir}/{safe}.m3u8", 'w', encoding='utf-8') as f:
                    f.write(f"#EXTM3U\n# {name}\n# Generated: {now_utc}\n\n")
                    f.write(f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}",{name} [{qtag}] 🔴 LIVE\n')
                    f.write(main_stream['url'] + "\n")
            else:
                fallback = f"https://www.youtube.com/watch?v={video_id}" if video_id else ch.get('channel_url', '')
                offline_list.append((name, channel_id, fallback))

        carried_main = 0
        carried_list = []

        for fn in files:
            body = []
            for extinf, url in live_entries[fn]:
                body += [extinf, url, ""]

            # CARRY-FORWARD: any previous entry not refreshed this run keeps playing
            # on its old URL as long as that URL still has >=30 min of life left.
            carried_names = set()
            for name, e in prev[fn].items():
                if name in live_names:
                    continue
                if e['expire'] - now_ts >= MIN_CARRY_SECONDS:
                    body += [e['extinf'], e['url'], ""]
                    carried_names.add(name)

            if fn == 'streams.m3u8':
                carried_main = len(carried_names)
                carried_list = sorted(carried_names)

            written_offline = 0
            for name, cid, fb in offline_list:
                if name in carried_names:
                    continue
                body += [f'#EXTINF:-1 tvg-id="{cid}" tvg-name="{name}" group-title="Offline",{name} [Offline]', fb, ""]
                written_offline += 1

            total = len(live_entries[fn]) + len(carried_names) + written_offline
            header = ["#EXTM3U", "#EXT-X-VERSION:3", f"# Generated: {now_utc}", f"# Total channels: {total}", ""]
            with open(fn, 'w', encoding='utf-8') as f:
                f.write('\n'.join(header + body))
            print(f"✅ {fn} ({total} entries)")

        if carried_main:
            print(f"♻️ Carried {carried_main} channel(s) on still-valid previous URLs: {', '.join(carried_list)}")

        live_count = len(live_names)
        offline_count = len(offline_list)
        errors = max(0, n_sources - len(channels_data))

        with open('stats.json', 'w') as f:
            json.dump({
                'generated': now_utc,
                'total_sources': n_sources,
                'live': live_count,
                'carried': carried_main,
                'offline': offline_count,
                'errors': errors
            }, f, indent=2)

        return live_count, carried_main, offline_count, errors, carried_list


def rotate_warp(script):
    """Restart the local WARP proxy with a fresh account (= new exit IP) via the workflow's up.sh."""
    try:
        r = subprocess.run(['bash', script], capture_output=True, text=True, timeout=240)
        tail = (r.stdout + r.stderr).strip().splitlines()[-4:]
        for l in tail:
            print(f"    {l}")
        return r.returncode == 0
    except Exception as e:
        print(f"    rotate failed: {e}")
        return False


def main():
    global PROXIES
    PROXIES = load_proxies()

    if not os.path.exists('streams.txt'):
        print("❌ streams.txt not found")
        return

    with open('streams.txt', 'r') as f:
        lines = [l.strip() for l in f if l.strip() and not l.startswith('#')]

    start = time.time()
    now_utc = datetime.now(timezone.utc)
    print(f"📡 Processing {len(lines)} channels...")
    generator = YouTubePlaylistGenerator()

    try:
        with open(NAMES_FILE) as f:
            source_names = json.load(f)
    except Exception:
        source_names = {}

    best = {}                          # source url -> best info so far
    attempts = {u: [] for u in lines}  # source url -> every failed try
    via = {}
    rounds_run = ['main']
    warp_up = os.environ.get('WARP_UP', '')
    state = {'warp': None}             # WARP proxy URL when it's passing traffic, else None (runner IP)

    def warp_check():
        info = exit_info(WARP_URL)
        state['warp'] = WARP_URL if ('error' not in info and info.get('warp') == 'on') else None
        return info

    net = {}
    if warp_up and os.path.exists(warp_up):
        net['start'] = warp_check()
        if not state['warp']:
            print(f"⚠️ WARP proxy not answering ({net['start']}) - restarting it once")
            rotate_warp(warp_up)
            net['start'] = warp_check()
    if not state['warp']:
        net['start'] = exit_info()
        print("⚠️ WARP unavailable - using the runner's own IP")
    net['warp'] = bool(state['warp'])
    print(f"🌐 Exit IP: {net['start']}")

    def is_live(info):
        return bool(info) and info.get('status') == 'live'

    def try_channel(url, rnd, proxy=None, plabel=''):
        info = best.get(url)
        for k, (label, clients) in enumerate(CLIENT_CHAIN):
            if is_live(info):
                break
            if k:
                time.sleep(random.uniform(4, 8) if rnd == 'main' else random.uniform(2, 4))
            method = label + (f' via {plabel}' if plabel else '')
            print(f"  🔄 [{rnd}] {method}")
            res = generator.get_stream_info(url, clients, proxy or state['warp'])
            if is_live(res):
                info = res
                key = label if rnd == 'main' else f'{label} @ {rnd}'
                via[key] = via.get(key, 0) + 1
                source_names[url] = res.get('name', '')
            else:
                attempts[url].append({'round': rnd, 'method': method,
                                      'error': generator.last_error or 'unknown error'})
                if res is not None and info is None:
                    info = res
                if GEO_ERR in (generator.last_error or ''):
                    break
        if info is not None:
            best[url] = info
        return info

    def retryable():
        out = []
        for u in lines:
            if is_live(best.get(u)):
                continue
            errs = ' '.join(a['error'] for a in attempts[u]).lower()
            if any(h in errs for h in NOT_LIVE_HINTS):
                continue
            out.append(u)
        return out

    def time_left():
        return time.time() - start < MAX_RUNTIME

    # ---- Round 1: every channel ----
    for i, url in enumerate(lines, 1):
        print(f"\n[{i}/{len(lines)}] {url}")
        time.sleep(random.uniform(2, 5))
        try_channel(url, 'main')

    # ---- Round 2: new Cloudflare WARP IP(s), retry only the blocked ones ----
    # Extra rotations happen only for channels whose link came back locked to the wrong country.
    def geo_locked(u):
        return not is_live(best.get(u)) and any(GEO_ERR in a['error'] for a in attempts[u])

    for rot in range(1, MAX_ROTATIONS + 1):
        retry = retryable()
        todo = retry if rot == 1 else [u for u in retry if geo_locked(u)]
        need = len(retry) >= ROTATE_IF_FAILED_AT_LEAST if rot == 1 else bool(todo)
        if not (need and warp_up and os.path.exists(warp_up) and time_left()):
            break
        label = 'new WARP IP' if rot == 1 else f'new WARP IP {rot}'
        why = 'look blocked' if rot == 1 else 'are still locked to the wrong country'
        print(f"\n♻️ {len(todo)} channel(s) {why} - getting a new Cloudflare WARP IP ({rot}/{MAX_ROTATIONS}) and retrying them")
        net['rotated_ok'] = rotate_warp(warp_up)
        net['after_rotate'] = warp_check()
        if not state['warp']:
            net['after_rotate'] = exit_info()
            print("⚠️ new WARP IP didn't come up - retrying from the runner's own IP")
        net['rotations'] = rot
        print(f"🌐 Exit IP now: {net['after_rotate']}")
        rounds_run.append(label)
        for i, url in enumerate(todo, 1):
            if not time_left():
                print(f"⏱️ time budget reached - stopping {label}")
                break
            print(f"\n[{label} {i}/{len(todo)}] {url}")
            time.sleep(random.uniform(1, 3))
            try_channel(url, label)

    # ---- Round 3: residential proxy, retry only the still-blocked ones ----
    retry = retryable()
    if retry and PROXIES and time_left():
        print(f"\n🏠 {len(retry)} channel(s) still failing - retrying via residential proxy ({len(PROXIES)} configured)")
        net['proxy_exit'] = exit_info(PROXIES[0])
        print(f"🌐 Proxy exit IP: {net['proxy_exit']}")
        rounds_run.append('proxy')
        for i, url in enumerate(retry, 1):
            if not time_left():
                print("⏱️ time budget reached - stopping round 3")
                break
            print(f"\n[proxy {i}/{len(retry)}] {url}")
            for p in random.sample(PROXIES, min(PROXY_TRIES_PER_CHANNEL, len(PROXIES))):
                if is_live(best.get(url)):
                    break
                try_channel(url, 'proxy', proxy=p, plabel=f'proxy#{PROXIES.index(p) + 1}')

    channels_data = [best[u] for u in lines if u in best]

    print("\n🎬 Generating playlists...")
    live, carried, offline, errors, carried_list = generator.generate_playlists(channels_data, len(lines))

    # ---- Error log ----
    failures = []
    for u in lines:
        if is_live(best.get(u)):
            continue
        name = source_names.get(u) or (best.get(u) or {}).get('name') or handle_of(u)
        errs = ' '.join(a['error'] for a in attempts[u]).lower()
        failures.append({
            'source': u,
            'name': name,
            'kind': ('not live' if any(h in errs for h in NOT_LIVE_HINTS)
                     else 'wrong country' if GEO_ERR in (attempts[u][-1]['error'] if attempts[u] else '')
                     else 'blocked / error'),
            'carried': name in carried_list,
            'last_error': attempts[u][-1]['error'] if attempts[u] else 'unknown',
            'attempts': attempts[u],
        })

    runtime = int(time.time() - start)
    report = {
        'generated': now_utc.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'total_sources': len(lines),
        'live_fresh': live,
        'carried': carried,
        'failed': len(failures),
        'blocked': sum(1 for f in failures if f['kind'] != 'not live'),
        'rounds': rounds_run,
        'live_via': via,
        'network': net,
        'proxies_configured': len(PROXIES),
        'runtime_sec': runtime,
        'failures': failures,
    }
    with open(ERRORS_FILE, 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    top = Counter(re.sub(r'^ERROR: \[[^\]]+\] [^:]+: ', '', f['last_error'])[:70] for f in failures)
    top_txt = '; '.join(f'{m} (x{n})' for m, n in top.most_common(2)) or '-'
    ip = net['start'].get('ip') or net['start'].get('error', '?')
    hist = (f"{now_utc.strftime('%Y-%m-%d %H:%M')} UTC | fresh {live}/{len(lines)}, carried {carried}, "
            f"failed {len(failures)} ({report['blocked']} blocked) | ip {ip} {net['start'].get('loc', '')} "
            f"| rounds: {', '.join(rounds_run)} | via {via} | {runtime}s | top error: {top_txt}")
    old = []
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, encoding='utf-8') as f:
            old = [l.rstrip('\n') for l in f if l.strip()]
    with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
        f.write('\n'.join((old + [sanitize(hist)])[-HISTORY_KEEP:]) + '\n')

    with open(NAMES_FILE, 'w', encoding='utf-8') as f:
        json.dump(source_names, f, indent=1, ensure_ascii=False)

    try:
        with open('stats.json') as f:
            st = json.load(f)
        st['live_via'] = via
        st['rounds'] = rounds_run
        with open('stats.json', 'w') as f:
            json.dump(st, f, indent=2)
    except Exception:
        pass
    generator.save_cache()

    print(f"\n{'='*56}")
    print(f"✅ DONE: {live} fresh / {carried} carried / {offline} offline / {len(failures)} failed / {len(lines)} sources")
    print(f"📊 live via: {via} | rounds: {', '.join(rounds_run)} | {runtime}s")
    if failures:
        print("❌ FAILED CHANNELS:")
        for f in failures:
            print(f"   - {f['name']} [{f['kind']}{', carried' if f['carried'] else ''}]: {f['last_error'][:140]}")
    print(f"{'='*56}")


if __name__ == "__main__":
    main()
