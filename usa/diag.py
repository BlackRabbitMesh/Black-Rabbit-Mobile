import socket,subprocess,time,os,re,asyncio,logging
from pathlib import Path
ACTIONS={'autoreboot off','bt reset','bt connect','bt restart','wifi on','reboot'}
def invoke(action):
    if action not in ACTIONS:return 'Unknown action'
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as s:
            s.settimeout(2)
            s.connect('/run/br-guard/control')
            s.sendall(action.encode())
            return s.recv(128).decode() or 'Control refused'
    except OSError:return 'Recovery service unavailable. Check br-guard.'
def read(*args):
    try:return subprocess.check_output(args,text=True,timeout=2,stderr=subprocess.DEVNULL).strip()
    except (OSError,subprocess.SubprocessError):return ''
def ip():
    rows=re.findall(r'^\d+: (\S+)\s+inet ([0-9.]+)',read('ip','-4','-o','addr','show','scope','global'),re.M)
    return ' '.join(f'{k} {v}' for k,v in sorted(rows,key=lambda item:not item[0].startswith('bnep'))) or 'No global IPv4 address'
def services():
    keys=['usb','logger','full','phone','tail-phone','guard','pan.timer']
    states=read('systemctl','show','-p','ActiveState','--value',*['br-'+k for k in keys]).split()
    if len(states)!=len(keys):return 'Unable to read services'
    return ' '.join(k+'='+('on' if s=='active' else s) for k,s in zip(keys,states))
def power():
    try:t=f"{int(Path('/sys/class/thermal/thermal_zone0/temp').read_text())/1000:.1f}C"
    except (OSError,ValueError):t='temp unknown'
    return t+' '+(read('vcgencmd','get_throttled') or 'throttle flags unavailable')+' '+(read('vcgencmd','measure_volts','core') or 'core V unavailable')+' core, not supply'
def uptime():
    n=int(float(Path('/proc/uptime').read_text().split()[0]))
    return f'Pi up {n//86400}d {n//3600%24}h {n//60%60}m {n%60}s'
def internet():
    via=read('ip','-4','route','get','1.1.1.1')
    dev=re.search(r'\bdev (\S+)',via)
    try:
        with socket.create_connection(('1.1.1.1',443),timeout=3):ok='OK'
    except OSError:ok='failed'
    dns='OK' if read('getent','ahostsv4','api.weather.gov') else 'failed'
    return f"Via {dev[1] if dev else '?'} | TCP 1.1.1.1:443 {ok} | weather DNS {dns}"
def history():
    try:return Path('/run/br-guard/latest').read_text().splitlines()[-1][-116:]
    except (IndexError,OSError):return 'No accessible guard log. Check sudo journalctl -u br-pan'
CHECKS={'ip':ip,'link':ip,'power':power,'services':services,'uptime':uptime,'internet':internet,'network':history}
async def reply(key,peer):
    from worker import m
    from brtools import queue_reply
    try:
        result=await asyncio.to_thread(CHECKS[key])
        with m.connect() as db:
            if db.execute('select 1 from br_owner where id=1 and key=?',(peer,)).fetchone():
                queue_reply(db,'owner',peer,None,None,result,time.time())
    except Exception:logging.exception('Diagnostics unavailable')

def bt_state():
    hw=read('bluetoothctl','show')
    power='on' if 'Powered: yes' in hw else 'off' if 'Powered: no' in hw else '?'
    try:n=int(Path('/run/br-guard/failures').read_text())
    except (OSError,ValueError):n='?'
    addr=re.search(r'bnep\d+ [0-9.]+',ip())
    return f"BT power {power} | {addr[0] if addr else 'no PAN IPv4'} | failed checks {n} | !ctl failures"
def fault():
    try:return 'Last fault/event '+Path('/run/br-guard/fault').read_text()[:98]
    except OSError:return history()
CHECKS.update(bluetooth=bt_state,failures=history)
import json
def outages():
    try:s=json.loads(Path('/run/br-guard/stats').read_text())
    except (ValueError,OSError):return 'Awaiting first network check'
    now=int(time.monotonic())
    span=str(now-s['start'])+'s down' if 'start' in s else 'up'
    return f"Since boot/update: {s.get('drops',0)} BT incidents | {s['state']} {span} | last recovery {s.get('last','-')}s | sampled {now-s['at']}s ago"
def health():
    bt=bt_state().split(' | failed')[0]
    net=internet().replace('1.1.1.1:443 ','').replace('weather ','')
    ar='armed' if Path('/run/br-guard/armed').exists() else 'off'
    return f"{bt} | {net} | auto reboot {ar}"
CHECKS.update(health=health,outages=outages)
