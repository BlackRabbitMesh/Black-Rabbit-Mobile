import asyncio,datetime as dt,tempfile,os,time,sqlite3,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import local as l,brtools as b,zipweather as wx
class Test(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
    self.d=tempfile.TemporaryDirectory()
    self.prev=Path.cwd()
    os.chdir(self.d.name)
    self.old=l.m.DB
    l.m.DB=Path('unit.db')
    l.m.initialize()
    self.ctx=l.m.connect()
    self.db=self.ctx.__enter__()
    b.dbinit(self.db)
    l.dispatchbox.init(self.db)
    self.db.executemany("insert into radio_channels values('USA',?,?)",[(0,'Public'),(1,'#test'),(7,'#weather'),(9,'#bot'),(21,'#bot-test'),(27,'#delaware')])
    self.db.commit()
    self.t=int(time.time())
 def tearDown(self):
    self.ctx.__exit__(None,None,None)
    l.m.DB=self.old
    os.chdir(self.prev);self.d.cleanup()
 def msg(self,text,slot=9,peer=None,**kw):
    name=b.c.channel_snapshot(self.db,'USA',slot)[0]
    p=dict(text=text if peer else 'Joe: '+text,channel_idx=slot,channel_name=name,sender_timestamp=self.t,txt_type=0)
    p.update(kw)
    b.c.run_bot(self.db,'USA',p,self.t,peer)
    self.db.commit()
 def sent(self):
    return [tuple(x) for x in self.db.execute('select target,body from outbox order by id')]
 async def test_public(self):
    for i in [0,27,7]:self.msg('!br rf',i)
    self.msg('!alerts 10001',0)
    self.assertEqual(self.sent(),[])
 async def test_weather_unchanged(self):
    with patch.object(wx,'start') as f:
        self.msg('!wx 02108',7)
        self.assertEqual(f.call_args.args[:2],('!wx','02108'))
 async def test_local_unchanged(self):
    self.msg('!time',1)
    self.assertIn('UTC',self.sent()[0][1])
 async def test_duplicate(self):
    self.msg('!br');self.msg('!br rf')
    self.t+=40;self.msg('!br',sender_timestamp=self.t-40)
    self.assertEqual(len(self.sent()),1)
 async def test_stale(self):
    self.msg('!br',sender_timestamp=self.t-900)
    self.assertFalse(self.sent())
 async def test_changed_slot(self):
    self.msg('!wind 10001',7)
    self.db.execute("update radio_channels set name='Public' where slot=7")
    self.db.commit()
    with patch.object(b,'weather',return_value='Wind'):
        await asyncio.gather(*b.tasks)
    self.assertFalse(self.sent())
 async def test_weather_reply(self):
    self.msg('!dry 10001',7)
    with patch.object(b,'weather',return_value='OK'):
        await asyncio.gather(*b.tasks)
    self.assertEqual(self.sent(),[('7','OK')])
 async def test_ops(self):
    self.msg('!br in',peer='a'*64)
    self.t+=40;self.msg('!br in',peer='a'*64)
    self.assertIn('Already',self.sent()[-1][1])
    self.t+=40;self.msg('!br out',peer='a'*64)
    self.assertIn('0 checked',self.sent()[-1][1])
 async def test_channel_net(self):
    self.msg('!br in',21)
    self.assertIn('direct message',self.sent()[0][1])
    self.assertEqual(self.db.execute('select count(*) from br_daily').fetchone()[0],0)
 async def test_radio(self):
    self.db.execute("insert into rx_packets(radio,at,kind,raw,duplicate,rssi,snr,hops,route,path) values('USA',?,'ADVERT','abcd',0,-92,7,1,'FLOOD','aa')",(self.t-3,))
    for cmd in ('rf','last','traffic','trend','routes','heard','health','board','1','2','3','4','5'):
        result=b.radio_report(self.db,cmd,[],None,self.t)
        self.assertTrue(result and len(b.clean(result).encode())<=120)
    self.assertIn('-92',b.radio_report(self.db,'rf',[],None,self.t))
 async def test_dist(self):
    self.assertIn('0.0 mi',b.distance(['FM29','FM29']))
    self.assertIn('Example',b.distance(['FM29','ZZ00']))
    self.assertIn('km',b.distance(['FM29aa','FN20']))
 async def test_pause(self):
    Path('br-paused').touch()
    self.msg('!br')
    self.assertFalse(self.sent())
 async def test_wx(self):
    hours=[dict(at=i*3600,end=i*3600+3600,pop=v,wind='N 7 mph',label=str(i)) for i,v in enumerate([60,10,20,40,None])]
    with patch.object(wx,'fetch',return_value=({'hours':hours},True)):
        self.assertIn('2 hourly',b.weather('dry','10001',0))
        self.assertIn('7 mph',b.weather('wind','10001',0))
 async def test_alerts(self):
    with patch.object(wx,'get',side_effect=[dict(places=[dict(latitude=39,longitude=-75)]),dict(features=[dict(properties=dict(status='Actual',event='Flood Watch',severity='Severe'))])]):
        self.assertIn('Flood Watch',b.weather('alerts','10001',0))
 async def test_unicode(self):
    self.assertLessEqual(len(b.clean('🐇'*50).encode()),120)
 async def test_burst(self):
    for i in range(12):
        self.msg('!br rf')
        self.t+=35
    self.assertEqual(len(self.sent()),8)
 async def test_alert_error(self):
    self.msg('!alerts 10001',7)
    with patch.object(b,'weather',side_effect=TimeoutError()),self.assertLogs(level='WARNING'):
        await asyncio.gather(*b.tasks)
    self.assertIn('unavailable',self.sent()[0][1])
 async def test_bulletin(self):
    wx.put('br-bulletin.json',dict(body='Field day',until=self.t+10))
    self.msg('!br board')
    self.assertIn('Field day',self.sent()[0][1])
    self.t+=40;self.msg('!br board')
    self.assertNotIn('Field day',self.sent()[1][1])
 async def test_signed(self):
    from Crypto.PublicKey import ECC
    from Crypto.Signature import eddsa
    key=ECC.generate(curve='Ed25519')
    msg=key.public_key().export_key(format='raw')+bytes(4)
    tail=bytes([130])+b'Roselle'
    sig=eddsa.new(key,'rfc8032').sign(msg+tail)
    raw=(bytes([1,0])+msg+sig+tail).hex()
    self.db.execute("insert into rx_packets(radio,at,kind,raw,duplicate,rssi,snr,hops,route,path) values('USA',?,'ADVERT',?,0,-92,7,0,'FLOOD','')",(self.t-3,raw))
    self.msg('!br seen Roselle',peer='b'*64)
    self.assertIn('Roselle',self.sent()[0][1])
    self.db.execute("update rx_packets set raw=?",(raw[:-2]+'11',))
    self.assertNotIn('Roselle',b.radio_report(self.db,'heard',[],None,self.t))
 async def test_kp(self):
    import io
    def payload(t):
        return io.BytesIO(b.json.dumps([dict(time_tag=dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat(),Kp=3.33)]).encode())
    with patch.object(b,'urlopen',side_effect=[payload(self.t),payload(self.t-25000)]):
        self.assertIn('3.33',b.kp(self.t))
        self.assertIn('stale',b.kp(self.t))
 async def test_group_boundary(self):
    self.msg('!br health',9,channel_name='#test')
    self.msg('!br health',9,txt_type=2)
    self.assertFalse(self.sent())
 async def test_board5(self):
    wx.put('br-bulletin-5.json',dict(body='Field day',until=self.t+3600))
    self.msg('!br board 5')
    self.assertIn('Field day',self.sent()[0][1])
 async def test_switch(self):
    d.put(self.db,'board',False);self.msg('!br board')
    self.assertFalse(self.sent())
 async def test_config(self):
    import control
    s='[Ping_Command]\nenabled = true\n# hi\n[Bot]\nenabled = true\n'
    self.assertEqual(control.edit(s,'Ping_Command'),s.replace('true','false',1))
 def setuprelay(self):
    self.a='aa'*32;self.b='bb'*32
    self.entries={k:dict(type=1) for k in (self.a,self.b)}
    d.contacts(self.db,self.entries)
    self.db.executemany('insert into rb_peer values(?,?,?)',[('alice',self.a,1),('bob',self.b,0)])
    for k in ('remote','relay'):d.put(self.db,k,True)
    self.db.commit()
 async def test_request(self):
    self.setuprelay()
    self.msg('!relay bob test')
    self.msg('!relay alice nope',peer=self.b)
    self.msg('!relay bob old',peer=self.a,sender_timestamp=self.t-901)
    self.assertFalse(self.sent())
    self.msg('!relay bob hi',peer=self.a)
    self.t+=40
    self.msg('!relay bob hi',peer=self.a,sender_timestamp=self.t-40)
    self.assertEqual(len(self.sent()),1)
    self.msg('!receipt 1',peer=self.a)
    self.assertIn('waiting',self.sent()[-1][1])
 async def test_invalid(self):
    self.setuprelay()
    for x in ('!ping','x'*81,'\x1b',''):self.assertNotIn('Queued',d.submit(self.db,'operator','bob',x,self.t))
    self.entries['b'*12+'a'*52]=dict(type=1)
    d.contacts(self.db,self.entries)
    self.assertFalse(d.unique(self.db,self.b))
 async def test_limits(self):
    self.setuprelay()
    for i in range(6):self.assertIn('Queued',d.submit(self.db,'operator','bob','hi',self.t))
    self.assertIn('limit',d.submit(self.db,'operator','bob','hi',self.t))
    self.db.commit()
    self.assertTrue(d.reserve(self.db,self.t));self.db.commit()
    self.assertIsNone(d.reserve(self.db,self.t+59))
    d.housekeeping(self.db,self.t+86401)
    self.assertFalse(self.db.execute('select 1 from rb_mail where body!=""').fetchone())
 async def test_pause_cancel(self):
    import control
    self.setuprelay()
    self.msg('!relay bob test',peer=self.a)
    d.put(self.db,'remote',False);self.db.commit()
    self.assertIsNone(d.reserve(self.db,self.t))
    control.cancel(self.db,'id=?',(1,))
    self.assertEqual(self.db.execute('select state from rb_mail').fetchone()[0],'cancelled')
 async def deliver(self,mode):
    self.setuprelay()
    self.msg('!relay bob test',peer=self.a)
    calls=[]
    async def send(dst,body,timestamp,attempt):
        self.assertEqual(dst.hex(),self.b)
        calls.append((timestamp,attempt))
        if mode=='early':d.on_ack('01020304')
        return SimpleNamespace(type=l.E.MSG_SENT,payload={'expected_ack':bytes.fromhex('01020304')})
    async def contacts():return SimpleNamespace(type=l.E.CONTACTS,payload=self.entries)
    mc=SimpleNamespace(commands=SimpleNamespace(send_msg=send,get_contacts=contacts))
    for offset in (0,121,722,2523,9724,10325):
        with patch('time.time',return_value=self.t+offset):
            await d.tick(mc)
            if mode=='late' and offset==121:d.on_ack('01020304')
    d.housekeeping(self.db,self.t+10325)
    self.assertEqual(calls,[(self.t,i) for i in range(dict(early=1,late=2,missing=5)[mode])])
    self.assertEqual(tuple(self.db.execute('select state,body from rb_mail').fetchone()),('unconfirmed' if mode=='missing' else 'radio ACK',''))
 async def test_early(self):await self.deliver('early')
 async def test_late(self):await self.deliver('late')
 async def test_missing(self):await self.deliver('missing')
import dispatchbox as d
class County(unittest.TestCase):
 def tearDown(self):self.db.close()
 def setUp(self):
    self.db=sqlite3.connect(':memory:')
    self.db.row_factory=sqlite3.Row
    self.db.execute('create table radio_channels(radio,slot,name)')
    self.db.execute("insert into radio_channels values('USA',39,'#nccboard')")
    self.db.execute('create table channel_generation(radio,slot,generation)')
    self.db.execute('create table bot_activity(at,trigger)')
    self.c=l.county
    self.c.init(self.db)
    self.t=1800000000
    for k in ('enabled','open','auto'):self.c.setflag(self.db,k,1)
    self.sent=[]
 def msg(self,text,slot=39):
    self.c.receive(self.db,'USA',dict(channel_name='#nccboard',channel_idx=slot,text='Bob: '+text,sender_timestamp=self.t),self.t)
 def run_tick(self,cmd=None):
    with patch.object(self.c,'queue_reply',side_effect=lambda *x:self.sent.append(x[5]) or True):
        if cmd:self.msg(cmd)
        self.c.tick(self.db,self.t)
 def test_publish(self):
    self.run_tick('!post Hello');self.t+=400;self.run_tick('!post Hello')
    self.assertEqual(self.sent,['NCC #1 @Bob | Hello'])
    self.run_tick('!board 1');self.assertEqual(len(self.sent),2)
 def test_private(self):
    self.msg('!post No',2);self.run_tick('chat');self.assertFalse(self.sent)
 def test_expire(self):
    self.run_tick('!post Hi');self.t+=86401;self.run_tick('!board 1')
    self.assertIn('No active',self.sent[-1])
 def test_closed(self):
    self.c.setflag(self.db,'open',0);self.run_tick('!post No');self.assertFalse(self.sent)
 def test_guard(self):
    self.msg('!post Hello');self.db.execute("update radio_channels set name='Public'");self.run_tick();self.assertFalse(self.sent)
 def test_limit(self):
    self.run_tick('!post Hello');self.run_tick('!post Again');self.t+=120;self.run_tick()
    self.assertEqual(len(self.sent),1)
 def test_pages_board(self):
    for i in range(7):self.c.add(self.db,self.t,'Desk','Post '+str(i),True)
    self.run_tick('!board')
    self.assertIn('!list 2',self.sent[-1])
    self.t+=31
    self.run_tick('!list 2')
    self.assertIn('IDs 2,1',self.sent[-1])
 def test_new_board(self):
    self.run_tick('!post Test')
    for cmd in ('!board1','!read 1','!read #1','!latest','!board 1'):
        self.t+=31
        self.run_tick(cmd)
        self.assertIn('Test',self.sent[-1])
    for cmd in ('!bbs','!list','!board'):
        self.t+=31
        self.run_tick(cmd)
        self.assertIn('1 active',self.sent[-1])
 def test_help(self):
    self.run_tick('!help')
    self.assertIn('!post',self.sent[-1])
    self.assertLessEqual(len(self.sent[-1].encode()),120)
    self.c.setflag(self.db,'open',0)
    self.t+=31
    self.run_tick('!help')
    self.assertIn('closed',self.sent[-1])
 def test_wait(self):
    self.run_tick('!board')
    self.t+=1
    self.run_tick('!help')
    self.run_tick('!latest')
    self.assertEqual(len(self.sent),1)
    self.t+=30
    self.run_tick()
    self.assertIn('!latest',self.sent[-1])
    self.t+=31
    self.run_tick()
    self.assertEqual(len(self.sent),2)
 def test_expired_hold(self):
    self.run_tick('!help')
    self.t+=5
    self.run_tick('!board')
    self.t+=70
    self.run_tick()
    self.assertEqual(len(self.sent),1)
 def test_disabled_hold(self):
    self.run_tick('!help')
    self.t+=5
    self.run_tick('!board')
    self.c.setflag(self.db,'enabled',0)
    self.t+=31
    self.run_tick()
    self.assertEqual(len(self.sent),1)
import guard as g,diag,owner as o,json
class Upgrade(unittest.TestCase):
 def setUp(self):
    self.db=sqlite3.connect(':memory:')
    self.addCleanup(self.db.close)
    self.db.row_factory=sqlite3.Row
    self.a,self.b='aa'*32,'bb'*32
    self.t=int(time.time())
    d.init(self.db);o.init(self.db)
    self.db.execute('create table events(timestamp,radio,event_type,payload)')
    d.contacts(self.db,{k:dict(type=1) for k in (self.a,self.b)})
    self.db.execute("insert into br_owner values(1,?,0,0,'','',0)",(self.a,))
    self.db.execute("insert into rb_peer values('dest',?,0)",(self.b,))
    d.put(self.db,'relay',True)
    self.assertIn('Queued',d.submit(self.db,'operator','dest','sample',self.t))
    self.db.commit()
    d.reserve(self.db,self.t)
    self.db.execute("insert into rb_codes values('aabbccdd',1)")
    self.db.commit()
 def state(self):return self.db.execute('select state from rb_mail').fetchone()[0]
 def dm(self,cmd,offset=0,other=False):
    k=self.b if other else self.a
    t=self.t+offset
    with patch.object(o,'queue_reply') as out,patch.object(d,'queue_reply'):
        l.c.run_bot(self.db,'USA',dict(pubkey_prefix=k[:12],sender_timestamp=t,txt_type=0,text=cmd),t,k)
        return out.call_args.args[5] if out.called else ''
 def test_saved(self):
    stamp=dt.datetime.fromtimestamp(self.t,dt.timezone.utc).isoformat()
    self.db.execute('insert into events values(?,?,?,?)',(stamp,'USA',l.E.ACK.value,json.dumps({'code':'AABBCCDD'})))
    self.db.commit()
    self.assertIsNone(d.reserve(self.db,self.t+122))
    self.assertEqual(self.state(),'radio ACK')
 def test_wrong(self):
    d.ack(self.db,'deadbeef',self.t)
    self.assertEqual(self.state(),'pending')
 def test_attributes(self):
    e=SimpleNamespace(payload={},attributes={'code':bytes.fromhex('aabbccdd')})
    d.ack(self.db,d.event_code(e),self.t)
    self.assertEqual(self.state(),'radio ACK')
 def test_got(self):
    self.dm('!got 1')
    self.assertEqual(self.state(),'pending')
    self.dm('!got 1',1,True)
    self.assertEqual(self.state(),'recipient OK')
 def test_cancel(self):
    self.dm('!ctl drop 1')
    self.dm('!ctl yes '+self.db.execute('select code from br_owner').fetchone()[0],15)
    self.assertEqual(self.state(),'cancelled')
 def test_confirm(self):
    with patch.object(diag,'invoke',return_value='accepted') as act:
        self.dm('!ctl bt restart',0,True)
        self.dm('!ctl reboot',10)
        code=self.db.execute('select code from br_owner').fetchone()[0]
        self.dm('!ctl yes wrong',25)
        act.assert_not_called()
        self.dm('!ctl yes '+code,40)
        self.dm('!ctl yes '+code,55)
        act.assert_called_once_with('reboot')
 def test_expiry(self):
    with patch.object(diag,'invoke') as act:
        self.dm('!ctl wifi on')
        self.dm('!ctl yes '+self.db.execute('select code from br_owner').fetchone()[0],191)
        act.assert_not_called()
 def test_pages(self):
    for i,page in enumerate(o.PAGES):
        self.assertLessEqual(len(page.encode()),120)
        self.assertEqual(self.dm('!ctl help '+str(i),i*15),page)
 def test_uid(self):
    self.assertNotIn('shell',g.ACTIONS)
    self.assertEqual(g.ACTIONS,diag.ACTIONS)
 def test_pan(self):
    for result,expected in [('FAILED','no neighbor'),('','no neighbor'),('REACHABLE','ok')]:
        with patch.object(g,'call',side_effect=[g.PAN,'10.1.1.2/24','8: bnep2 inet 10.1.1.2/24','default via 10.1.1.1',None,result]):
            self.assertEqual(g.pan(),expected)
 def test_healthy(self):
    with tempfile.TemporaryDirectory() as tmp,patch.object(g,'DIR',Path(tmp)),patch.object(g,'pan',return_value='ok'),patch.object(g,'sample',return_value=False),patch.object(g,'call') as run:
        g.check()
        run.assert_not_called()
 def test_recover(self):
    with tempfile.TemporaryDirectory() as tmp,patch.object(g,'DIR',Path(tmp)),patch.object(g,'ssh',return_value=False),patch.object(g,'known',return_value=True),patch.object(g,'pan',return_value='no neighbor'),patch.object(g,'log'),patch.object(g,'wifi') as wifi,patch.object(g,'call',return_value='Powered: yes'),patch.object(g,'up',return_value=False) as up:
        g.check();g.check();up.assert_not_called()
        g.check();g.check();up.assert_called_once();wifi.assert_called_once()
 def test_wifi(self):
    with patch.object(g.Path,'read_text',return_value='1'*36),patch.object(g,'call',side_effect=['fallback','fallback','Station connected']),patch.object(g,'up') as up:
        g.wifi()
        up.assert_not_called()
class Guard4(unittest.TestCase):
 def setUp(self):
    self.tmp=tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    def mock(k,**kw):
        p=patch.object(g,k,**kw)
        self.addCleanup(p.stop)
        return p.start()
    mock('DIR',new=Path(self.tmp.name))
    mock('log')
    self.call=mock('call',return_value='4: bnep0 inet 10.0.0.1/24')
    self.probe=mock('probe',return_value=False)
    self.ssh=mock('ssh',return_value=False)
    self.wifi=mock('wifi')
    self.choose=mock('choose_wifi',return_value=False)
 def failing(self):
    with patch.object(g.time,'monotonic',side_effect=[1000,1060,1120,1120]):
        self.assertFalse(g.sample('ok'))
        self.assertFalse(g.sample('ok'))
        return g.sample('ok')
 def test_retry(self):
    self.assertTrue(self.failing())
    self.wifi.assert_called_once()
    with patch.object(g.time,'monotonic',return_value=1180):self.assertFalse(g.sample('ok'))
 def test_avoid_ssh(self):
    self.ssh.return_value=True
    self.assertFalse(self.failing())
    self.wifi.assert_not_called()
 def test_fallback(self):
    self.choose.return_value=True
    self.assertFalse(self.failing())
    self.choose.assert_called_once()
 def test_duration(self):
    self.probe.return_value=True
    with patch.object(g.time,'monotonic',side_effect=[100,141,155]):
        g.sample('offline');g.sample('offline');g.sample('ok')
    self.assertEqual((g.saved('stats')['last'],g.saved('stats')['drops']),(55,1))
 def test_reboot(self):
    self.call.return_value=''
    def action(*a,**kw):
        if a[0]=='bluetoothctl':return 'Powered: no'
        return ''
    self.call.side_effect=action
    with patch.object(g,'recent',return_value=4),patch.object(g,'idle',return_value=True),patch.object(g.time,'monotonic',return_value=950):
        g.reboot_guard(15)
        self.call.assert_not_called()
        marker=g.DIR/'armed'
        marker.touch()
        self.ssh.return_value=True
        g.reboot_guard(15)
        self.ssh.return_value=False
        g.reboot_guard(9)
        self.assertTrue(marker.exists())
        self.call.assert_not_called()
        g.reboot_guard(15);g.reboot_guard(15)
        self.assertEqual(sum(c.args[:2]==('systemctl','reboot') for c in self.call.call_args_list),1)
        self.assertFalse(marker.exists())
 def test_priority(self):
    from unittest.mock import call
    with patch.object(g.Path,'read_text',return_value='uuid'),patch.object(g,'saved',return_value={}),patch.object(g,'record') as write:
        self.probe.return_value=True
        self.call.side_effect=['uuid','default via 10.0.0.2 dev wlan0 metric 600','']
        self.assertTrue(choose_real())
        write.assert_called_once_with('priority',dict(gw='10.0.0.2'))
 def test_health(self):
    with patch.object(diag,'bt_state',return_value='BT power on | bnep0 192.0.2.140 | failed checks 0'),patch.object(diag,'internet',return_value='Via bnep0 | TCP 1.1.1.1:443 OK | weather DNS OK'):
        self.assertIn('DNS OK',diag.health())
        self.assertLessEqual(len(diag.health()),120)
choose_real=g.choose_wifi
if __name__=='__main__':unittest.main()
