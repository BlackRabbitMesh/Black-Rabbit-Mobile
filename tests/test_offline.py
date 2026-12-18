"""No hardware or network. Exercise real handlers with a stubbed worker."""
import sys, sqlite3, unittest, types
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'usa'))
with patch.dict(sys.modules, worker=types.SimpleNamespace(m=None,c=None,E=None,traffic=None,bot_library=None)):
    import county, dispatchbox as mail, brtools as bot

class Offline(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        county.init(self.db)
        mail.init(self.db)
        county.setflag(self.db,'open',1)

    def test_board(self):
        add=lambda t,msg:county.add(self.db,t,'guest',msg)
        self.assertFalse(add(1000,'é'*41))
        self.assertEqual(add(1000,'é'*40),1)
        self.assertFalse(add(1001,'too soon'))
        self.assertFalse(add(1400,'é'*40))
        self.assertEqual(add(1400,'second'),2)

    def test_delivery(self):
        self.db.execute("insert into rb_mail(id,created,body) values(1,100,'test')")
        self.db.execute("insert into rb_codes values('deadbeef',1)")
        state=lambda:self.db.execute('select state,body from rb_mail').fetchone()
        mail.ack(self.db,'00000000',101)
        self.assertEqual(state(),('waiting','test'))
        mail.ack(self.db,'deadbeef',102)
        self.assertEqual(state(),('radio ACK',''))

    def test_payload(self):
        self.assertLessEqual(len(bot.clean('🐇'*60).encode()),120)

    def test_opt_in(self):
        self.assertFalse(mail.get(self.db,'relay'))
        self.assertFalse(mail.get(self.db,'remote'))
