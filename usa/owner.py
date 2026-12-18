import diag
import re,time,secrets,sys,os,subprocess
from pathlib import Path
import dispatchbox as d,zipweather as wx
from brtools import queue_reply
def init(db):
    db.execute("create table if not exists br_owner (id integer primary key,key text,last int,stamp int,proposal text,code text,until int)")
def settings(db):
    out=dict(zip=wx.default(),schedule=Path('wx-auto').exists(),plus=not Path('br-paused').exists())
    out.update({k:d.get(db,k) for k in ('weather','board','radio','net','local')})
    if 'county' in sys.modules and db.execute("select 1 from sqlite_master where name='ncc_flags'").fetchone():
        import county
        out.update({k:bool(county.flag(db,k)) for k in ('enabled','open','auto')})
    return out
def apply(db,k,v):
    if k=='zip':
        tmp=Path('wx-default.owner')
        tmp.write_text(v);tmp.replace('wx-default')
        return
    on=v=='on'
    if k in ('schedule','plus'):
        p=Path('wx-auto' if k=='schedule' else 'br-paused')
        if on==(k=='schedule'):p.touch()
        else:p.unlink(missing_ok=True)
    elif k in ('enabled','open','auto'):
        import county
        if on and county.target(db) is None:return 'No unique #nccboard slot.'
        county.setflag(db,k,int(on))
        if not on and k!='open':db.execute('update ncc_posts set pending=0')
    else:d.put(db,k,on)
def link():
    s=subprocess.run(['/usr/sbin/ip','-4','-o','addr','show'],capture_output=True,text=True,timeout=2).stdout
    return ' '.join(k+' '+v for k,v in re.findall(r'\d+: (bnep\d+|tailscale0)\s+inet ([0-9.]+)',s)) or 'No Bluetooth or Tailscale IPv4'
def handle(db,radio,p,now,peer):
    if radio!='USA' or not peer or p.get('txt_type')!=0 or 'channel_idx' in p:return
    row=db.execute('select * from br_owner where id=1').fetchone()
    if not row or peer!=row['key'] or p.get('pubkey_prefix')!=peer[:12] or not d.unique(db,peer):return
    stamp=p.get('sender_timestamp')
    if type(stamp)!=int or not now-300<=stamp<=now+60 or stamp<=row['stamp'] or now-row['last']<10:return
    text=p['text'].lower().strip()
    if len(text)>60:return
    args=text.split()[1:]
    opts=settings(db)
    msg='!ctl help for commands | !ctl status | !ctl mail'
    action=' '.join(args)
    if action in diag.CHECKS:
        db.execute('update br_owner set last=?,stamp=?',(int(now),stamp))
        diag.asyncio.get_running_loop().create_task(diag.reply(action,peer))
        return
    if action in diag.ACTIONS or re.fullmatch('drop [0-9]{1,12}',action):
        code=secrets.token_hex(5)
        db.execute('update br_owner set proposal=?,code=?,until=?',('action '+action,code,now+180))
        msg=f'Confirm {action}? Wait 10s. DM !ctl yes {code} within 3 min. !ctl cancel to abort.'
    elif args and args[0] in ('help','test','queue','mail','peers'):
        msg=extra(db,args,peer,int(now))
    elif args in ([],['status']):
        msg=' '.join(k+'='+('1' if v else '0') if type(v)==bool else k+'='+v for k,v in opts.items())
    elif args==['link']:msg=link()
    elif args==['cancel']:
        db.execute("update br_owner set code='',proposal='',until=0")
        msg='Pending change cancelled'
    elif len(args)==2:
        opts.update(relay=True,remote=True)
        k,v=args
        if k=='yes':
            if now<=row['until'] and row['code'] and secrets.compare_digest(row['code'].encode(),v.encode()):
                key,val=row['proposal'].split(' ',1)
                db.execute("update br_owner set code='',proposal='',until=0")
                if key=='action' and val in diag.ACTIONS:
                    msg=diag.invoke(val)
                elif key=='action' and re.fullmatch('drop [0-9]{1,12}',val):
                    n=val.split()[1]
                    changed=db.execute("update rb_mail set state='cancelled',body='',finished=?,note='' where id=? and state in ('waiting','pending')",(int(now),n)).rowcount
                    msg='Cancelled #'+n if changed else 'Job not active'
                else:msg=(apply(db,key,val) or 'Applied '+row['proposal']) if key in opts else 'Unavailable' 
            else:msg='Invalid or expired confirmation'
        elif k in opts and (re.fullmatch('[0-9]{5}',v) if k=='zip' else v in ('on','off')):
            code=secrets.token_hex(4)
            db.execute('update br_owner set proposal=?,code=?,until=?',(k+' '+v,code,now+180))
            msg=f'Change {k} to {v}? After 10s send !ctl yes {code} within 3 min'
    db.execute('update br_owner set last=?,stamp=?',(int(now),stamp))
    queue_reply(db,'owner',peer,None,None,msg,now)
def wrap(fn):
    def route(db,radio,payload,now,peer=None):
        if str(payload.get('text','')).strip().lower().split()[:1]==['!ctl']:
            return handle(db,radio,payload,now,peer)
        return fn(db,radio,payload,now,peer)
    return route
def manage(action):
    with d.m.connect() as db:
        init(db)
        if action=='disable':
            db.execute('delete from br_owner')
            print('Mesh control disabled');return
        if action=='status':
            print('Owner',db.execute('select key from br_owner').fetchone() is not None)
            print(settings(db));return
        for key,name in db.execute('select key,name from rb_contact where kind=1'):
            if d.unique(db,key):print(ascii(name),key)
        key=input('Paste the independently verified full public key of your OTHER companion or Enter to cancel > ').strip().lower()
        if not key:return
        if not re.fullmatch('[a-f0-9]{64}',key) or not d.unique(db,key):raise SystemExit('No unique companion match')
        db.execute('insert or replace into br_owner values(1,?,0,?,"","",0)',(key,int(time.time())-1))
        print('Owner enrolled. DM !ctl status from that companion.')
# Black Rabbit mail help v1
PAGES=[
'!ctl help N: 1 setup 2 wx 3 board 4 relay 5 queue 6 confirm 7 RF 8 NCC 9 checks 10 recovery 11 ACK 12 BT 13 health. 10s.',
'1 Settings: !ctl status (1=on) | !ctl link (IPs) | !ctl plus on/off | !ctl local on/off | !ctl radio on/off',
'2 Weather: !ctl zip 10001 | !ctl weather on/off | !ctl schedule on/off (8am/6pm ET). #weather: !wx 10001',
'3 Boards: !ctl board on/off (owner slots) | !ctl enabled on/off (NCC) | !ctl open on/off | !ctl auto on/off',
'4 Relay: !ctl mail | !ctl relay on/off | !ctl remote on/off | !relay alias text (80 bytes) | !receipt ID. Wait 30s.',
'5 Queue: !ctl test (send to me) | !ctl queue | !ctl queue ID | !ctl peers 1. Manage contacts/cancel jobs via ~/br-menu.',
'6 Confirm: wait 10s, then !ctl yes CODE within 3 min. !ctl cancel drops a pending change. New requests replace it.',
'7 Radio: !ctl net on/off | !br rf | !br traffic | !br routes | !br last | !br health | !br heard | !br net',
'8 On #nccboard: !help !latest !post text !board1. In DM: !br board 1 through 5. Use !ctl help 3 for controls.',
'9 !ctl ip | !ctl internet | !ctl uptime | !ctl services | !ctl power | !ctl network (last event)',
'10 !ctl bt connect | !ctl bt restart | !ctl wifi on | !ctl reboot (local opt-in). Confirm each via !ctl yes CODE',
'11 Recipient DM !got ID stops retries. Owner !ctl drop ID cancels a job. !ctl queue ID shows result.',
'12 !ctl bluetooth | !ctl failures | !ctl bt reset (offline only, confirm with !ctl yes CODE). Wait 2 min.',
'13 !ctl health | !ctl outages | !ctl autoreboot off (confirm). Arm once via SSH. !ctl network for last event.'
]
def extra(db,args,peer,now):
    if args[0]=='help':
        return PAGES[int(args[1])] if len(args)==2 and args[1] in map(str,range(1,len(PAGES))) else PAGES[0]
    if args==['mail']:
        n=db.execute("select count(*) from rb_mail where state in ('waiting','pending')").fetchone()[0]
        return f"relay={int(d.get(db,'relay'))} remote={int(d.get(db,'remote'))} pending={n}/20 | !ctl test | !ctl peers | !ctl queue"
    if args[0]=='peers':
        page=int(args[1]) if len(args)==2 and re.fullmatch('[1-9][0-9]?',args[1]) else 1
        names=[r[0]+('+' if r[1] else '') for r in db.execute('select alias,accept from rb_peer order by alias limit 5 offset ?',((page-1)*5,))]
        return f'Peers {page} (+ can send): '+(', '.join(names) or 'none')+f' | !ctl peers {page+1}'
    if args==['test']:
        r=db.execute('select alias from rb_peer where key=?',(peer,)).fetchone()
        if not r:return 'Add your own companion under D in ~/br-menu first.'
        if db.execute("select 1 from rb_mail where dest=? and origin='operator' and state in ('waiting','pending')",(peer,)).fetchone():return 'Already queued for you. Send !ctl queue'
        result=d.submit(db,'operator',r[0],'Black Rabbit relay test',now)
        if result.startswith('Queued'):
            n=db.execute('select last_insert_rowid()').fetchone()[0]
            db.execute('update rb_mail set due=? where id=?',(now+20,n))
            return f'Test #{n} queued for you. After receipt DM !got {n} if still pending. Check !ctl queue {n}'
        return result
    if args==['queue']:
        rows=db.execute("select id,state from rb_mail order by finished is null desc,id desc limit 4")
        return 'Queue: '+(' | '.join(f'#{i} {s}' for i,s in rows) or 'empty')
    if args[0]=='queue' and len(args)==2 and re.fullmatch('[0-9]{1,12}',args[1]):
        r=db.execute('select id,alias,state,attempts,note from rb_mail where id=?',(args[1],)).fetchone()
        return f'#{r[0]} to {r[1]} | {r[2]} | attempts {r[3]}/5 | {r[4]}' if r else 'No matching job.'
    return PAGES[0]

