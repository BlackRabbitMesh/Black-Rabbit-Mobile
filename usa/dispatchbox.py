"""Opt-in direct-message queue, driven by the existing single-device logger."""
import asyncio, hashlib, json, logging, re, time
from pathlib import Path
from worker import m, c, E
from brtools import queue_reply
policy={'relay':False,'remote':False,'board':True,'local':True,'weather':True,'net':True,'radio':True}
ACTIVE=('waiting','pending')
def init(db):
    for stmt in [
    "create table if not exists rb_setting(k text primary key,v text)",
    "create table if not exists rb_contact(key text primary key,name text,kind int)",
    "create table if not exists rb_peer(alias text primary key,key text unique,accept int)",
    """create table if not exists rb_mail(id integer primary key autoincrement, origin text, dest text, alias text, body text,
    token text unique, created int, due int, attempts int default 0,state text default 'waiting',note text default '', finished int)""",
    'create table if not exists rb_codes(code text, id int, primary key(code,id))',
    'create table if not exists rb_rate(k text primary key,t int)']:
        db.execute(stmt)
def get(db,k):
    r=db.execute('select v from rb_setting where k=?',(k,)).fetchone()
    return bool(int(r[0])) if r else policy[k]
def put(db,k,v):
    db.execute('insert or replace into rb_setting values(?,?)',(k,str(int(v))))
def contacts(db,entries):
    db.execute('delete from rb_contact')
    for key,meta in entries.items():
        if re.fullmatch('[0-9a-f]{64}',key):
            db.execute('insert into rb_contact values(?,?,?)',(key,meta.get('adv_name') or '',meta.get('type')))
def unique(db,key):
    rows=db.execute('select key,kind from rb_contact where substr(key,1,12)=?',(key[:12],)).fetchall()
    return len(rows)==1 and rows[0][0]==key and rows[0][1]==1
def submit(db,origin,alias,body,now,token=None):
    if not get(db,'relay'):return 'Relay paused.'
    sender='operator'
    if origin!='operator':
        actor=db.execute('select alias from rb_peer where key=? and accept=1',(origin,)).fetchone()
        if not actor or not get(db,'remote') or not unique(db,origin):return None
        sender=actor[0]
    if token and db.execute('select id from rb_mail where token=?',(token,)).fetchone():return None
    who=db.execute('select key from rb_peer where alias=?',(alias,)).fetchone()
    if not who or not unique(db,who[0]) or who[0]==origin:return 'Choose another approved companion alias.'
    body=body.strip()
    if not body or not body.isprintable() or len(body.encode())>80 or body.startswith('!'):return 'Send 1-80 bytes of plain text. No commands.'
    n=db.execute("select count(*) from rb_mail where state in ('waiting','pending')").fetchone()[0]
    if n>=20 or db.execute("select count(*) from rb_mail where origin=? and created>?",(origin,now-3600)).fetchone()[0]>=6:return 'Queue or hourly limit reached.'
    ident=db.execute('insert into rb_mail(origin,dest,alias,body,token,created,due) values(?,?,?,?,?,?,?)',
        (origin,who[0],alias,sender+': '+body,token,now,now)).lastrowid
    return f'Queued #{ident} for {alias}. DM !receipt {ident} for status.'
def inbound(db,peer,text,payload,now):
    if not peer or payload.get('txt_type')!=0 or not get(db,'remote') or not get(db,'relay'):return
    if not db.execute('select 1 from rb_peer where key=? and accept=1',(peer,)).fetchone() or not unique(db,peer):return
    stamp=payload.get('sender_timestamp')
    if not isinstance(stamp,int) or not -300<=now-stamp<=900:return
    parts=text.split(maxsplit=2)
    token=hashlib.sha256(json.dumps([peer,text,stamp]).encode()).hexdigest()
    if db.execute('select 1 from rb_rate where k in (?,?) and t>?',(peer,'incoming',now-30)).fetchone():return
    if db.execute('select 1 from rb_rate where k=?',(token,)).fetchone():return
    if parts[0].lower()=='!receipt':
        r=db.execute('select id,state,attempts from rb_mail where origin=? and id=?',(peer,parts[1].lstrip('#')[:16] if len(parts)==2 else '')).fetchone()
        msg=f'#{r[0]} {r[1]}, attempts {r[2]}' if r else 'No matching receipt.'
    elif len(parts)==3:msg=submit(db,peer,parts[1].lower(),parts[2],now,token)
    else:msg='DM !relay alias text or !receipt ID'
    if msg:
        for k in [peer,'incoming',token]:db.execute('insert or replace into rb_rate values(?,?)',(k,now))
        queue_reply(db,'relay',peer,None,None,msg,now)
def wrap(original):
    def handle(db,radio,payload,now,peer=None):
        text=str(payload.get('text','')).strip()
        if not peer and not text.startswith('!'):text=text.split(': ',1)[-1].strip()
        args=text.lower().split()
        if not args:return
        cmd=args[0]
        if cmd=='!got':
            received(db,peer,args,payload,int(now))
            return
        if cmd in ('!relay','!receipt'):
            inbound(db,peer,text,payload,int(now));return
        if cmd=='!br':
            sub=args[1] if len(args)>1 else ''
            if sub=='board' and not get(db,'board'):return
            if sub in ('in','out','net') and not get(db,'net'):return
            if sub in ('rf','traffic','trend','last','routes','heard','seen','health') and not get(db,'radio'):return
            if sub in ('dry','wind','alerts') and not get(db,'weather'):return
        elif cmd in ('!alerts','!wind','!dry') or (not peer and payload.get('channel_name')=='#weather'):
            if not get(db,'weather'):return
        elif not get(db,'local'):return
        return original(db,radio,payload,now,peer)
    return handle
def ack(db,code,now):
    code=normalize(code)
    if not code:return
    ids=db.execute("""select distinct m.id from rb_mail m join rb_codes a on a.id=m.id
      where a.code=? and m.created>=?""",(code,now-86400)).fetchall()
    if len(ids)==1:
        db.execute("update rb_mail set state='radio ACK',body='',finished=?,note='' where id=? and state in ('waiting','pending','unconfirmed')",(now,ids[0][0]))
def housekeeping(db,t):
    db.execute("update rb_mail set state='expired',body='',finished=? where created<=? and state in ('waiting','pending')",(t,t-86400))
    db.execute("update rb_mail set state='unconfirmed',body='',finished=? where attempts>=5 and due<=? and state='pending'",(t,t))
    db.execute('delete from rb_mail where finished<?',(t-7*86400,))
    db.execute('delete from rb_codes where id not in (select id from rb_mail)')
    db.execute('delete from rb_rate where t<?',(t-86400,))
def allowed(db,row):
    if not get(db,'relay'):return False
    if row['origin']!='operator' and (not unique(db,row['origin']) or not get(db,'remote') or not db.execute('select 1 from rb_peer where key=? and accept=1',(row['origin'],)).fetchone()):return False
    return bool(db.execute('select 1 from rb_peer where alias=? and key=?',(row['alias'],row['dest'])).fetchone())
def reserve(db,t):
    db.execute('begin immediate')
    reconcile(db,t)
    housekeeping(db,t)
    if not get(db,'relay') or db.execute("select 1 from rb_rate where k='tx' and t>?",(t-60,)).fetchone():return
    for row in db.execute("select * from rb_mail where state in ('waiting','pending') and attempts<5 and due<=? order by due,id",(t,)).fetchall():
        if not allowed(db,row):continue
        if not unique(db,row['dest']):
            db.execute("update rb_mail set due=?,note='check contact' where id=?",(t+300,row['id']));continue
        db.execute("update rb_mail set state='pending',attempts=attempts+1,due=?,note='waiting for ACK' where id=?",
            (t+(120,600,1800,7200,600)[row['attempts']],row['id']))
        db.execute("insert or replace into rb_rate values('tx',?)",(t,))
        return row
async def tick(mc):
    t=int(time.time())
    with m.connect() as db:
        if t>=getattr(tick,'audit',0):
            reconcile(db,t)
            tick.audit=t+60
        if not get(db,'relay') or not db.execute("select 1 from rb_mail where state in ('waiting','pending') and attempts<5 and due<=?",(t,)).fetchone():
            if t>=getattr(tick,'cleanup',0):
                housekeeping(db,t)
                tick.cleanup=t+60
            return
        if db.execute("select 1 from rb_rate where k='poll' and t>?",(t-60,)).fetchone():return
        housekeeping(db,t)
        db.execute("insert or replace into rb_rate values('poll',?)",(t,))
    result=await asyncio.wait_for(mc.commands.get_contacts(),30)
    if result.type!=E.CONTACTS:return
    with m.connect() as db:contacts(db,result.payload)
    with m.connect() as db:
        row=reserve(db,int(time.time()))
    if not row:return
    with m.connect() as db:
        if not db.execute("select 1 from rb_mail where id=? and state='pending'",(row['id'],)).fetchone() or not allowed(db,row):return
    code=None
    wait=0
    try:
        result=await asyncio.wait_for(mc.commands.send_msg(bytes.fromhex(row['dest']),f"[BR#{row['id']} DM !got {row['id']}] "+row['body'],
            timestamp=row['created'],attempt=row['attempts']),15)
        if result.type==E.MSG_SENT:
            code=normalize(result.payload.get('expected_ack')) or normalize((getattr(result,'attributes',None) or {}).get('expected_ack'))
            wait=min(7200,int(result.payload.get('suggested_timeout',0)/1000)+10)
    except Exception as e:logging.warning('Relay attempt: %s',type(e).__name__)
    with m.connect() as db:
        db.execute('begin immediate')
        if code and len(code)==8:
            db.execute('insert or ignore into rb_codes values(?,?)',(code,row['id']))
            db.execute("update rb_mail set due=max(due,?) where id=?",(t+wait,row['id']))
            # The event callback may have run before send_msg returned.
            if db.execute('select 1 from rb_rate where k=? and t>=?',('ack:'+code,t)).fetchone():ack(db,code,int(time.time()))
        else:db.execute("update rb_mail set note='no send confirmation' where id=? and state='pending'",(row['id'],))
def on_ack(code):
    code=normalize(code)
    if not code:return
    t=int(time.time())
    with m.connect() as db:
        db.execute('insert or replace into rb_rate values(?,?)',('ack:'+code,t))
        ack(db,code,t)

def normalize(code):
    if isinstance(code,(bytes,bytearray,memoryview)):code=bytes(code).hex()
    if isinstance(code,str) and re.fullmatch('[a-fA-F0-9]{8}',code):return code.lower()
def event_code(e):
    for obj in (e.payload,getattr(e,'attributes',None)):
        if isinstance(obj,dict):
            for k in ('code','ack_code'):
                if normalize(obj.get(k)):return normalize(obj[k])
def reconcile(db,t):
    codes=dict(db.execute("""select a.code,min(m.created) from rb_codes a join rb_mail m on m.id=a.id
      where m.state in ('waiting','pending','unconfirmed') and m.created>=? group by a.code""",(t-86400,)))
    if not codes:return
    for code,since in codes.items():
        if db.execute('select 1 from rb_rate where k=? and t>=?',('ack:'+code,since)).fetchone():ack(db,code,t)
    for stamp,data in db.execute("select timestamp,payload from events where radio='USA' and event_type=? order by rowid desc limit 256",(E.ACK.value,)):
        try:
            import datetime
            seen=datetime.datetime.fromisoformat(stamp).timestamp()
            obj=json.loads(data)
            code=normalize(obj.get('code')) or normalize(obj.get('ack_code'))
            if code in codes and codes[code]<=seen<=t+1:ack(db,code,t)
        except (TypeError,ValueError,AttributeError):continue
def received(db,peer,args,p,t):
    if len(args)!=2 or not peer or p.get('txt_type')!=0 or 'channel_idx' in p or p.get('pubkey_prefix')!=peer[:12] or not unique(db,peer):return
    n=args[1].lstrip('#')
    stamp=p.get('sender_timestamp')
    if not re.fullmatch('[0-9]{1,12}',n) or type(stamp)!=int or not t-900<=stamp<=t+60:return
    if db.execute("""update rb_mail set state='recipient OK',body='',note='',finished=? where id=? and dest=?
        and attempts>0 and created>=? and created<=? and state in ('pending','unconfirmed')""",(t,n,peer,t-86400,stamp+60)).rowcount:
        queue_reply(db,'got',peer,None,None,f'#{n} recipient confirmed. Retries stopped.',t)
