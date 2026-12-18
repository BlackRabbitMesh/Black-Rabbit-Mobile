import sys,time,asyncio,os
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import worker as w
w.ip=lambda:'127.0.0.1'
w.home=Path.cwd()
w.m.DB=Path(__file__).resolve().parents[1]/'history.db'
c=w.c
def extended():
    if not Path('full').exists():return False
    try:
        pid=int(Path('full.pid').read_text())
        sockets=set()
        for f in Path(f'/proc/{pid}/fd').iterdir():
            try:sockets.add(os.readlink(f))
            except FileNotFoundError:continue
        for row in Path('/proc/net/tcp').read_text().splitlines()[1:]:
            fields=row.split()
            if fields[2]=='0100007F:1388' and fields[3]=='01' and 'socket:['+fields[9]+']' in sockets:return True
    except (ValueError, OSError):pass
    return False
import zipweather
def local(db,radio,payload,now,peer=None):
    text=str(payload.get('text','')).strip()
    if peer is None:
        if payload.get('channel_name') not in ('#test','#testing','#weather'):return
        text=text.split(': ',1)[-1]
    cmd=text.split(maxsplit=1)[0] if text else ''
    names={'!heard':'neighbors','!battery':'battery','!uptime':'uptime','!signal':'signal','!nodes':'nodes','!healthcheck':'healthcheck','!time':'time'}
    if not extended():
        names.update({'!ping':'ping','!help':'help','!stats':'stats','!path':'path','!neighbors':'neighbors','!status':'status','!test':'ping'})
    if peer is None and payload.get('channel_name')=='#weather':
        if payload.get('channel_idx')!=7:return
        req=zipweather.parse(text)
        if not req:return
        cmd,z=req
        names={cmd:'zip'}
    if cmd not in names:return

    if peer is not None and payload.get('txt_type')!=0:return
    slot=payload.get('channel_idx') if peer is None else None
    if peer is None and (type(slot)!=int or not 0<=slot<8):return
    command=cmd
    channel=slot
    text=str(payload.get('text','')).strip()
    db.execute("DELETE FROM bot_seen WHERE seen<?", (now - 86400,))
    fingerprint = hashlib.sha256(json.dumps([channel if peer is None else peer, payload.get("sender_timestamp"), text]).encode()).hexdigest()
    if not db.execute("INSERT OR IGNORE INTO bot_seen VALUES(?,?,?)", (radio, fingerprint, now)).rowcount:
        return
    last = db.execute("SELECT sent FROM bot_last WHERE radio=?", (radio,)).fetchone()
    cooldown,burst=bot_library.rate_limits(db,radio)
    if last and now - last["sent"] < cooldown:
        return
    # Cap bursts per network in addition to the existing durable cooldown and deduplication.
    if db.execute("SELECT COUNT(*) FROM bot_activity WHERE radio=? AND at>?", (radio,now-600)).fetchone()[0] >= burst:
        return

    kind=names[cmd]
    if kind=='zip':
        db.execute('INSERT OR REPLACE INTO bot_last VALUES(?,?)',(radio,now))
        zipweather.start(cmd,z,c.channel_snapshot(db,radio,7)[1])
        return
    # Use the existing template renderer with an isolated lookup for this command.
    class View:
        def execute(self,sql,args=()):
            if sql.startswith('SELECT id FROM bot_templates'):
                return db.execute('SELECT ?', (kind,))
            return db.execute(sql,args)
    reply=' '.join(names) if cmd=='!help' else bot_library.render(View(),radio,cmd,'',now,payload)
    reply = bot_library.mesh_reply(reply)
    ident = enqueue(db, radio, "channel", str(channel), reply) if peer is None else enqueue(db, radio, "direct", peer, reply)
    db.execute("INSERT INTO bot_activity VALUES(?,?,?,?,?)",(ident,radio,command,channel,now))
    db.execute("INSERT OR REPLACE INTO bot_last VALUES(?,?)", (radio, now))



from worker import bot_library,m,MeshCore,E,save,send,logging
from collector import hashlib,json,enqueue
home=Path.cwd()
import brtools
import dispatchbox
import county
original_bot=dispatchbox.wrap(brtools.hook(local))
def county_bot(db,radio,payload,now,peer=None):
    if not county.receive(db,radio,payload,now,peer):
        return original_bot(db,radio,payload,now,peer)
c.run_bot=county_bot

import owner
c.run_bot=owner.wrap(c.run_bot)
async def run():
    r='USA'
    relay_due=0
    with m.connect() as db:dispatchbox.init(db);county.init(db)
    (home/'ready').unlink(missing_ok=True)
    with m.connect() as db: floor=db.execute('select coalesce(max(id),0) from outbox').fetchone()[0]
    host='127.0.0.1'
    mc=await MeshCore.create_tcp(host,5000)
    if not mc: raise RuntimeError('Proxy unavailable')
    async def receive(e):
        try:
            if e.type==E.ACK:
                try:dispatchbox.on_ack(dispatchbox.event_code(e))
                except Exception:logging.exception('ACK processing failed')
            await save(r,e)
        except Exception: logging.exception('Event storage failed')
    for kind in c.EVENTS: mc.subscribe(kind,receive)
    if (await mc.commands.send_appstart()).type!=E.SELF_INFO: raise RuntimeError('Handshake failed')
    for slot in (*range(8),39): await c.read_channel(mc,r,slot)
    await mc.ensure_contacts(follow=True)
    with m.connect() as db:
        dispatchbox.contacts(db,mc.contacts)
        for k,v in mc.contacts.items():
            c.save_contact(db,r,k,v.get('adv_name'))
            c.save_node(db,r,c.encode(k),v)
    with m.connect() as db:brtools.dbinit(db)
    next_slot=8
    refresh=0
    sample=0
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
        if not failures and time.monotonic()>=sample:
            c.set_online(r,True)
            for fn in (mc.commands.get_stats_core,mc.commands.get_stats_radio,mc.commands.get_stats_packets):
                await fn()
            sample=time.monotonic()+22
        if not failures and time.monotonic()>=refresh:
            await c.read_channel(mc,r,next_slot)
            next_slot=(next_slot+1)%40
            refresh=time.monotonic()+(1 if not getattr(run,'swept',False) else 15)
            if next_slot==0:run.swept=True
        tick=time.time()
        key=zipweather.scheduled(tick)
        if key and tick>=zipweather.retry and await c.read_channel(mc,r,7):
            with m.connect() as db:
                if c.channel_snapshot(db,r,7)[0]=='#weather':
                    zipweather.start('!wx',zipweather.default(),c.channel_snapshot(db,r,7)[1],key)
        await send(mc,r,floor)
        if not failures and time.monotonic()>=relay_due:
            try:
                with m.connect() as db:county.tick(db,int(time.time()))
            except Exception:logging.exception('County board check failed')
            try:await dispatchbox.tick(mc)
            except Exception:logging.exception('Relay tick failed')
            relay_due=time.monotonic()+10
        await asyncio.sleep(1)
    raise ConnectionError('Disconnected')

if __name__=='__main__':asyncio.run(run())
