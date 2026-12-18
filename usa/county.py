import time,re,hashlib
from worker import c,m
from brtools import queue_reply
NAME='#nccboard'
def init(db):
    db.execute('create table if not exists ncc_posts(id integer primary key autoincrement, at int, author text, body text, expires int, pending int)')
    db.execute('create table if not exists ncc_flags(k text primary key,v int)')
def flag(db,k):
    row=db.execute('select v from ncc_flags where k=?',(k,)).fetchone()
    return row[0] if row else 0
def setflag(db,k,v):db.execute('insert or replace into ncc_flags values(?,?)',(k,v))
def target(db):
    slots=db.execute("select slot from radio_channels where radio='USA' and name=?",(NAME,)).fetchall()
    if len(slots)==1 and 1<=slots[0][0]<40:return slots[0][0]
def add(db,t,name,body,operator=False):
    if not body or not body.isprintable() or len(body.encode())>80 or body.startswith('!'):return
    if db.execute('select 1 from ncc_posts where body=? and at>?',(body,t-86400)).fetchone():return
    if not operator:
        if not flag(db,'open') or db.execute("select 1 from ncc_posts where author=? and at>?",(name,t-300)).fetchone():return
        if db.execute("select count(*) from ncc_posts where at>? and author!='Desk'",(t-3600,)).fetchone()[0]>=6:return
    return db.execute('insert into ncc_posts(at,author,body,expires,pending) values(?,?,?,?,?)',(t,name,body,t+86400,int(bool(flag(db,'auto'))))).lastrowid
def render(row):
    return f"NCC #{row['id']} {row['author']} | {row['body']}"
def emit(db,slot,t,body):
    if t-flag(db,'tx')<30:return False
    if db.execute("select count(*) from bot_activity where at>? and trigger='!br ncc'",(t-600,)).fetchone()[0]>=8:return False
    if queue_reply(db,'ncc',None,slot,c.channel_snapshot(db,'USA',slot),body,t):
        setflag(db,'tx',t);return True
def receive(db,radio,p,now,peer=None):
    if peer is not None or radio!='USA' or p.get('channel_name')!=NAME:return False
    slot=target(db)
    if slot is None or slot!=p.get('channel_idx') or not flag(db,'enabled') or p.get('txt_type',0)!=0:return True
    name,sep,text=str(p.get('text','')).partition(': ')
    stamp=p.get('sender_timestamp')
    if not sep or type(stamp)!=int or not -300<=now-stamp<=900:return True
    name='@'+(re.sub('[^a-zA-Z0-9._ -]','',name).strip()[:12] or 'guest')
    text=text.strip()
    if text.lower().startswith('!post '):
        add(db,int(now),name,text[6:].strip());return True
    # NCC help v4
    cmd=' '.join(text.lower().split())
    read=re.fullmatch(r'!(?:board|read) ?#?([0-9]{1,9})',cmd)
    page=re.fullmatch(r'!(?:board page|bbs|list) ([1-9][0-9]{0,2})',cmd)
    if page:cmd='!board'
    if cmd in ('!bbs','!list'):cmd='!board'
    if cmd in ('!bbs help','!commands'):cmd='!help'
    if not read and cmd not in ('!board','!latest','!help','!board help','!boardhelp','!ncc','!read','!post'):return True
    tag='req'+hashlib.sha256(str((name,text.lower(),stamp)).encode()).hexdigest()
    if flag(db,tag):return True
    number=int(read[1]) if read else 0
    if read and not number:return True
    kind=number or {'!latest':-1,'!board':-2,'!post':-3}.get(cmd,-4)
    if page:kind=-10-int(page[1])
    if send_read(db,slot,now,kind):
        if flag(db,'hold')==kind:setflag(db,'hold',0)
    elif 0<=now-flag(db,'tx')<30 and (not flag(db,'hold') or now>flag(db,'until')):
        setflag(db,'hold',kind)
        setflag(db,'until',int(now)+60)
        setflag(db,'heldslot',slot)
    else:return True
    setflag(db,tag,int(now))
    return True
def send_read(db,slot,now,kind):
    number=max(0,kind)
    cmd={-1:'!latest',-2:'!board',-3:'!post',-4:'!help'}.get(kind)
    if number or cmd=='!latest':
        if number:
            r=db.execute('select * from ncc_posts where id=? and expires>?',(number,now)).fetchone()
        else:
            r=db.execute('select * from ncc_posts where expires>? order by id desc limit 1',(now,)).fetchone()
        body=render(r) if r else 'NCC | No active notice found. !board lists IDs | !help'
    elif cmd=='!board' or kind<-10:
        page=-kind-10 if kind<-10 else 1
        ids=[str(r[0]) for r in db.execute('select id from ncc_posts where expires>? order by id desc limit 5 offset ?',(now,5*(page-1)))]
        total=db.execute('select count(*) from ncc_posts where expires>?',(now,)).fetchone()[0]
        more=f' | !list {page+1}' if total>page*5 else ''
        body=f'NCC {total} active | IDs '+(','.join(ids) or 'none')+(' | Read !board'+ids[0] if ids else ' | !board')+more+' | !help'
    elif cmd=='!post':
        body='NCC | !post Your message | 80 bytes max | 1 per 5 min | Posts expire after 24h' if flag(db,'open') else 'NCC | Posting closed. !board lists IDs.'
    else:
        body='NCC | !board list | !board1 read #1 | !latest newest | '+('!post text (80 bytes)' if flag(db,'open') else 'Posting closed')+' | 24h posts | Wait 30s'
    return emit(db,slot,now,body)
def tick(db,t):
    db.execute('delete from ncc_posts where expires<=?',(t,))
    db.execute("delete from ncc_flags where k like 'req%' and v<?",(t-86400,))
    slot=target(db)
    hold=flag(db,'hold')
    if hold:
        if slot!=flag(db,'heldslot') or t>flag(db,'until') or not flag(db,'enabled'):
            setflag(db,'hold',0)
        elif t-flag(db,'tx')>=30:
            setflag(db,'hold',0)
            send_read(db,slot,t,hold)
    if slot is None or not flag(db,'enabled') or not flag(db,'auto') or t-flag(db,'announce')<90:return
    r=db.execute('select * from ncc_posts where pending=1 order by id limit 1').fetchone()
    if r and emit(db,slot,t,render(r)):
        db.execute('update ncc_posts set pending=0 where id=?',(r['id'],))
        setflag(db,'announce',t)
def menu(db):
    t=int(time.time())
    print('New Castle County | #nccboard | slot',target(db) or 'missing or ambiguous')
    for k in ('enabled','open','auto'):print(k,'ON' if flag(db,k) else 'OFF')
    for r in db.execute('select * from ncc_posts where expires>? order by id desc limit 30',(t,)):
        print(render(r),'waiting' if r['pending'] else '')
    a=input('1 Board  2 Public posting  3 Auto announce  P Publish  D Delete  Enter Back > ').strip().lower()
    if a in ('1','2','3'):
        k=('enabled','open','auto')[int(a)-1]
        v=1-flag(db,k)
        if v and target(db) is None:print('Add #nccboard to the radio first');return
        setflag(db,k,v)
        if not v and k in ('auto','enabled'):db.execute('update ncc_posts set pending=0')
        print(k,'ON' if v else 'OFF')
    elif a=='p' and flag(db,'enabled'):
        body=input('Public notice (80 bytes max) > ').strip()
        if input('Publish to #nccboard? YES > ')=='YES':print('Notice',add(db,int(time.time()),'Desk',body,True) or 'rejected or duplicate')
    elif a=='d':
        n=input('Remove ID > ').strip()
        if n.isdecimal():db.execute('delete from ncc_posts where id=?',(n,))
