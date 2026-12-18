import sqlite3, json, time, re
from pathlib import Path
from contextlib import contextmanager
import monitoring
import pairing
import traffic
import presets
import repeater
import bot_library
from flask import request, jsonify, render_template_string
DB=Path(__file__).with_name('dualmesh.db')
RADIOS=('USA','Philly')
def initialize():
    with connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, radio TEXT, kind TEXT, target TEXT, body TEXT, status TEXT DEFAULT 'queued', detail TEXT DEFAULT '', created REAL);
        CREATE TABLE IF NOT EXISTS bot_rules(radio TEXT, trigger TEXT, reply TEXT, enabled INTEGER, PRIMARY KEY(radio,trigger));
        CREATE TABLE IF NOT EXISTS bot_channels(radio TEXT, trigger TEXT, channel INTEGER, PRIMARY KEY(radio,trigger));
        CREATE TRIGGER IF NOT EXISTS clear_bot_channel AFTER DELETE ON bot_rules
            BEGIN DELETE FROM bot_channels WHERE radio=OLD.radio AND trigger=OLD.trigger; END;
        CREATE TABLE IF NOT EXISTS rule_migrated(radio TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS bots(radio TEXT PRIMARY KEY, enabled INTEGER DEFAULT 0, trigger TEXT, reply TEXT);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,timestamp TEXT,radio TEXT,event_type TEXT,payload TEXT);
        CREATE TABLE IF NOT EXISTS contacts(radio TEXT, key TEXT, name TEXT, alias TEXT DEFAULT '', hidden INTEGER DEFAULT 0, PRIMARY KEY(radio,key));
        CREATE TABLE IF NOT EXISTS radio_state(radio TEXT PRIMARY KEY, online INTEGER, updated REAL);
        CREATE TABLE IF NOT EXISTS bot_seen(radio TEXT, fingerprint TEXT, seen REAL, PRIMARY KEY(radio,fingerprint));
        CREATE TABLE IF NOT EXISTS bot_last(radio TEXT PRIMARY KEY, sent REAL);
        CREATE TABLE IF NOT EXISTS channel_generation(radio TEXT,slot INTEGER,generation INTEGER,fingerprint TEXT,PRIMARY KEY(radio,slot));
        CREATE INDEX IF NOT EXISTS radio_event ON events(radio,event_type,id);
        CREATE INDEX IF NOT EXISTS radio_outbox ON outbox(radio,status,id);
        """ + monitoring.SCHEMA + traffic.SCHEMA + presets.SCHEMA + repeater.SCHEMA + bot_library.SCHEMA + pairing.SCHEMA)
        if "source" not in {row["name"] for row in db.execute("PRAGMA table_info(bot_weather_places)")}:
            db.execute("ALTER TABLE bot_weather_places ADD COLUMN source TEXT")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(outbox)")}
        for name, kind in {"request_id": "TEXT", "ack": "TEXT", "deadline": "REAL", "channel_generation": "INTEGER", "channel_name": "TEXT"}.items():
            if name not in columns:
                db.execute(f"ALTER TABLE outbox ADD COLUMN {name} {kind}")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS retry_key ON outbox(radio,request_id)")
        for radio in RADIOS:
            if db.execute("INSERT OR IGNORE INTO rule_migrated VALUES(?)",(radio,)).rowcount:
                db.execute("INSERT OR IGNORE INTO bot_rules(radio,trigger,reply,enabled) SELECT radio,trigger,reply,enabled FROM bots WHERE radio=?",(radio,))


@contextmanager
def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def request_object():
    value = request.get_json(silent=True)
    return value if isinstance(value, dict) else {}


def enqueue(db,radio,kind,target,body):
    name,generation=monitoring.channel_snapshot(db,radio,int(target)) if kind=='channel' else (None,0)
    return db.execute('INSERT INTO outbox(radio,kind,target,body,created,channel_generation,channel_name) VALUES(?,?,?,?,?,?,?)',
                      (radio,kind,target,body,time.time(),generation,name)).lastrowid

OUTBOX_FIELDS = ("id,kind,target,body,CASE WHEN status='awaiting ACK' AND deadline<CAST(strftime('%s','now') AS INTEGER) "
                 "THEN 'ACK timed out' ELSE status END AS status,detail,created,channel_generation,channel_name,(SELECT trigger FROM bot_activity WHERE outbox_id=outbox.id) AS bot_trigger")
RULES_QUERY = """SELECT r.radio,r.trigger,r.reply,r.enabled,c.channel FROM bot_rules r
    LEFT JOIN bot_channels c USING(radio,trigger) WHERE r.radio=? ORDER BY r.trigger"""
MESSAGE_TYPES = ("contact_message", "channel_message", "contact_msg_recv", "channel_msg_recv")


def install(app):
    initialize()
    pairing.install(app, connect)
    monitoring.install(app, connect, RADIOS)
    traffic.install(app, connect, RADIOS)
    presets.install(app, connect)
    repeater.install(app, connect, RADIOS)
    bot_library.install(app, connect, RADIOS)

    @app.get('/api/sync/<radio>')
    def sync(radio):
        if radio not in RADIOS:
            return jsonify(error='Invalid radio'), 400
        after = request.args.get('after', type=int)
        before = request.args.get('before', type=int)
        out_before = request.args.get('out_before', type=int)
        if sum(value is not None and value < 0 for value in (after, before, out_before)) or (after is not None and before is not None):
            return jsonify(error='Invalid cursor'), 400
        watch = request.args.get('watch', '')
        if watch and not re.fullmatch(r'[0-9]{1,18}(,[0-9]{1,18}){0,99}', watch):
            return jsonify(error='Invalid watched messages'),400
        watched = [int(value) for value in watch.split(',')] if watch else []
        with connect() as db:
            channel_entries=monitoring.channel_list(db,radio)
            eligible = "radio=? AND event_type IN (?,?,?,?)"
            if after is not None:
                events = db.execute(f"SELECT * FROM events WHERE {eligible} AND id>? ORDER BY id LIMIT 101",
                                    (radio, *MESSAGE_TYPES, after)).fetchall()
            elif before is not None:
                events = db.execute(f"SELECT * FROM events WHERE {eligible} AND id<? ORDER BY id DESC LIMIT 101",
                                    (radio, *MESSAGE_TYPES, before)).fetchall()
            else:
                events = db.execute(f"SELECT * FROM events WHERE {eligible} ORDER BY id DESC LIMIT 101",
                                    (radio, *MESSAGE_TYPES)).fetchall()
            contacts = [dict(row) for row in db.execute("SELECT key,name,alias,hidden FROM contacts WHERE radio=? ORDER BY name,key", (radio,))]
            for contact in contacts:
                contact.update(monitoring.details(db,radio,contact["key"]))
            state = db.execute("SELECT online,updated FROM radio_state WHERE radio=?", (radio,)).fetchone()
            outgoing = db.execute(f"SELECT {OUTBOX_FIELDS} FROM outbox WHERE radio=? AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT 101",
                                  (radio, out_before, out_before)).fetchall()
            pending = db.execute(
                f"SELECT {OUTBOX_FIELDS} FROM outbox WHERE radio=? AND id IN (" +
                ",".join("?" for _ in watched) + ")", (radio,*watched)).fetchall() if watched else []
        return jsonify(events=[dict(row) for row in events[:100]], more=len(events)>100,
                       outgoing=[dict(row) for row in outgoing[:100]], more_outgoing=len(outgoing)>100,
                       pending=[dict(row) for row in pending], contacts=contacts, channels=channel_entries,
                       online=bool(state and state['online'] and time.time()-state['updated']<30))

    @app.post('/api/contacts/<radio>/<key>')
    def update_contact(radio, key):
        d = request_object()
        alias, hidden = d.get('alias'), d.get('hidden')
        if (radio not in RADIOS or not re.fullmatch('[0-9a-f]{64}',key) or
                not isinstance(alias,str) or len(alias)>80 or not isinstance(hidden,bool)):
            return jsonify(error='Invalid contact'),400
        with connect() as db:
            changed = db.execute('UPDATE contacts SET alias=?,hidden=? WHERE radio=? AND key=?',
                                 (alias.strip(),hidden,radio,key)).rowcount
        return (jsonify(ok=True) if changed else (jsonify(error='Contact not found'),404))

    @app.get('/messages')
    def messages():
        return render_template_string(Path(__file__).with_name('messages.html').read_text())
    @app.get('/api/messages/<radio>')
    def data(radio):
        if radio not in RADIOS: return jsonify(error='Invalid radio'),400
        with connect() as db:
            events=[dict(r) for r in db.execute("SELECT * FROM events WHERE radio=? AND event_type IN ('contact_message','channel_message','contact_msg_recv','channel_msg_recv','new_contact','advertisement') ORDER BY id DESC LIMIT 200",(radio,))]
            outgoing=[dict(r) for r in db.execute('SELECT * FROM outbox WHERE radio=? ORDER BY id DESC LIMIT 100',(radio,))]
            bot=db.execute('SELECT * FROM bots WHERE radio=?',(radio,)).fetchone()
            rules=[dict(r) for r in db.execute(RULES_QUERY,(radio,))]
            names={}
            for row in db.execute("SELECT payload FROM events WHERE radio=? AND event_type='rx_log_data' AND payload LIKE '%adv_name%' ORDER BY id DESC LIMIT 2000",(radio,)):
                x=json.loads(row['payload'])
                if x.get('adv_key') and x.get('adv_name'): names.setdefault(x['adv_key'],x['adv_name'])
        return jsonify(events=events,outgoing=outgoing,bot=dict(bot) if bot else {},names=names,rules=rules)
    @app.post('/api/messages/<radio>')
    def send(radio):
        d = request_object()
        kind, target, body, req = d.get('kind'), d.get('target'), d.get('body'), d.get('request_id')
        if not isinstance(body,str) or not isinstance(target,(str,int)):
            return jsonify(error='Invalid target or message'),400
        target, body = str(target).lower(), body.strip()
        if (radio not in RADIOS or not body or len(body.encode())>120 or
                not ((kind=='channel' and target in '01234567' and len(target)==1) or
                     (kind=='direct' and re.fullmatch('[0-9a-f]{64}',target))) or
                (req is not None and (not isinstance(req,str) or not re.fullmatch('[a-zA-Z0-9_-]{1,80}',req)))):
            return jsonify(error='Invalid target or message (120 UTF-8 bytes maximum)'),400
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM outbox WHERE radio=? AND request_id=?',(radio,req)).fetchone() if req else None
            if old:
                if (old['kind'],old['target'],old['body']) != (kind,target,body):
                    return jsonify(error='Request ID already used for a different message'),409
                return jsonify(id=old['id'],status=old['status'])
            if kind=='channel':
                name,generation=monitoring.channel_snapshot(db,radio,int(target))
                expected=d.get('channel_generation')
                if name=="" or (expected is not None and (type(expected) is not int or expected!=generation)):
                    return jsonify(error='Channel slot changed or is empty'),409
            ident = enqueue(db,radio,kind,target,body)
            db.execute('UPDATE outbox SET request_id=? WHERE id=?',(req,ident))
        return jsonify(id=ident,status='queued')

    @app.post('/api/bot/<radio>')
    def bot(radio):
        d=request_object(); trigger=str(d.get('trigger','')).strip(); reply=str(d.get('reply','')).strip()
        if radio not in RADIOS or not trigger.startswith('!') or not reply or reply.startswith('!') or len(reply.encode())>120: return jsonify(error='Use a !command and a non-command reply of at most 120 bytes'),400
        with connect() as db:
            enabled = int(d.get('enabled') is True)
            old = db.execute('SELECT trigger FROM bots WHERE radio=?',(radio,)).fetchone()
            if old and old['trigger'] != trigger:
                db.execute('DELETE FROM bot_rules WHERE radio=? AND trigger=?',(radio,old['trigger']))
            db.execute('DELETE FROM bot_channels WHERE radio=? AND trigger=?',(radio,trigger))
            db.execute('INSERT OR REPLACE INTO bots VALUES(?,?,?,?)',(radio,enabled,trigger,reply))
            db.execute('INSERT OR REPLACE INTO bot_rules(radio,trigger,reply,enabled) VALUES(?,?,?,?)',(radio,trigger,reply,enabled))
        return jsonify(ok=True)

    @app.get('/api/rules/<radio>')
    def get_rules(radio):
        if radio not in RADIOS:
            return jsonify(error='Invalid radio'),400
        with connect() as db:
            rows = db.execute(RULES_QUERY,(radio,))
            return jsonify(rules=[dict(row) for row in rows])

    @app.post('/api/rules/<radio>')
    def rules(radio):
        d=request_object(); rs=d.get('rules')
        if radio not in RADIOS or not isinstance(rs,list) or len(rs)>30: return jsonify(error='Invalid rules'),400
        clean=[]; seen=set()
        for r in rs:
            if not isinstance(r,dict): return jsonify(error='Invalid rule'),400
            t=str(r.get('trigger','')).strip(); p=str(r.get('reply','')).strip()
            if not re.fullmatch(r'![\w-]{1,40}',t) or t in seen or not p or p.startswith('!') or len(p.encode())>120: return jsonify(error='Unique !commands and non-command replies required'),400
            channel = r.get('channel')
            if channel is not None and (type(channel) is not int or not 0 <= channel <= 7):
                return jsonify(error='Invalid channel'),400
            seen.add(t); clean.append((radio,t,p,int(r.get('enabled') is True),channel))
        with connect() as db:
            # Preserve template identities across the existing replace-all rules API.
            if clean:
                triggers={row[1] for row in clean}
                for previous in db.execute("SELECT trigger FROM bot_templates WHERE radio=?",(radio,)).fetchall():
                    if previous[0] not in triggers:
                        db.execute("DELETE FROM bot_templates WHERE radio=? AND trigger=?",(radio,previous[0]))
            else:
                db.execute("DELETE FROM bot_templates WHERE radio=?",(radio,))
            db.execute('DELETE FROM bot_rules WHERE radio=?',(radio,))
            db.executemany('INSERT INTO bot_rules VALUES(?,?,?,?)', [row[:4] for row in clean])
            db.executemany('INSERT INTO bot_channels VALUES(?,?,?)',
                           [(net,trigger,channel) for net,trigger,_,_,channel in clean if channel is not None])
        return jsonify(ok=True)
