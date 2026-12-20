"""Read-only MT5 KeyLevels desktop scanner; the entire frontend is dashboard.html."""
import argparse
import asyncio
import copy
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from local_mt5 import LocalMT5
from runtime_info import connection_order, device_info, state_path, webview_gui

HERE = Path(__file__).resolve().parent
ARIA = Path(os.environ.get('ARIA_HOME', str(Path.home() / '.aria')))
STATE = state_path()
FRAMES = {'D1': 86400, 'H8': 28800, 'H4': 14400, 'H1': 3600}
TOOLS = {'get_account_info', 'get_all_positions', 'get_all_pending_orders', 'get_deals', 'get_symbols', 'get_candles_latest'}
RULES = {
    'FVG retest': 'A prior three-candle wick gap is touched and the close finishes beyond its near edge, on the original side.',
    'Order block retest': 'Last opposite candle before a displacement body (≥ 1.5× median of prior five bodies) that closes past its entire range; use that opposite candle’s full range.',
    'Breaker block retest': 'A close through the far edge of a detected order block flips its polarity; a later candle retests and rejects it from the flipped side.',
    'Keylevel sweep': 'Wick through the previous completed D1 high/low, then close back inside that level. For D1, this can also match the adjacent candle sweep.',
    'Structure inducement sweep': 'A confirmed higher pivot low after a bullish close through a prior pivot high (bearish mirror: lower pivot high after a close below a prior pivot low); wick through the inducement level and reclaim it.',
    'Swing point liquidity sweep': 'Wick through an unswept 2-left/2-right pivot and close back through it. The pivot must have been confirmed before the signal candle.',
    'CRT': 'Take only one side of the immediately preceding candle range, then close strictly back within the range (candle-range sweep proxy).',
    'Candle high/low sweep': 'Wick beyond the previous candle high/low and close back across that boundary; may flag both sides.',
}

@dataclass(frozen=True)
class Bar:
    t: int
    o: float
    h: float
    l: float
    c: float


def rows(text, required, allow_empty=False):
    if not isinstance(text, str):
        raise ValueError('Expected CSV from MT5')
    if not text.strip() and allow_empty:
        return []
    reader = csv.DictReader(io.StringIO(text))
    if not set(required).issubset(reader.fieldnames or []):
        raise ValueError('MT5 returned unexpected CSV headers')
    return list(reader)


def closed_candles(text, tf, now):
    items = {}
    for r in rows(text, ('time','open','high','low','close')):
        d = datetime.fromisoformat(r['time'].replace('Z', '+00:00'))
        t = int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
        values = tuple(float(r[key]) for key in ('open','high','low','close'))
        o,h,l,c = values
        if not all(map(math.isfinite,values)) or not l <= min(o,c) <= max(o,c) <= h:
            raise ValueError('Invalid OHLC data')
        if t + FRAMES[tf] <= now:
            items[t] = Bar(t,*values)
    return sorted(items.values(),key=lambda b:b.t)


def detect(bars, daily):
    """Return independent latest closed-bar candidates; never reads future pivots."""
    from statistics import median
    if len(bars) < 12:
        return []
    prev, cur = bars[-2:]
    past = bars[:-1]
    hits = {}

    def add(kind, side, level):
        hits[kind,side] = {'pattern':kind,'side':side,'level':level}

    def sweep(kind, lo, hi):
        if lo is not None and cur.l < lo < cur.c:
            add(kind,'bullish',lo)
        if hi is not None and cur.h > hi > cur.c:
            add(kind,'bearish',hi)

    sweep('Candle high/low sweep', prev.l, prev.h)
    if prev.l < cur.c < prev.h:
        if cur.l < prev.l and cur.h <= prev.h:
            add('CRT','bullish',prev.l)
        elif cur.h > prev.h and cur.l >= prev.l:
            add('CRT','bearish',prev.h)
    ref = next((b for b in reversed(daily) if b.t + FRAMES['D1'] <= cur.t), None)
    if ref:
        sweep('Keylevel sweep',ref.l,ref.h)

    pivots = {'bullish': [], 'bearish': []}
    for i in range(2,len(past)-2):
        b = past[i]
        others = past[i-2:i]+past[i+1:i+3]
        if all(b.l < x.l for x in others):
            pivots['bullish'].append((i,b.l))
        if all(b.h > x.h for x in others):
            pivots['bearish'].append((i,b.h))
    for side,lst in pivots.items():
        bull = side == 'bullish'
        opposite = pivots['bearish' if bull else 'bullish']
        for j in range(1,len(lst)):
            old_i, old = lst[j-1]
            i, level = lst[j]
            if not (level > old if bull else level < old):
                continue
            refs = [(k,v) for k,v in opposite if k+2 < i]
            if not refs:
                continue
            k,v = refs[-1]
            broken = any(b.c > v if bull else b.c < v for b in past[max(old_i,k+2)+1:i+1])
            untouched = all(b.l >= level if bull else b.h <= level for b in past[i+1:])
            if broken and untouched and (cur.l < level < cur.c if bull else cur.h > level > cur.c):
                add('Structure inducement sweep',side,level)
        for i,level in lst:
            if all(b.l >= level if bull else b.h <= level for b in past[i+1:]) and (cur.l < level < cur.c if bull else cur.h > level > cur.c):
                add('Swing point liquidity sweep',side,level)

    def zone(kind, side, low, high):
        if cur.l <= high and cur.h >= low and (cur.c > high if side=='bullish' else cur.c < low):
            add(kind,side,high if side=='bullish' else low)

    def invalid(b, side, low, high):
        return b.c < low if side=='bullish' else b.c > high

    for i in range(max(2,len(past)-40),len(past)):
        a,m,b = past[i-2:i+1]
        gap = ('bullish',a.h,b.l) if a.h < b.l and m.c > m.o else ('bearish',b.h,a.l) if b.h < a.l and m.c < m.o else None
        tail = past[i+1:]
        if gap and not any(invalid(x,*gap) for x in tail):
            zone('FVG retest',*gap)
        if i < 5:
            continue
        a = past[i-1]
        typical = median(abs(x.c-x.o) for x in past[i-5:i])
        if not typical or abs(b.c-b.o) < typical*1.5:
            continue
        side = 'bullish' if a.c < a.o and b.c > a.h and b.c > b.o else 'bearish' if a.c > a.o and b.c < a.l and b.c < b.o else None
        if not side:
            continue
        flip_idx = next((k for k,x in enumerate(tail) if invalid(x,side,a.l,a.h)),None)
        if flip_idx is None:
            zone('Order block retest',side,a.l,a.h)
        else:
            flipped = 'bearish' if side=='bullish' else 'bullish'
            if not any(invalid(x,flipped,a.l,a.h) for x in tail[flip_idx+1:]):
                zone('Breaker block retest',flipped,a.l,a.h)
    return list(hits.values())


def configs():
    try:
        data = json.loads((ARIA/'mcp_servers.json').read_text(encoding='utf-8-sig'))
    except FileNotFoundError as exc:
        raise RuntimeError('No ARIA MetaTrader MCP config found. See README.md for setup.') from exc
    entries = data.get('servers', data.get('mcpServers', {}))
    if isinstance(entries,dict):
        entries = [dict(v,name=k) for k,v in entries.items()]
    cfg = next((x for x in entries if x.get('name')=='metatrader' and x.get('enabled',True)), None)
    if not cfg or not cfg.get('command'):
        raise RuntimeError('Enable the existing MetaTrader stdio MCP server in ARIA or install its local MT5 launcher.')
    return cfg


async def call(session, method, **args):
    if method not in TOOLS:
        raise ValueError('Only read-only MT5 calls are permitted')
    if isinstance(session, LocalMT5):
        return await session.read(method,args)
    result = await session.call_tool(method,args)
    content = [getattr(b,'text','') for b in result.content if getattr(b,'type',None)=='text']
    if getattr(result,'is_error',getattr(result,'isError',False)):
        raise RuntimeError(' '.join(content).strip()[:170] or 'MT5 tool returned an error')
    data = getattr(result,'structured_content',getattr(result,'structuredContent',None))
    if data is not None:
        return data.get('result',data) if isinstance(data,dict) else data
    if method=='get_symbols':
        if len(content)==1 and content[0].lstrip().startswith('['):
            return json.loads(content[0])
        return content
    if method=='get_account_info':
        return json.loads('\n'.join(content))
    return '\n'.join(content)


DEFAULT = {'symbols':['Volatility 10 Index','Volatility 25 Index','Volatility 50 Index','Volatility 75 Index','Volatility 100 Index'], 'interval':60}


class Desk:
    def __init__(self, file=STATE):
        self.file = file
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.audio_wake = threading.Event()
        self.check_audio = threading.Event()
        self.settings = copy.deepcopy(DEFAULT)
        self.seen = {}
        self.alerts = []
        self.snooze_until = 0
        self.rev = 0
        self.data = {'status':'Connecting','account':{},'positions':[],'orders':[],'deals':[], 'signals':[], 'errors':[], 'available':[], 'updated':None}
        self.sound = 'Ready'
        self.device = device_info()
        try:
            data = json.loads(file.read_text())
            self.settings.update(data['settings']); self.seen = data.get('seen',{}); self.alerts = data.get('alerts',[]); self.snooze_until = data.get('snooze_until',0)
        except FileNotFoundError:
            pass
        except (ValueError, OSError, KeyError, TypeError):
            self.data['errors'] = ['Saved settings could not be loaded; using defaults.']

    def save(self):
        self.file.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        temp = self.file.with_suffix('.tmp')
        fd = os.open(temp, os.O_WRONLY|os.O_TRUNC|os.O_CREAT, 0o600)
        with os.fdopen(fd,'w') as f:
            json.dump(dict(settings=self.settings,seen=self.seen,alerts=self.alerts,snooze_until=self.snooze_until),f)
        temp.replace(self.file)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(dict(self.data, settings=self.settings, rules=RULES, frames=list(FRAMES), alerts=self.alerts, snooze=self.snooze_until, sound=self.sound, device=self.device))

    def apply(self, matrix, settings, rev):
        with self.lock:
            if rev != self.rev:
                return False
            for row in matrix:
                t = row.get('candle')
                if t is None:
                    continue
                key = row['symbol']+'|'+row['frame']
                last = self.seen.get(key)
                if last is not None and t <= last:
                    continue
                self.seen[key] = t
                if last is not None and row['hits']:
                    self.alerts.insert(0,dict(row, created=int(time.time()), pending=True))
                    self.audio_wake.set()
            if len(self.alerts) > 250:
                # Never discard an unacknowledged alert merely to enforce the history cap.
                self.alerts = [a for i,a in enumerate(self.alerts) if i<250 or a['pending']]
            self.save()
            return True

    def ring_due(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            return now >= self.snooze_until and any(a['pending'] for a in self.alerts)

    def audio(self):
        while not self.stop.is_set():
            self.audio_wake.clear()
            test = self.check_audio.is_set()
            self.check_audio.clear()
            if test or self.ring_due():
                msg = 'Native sound played'
                try:
                    if sys.platform=='darwin':
                        subprocess.run(['/usr/bin/afplay','/System/Library/Sounds/Glass.aiff'],check=True,timeout=5,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    elif sys.platform=='win32':
                        import winsound
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    else:
                        subprocess.run(['paplay','/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga'],check=True,timeout=5,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                except (OSError,subprocess.SubprocessError,RuntimeError):
                    msg = 'Sound unavailable — check output/system audio'
                with self.lock:
                    self.sound = msg
            self.audio_wake.wait(4)

    def update_settings(self, symbols, interval):
        with self.lock:
            self.settings = {'symbols':symbols,'interval':interval}
            self.rev += 1
            self.data['signals'] = []
            self.save()
            self.wake.set()

    def snooze(self, minutes):
        with self.lock:
            self.snooze_until = int(time.time())+minutes*60 if minutes else 0
            self.save()
            self.audio_wake.set()

    def acknowledge(self):
        with self.lock:
            for alert in self.alerts:
                alert['pending'] = False
            self.save()
            self.audio_wake.set()


async def collect(session, desk, persist=True, transport=None):
    now = time.time()
    with desk.lock:
        settings, rev = copy.deepcopy(desk.settings), desk.rev
        previous = copy.deepcopy(desk.data)
    data = dict(previous, status='Live',errors=[],signals=[],transport=transport)
    end = datetime.now(timezone.utc).date()
    reads = [('account','get_account_info',{},None),('positions','get_all_positions',{},('symbol',)),('orders','get_all_pending_orders',{},('symbol',)),('deals','get_deals',{'from_date':str(end-timedelta(days=30)), 'to_date':str(end+timedelta(days=1)), 'symbol':None},('time','profit'))]
    for key, method, params, fields in reads:
        try:
            raw = await call(session,method,**params)
            if fields:
                raw = rows(raw,fields,allow_empty=True)
                if key=='deals':
                    raw = sorted(raw,key=lambda r:r.get('time_msc') or r['time'],reverse=True)[:500]
            elif not isinstance(raw,dict) or not {'balance','equity'}.issubset(raw):
                raise ValueError('Account schema missing balance/equity')
            data[key] = raw
        except Exception as exc:
            data['errors'].append(f'{key}: {exc}')
    if not previous['available']:
        try:
            available = await call(session,'get_symbols',group='*')
            if isinstance(available,dict):
                available = available.get('symbols',[])
            data['available'] = sorted({x.strip() for x in available if isinstance(x,str) and x.strip()})
        except Exception as exc:
            data['errors'].append(f'Symbol directory: {exc}')
    for symbol in settings['symbols']:
        daily = []
        for tf in FRAMES:
            row = dict(symbol=symbol,frame=tf,candle=None,hits=[])
            try:
                bars = closed_candles(await call(session,'get_candles_latest',symbol_name=symbol,timeframe=tf,count=125),tf,now)
                if len(bars)<12:
                    raise ValueError('Fewer than 12 closed candles')
                if tf=='D1':
                    daily = bars
                row.update(candle=bars[-1].t, hits=detect(bars,daily))
                if not daily:
                    row['note'] = 'D1 reference unavailable; prior-day sweep not evaluated.'
            except Exception as exc:
                row['error'] = str(exc)[:200]
            data['signals'].append(row)
    if data['errors'] or any(r.get('error') for r in data['signals']):
        data['status'] = 'Partial data' if data['account'] or any(r['candle'] for r in data['signals']) else 'Disconnected'
    data['updated'] = int(time.time())
    with desk.lock:
        if desk.rev == rev:
            if persist:
                desk.apply(data['signals'],settings,rev)
            desk.data = data
    return data


async def poll(session, desk, once, transport):
    while not desk.stop.is_set():
        desk.wake.clear()
        data = await collect(session, desk, persist=not once, transport=transport)
        if once:
            return data
        if data['status']=='Disconnected' or any(e.startswith('account:') for e in data['errors']):
            detail = next((e for e in data['errors'] if e.startswith('account:')), 'No MT5 data')
            raise RuntimeError(detail + '; reconnecting')
        await asyncio.to_thread(desk.wake.wait,desk.settings['interval'])


async def connect_mcp(desk, once):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    cfg = configs()
    server = StdioServerParameters(command=os.path.expanduser(os.path.expandvars(cfg['command'])),args=cfg.get('args') or [],env=cfg.get('env') or None)
    with open(os.devnull,'w') as log:
        async with stdio_client(server,errlog=log) as (r,w), ClientSession(r,w,read_timeout_seconds=15) as session:
            await asyncio.wait_for(session.initialize(),20)
            return await poll(session, desk, once, 'ARIA MCP')


async def connect_local(desk, once):
    if sys.platform != 'win32':
        raise RuntimeError('Direct MT5 terminal access requires Windows; use ARIA MCP on macOS.')
    try:
        import MetaTrader5
    except ImportError as exc:
        raise RuntimeError('MetaTrader5 Python bindings are unavailable. Use 64-bit Windows Python and install requirements.txt.') from exc
    with LocalMT5(MetaTrader5) as session:
        return await poll(session, desk, once, 'Local MT5')


async def connect(desk, once=False, mode='auto'):
    errors, partial = [], None
    for method in connection_order(mode):
        if desk.stop.is_set():
            return None
        try:
            data = await {'local': connect_local, 'mcp': connect_mcp}[method](desk, once)
            if not once or (data and data['account']):
                return data
            partial = data if partial is None or any(r['candle'] for r in data['signals']) else partial
            errors.extend(f'{method}: {msg}' for msg in data['errors'])
        except Exception as exc:
            errors.append(f'{method}: {root_error(exc)}')
    if partial and len(connection_order(mode)) == 1:
        return partial
    raise RuntimeError(' | '.join(errors) or 'No MT5 connection available.')


def root_error(e):
    while getattr(e,'exceptions',()):
        e = e.exceptions[0]
    return str(e) or type(e).__name__


def worker(desk, mode):
    while not desk.stop.is_set():
        try:
            asyncio.run(connect(desk, mode=mode))
        except Exception as exc:
            with desk.lock:
                desk.data.update(status='Disconnected',errors=[root_error(exc)],transport=None)
            if not desk.stop.is_set():
                desk.wake.wait(12)
                desk.wake.clear()


class Bridge:
    def __init__(self,desk):
        self._desk = desk

    def snapshot(self):
        return self._desk.snapshot()

    def scan(self):
        self._desk.wake.set()
        return True

    def settings(self,text,interval):
        symbols = list(dict.fromkeys(s.strip() for s in text.replace(',', '\n').splitlines() if s.strip()))
        if not 1<=len(symbols)<=32 or any(len(s)>100 for s in symbols) or not 20<=int(interval)<=900:
            return 'Use 1–32 MT5 symbols and an interval from 20 to 900 seconds.'
        self._desk.update_settings(symbols,int(interval))
        return ''

    def snooze(self,minutes):
        if minutes in (0,5,15,30,60):
            self._desk.snooze(minutes)
        return True

    def acknowledge(self):
        self._desk.acknowledge()
        return True

    def test_sound(self):
        self._desk.check_audio.set()
        self._desk.audio_wake.set()
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check',action='store_true',help='Run a single read-only MT5 integration scan and print counts')
    parser.add_argument('--device', action='store_true', help='Print the detected device and native WebView without connecting')
    parser.add_argument('--connection', choices=('auto','local','mcp'), default=os.environ.get('AYTRADES_MT5_CONNECTION', 'auto'))
    args = parser.parse_args()
    if args.connection not in ('auto','local','mcp'):
        parser.error('AYTRADES_MT5_CONNECTION must be auto, local or mcp')
    if args.device:
        print(json.dumps(dict(device=device_info(), webview=webview_gui(), connections=connection_order(args.connection)), ensure_ascii=False))
        return 0
    if webview_gui() is None:
        parser.error('This app supports macOS and Windows.')
    desk = Desk()
    if args.check:
        try:
            data = asyncio.run(connect(desk,once=True,mode=args.connection))
        except Exception as exc:
            print('MT5 check failed:',root_error(exc),file=sys.stderr)
            return 1
        frames = {tf:sum(r['frame']==tf and r['candle'] is not None for r in data['signals']) for tf in FRAMES}
        print(json.dumps(dict(status=data['status'],device=desk.device,transport=data['transport'],currency=data['account'].get('currency'),account=bool(data['account']),positions=len(data['positions']),orders=len(data['orders']),deals=len(data['deals']),symbols=len(data['available']),frames=frames,signals=sum(bool(r['hits']) for r in data['signals']),errors=data['errors'],frame_errors=[(r['symbol'],r['frame'],r['error']) for r in data['signals'] if 'error' in r]),ensure_ascii=False))
        return 0 if data['status']=='Live' else 1
    import webview
    win = webview.create_window('AYTRADES KEYLEVELS',url=(HERE/'dashboard.html').as_uri(),js_api=Bridge(desk),width=1340,height=900,min_size=(840,640),background_color='#0b101b')
    def start():
        threading.Thread(target=worker,args=(desk,args.connection),daemon=True).start()
        threading.Thread(target=desk.audio,daemon=True).start()
    def close():
        desk.stop.set(); desk.wake.set(); desk.audio_wake.set()
    win.events.closed += close
    webview.start(start, gui=webview_gui())
    return 0


if __name__=='__main__':
    raise SystemExit(main())
