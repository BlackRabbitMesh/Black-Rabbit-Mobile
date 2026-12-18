import asyncio,json,re,time,sys,datetime as dt,logging
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from pathlib import Path
from zoneinfo import ZoneInfo
zone=ZoneInfo('America/New_York')
pattern=r'[0-9]{5}'
def default():
    p=Path('wx-default')
    return p.read_text().strip() if p.exists() else '10001'
def parse(text):
    s=text.lower().strip()
    if re.fullmatch(pattern,s):return '!wx',s
    args=s.split()
    if not args or args[0] not in ('!wx','!weather','!forecast','!hourly','!rain','!today','!tomorrow'):return None
    return args[0],default() if len(args)==1 else args[1] if len(args)==2 and re.fullmatch(pattern,args[1]) else ''
def read(p):
    try:return json.loads(Path(p).read_text())
    except (OSError,ValueError):return {}
def put(p,x):
    temp=Path(p+'.tmp')
    temp.write_text(json.dumps(x))
    temp.replace(p)
def get(url):
    if not url.startswith(('https://api.zippopotam.us/us/','https://api.weather.gov/')):raise ValueError()
    with urlopen(Request(url,headers={'User-Agent':'BlackRabbitMobile/2.0 (MeshCore ZIP forecast)'}),timeout=9) as r:return json.load(r)
def fetch(z,now):
    if not re.fullmatch(pattern,z):return 'Use !wx 10001 or !forecast 10001',False
    cache=read('wx-detail.json')
    item=cache.get(z,{})
    age=now-item.get('at',0)
    if item and 0<=age<900:return item,True
    try:
        point=item.get('point')
        if not point:
            try:place=get('https://api.zippopotam.us/us/'+z)['places'][0]
            except HTTPError as e:
                if e.code==404:return 'ZIP '+z+' not found',False
                raise
            point='%.4f,%.4f'%(float(place['latitude']),float(place['longitude']))
        url=get('https://api.weather.gov/points/'+point)['properties']['forecastHourly']
        periods=get(url)['properties']['periods']
        hours=[row(x) for x in periods[:60] if isinstance(x.get('temperature'),(int,float)) and dt.datetime.fromisoformat(x['endTime']).timestamp()>now]
        if not hours or hours[0]['at']>now:raise ValueError('No current forecast')
        item=dict(at=now,point=point,hours=hours)
        cache[z]=item
        put('wx-detail.json',dict(sorted(cache.items(),key=lambda kv:kv[1]['at'])[-64:]))
        return item,True
    except Exception as exc:
        logging.warning('ZIP weather lookup failed %s %s',type(exc).__name__,getattr(exc,'code',''))
        if item and 0<=age<7200:return item,False
        return z+' forecast unavailable. Try again later.',False
def pct(x,key):
    v=(x.get(key) or {}).get('value')
    return round(v) if isinstance(v,(int,float)) and 0<=v<=100 else None
def wind(x):
    speed=x.get('windSpeed') or ''
    return ' '.join(filter(None,[x.get('windDirection'),speed])) if speed else ''
def tidy(x):
    return ' '.join(x.encode('ascii','ignore').decode().split())
def short(x):
    for key,label in [('Freezing Rain','Ice'),('Thunder','Storms'),('Snow','Snow'),('Sleet','Sleet'),('Rain','Rain'),('Showers','Showers'),('Fog','Fog'),('Partly Cloudy','Pt cloudy'),('Mostly Sunny','Mostly sun'),('Cloud','Cloudy')]:
        if key.lower() in x.lower():return label
    return x if len(x)<13 else x[:11]+'~'
def row(x):
    dt0=dt.datetime.fromisoformat(x['startTime'])
    t=x['temperature']
    if x.get('temperatureUnit')=='C':t=t*1.8+32
    return dict(at=dt0.timestamp(),end=dt.datetime.fromisoformat(x['endTime']).timestamp(),
        label=dt0.strftime('%I%p').lstrip('0'),day=dt0.date().isoformat(),temp=round(t),
        desc=tidy(x.get('shortForecast') or ''),pop=pct(x,'probabilityOfPrecipitation'),
        rh=pct(x,'relativeHumidity'),wind=tidy(wind(x)))
def pack(parts):
    result=''
    for separator,part in parts:
        if part and len(result+separator+part)<=120:result+=separator+part
    return result
def render(cmd,z,item,now,fresh):
    rows=[r for r in item['hours'] if r['end']>now]
    if not rows or rows[0]['at']>now:return z+' forecast gap. Try later.'
    x=rows[0]
    tag=z+(' NWS' if fresh else ' cached '+str(int((now-item['at'])//60))+'m')
    def pop(r):return str(r['pop'])+'%' if r['pop'] is not None else ''
    def line(r):
        return ' '.join(filter(None,[r['label'],str(r['temp'])+'F',short(r['desc']),pop(r)]))
    if cmd in ('!hourly','!forecast'):
        return pack([('',tag+' | precip %')]+[('\n',line(rows[i])) for i in (3,6,9) if i<len(rows)])
    if cmd=='!rain':
        parts=[('',tag+' | hourly precip')]
        for r in rows[:8]:
            parts.append(('\n' if (len(parts)-1)%4==0 else ' ',r['label']+' '+(pop(r) or '?')))
        return pack(parts)
    if cmd in ('!today','!tomorrow'):
        day=dt.date.fromisoformat(x['day'])+dt.timedelta(days=int(cmd=='!tomorrow'))
        group=[r for r in rows if r['day']==day.isoformat()]
        if not group:return tag+' day unavailable'
        when='Rest of today' if cmd=='!today' else day.strftime('%a %b %d')
        parts=[('',tag+' | '+when)]
    else:
        group=rows[:12]
        desc=x['desc'] if len(x['desc'])<=26 else short(x['desc'])
        parts=[('',tag+' '+x['label']+' '+str(x['temp'])+'F '+desc),
               ('\n','Wind '+x['wind'] if x['wind'] else ''),
               (' | ','RH '+str(x['rh'])+'%' if x['rh'] is not None else ''),
               (' | ','Precip '+pop(x) if pop(x) else '')]
    temps=[r['temp'] for r in group]
    peak=max((r for r in group if r['pop'] is not None),key=lambda r:r['pop'],default=None)
    prefix='' if cmd in ('!today','!tomorrow') else str(len(group))+'h '
    parts.append(('\n',prefix+'Hi '+str(max(temps))+'F Lo '+str(min(temps))+'F'))
    if peak:
        parts.append((' | ','Peak precip '+pop(peak)+(' '+peak['label'] if peak['pop'] else '')))
    if not prefix:
        sample=peak if peak and peak['pop'] else group[len(group)//2]
        parts.extend([('\n',sample['label']+' '+short(sample['desc'])),(' | ',sample['wind'])])
    return pack(parts)
def report(cmd,z):
    now=time.time()
    item,fresh=fetch(z,now)
    if isinstance(item,str):return item,False
    return render(cmd,z,item,now,fresh),fresh
def scheduled(now):
    d=dt.datetime.fromtimestamp(now,zone)
    k=d.strftime('%Y%m%d%H')
    if Path('wx-auto').exists() and d.hour in (8,18) and d.minute<10 and read('wx-sent.json')!=k:return k
pending=set()
lock=asyncio.Lock()
retry=0
def start(cmd,z,gen,key=None):
    global retry
    if key:
        if time.time()<retry:return
        retry=time.time()+120
    if len(pending)>=3:return
    task=asyncio.create_task(deliver(cmd,z,gen,key))
    pending.add(task)
    task.add_done_callback(pending.discard)
async def deliver(cmd,z,gen,key):
    from worker import m,c,bot_library
    try:
        async with lock:
            body,fresh=await asyncio.to_thread(report,cmd,z)
            if key and (not fresh or scheduled(time.time())!=key):return
            with m.connect() as db:
                if c.channel_snapshot(db,'USA',7)!=('#weather',gen):return
                ident=m.enqueue(db,'USA','channel','7',bot_library.mesh_reply(body))
                db.execute('INSERT INTO bot_activity VALUES(?,?,?,?,?)',(ident,'USA','scheduled-wx' if key else cmd,7,time.time()))
            if key:put('wx-sent.json',key)
    except Exception:logging.exception('Weather queue failure')
if __name__=='__main__':
    z=sys.argv[1] if len(sys.argv)>1 else default()
    if not re.fullmatch(pattern,z):raise SystemExit('Use a five-digit US ZIP')
    print('Scheduled ZIP',default(),'Auto posts',Path('wx-auto').exists())
    print(report(sys.argv[2] if len(sys.argv)>2 else '!wx',z)[0])
