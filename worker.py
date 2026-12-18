import sys, os, json, sqlite3, asyncio, time, logging, subprocess
from pathlib import Path
home=Path(__file__).resolve().parent
sys.path.insert(0,str(home/'core'))
import messaging as m, collector as c, traffic, bot_library
from meshcore import MeshCore, EventType as E
m.DB=home/'history.db'
logging.basicConfig(level=logging.INFO)
def ip():
    return subprocess.check_output(['ip','-4','-o','addr','show','wlan0','scope','global'],text=True).split()[3].split('/')[0]
def setup(src,port):
    matches=[k for k,v in json.loads((src/'radios.json').read_text()).items() if Path(v).resolve()==Path(port).resolve() and k in m.RADIOS]
    if len(matches)!=1: raise SystemExit('No unique USB match in radios.json. No profile selected.')
    radio=matches[0]
    if not m.DB.exists():
        with sqlite3.connect((src/'dualmesh.db').as_uri()+'?mode=ro',uri=True) as a, sqlite3.connect(home/'snapshot.tmp') as b:
            a.backup(b)
            assert b.execute('pragma quick_check').fetchone()[0]=='ok'
        (home/'snapshot.tmp').replace(m.DB)
    m.initialize()
    with m.connect() as db:
        print('USB profile:',radio,'Enabled triggers:',[r[0] for r in db.execute('select trigger from bot_rules where enabled=1 and radio=?',(radio,))])
        print('Packet retention per profile:',traffic.retention(db))
    (home/'profile').write_text(radio)
def status():
    with m.connect() as db:
        print('Packet count, last local time, profile:')
        for row in db.execute("select count(*),datetime(max(at),'unixepoch','localtime'),radio from rx_packets group by radio"): print(*row)
        print('Recent bot replies:')
        for row in db.execute("select datetime(at,'unixepoch','localtime'),trigger,status from bot_activity join outbox on outbox.id=bot_activity.outbox_id order by at desc limit 5"): print(*row)
async def save(r,event):
    c.record(r,event)
    if event.type!=E.RX_LOG_DATA: return
    p=dict(event.payload)
    raw=p.get('payload')
    if isinstance(raw,bytes): raw=p['payload']=raw.hex()
    if not isinstance(raw,str): return
    try:
        with m.connect() as db: names=tuple(traffic.candidates(db))
        if getattr(save,'names',None)!=names:
            save.decoder=await traffic.parser(names)
            save.names=names
        data=await traffic.decode(raw,save.decoder)
        with m.connect() as db: traffic.record(db,r,p,data)
    except Exception:
        logging.exception('Packet decode failed, retaining raw observation')
        with m.connect() as db: traffic.record(db,r,p,{})
async def send(mc,r,floor):
    with m.connect() as db:
        job=db.execute("""select o.* from outbox o join bot_activity b on b.outbox_id=o.id
            where o.radio=? and o.id>? and o.status='queued' order by o.id limit 1""",(r,floor)).fetchone()
        db.execute("update outbox set status='ACK timed out' where radio=? and status='awaiting ACK' and deadline<?",(r,time.time()))
    if not job:return
    valid=time.time()-job['created']<90
    if valid and job['kind']=='channel':
        slot=int(job['target'])
        valid=bool(await c.read_channel(mc,r,slot))
        with m.connect() as db:
            name,gen=c.channel_snapshot(db,r,slot)
            valid=valid and bool(name) and gen==job['channel_generation'] and name==job['channel_name']
    with m.connect() as db:
        db.execute("update outbox set status=? where id=?",('sending' if valid else 'blocked',job['id']))
    if valid: await c.dispatch(mc,r,job)
async def run():
    r=(home/'profile').read_text().strip()
    (home/'ready').unlink(missing_ok=True)
    with m.connect() as db: floor=db.execute('select coalesce(max(id),0) from outbox').fetchone()[0]
    host=ip()
    mc=await MeshCore.create_tcp(host,5000)
    if not mc: raise RuntimeError('Proxy unavailable')
    async def receive(e):
        try: await save(r,e)
        except Exception: logging.exception('Event storage failed')
    for kind in c.EVENTS: mc.subscribe(kind,receive)
    if (await mc.commands.send_appstart()).type!=E.SELF_INFO: raise RuntimeError('Handshake failed')
    for slot in range(8): await c.read_channel(mc,r,slot)
    await mc.ensure_contacts(follow=True)
    with m.connect() as db:
        for k,v in mc.contacts.items():
            c.save_contact(db,r,k,v.get('adv_name'))
            c.save_node(db,r,c.encode(k),v)
    workers=[asyncio.create_task(f(m.connect)) for f in (bot_library.weather_worker,bot_library.solar_worker)]
    failures=0
    while mc.is_connected:
        for _ in range(12):
            msg=await mc.commands.get_msg()
            if msg.type==E.ERROR:
                failures+=1
                if failures>=3: raise RuntimeError('Message sync failed')
                break
            failures=0
            if not (home/'ready').exists():
                (home/'ready').write_text(host)
                print('Connected to Heltec through proxy:',host,r,flush=True)
            if msg.type==E.NO_MORE_MSGS: break
        await send(mc,r,floor)
        await asyncio.sleep(1)
    raise ConnectionError('Disconnected')
if __name__=='__main__':
    if sys.argv[1]=='setup': setup(Path(sys.argv[2]),sys.argv[3])
    elif sys.argv[1]=='status': status()
    else: asyncio.run(run())
