"""Retained MeshCore RX observations and public channel discovery."""
import asyncio
import hashlib
import json
import math
import re
import time

from flask import jsonify, request
from Crypto.Signature import eddsa
from meshcore.meshcore_parser import MeshcorePacketParser

from monitoring import admin_token, authorize

CANDIDATES = "Public #test #wardriving #weather #testing #bot #healthcheck #rdumesh #chattanooga #nhmesh #li #bot-test #tenntalk #ct #farc #bots #longfast #bsmesh".split()
PUBLIC_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")
SCHEMA = """
CREATE TABLE IF NOT EXISTS rx_packets(id INTEGER PRIMARY KEY,radio TEXT,at INTEGER,kind TEXT,raw TEXT,signature TEXT,
   duplicate INTEGER,rssi REAL,snr REAL,path TEXT,hops INTEGER,route TEXT,channel TEXT,decoded TEXT);
CREATE INDEX IF NOT EXISTS rx_radio_id ON rx_packets(radio,id);
CREATE INDEX IF NOT EXISTS rx_radio_signature ON rx_packets(radio,signature,at);
CREATE TABLE IF NOT EXISTS rx_settings(name TEXT PRIMARY KEY,value INTEGER);
CREATE TABLE IF NOT EXISTS rx_candidates(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS heard_channels(radio TEXT, name TEXT, first_seen INTEGER,last_seen INTEGER,messages INTEGER,
   muted INTEGER DEFAULT 1,pinned INTEGER DEFAULT 0, PRIMARY KEY(radio,name));
CREATE TABLE IF NOT EXISTS heard_messages(radio TEXT,channel TEXT,signature TEXT,at INTEGER,body TEXT,
   PRIMARY KEY(radio,channel,signature));
CREATE INDEX IF NOT EXISTS heard_recent ON heard_messages(radio,channel,at);
"""
DEFAULT_LIMIT = 5000


def candidates(db):
    return CANDIDATES + [row[0] for row in db.execute("SELECT name FROM rx_candidates ORDER BY name")]


def public_key(name):
    return PUBLIC_KEY if name=="Public" else hashlib.sha256(name.encode("utf-8")).digest()[:16]


async def parser(names):
    decoder = MeshcorePacketParser()
    decoder.decrypt_channels = True
    for index,name in enumerate(names):
        key=public_key(name)
        await decoder.newChannel(dict(channel_idx=index,channel_name=name,channel_secret=key,
                                      channel_hash=hashlib.sha256(key).hexdigest()[:2]))
    return decoder


async def decode(raw,decoder):
    try:
        values=await decoder.parsePacketPayload(bytes.fromhex(raw),{})
        # Only ordinary, authenticated group text activates a candidate.
        if values.get("txt_type") != 0 or not values.get("message"):
            values.pop("message",None)
        return values
    except (ValueError,IndexError,TypeError):
        return {}


def number(value):
    return value if type(value) in (int,float) and math.isfinite(value) else None


def store_channel(db, radio, decoded, at):
    name,body=decoded.get("chan_name"),decoded.get("message")
    if not name or not body or not decoded.get("crypted"):
        return
    identity=hashlib.sha256(json.dumps([decoded.get("sender_timestamp"),body],ensure_ascii=False).encode()).hexdigest()
    inserted=db.execute("INSERT OR IGNORE INTO heard_messages VALUES(?,?,?,?,?)",(radio,name,identity,at,body)).rowcount
    if inserted:
        db.execute("""INSERT INTO heard_channels(radio,name,first_seen,last_seen,messages) VALUES(?,?,?,?,1)
           ON CONFLICT(radio,name) DO UPDATE SET first_seen=MIN(first_seen,excluded.first_seen),
           last_seen=MAX(last_seen,excluded.last_seen),messages=messages+1""",(radio,name,at,at))
        db.execute("""DELETE FROM heard_messages WHERE radio=? AND channel=? AND signature IN
            (SELECT signature FROM heard_messages WHERE radio=? AND channel=? ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 2000)""",
            (radio,name,radio,name))


def retention(db):
    row=db.execute("SELECT value FROM rx_settings WHERE name='limit'").fetchone()
    return row[0] if row else DEFAULT_LIMIT


def retain(db,radio):
    limit=retention(db)
    db.execute("""DELETE FROM rx_packets WHERE radio=? AND id <
                  COALESCE((SELECT id FROM rx_packets WHERE radio=? ORDER BY id DESC LIMIT 1 OFFSET ?),0)""",
               (radio,radio,limit-1))


def record(db,radio,payload,decoded):
    raw=payload.get("payload","")
    if not isinstance(raw,str) or not re.fullmatch("(?:[a-fA-F0-9]{2}){2,255}",raw):
        return
    signature=hashlib.sha256(bytes([decoded.get("payload_type",0)&255])+decoded.get("pkt_payload",bytes.fromhex(raw))).hexdigest()
    at=int(number(payload.get("recv_time")) or time.time())
    duplicate=db.execute("SELECT 1 FROM rx_packets WHERE radio=? AND signature=? AND at BETWEEN ? AND ? LIMIT 1",
                         (radio,signature,at-30,at)).fetchone() is not None
    db.execute("""INSERT INTO rx_packets(radio,at,kind,raw,signature,duplicate,rssi,snr,path,hops,route,channel,decoded)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (radio,at,decoded.get("payload_typename","Unknown"),raw,signature,duplicate,number(payload.get("rssi")),
         number(payload.get("snr")),decoded.get("path"),decoded.get("path_len"),decoded.get("route_typename"),
         decoded.get("chan_name") if decoded.get("message") else None,decoded.get("message")))
    store_channel(db,radio,decoded,at)
    retain(db,radio)


async def reprocess(rows,name):
    decoder=await parser([name])
    matches=[]
    for row in rows:
        decoded=await decode(row["raw"],decoder)
        if decoded.get("message"):
            matches.append((row,decoded))
    return matches


def identities(db,radios):
    result={radio:{} for radio in radios}
    for row in db.execute("SELECT radio,key,name,alias FROM contacts"):
        if row["radio"] in result:
            result[row["radio"]][row["key"]]=row["alias"] or row["name"]
    return result


def observed_hops(packet,known):
    path=packet.get("path") or ""
    hops=packet.get("hops") or 0
    if packet.get("route") not in ("FLOOD","TC_FLOOD") or not hops or len(path) not in (2*hops,4*hops,6*hops):
        return []
    width=len(path)//hops
    result=[]
    for index in range(0,len(path),width):
        prefix=path[index:index+width]
        matches=[key for key in known if key.startswith(prefix)]
        state="resolved" if len(matches)==1 else "ambiguous" if matches else "unknown"
        result.append(dict(identifier=prefix,state=state,name=known[matches[0]] if state=="resolved" else None))
    return result


def verified_advert(packet,known):
    if packet.get("kind")!="ADVERT" or packet.get("hops") is None or packet.get("route") not in ("FLOOD","DIRECT","TC_FLOOD","TC_DIRECT"):
        return None
    try:
        raw=bytes.fromhex(packet["raw"])
    except (TypeError,ValueError):
        return None
    if len(raw)<2:
        return None
    offset=6 if (raw[0] & 3) in (0,3) else 2
    path=packet.get("path") or ""
    hops=packet["hops"]
    if len(path) not in (2*hops,4*hops,6*hops):
        return None
    if path and raw[offset:offset+len(path)//2].hex()!=path.lower():
        return None
    payload=raw[offset+len(path)//2:]
    if not 101<=len(payload)<=132:
        return None
    try:
        verifier=eddsa.new(eddsa.import_public_key(payload[:32]),"rfc8032")
        verifier.verify(payload[:36]+payload[100:],payload[36:100])
    except ValueError:
        return None
    key=payload[:32].hex()
    flags=payload[100]
    name_at=101+(8 if flags&0x10 else 0)+(2 if flags&0x20 else 0)+(2 if flags&0x40 else 0)
    name=None
    if flags&0x80 and name_at<len(payload):
        try:
            value=payload[name_at:].decode("utf-8")
            name=value if value.isprintable() else None
        except UnicodeDecodeError:
            pass
    return dict(identifier=key,state="signed advert",name=known.get(key) or name)


def enrich(packet,known):
    packet["bytes"]=len(packet["raw"])//2
    packet["observed_path"]=observed_hops(packet,known)
    if packet["observed_path"]:
        packet["transmitter"]=packet["observed_path"][-1]
    else:
        packet["transmitter"]=None
    advertiser=verified_advert(packet,known)
    if advertiser and packet.get("hops")==0:
        packet["transmitter"]=advertiser
    packet["advertiser"]=advertiser
    decoded=packet.get("decoded") or ""
    sender,split,_=decoded.partition(": ")
    packet["sender"]=(advertiser["name"] or advertiser["identifier"]) if advertiser else sender if split and len(sender)<=31 else None
    packet["destination"]=packet.get("channel")
    return packet


def install(app,connect,radios):
    @app.get("/api/reception")
    def reception():
        radio=request.args.get("radio")
        if radio and radio not in radios:
            return jsonify(error="Invalid network"),400
        groups={}
        with connect() as db:
            names=identities(db,radios)
            for network in (radio,) if radio else radios:
                rows=db.execute("SELECT * FROM rx_packets WHERE radio=? ORDER BY id DESC LIMIT 500",(network,))
                packets=[enrich(dict(row),names[network]) for row in rows]
                recent={}
                for packet in packets:
                    hop=packet["transmitter"]
                    if not hop:
                        continue
                    item=recent.setdefault(hop["identifier"],dict(identity=hop,count=0,latest=packet,history=[]))
                    item["count"]+=1
                    if len(item["history"])<12:
                        item["history"].append(packet)
                groups[network]=dict(latest=next((packet for packet in packets if packet["transmitter"]),None),
                                     stations=list(recent.values())[:40] if radio else [])
        return jsonify(radios=groups)


    @app.get("/api/traffic")
    def traffic():
        radio=request.args.get("radio","All")
        sort=request.args.get("sort","latest")
        if radio not in (*radios,"All") or sort not in ("latest","strongest","oldest"):
            return jsonify(error="Invalid traffic filter"),400
        query=request.args.get("q","")[:100].lower()
        kind=request.args.get("kind","")[:32]
        route=request.args.get("route","")[:32]
        limit=min(5000,max(1,request.args.get("limit",120,type=int)))
        before=request.args.get("before",0,type=int)
        terms=["(?='All' OR radio=?)","(?='' OR kind=?)","(?='' OR route=?)","(?=0 OR id<?)"]
        args=[radio,radio,kind,kind,route,route,before,before]
        if request.args.get("unique")=="1":
            terms.append("duplicate=0")
        ordering=dict(latest="id DESC",oldest="id",strongest="rssi IS NULL,rssi DESC,id DESC")[sort]
        with connect() as db:
            known=identities(db,radios)
            if query:
                # Prefilter candidate name matches using path bytes or the public advert payload.
                # Match against enriched authenticated identities before returning the result.
                keys={net:[key for key,name in names.items() if name and query in name.casefold()]
                      for net,names in known.items()}
                terms.append("""(instr(lower(raw||' '||kind||' '||signature||' '||coalesce(path,'')||' '||
                                   coalesce(channel,'')||' '||coalesce(decoded,'')),?)>0 OR CAST(id AS TEXT)=? OR kind='ADVERT'
                                   OR EXISTS(SELECT 1 FROM json_each(?) WHERE
                                       instr(coalesce(rx_packets.path,''),substr(value,1,2))>0 OR
                                       (kind='ADVERT' AND instr(raw,value)>0)))""")
                args.extend((query,query,json.dumps([key for names in keys.values() for key in names])))
            page_size=limit if not query else min(5000,max(200,limit*4))
            rows=db.execute("SELECT * FROM rx_packets WHERE "+" AND ".join(terms)+f" ORDER BY {ordering} LIMIT ?",(*args,page_size))
            packets=[]
            for row in rows:
                packet=enrich(dict(row),known[row["radio"]])
                if query:
                    identities_found=packet["observed_path"]+[station for station in (packet["transmitter"],packet["advertiser"]) if station]
                    searchable=" ".join(str(packet.get(field) or "") for field in
                                        ("raw","kind","signature","path","channel","decoded")).casefold()
                    if query!=str(packet["id"]) and query not in searchable and not any(
                            query in (station.get("name") or "").casefold() for station in identities_found):
                        continue
                packets.append(packet)
                if len(packets)==limit:
                    break
            stats=[dict(row) for row in db.execute("""SELECT radio,COUNT(*) AS count,SUM(duplicate) AS duplicates,
                       AVG(rssi) AS avg_rssi,AVG(snr) AS avg_snr,MAX(rssi) AS peak_rssi,
                       SUM(route IN ('DIRECT','TC_DIRECT')) AS direct,
                       SUM(route IN ('FLOOD','TC_FLOOD')) AS flood,
                       SUM(at>=?) AS recent FROM rx_packets GROUP BY radio""",(time.time()-60,))]
            kinds=[dict(row) for row in db.execute("SELECT radio,kind,COUNT(*) AS count FROM rx_packets GROUP BY radio,kind")]
            max_rows=retention(db)
        return jsonify(packets=packets,stats=stats,kinds=kinds,retention=max_rows)

    @app.post("/api/traffic/retention")
    def set_retention():
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        body=request.get_json(silent=True)
        limit=body.get("limit") if isinstance(body,dict) else None
        if type(limit) is not int or not 100<=limit<=50000:
            return jsonify(error="Retention must be 100–50000 observations per radio"),400
        with connect() as db:
            db.execute("INSERT OR REPLACE INTO rx_settings VALUES('limit',?)",(limit,))
            for radio in radios:
                retain(db,radio)
        return jsonify(retention=limit)

    @app.get("/api/discovery/<radio>")
    def discovery(radio):
        if radio not in radios:
            return jsonify(error="Invalid radio"),400
        with connect() as db:
            channels=[dict(row) for row in db.execute("SELECT * FROM heard_channels WHERE radio=? ORDER BY pinned DESC,last_seen DESC,name",(radio,))]
            return jsonify(channels=channels,candidates=candidates(db))

    @app.get("/api/discovery/<radio>/messages")
    def discovered_messages(radio):
        if radio not in radios:
            return jsonify(error="Invalid radio"),400
        name=request.args.get("channel","")[:32]
        with connect() as db:
            items=[dict(row) for row in db.execute("SELECT at,body FROM heard_messages WHERE radio=? AND channel=? ORDER BY at DESC,rowid DESC LIMIT 200",(radio,name))]
        return jsonify(messages=items)

    @app.post("/api/discovery/<radio>")
    def configure_discovery(radio):
        if radio not in radios:
            return jsonify(error="Invalid radio"),400
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        body=request.get_json(silent=True)
        if not isinstance(body,dict):
            return jsonify(error="Invalid request"),400
        name=body.get("name","")
        if body.get("action")=="preferences":
            if not isinstance(name,str) or type(body.get("muted")) is not bool or type(body.get("pinned")) is not bool:
                return jsonify(error="Invalid channel preferences"),400
            with connect() as db:
                changed=db.execute("UPDATE heard_channels SET muted=?,pinned=? WHERE radio=? AND name=?", (body["muted"],body["pinned"],radio,name)).rowcount
            return (jsonify(ok=True),200) if changed else (jsonify(error="Channel not discovered"),404)
        if not isinstance(name,str) or not re.fullmatch("#[A-Za-z0-9_-]{1,30}",name):
            return jsonify(error="Use # followed by 1–30 letters, digits, underscores, or hyphens"),400
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing=candidates(db)
            if len(existing)>=128 and name not in existing:
                return jsonify(error="Candidate limit reached"),409
            if name not in CANDIDATES:
                db.execute("INSERT OR IGNORE INTO rx_candidates VALUES(?)",(name,))
            rows=db.execute("SELECT * FROM rx_packets WHERE kind='GRP_TXT' ORDER BY id DESC LIMIT 50000").fetchall()
        matches=asyncio.run(reprocess(rows,name))
        with connect() as db:
            for row,decoded in matches:
                store_channel(db,row["radio"],decoded,row["at"])
                db.execute("UPDATE rx_packets SET channel=?,decoded=? WHERE id=?",(name,decoded["message"],row["id"]))
        return jsonify(name=name,observations=len(matches))
