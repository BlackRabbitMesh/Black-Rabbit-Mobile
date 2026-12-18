"""Root-owned. No user scripts, shell parsing, or arbitrary arguments."""
import os,sys,time,subprocess as sp,socket,struct,pwd,threading,re,fcntl,logging
from pathlib import Path
from logging.handlers import RotatingFileHandler
os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin',LC_ALL='C')
PAN=''
DIR=Path('/run/br-guard')
ACTIONS={'autoreboot off','bt reset','bt connect','bt restart','wifi on','reboot'}
def call(*args,timeout=8):
    try:
        p=sp.run(args,stdout=sp.PIPE,stderr=sp.DEVNULL,timeout=timeout,text=True,errors='replace')
        return p.stdout.strip() if p.returncode==0 else None
    except (OSError,sp.TimeoutExpired):return None
def log(msg):
    logger=logging.getLogger('br')
    if not logger.handlers:
        h=RotatingFileHandler('/var/log/br-guard/events.log',maxBytes=128000,backupCount=2)
        h.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        logger.addHandler(h)
    logger.warning(msg)
    (DIR/'latest').write_text(time.strftime('%m-%d %H%M ') + msg)
    (DIR/'latest').chmod(0o644)
    print(msg,flush=True)
def up(uuid,wait):
    return call('nmcli','-w',str(wait),'connection','up','uuid',uuid,timeout=wait+4) is not None
def pan():
    a=call('nmcli','-g','UUID','connection','show','--active')
    if a is None:return 'unknown'
    if PAN not in a.splitlines():return 'offline'
    addr=(call('nmcli','-g','IP4.ADDRESS','connection','show','uuid',PAN) or '').splitlines()
    for line in (call('ip','-o','-4','addr','show') or '').splitlines():
        f=line.split()
        if len(f)<4 or not re.fullmatch('bnep[0-9]+',f[1]) or f[3] not in addr:continue
        dev=f[1]
        route=call('ip','-4','route','show','default','dev',dev)
        if route is None:return 'unknown'
        g=re.search(r'default via ([0-9.]+)',route)
        if not g:return 'no route'
        gw=g[1]
        if call('ping','-n','-I',dev,'-c1','-W3',gw) is not None:return 'ok'
        neighbor=call('ip','neigh','show','to',gw,'dev',dev)
        if neighbor is None:return 'unknown'
        if re.search(r'\b(REACHABLE|DELAY|PROBE|STALE|PERMANENT)\b',neighbor):return 'ok'
        return 'no neighbor'
    return 'no IPv4'
def gap(key,period):
    now=time.monotonic()
    f=DIR/key
    if f.exists() and now-float(f.read_text())<period:return False
    f.write_text(str(now))
    return True
def wifi(force=False):
    if force:call('nmcli','radio','wifi','on')
    uid=Path('/etc/br-guard-wifi').read_text().strip()
    if not re.fullmatch('[0-9a-f-]{36}',uid):return
    current=call('nmcli','-g','GENERAL.CON-UUID','device','show','wlan0')
    if current==uid:return
    fallback=call('nmcli','-g','connection.uuid','connection','show','id','DualMesh-Fallback')
    if current not in ('','--',fallback) or current is None:return
    if current==fallback:
        stations=call('iw','dev','wlan0','station','dump')
        if stations or (stations is None and not force):return
        conns=call('ss','-Htn','state','established')
        if conns is None or '192.168.50.1:' in conns:return
    if not force and not gap('scan',120):return
    ssid=call('nmcli','-g','802-11-wireless.ssid','connection','show','uuid',uid)
    visible=call('nmcli','-t','-f','SSID','device','wifi','list','ifname','wlan0','--rescan','yes',timeout=15)
    if not force and (not ssid or ssid not in (visible or '').splitlines()):return
    if up(uid,24):log('Saved phone hotspot activated')
    elif current==fallback and fallback:
        log('Hotspot unavailable. Fallback restored='+str(up(fallback,20)))
    else:log('Hotspot unavailable')
DR=Path('/sys/bus/serial/drivers/hci_uart_bcm')
DEV=Path('/sys/bus/serial/devices/serial0-0')
HCI=Path('/sys/class/bluetooth/hci0/device')
def matched():
    return (Path('/proc/device-tree/model').read_bytes().startswith(b'Raspberry Pi 3 Model B Plus')
        and DEV.exists() and '3f201000.serial' in DEV.resolve().parts
        and (DEV/'driver').resolve()==DR and HCI.resolve()==DEV.resolve()
        and all((DR/x).exists() for x in ('bind','unbind')))
def recent():
    data=call('journalctl','-k','-b','--since','4 minutes ago','-n','250','--no-pager','-o','cat') or ''
    return data.lower().count('hci0: opcode 0x0c03 failed: -110')
def report(text):
    log(text)
    f=DIR/'fault'
    f.write_text(time.strftime('%H:%M ')+text)
    f.chmod(0o644)
def idle():
    devices=call('ip','-o','link','show')
    peers=call('bluetoothctl','devices','Connected')
    return devices is not None and 'bnep' not in devices and peers=='' and pan()=='offline'
LOCAL=''
PHONE=''
def evidence():
    if not matched() or not (Path('/var/lib/bluetooth')/LOCAL/PHONE/'info').is_file():return False
    if call('bluetoothctl','list')!='':return False
    if 'Index list with 0 items' not in (call('btmgmt','info') or ''):return False
    cfg=call('btmgmt','config') or ''
    return bool(re.search(r'hci0:\s+Unconfigured controller',cfg,re.I))
def known():
    return 'Controller '+LOCAL in (call('bluetoothctl','show') or '')
def recover(n,manual):
    if known():
        if manual or (n>=3 and recent()>=2 and gap('bluez3',1800)):
            if idle() and (manual or 'Powered: no' in (call('bluetoothctl','show') or '')):
                report('BT restarting BlueZ only')
                call('systemctl','restart','bluetooth.service',timeout=15)
                time.sleep(4)
        return known()
    if n<2 and not manual:return False
    if not gap('address3',300):return False
    if not evidence():
        report('BT identity unavailable. Check btmgmt config and boot logs')
        return False
    if not gap('restore3',3600):return False
    report('Unconfigured hci0. Restoring paired Pi address')
    call('btmgmt','-i','0','public-addr',LOCAL,timeout=20)
    for _ in range(12):
        time.sleep(1)
        if known():
            report('Original BT identity verified')
            return True
    report('BT identity unavailable after repair. Keep Wi-Fi on')
    return False
import json
def record(name,data):
    p=DIR/name
    tmp=DIR/(name+'.tmp')
    tmp.write_text(json.dumps(data))
    tmp.chmod(0o644)
    tmp.replace(p)
def saved(name):
    try:return json.loads((DIR/name).read_text())
    except (OSError,ValueError):return {}
def probe(dev):
    if not re.fullmatch('bnep[0-9]+|wlan0',dev):return False
    for host in ('1.1.1.1','8.8.8.8'):
        try:
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
                s.settimeout(3)
                s.setsockopt(socket.SOL_SOCKET,socket.SO_BINDTODEVICE,dev.encode()+b'\0')
                s.connect((host,443 if host=='1.1.1.1' else 53))
                return True
        except OSError:pass
    return False
def ssh():
    v=call('ss','-Htn','state','established','sport = :22')
    return v is None or bool(v)
def choose_wifi():
    uid=Path('/etc/br-guard-wifi').read_text().strip()
    if not uid or call('nmcli','-g','GENERAL.CON-UUID','device','show','wlan0')!=uid:return False
    if not probe('wlan0'):return False
    route=call('ip','-4','route','show','default','dev','wlan0') or ''
    gw=re.search(r'default via ([0-9.]+)',route)
    if not gw:return False
    prev=saved('priority')
    if prev.get('gw')==gw[1] and 'metric 67' in route:return True
    if prev:release()
    if call('ip','-4','route','add','default','via',gw[1],'dev','wlan0','metric','67','proto','67') is None:return False
    record('priority',dict(gw=gw[1]))
    log('Verified hotspot temporarily preferred')
    return True
def release():
    gw=saved('priority').get('gw')
    if gw:
        call('ip','-4','route','del','default','via',gw,'dev','wlan0','metric','67','proto','67')
        if 'metric 67' not in (call('ip','-4','route','show','default','dev','wlan0','proto','67') or ''):
            (DIR/'priority').unlink(missing_ok=True)
            log('Hotspot preference released')
def sample(state):
    st=saved('stats')
    now=int(time.monotonic())
    if state=='unknown':return False
    if state=='ok' and now-st.get('at',-999)<55 and st.get('state') in ('ok','probe failed'):
        return False
    if state=='ok':
        row=call('ip','-o','-4','addr','show') or ''
        dev=re.search(r'^\d+: (bnep\d+)\s+inet ',row,re.M)
        if not dev:return False
        if not probe(dev[1]):state='probe failed'
    st.update(at=now,state=state)
    if state=='ok':
        st['good']=st.get('good',0)+1
        st['bad']=0
        if 'start' in st:
            st['last']=max(0,now-st.pop('start'))
            log('BT internet restored after '+str(st['last'])+'s')
        if st['good']>=2 and saved('priority') and not ssh():release()
    else:
        st['good']=0
        st['bad']=st.get('bad',0)+1 if state=='probe failed' else 0
        if 'start' not in st:
            st.update(start=now,drops=st.get('drops',0)+1)
            log('BT outage detected '+state)
    record('stats',st)
    if st['bad']<3:return False
    if ssh():return False
    wifi()
    if ssh() or choose_wifi():return False
    return gap('internet-cycle',900)
def reboot_guard(n):
    arm=DIR/'armed'
    if not arm.exists() or n<10:return
    if time.monotonic()<900 or recent()<3 or ssh():return
    if 'Powered: no' not in (call('bluetoothctl','show') or ''):return
    if not idle() or probe('wlan0') or call('ip','-4','route','show','default')!='':return
    try:arm.unlink()
    except FileNotFoundError:return
    log('One-shot reboot consumed. Repeated HCI timeouts and no default route')
    call('systemctl','reboot','--no-block')

def check(action=''):
    with open(DIR/'lock','w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            if not action:return
            fcntl.flock(lock,fcntl.LOCK_EX)
        if action=='wifi on':return wifi(True)
        if action=='bt reset':
            (DIR/'request').write_text(str(time.monotonic()))
            log('BT reset queued for watchdog')
            return
        req=DIR/'request'
        manual=False
        if not action and req.exists():
            manual=time.monotonic()-float(req.read_text())<180
            req.unlink()
        state=pan()
        if manual and state!='offline':
            report('BT reset skipped. PAN '+state)
            return
        count=DIR/'failures'
        n=int(count.read_text()) if count.exists() else 0
        if not count.exists():count.write_text('0')
        count.chmod(0o644)
        renew=sample(state) if not action and not manual else False
        if renew:
            log('Refreshing PAN after repeated failed TCP checks')
            state='failed probes'
            n=max(n,2)
        if state=='ok' and action!='bt restart':
            if n or action:log('Bluetooth gateway reachable')
            count.write_text('0')
            return
        n+=1
        count.write_text(str(n))
        if n<=4 or n%10==0 or action:log(f'Bluetooth {state} check {n}')
        if state=='unknown' and not action:return
        if state!='offline' and n<3 and not action:return
        if state!='offline' and not action and ssh():return
        if state!='offline' and not action and not gap('cycle',300):return
        if state!='offline':call('nmcli','-w','8','connection','down','uuid',PAN,timeout=10)
        if state=='offline' and not recover(n,manual):
            if n>=3:wifi()
            return
        if action=='bt restart':
            call('systemctl','restart','bluetooth.service',timeout=20)
            time.sleep(3)
        if not known():return
        if 'Powered: yes' not in (call('bluetoothctl','show') or ''):
            call('rfkill','unblock','bluetooth')
            call('bluetoothctl','power','on')
        if 'Powered: yes' not in (call('bluetoothctl','show') or ''):
            if n<=5 or n%10==0 or action or manual:
                report(f'BT power unavailable. Failures {n}, recent reset timeouts {recent()}')
            if n>=3:wifi()
            if not action and state=='offline':reboot_guard(n)
            return
        if known() and up(PAN,55) and pan()=='ok':
            count.write_text('0')
            log('Bluetooth recovered')
        elif n>=3:
            if n<=5 or n%10==0 or manual:report(f'BT powered, tether unavailable. Check {n}')
            wifi()
def authorized(uid,pid):
    return uid==pwd.getpwnam('pi').pw_uid and any(x.endswith('/br-logger.service') for x in Path(f'/proc/{pid}/cgroup').read_text().splitlines())
def run(action):
    time.sleep(20)
    log('Executing '+action)
    if action=='reboot' and not Path('/etc/br-guard-reboot').is_file():return
    if action=='reboot':call('systemctl','reboot','--no-block')
    else:check(action)
def server():
    path=DIR/'control'
    path.unlink(missing_ok=True)
    listener=socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET)
    listener.bind(str(path))
    os.chown(path,0,pwd.getpwnam('pi').pw_gid)
    path.chmod(0o660)
    listener.listen(4)
    worker=None
    while True:
        conn,_=listener.accept()
        with conn:
            try:
                conn.settimeout(2)
                pid,uid,_=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if not authorized(uid,pid):continue
                action=conn.recv(64).decode('ascii')
                if action not in ACTIONS:continue
                if action=='autoreboot off':
                    (DIR/'armed').unlink(missing_ok=True)
                    conn.send(b'Automatic reboot disarmed')
                    continue
                if action=='reboot' and not Path('/etc/br-guard-reboot').is_file():
                    conn.send(b'Reboot locked. Enable locally first.');continue
                if (worker and worker.is_alive()) or not gap('manual',90):
                    conn.send(b'Busy. Retry in 90 seconds.');continue
                log('Owner requested '+action)
                worker=threading.Thread(target=run,args=(action,),daemon=True)
                worker.start()
                conn.send(b'Accepted. Starts in 20s. Check !ctl ip after 90s.')
            except (ValueError,OSError,KeyError):continue
if __name__=='__main__':
    if not all((PAN,LOCAL,PHONE)):raise SystemExit('Reference only. Provision device settings first.')
    if sys.argv[1:]==['release']:release()
    elif sys.argv[1:]==['watch']:check()
    elif sys.argv[1:]==['server']:server()

