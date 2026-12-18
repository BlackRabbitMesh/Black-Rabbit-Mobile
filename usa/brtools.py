"""Black Rabbit additions for the single-radio logger. No second serial reader."""
import asyncio,datetime as dt,hashlib,logging,math,re,time,json
from pathlib import Path
from urllib.request import Request,urlopen
import zipweather as wx
from worker import m,c,traffic,bot_library
PAGES=[
'Black Rabbit | !br 2 radio | !br 3 weather | !br 4 net | !br 5 ham | !br board | !br health',
'!br rf | !br traffic | !br routes | !br last | !br trend | !br heard | DM !br seen NAME',
'#weather: !wx !forecast !today !tomorrow !rain !dry !wind !alerts + ZIP. DM: !br dry 10001',
'DM !br in (once per day) or !br out. !br net = daily count. !br board = operator bulletin.',
'!br kp NOAA geomagnetic index | !br dist FM29 FN20 (4 or 6 character Maidenhead grids)']
EXTRA={'!dry','!wind','!alerts'}
GROUPS={'#test','#testing','#bot','#bot-test'}
def clean(s):
    b=' '.join(str(s).split()).encode()
    return b[:117].decode(errors='ignore')+'...' if len(b)>120 else b.decode()
def age(s):
    return str(int(s))+'s' if s<60 else str(int(s//60))+'m' if s<3600 else str(int(s//3600))+'h'
def dbinit(db):
    db.execute('CREATE TABLE IF NOT EXISTS br_daily(day TEXT,tag TEXT,PRIMARY KEY(day,tag))')
    db.execute('CREATE TABLE IF NOT EXISTS br_limit(tag TEXT PRIMARY KEY,ts REAL)')
    db.execute('CREATE INDEX IF NOT EXISTS br_bytime ON rx_packets(radio,at)')
def grid(s):
    s=s.upper()
    if not re.fullmatch('[A-R]{2}[0-9]{2}([A-X]{2})?',s):raise ValueError()
    x=(ord(s[0])-65)*20-180+2*int(s[2])
    y=(ord(s[1])-65)*10-90+int(s[3])
    if len(s)==4:return x+1,y+.5
    return x+(ord(s[4])-64.5)/12,y+(ord(s[5])-64.5)/24
def distance(args):
    try:
        (x,y),(u,v)=map(grid,args)
    except ValueError:return 'Example: !br dist FM29 FN20'
    a,b,dl=map(math.radians,(y,v,u-x))
    h=math.sin((b-a)/2)**2+math.cos(a)*math.cos(b)*math.sin(dl/2)**2
    km=12742*math.asin(min(1,math.sqrt(h)))
    return f'Grid centers {args[0].upper()} to {args[1].upper()}: {km*.621371:.1f} mi / {km:.1f} km'
def radio_report(db,cmd,args,peer,now):
    if cmd in ('help','1','2','3','4','5'):return PAGES[int(cmd)-1 if cmd.isdigit() else 0]
    if cmd=='dist':return distance(args)
    if cmd=='board':
        n=args[0] if args else '1'
        if n not in ('1','2','3','4','5'):return 'Use !br board 1 through 5'
        b=wx.read('br-bulletin.json' if n=='1' else 'br-bulletin-'+n+'.json')
        return 'Bulletin: '+b['body'] if b.get('until',0)>now else 'No current operator bulletin.'
    if cmd in ('in','out','net'):
        if cmd!='net' and not peer:return 'Check in by direct message: !br in'
        today=dt.datetime.fromtimestamp(now,wx.zone).date().isoformat()
        db.execute('delete from br_daily where day<>?',(today,))
        msg=''
        if peer:
            tag=hashlib.sha256((today+peer).encode()).hexdigest()
            if cmd=='in':
                new=db.execute('insert or ignore into br_daily values(?,?)',(today,tag)).rowcount
                msg='Checked in. ' if new else 'Already checked in. '
            if cmd=='out':
                db.execute('delete from br_daily where tag=?',(tag,))
                msg='Checked out. '
        return msg+'Black Rabbit net '+today+' ET: '+str(db.execute('select count(*) from br_daily').fetchone()[0])+' checked in'
    if cmd=='health':
        row=db.execute("select updated from radio_state where radio='USA'").fetchone()
        return 'Black Rabbit | '+str(int(bot_library.pi_uptime()/3600))+'h Pi uptime | last radio check '+(age(now-row[0]) if row else 'unknown')
    if cmd in ('seen','heard'):
        if cmd=='seen' and not peer:return 'Use a DM for !br seen NAME'
        q=' '.join(args).casefold()
        if cmd=='seen' and len(q)<3:return 'DM !br seen NAME (3+ characters)'
        matches={}
        for r in db.execute("select * from rx_packets where radio='USA' and kind='ADVERT' and at between ? and ? order by at desc limit 100",(now-86400,now)):
            a=traffic.verified_advert(dict(r),{})
            if not a or not a['name'] or (cmd=='seen' and q not in a['name'].casefold()):continue
            matches.setdefault(a['identifier'],(a['name'],age(now-r['at']),r['hops']))
            if cmd=='heard' and len(matches)>=4:break
            if cmd=='seen' and len(matches)>1:return 'Multiple matches. Use a longer name.'
        if not matches:return 'No matching signed advert among last 100 adverts in 24h.'
        return 'Adverts: '+', '.join(f'{n} {t} ago {h}hops' for n,t,h in matches.values())
    rows=db.execute("select at,duplicate,rssi,snr,hops,kind,path,route from rx_packets where radio='USA' and at between ? and ? order by at desc",(now-3600,now)).fetchall()
    if cmd not in ('rf','traffic','routes','last','trend'):return PAGES[0]
    if not rows:return 'No saved USA observations in last hour.'
    def mean(rows,k,unit):
        vals=[r[k] for r in rows if isinstance(r[k],(float,int))]
        return f'{sum(vals)/len(vals):.1f}{unit}' if vals else 'n/a'
    if cmd=='rf':
        return f"1h RX {len(rows)} | mean RSSI {mean(rows,'rssi','dBm')} | mean SNR {mean(rows,'snr','dB')}"
    if cmd=='last':
        r=rows[0]
        return f"Last RX {age(now-r['at'])} ago | RSSI {mean([r],'rssi','dBm')} SNR {mean([r],'snr','dB')} | hops "+str(r['hops'] if r['hops'] is not None else '?')
    if cmd=='trend':
        parts=[]
        for i in range(3):
            group=[r for r in rows if i*1200<=now-r['at']<(i+1)*1200]
            parts.append(str(len(group))+'/'+mean(group,'snr',''))
        return 'RX/avg SNR dB per 20m, oldest first: '+' | '.join(reversed(parts))
    if cmd=='routes':
        flood=[r for r in rows if r['route'] in ('FLOOD','TC_FLOOD') and isinstance(r['hops'],int) and 0<=r['hops']<=63]
        if not flood:return 'No decoded flood paths in the past hour.'
        paths={r['path'] for r in flood if r['path']}
        return f"1h floods {len(flood)} | zero hops {sum(r['hops']==0 for r in flood)} | max {max(r['hops'] for r in flood)} hops | {len(paths)} distinct nonempty paths"
    return f"1h RX {len(rows)} | {sum(bool(r['duplicate']) for r in rows)} repeats | {sum(r['kind']=='ADVERT' for r in rows)} adverts | {sum(now-r['at']<900 for r in rows)} RX last 15m"
def windspeed(x):
    return max(map(int,re.findall(r'[0-9]+',x['wind'])),default=-1)
def weather(cmd,z,now):
    if not re.fullmatch(wx.pattern,z):return 'Use a five-digit ZIP, e.g. !dry 10001'
    if cmd=='alerts':
        point=wx.read('wx-detail.json').get(z,{}).get('point')
        if not point:
            p=wx.get('https://api.zippopotam.us/us/'+z)['places'][0]
            point='%.4f,%.4f'%(float(p['latitude']),float(p['longitude']))
        data=wx.get('https://api.weather.gov/alerts/active?point='+point)
        alerts=[x['properties'] for x in data['features'] if x['properties']['status']=='Actual']
        if not alerts:return z+' NWS ZIP center: no active alerts returned. Check weather.gov for your address.'
        rank=['Extreme','Severe','Moderate','Minor','Unknown']
        top=min(alerts,key=lambda a:rank.index(a['severity']) if a.get('severity') in rank else 5)
        return f"{z} NWS ZIP center: {len(alerts)} active. {top['event'][:47]}. Details: weather.gov"
    item,fresh=wx.fetch(z,now)
    if isinstance(item,str):return item
    if 'hours' not in item:
        path='br-hours-'+z+'.json'
        point=item['point']
        item=wx.read(path)
        if not 0<=now-item.get('at',0)<900:
            try:
                url=wx.get('https://api.weather.gov/points/'+point)['properties']['forecastHourly']
                values=wx.get(url)['properties']['periods']
                rows=[]
                for x in values[:18]:
                    a=dt.datetime.fromisoformat(x['startTime'])
                    rows.append(dict(at=a.timestamp(),end=dt.datetime.fromisoformat(x['endTime']).timestamp(),
                        label=a.strftime('%I%p').lstrip('0'),wind=((x.get('windDirection') or '')+' '+(x.get('windSpeed') or '')).strip(),
                        pop=(x.get('probabilityOfPrecipitation') or {}).get('value')))
                item=dict(at=now,hours=rows)
                wx.put(path,item)
                for extra in sorted(Path('.').glob('br-hours-?????.json'),key=lambda p:p.stat().st_mtime,reverse=True)[64:]:extra.unlink(missing_ok=True)
                fresh=True
            except Exception:
                if not 0<=now-item.get('at',0)<7200:raise
                fresh=False
    rows=[x for x in item['hours'] if x['end']>now][:12]
    if not rows:return 'No recent hourly data.'
    tag=z+(' NWS ' if fresh else ' cached '+age(now-item['at'])+' ')
    if cmd=='wind':
        r=max(rows,key=windspeed)
        if windspeed(r)<0:return tag+'Wind data unavailable.'
        return tag+f"{rows[0]['label']} {rows[0]['wind']} | highest forecast wind over {len(rows)}h: {r['label']} {r['wind']}"
    best=[];run=[]
    for x in rows:
        if run and run[-1]['end']!=x['at']:run=[]
        if x['pop'] is None or x['pop']>20:run=[];continue
        run.append(x)
        if len(run)>len(best):best=run[:]
    if not best:return tag+'No hours with reported precipitation chance <=20% in next '+str(len(rows))+'h.'
    return tag+f"Longest stretch (<=20% precip/hr): {best[0]['label']} thru {best[-1]['label']} local | {len(best)} hourly slots"
def kp(now):
    req=Request('https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json',headers={'User-Agent':'BlackRabbitMobile/3.0'})
    with urlopen(req,timeout=9) as resp:data=json.load(resp)
    if isinstance(data[0],list):data=[dict(zip(data[0],r)) for r in data[1:]]
    t=dt.datetime.fromisoformat(data[-1]['time_tag'])
    if not t.tzinfo:t=t.replace(tzinfo=dt.timezone.utc)
    if not 0<=now-t.timestamp()<=21600:return 'NOAA Kp data stale or clock incorrect.'
    return 'NOAA Kp '+str(data[-1]['Kp'])+' at '+t.strftime('%d %b %H:%M UTC')+' | last 3: '+', '.join(str(r['Kp']) for r in data[-3:])
tasks=set()
def queue_reply(db,cmd,peer,slot,generation,body,now):
    if peer is None:
        if c.channel_snapshot(db,'USA',slot)!=generation:return False
        ident=m.enqueue(db,'USA','channel',str(slot),clean(body))
    else:ident=m.enqueue(db,'USA','direct',peer,clean(body))
    db.execute('INSERT INTO bot_activity VALUES(?,?,?,?,?)',(ident,'USA','!br '+cmd,slot,now))
    return True
async def answer(cmd,z,peer,slot,generation,now):
    try:
        async with wx.lock:
            try:
                body=await (asyncio.to_thread(kp,time.time()) if cmd=='kp' else asyncio.to_thread(weather,cmd,z,time.time()))
            except Exception as exc:
                logging.warning('BR %s provider failed: %s',cmd,type(exc).__name__)
                body='NWS alerts unavailable. Check weather.gov.' if cmd=='alerts' else 'Data unavailable. Check ZIP or retry later.'
        if time.time()-now>65:return
        with m.connect() as db:queue_reply(db,cmd,peer,slot,generation,body,time.time())
    except Exception:logging.exception('BR deferred response failed')
def receive(db,radio,payload,now,peer=None):
    if radio!='USA':return False
    text=str(payload.get('text','')).strip()
    slot=None
    gen=None
    if peer is None:
        slot=payload.get('channel_idx')
        if type(slot)!=int or not 0<=slot<40:return False
        if not text.startswith('!'):text=text.split(': ',1)[-1].strip()
        gen=c.channel_snapshot(db,radio,slot)
        if not gen[0] or gen[0]!=payload.get('channel_name'):return False
    elif not re.fullmatch('[0-9a-f]{64}',peer):return False
    tokens=text.split()
    if not tokens:return False
    name=tokens[0].lower()
    if name in EXTRA and (peer or gen[0]=='#weather'):
        cmd=name[1:];args=tokens[1:]
    elif name=='!br' and (peer or gen[0] in GROUPS):
        cmd=tokens[1].lower() if len(tokens)>1 else 'help'
        args=tokens[2:]
    else:return False
    if cmd not in ('help','1','2','3','4','5','rf','traffic','trend','routes','last','board','health','in','out','net','heard','seen','dist','dry','wind','alerts','kp'):cmd='help'
    if payload.get('txt_type',0)!=0 or len(text)>160 or Path('br-paused').exists():return True
    stamp=payload.get('sender_timestamp')
    if isinstance(stamp,int) and stamp>1000000000 and not -300<=now-stamp<=600:return True
    who=peer or 'channel:'+str(slot)
    digest=lambda s:hashlib.sha256(s.encode()).hexdigest()
    duplicate=digest(json.dumps([who,stamp,payload['text']]))
    db.execute('delete from br_limit where ts<?',(now-86400,))
    for tag,seconds in [('dedup'+duplicate,86400 if stamp else 120),('peer'+digest(who),30),('total',10)]:
        if db.execute('select 1 from br_limit where tag=? and ts>?',(tag,now-seconds)).fetchone():return True
    if db.execute("select count(*) from bot_activity where radio=? and at>?",(radio,now-600)).fetchone()[0]>=8:return True
    for tag in ('dedup'+duplicate,'peer'+digest(who),'total'):
        db.execute('insert or replace into br_limit values(?,?)',(tag,now))
    if cmd in ('alerts','dry','wind','kp'):
        z=wx.default() if not args else args[0] if len(args)==1 else ''
        if len(tasks)<3:
            t=asyncio.create_task(answer(cmd,z,peer,slot,gen,now))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
    else:
        queue_reply(db,cmd,peer,slot,gen,radio_report(db,cmd,args,peer,now),now)
    return True

def hook(original):
    def call(db,radio,payload,now,peer=None):
        try:
            if receive(db,radio,payload,now,peer):return
        except Exception:
            logging.exception('BR handler failed')
            return
        return original(db,radio,payload,now,peer)
    return call
