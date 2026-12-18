import local,dispatchbox as d,zipweather as wx
import re,time,sys,subprocess as sp,configparser,os,tempfile,shutil
from pathlib import Path
def yn(v):return 'ON ' if v else 'OFF'
def safe(v):return ''.join(ch if ch.isprintable() else '?' for ch in str(v))
def ask(prompt):return input(prompt+' > ').strip()
def active(name):return sp.run(['systemctl','is-active','--quiet',name]).returncode==0
def atomic(p,data):
    with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:f.write(data)
    os.replace(f.name,p)
def options(raw):
    c=configparser.ConfigParser(interpolation=None)
    c.read_string(raw)
    return sorted((k,c.getboolean(k,'enabled')) for k in c if k.endswith('_Command') and c.has_option(k,'enabled'))
def edit(raw,k):
    parts=re.split(r'(?m)^(?=\[)',raw)
    for i,s in enumerate(parts):
        if s.startswith('['+k+']'):
            parts[i],n=re.subn(r'(?im)^([ \t]*enabled[ \t]*=[ \t]*)(true|false|yes|no|1|0)(?=[ \t]*$)',lambda m:m[1]+('false' if dict(options(raw))[k] else 'true'),s)
            assert n==1
    out=''.join(parts)
    assert dict(options(out))[k]!=dict(options(raw))[k]
    return out
def commands():
    p=Path('app/config.ini')
    raw=p.read_text()
    opts=options(raw)
    for i,(k,v) in enumerate(opts,1):print(i,yn(v),safe(k))
    a=ask('Toggle number or Enter to return')
    if not a.isdecimal() or not 1<=int(a)<=len(opts):return
    k,v=opts[int(a)-1]
    if k.lower().split('_')[0] in ('repeater','schedule','webviewer','alert','advert','announcements','feed','greeter','multitest','hacker'):
        print('Read only. Review permissions and broadcast settings separately.');return
    update=edit(raw,k)
    if ask('Set '+safe(k)+' '+yn(not v)+' and restart br-full? Type YES')!='YES':return
    sp.run(['sudo','-v'],check=True)
    if not active('br-full') or p.read_text()!=raw or p.is_symlink():raise ValueError('Bot inactive or config changed')
    backup=Path('desk-config-'+str(time.time_ns()))
    atomic(backup,p.read_bytes())
    print('Backup',backup.absolute())
    try:
        atomic(p,update.encode())
        sp.run(['sudo','systemctl','restart','br-full'],check=True)
        for _ in range(45):
            time.sleep(1)
            if active('br-full') and local.extended():
                time.sleep(3)
                if local.extended():return
        raise ValueError('No proxy connection')
    except BaseException:
        atomic(p,backup.read_bytes())
        sp.run(['sudo','systemctl','restart','br-full'])
        print('Restored config')
        raise
def cancel(db,where,args):
    print('Cancelled',db.execute("update rb_mail set state='cancelled',body='',finished=? where state in ('waiting','pending') and "+where,(int(time.time()),*args)).rowcount)
def directory(db):
    for alias,key,send in db.execute('select * from rb_peer'):print(alias,key[:12],'can submit',yn(send))
    action=ask('Enter A to add, R to revoke, or Enter to go back').lower()
    if action=='r':
        a=ask('Alias to remove and cancel related jobs').lower()
        r=db.execute('select key from rb_peer where alias=?',(a,)).fetchone()
        if r:
            db.execute('delete from rb_peer where alias=?',(a,))
            cancel(db,'(origin=? or dest=?)',(r[0],r[0]))
    if action!='a':return
    rows=[r for r in db.execute('select key,name from rb_contact order by name') if d.unique(db,r[0])]
    for i,(key,name) in enumerate(rows,1):print(i,safe(name),key[:12])
    x=ask('Companion number or Enter')
    if not x.isdecimal() or not 1<=int(x)<=len(rows):return
    key=rows[int(x)-1][0]
    print('Verify full public key with owner',key)
    a=ask('New alias, 3-12 letters or digits').lower()
    if not re.fullmatch('[a-z][a-z0-9]{2,11}',a) or a=='operator':raise ValueError('Invalid alias')
    allow=ask('Allow this person to submit to other approved aliases? Type YES')=='YES'
    if ask('Confirm by typing final 6 key digits').lower()==key[-6:]:
        db.execute('insert into rb_peer values(?,?,?)',(a,key,int(allow)))
def board(db):
    for n in '12345':print(n,safe(local.brtools.radio_report(db,'board',[n],None,time.time())))
    n=ask('Slot 1-5 or Enter')
    if n not in list('12345'):return
    filename='br-bulletin.json' if n=='1' else 'br-bulletin-'+n+'.json'
    body=ask('New bulletin, - clears, Enter keeps')
    if body=='-':Path(filename).unlink(missing_ok=True)
    elif body:
        if len(body.encode())>105 or not body.isprintable():raise ValueError('Max 105 printable bytes')
        hours=int(ask('Hours 1-168, default 24') or 24)
        if not 1<=hours<=168:raise ValueError('Invalid hours')
        wx.put(filename,dict(body=body,until=time.time()+hours*3600))
def menu():
    labels=['Relay engine','Remote DM submissions','Bulletin reads','Local legacy replies','ZIP weather requests','Net check-ins','RF reports']
    for name in ['br-usb','br-logger','br-phone','br-full','br-pan.timer']:print(name,yn(active(name)))
    print('Extended bot TCP',yn(local.extended()))
    while True:
        with d.m.connect() as db:
            print('\nBLACK RABBIT   |   USA')
            for i,k in enumerate(d.policy,1):print(i,yn(d.get(db,k)),labels[i-1])
            print('8',yn(not Path('br-paused').exists()),'Plus commands')
            print('9',yn(Path('wx-auto').exists()),'Scheduled weather   Z ZIP',safe(wx.default()))
            print('C County board   B Bulletin   E Extended commands\nD Directory   M Send later   Q Queue\nX Exit        Numbers toggle settings')
            if 'status' in sys.argv:return
            a=ask('Choose').lower()
            if a=='x':return
            if a in list('1234567'):
                k=list(d.policy)[int(a)-1]
                if k in ('relay','remote') and not d.get(db,k) and ask('Resume eligible jobs? Type YES')!='YES':continue
                d.put(db,k,not d.get(db,k))
            elif a in ('8','9'):
                p=Path('br-paused' if a=='8' else 'wx-auto')
                if p.exists():p.unlink()
                else:p.touch()
            elif a=='z':
                z=ask('Default ZIP')
                if re.fullmatch('[0-9]{5}',z):atomic(Path('wx-default'),z.encode())
            elif a=='c':local.county.menu(db)
            elif a=='b':board(db)
            elif a=='e':commands()
            elif a=='d':directory(db)
            elif a=='m':
                alias=ask('Recipient alias').lower()
                body=ask('Message, max 80 bytes')
                if ask('Queue now for '+safe(alias)+'? Type YES')=='YES':print(d.submit(db,'operator',alias,body,int(time.time())))
            elif a=='q':
                for r in db.execute("select id,alias,state,attempts,datetime(due,'unixepoch','localtime'),note from rb_mail order by finished is null desc,id desc limit 40"):
                    print('#',r[0],r[1],r[2],'tries',r[3],*(r[4:] if r[2] in d.ACTIVE else []))
                n=ask('Cancel ID or Enter')
                if n.isdecimal():cancel(db,'id=?',(n,))
if __name__=='__main__':
    os.umask(0o077)
    while True:
        try:menu();break
        except (EOFError,KeyboardInterrupt):break
        except Exception as e:
            print('Action failed',safe(e))
            if 'status' in sys.argv:raise
            ask('Enter to continue')
