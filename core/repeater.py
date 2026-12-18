"""Authenticated MeshCore repeater operations through the owning radio worker."""
import asyncio
import json
import re
import time

from flask import jsonify, request
from meshcore import EventType
from meshcore.lpp_json_encoder import lpp_json_encoder

from monitoring import admin_token, authorize, decode_secret, parse_command, seal_secret

SCHEMA="""
CREATE TABLE IF NOT EXISTS repeater_jobs(id INTEGER PRIMARY KEY, radio TEXT, target TEXT, command TEXT,
    sealed_secret TEXT, state TEXT, created REAL, result TEXT);
CREATE TABLE IF NOT EXISTS repeater_samples(id INTEGER PRIMARY KEY,radio TEXT,target TEXT,at REAL,kind TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS repeater_sample_target ON repeater_samples(radio,target,id);
CREATE INDEX IF NOT EXISTS repeater_queue ON repeater_jobs(radio,state,id);
"""
SETTINGS={
    "radio": "radio", "tx": "tx", "lat":"lat", "lon":"lon", "name":"name", "repeat":"repeat",
    "path.hash.mode":"path.hash.mode", "loop.detect":"loop.detect",
    "flood.advert.interval":"flood.advert.interval", "advert.interval":"advert.interval",
    "owner.info":"owner.info"
}
READS={"get "+key for key in SETTINGS}|{"ver","board","time","clock","neighbors","region","region home","region default","region get *"}


def read_radio(text):
    """Parse the CommonRadioPrefs firmware get radio response."""
    if not isinstance(text,str):
        return None
    match=re.fullmatch(r"\s*>\s*(\d+(?:\.\d+)?),(\d+(?:\.\d+)?),(\d+),(\d+)\s*",text)
    if match is None:
        return None
    freq,bw,sf,cr=match.groups()
    return dict(radio_freq=float(freq),radio_bw=float(bw),radio_sf=int(sf),radio_cr=int(cr))


REGION_NAME=r"(?:\*|#?[A-Za-z0-9][A-Za-z0-9_-]{0,30})"
REGION_WRITE=re.compile(r"region (allowf|denyf|home|default) ("+REGION_NAME+r")")
REGION_CREATE=re.compile(r"region put ("+REGION_NAME+r")(?: ("+REGION_NAME+r"))?")
REGION_REMOVE=re.compile(r"region remove ("+REGION_NAME+r")")
ACL_WRITE=re.compile(r"setperm [0-9a-f]{64}(?: [0-3])?")


MANUAL_ROUTE=re.compile(r"route set ([123]):([0-9a-f]{2,128})")
ROUTE_READ={"route show"}
ROUTE_WRITE={"route direct","route flood","route discover"}


def manual_route(command):
    match=MANUAL_ROUTE.fullmatch(command)
    if match:
        width,path=int(match[1]),match[2]
        if len(path)%(2*width)==0 and 1<=len(path)//(2*width)<=63:
            return width,path
    return None


def changes(command):
    return command in ROUTE_WRITE or manual_route(command) is not None or bool(ACL_WRITE.fullmatch(command)) or bool(REGION_WRITE.fullmatch(command) or REGION_CREATE.fullmatch(command) or REGION_REMOVE.fullmatch(command)) or command=="region save" or command.startswith(("set ","tempradio ","neighbor.remove ")) or command in ("reboot","discover.neighbors","advert","advert.zerohop","clock sync")


def validate(command,confirmed):
    if not isinstance(command,str) or len(command.encode())>(145 if command.startswith("route set ") else 110) or not command.isprintable():
        raise ValueError("Invalid repeater command")
    if command in READS or command in ROUTE_READ or command in ("status","telemetry","login") or re.fullmatch(r"region get "+REGION_NAME,command):
        return
    if not confirmed:
        raise ValueError("Explicit confirmation required for changes")
    if command in ROUTE_WRITE or manual_route(command) is not None or ACL_WRITE.fullmatch(command):
        return
    if command in ("reboot","discover.neighbors","advert","advert.zerohop","clock sync","region save") or REGION_WRITE.fullmatch(command) or REGION_CREATE.fullmatch(command) or REGION_REMOVE.fullmatch(command):
        return
    if re.fullmatch(r"neighbor\.remove [a-f0-9]{64}",command):
        return
    if command.startswith("tempradio "):
        items=command[10:].split(",")
        if len(items)!=5 or not 1<=int(items[4])<=30:
            raise ValueError("Temporary radio duration must be 1–30 minutes")
        parse_command(dict(action="radio",confirm=True,freq=float(items[0]),bw=float(items[1]),sf=int(items[2]),cr=int(items[3])))
        return
    match=re.fullmatch(r"set ([a-z.]+) (.+)",command)
    if not match or match[1] not in SETTINGS:
        raise ValueError("Unsupported repeater command")
    key,value=match.groups()
    if key=="radio":
        items=value.split(",")
        if len(items)!=4:
            raise ValueError("Use frequency,bandwidth,SF,CR")
        parse_command(dict(action="radio",confirm=True,freq=float(items[0]),bw=float(items[1]),sf=int(items[2]),cr=int(items[3])))
    elif key in ("lat","lon"):
        if not abs(float(value))<=(90 if key=="lat" else 180):
            raise ValueError("Invalid coordinate")
    elif key=="owner.info":
        if len(value.encode())>65:
            raise ValueError("Owner information exceeds 65 bytes")
    elif key=="name":
        if len(value.encode())>23:
            raise ValueError("Advertised name must be at most 23 bytes")
    elif key in ("tx","path.hash.mode","flood.advert.interval","advert.interval"):
        lo,hi={"tx":(1,22),"path.hash.mode":(0,2),"flood.advert.interval":(3,168),"advert.interval":(60,240)}[key]
        if not re.fullmatch("[0-9]+",value) or not lo<=int(value)<=hi:
            raise ValueError(f"Use an integer from {lo} to {hi}")
    elif key=="repeat" and value not in ("on","off") or key=="loop.detect" and value not in ("off","minimal","moderate","strict"):
        raise ValueError("Unsupported value")


def install(app,connect,radios):
    @app.post("/api/repeater/<radio>")
    def queue_repeater(radio):
        token=admin_token()
        if not authorize(token):
            return jsonify(error="Valid Pi radio admin token required"),403
        body=request.get_json(silent=True)
        if radio not in radios or not isinstance(body,dict):
            return jsonify(error="Invalid network or request"),400
        key,password,command=body.get("key"),body.get("password"),body.get("command")
        if (not isinstance(key,str) or not re.fullmatch("[a-f0-9]{64}",key) or
            not isinstance(command,str) or (not command.startswith("route ") and
            (not isinstance(password,str) or not password or len(password.encode())>64 or "\x00" in password))):
            return jsonify(error="A public key and authorized repeater password are required"),400
        try:
            validate(command,body.get("confirm") is True)
        except (ValueError,OverflowError) as error:
            return jsonify(error=str(error)),400
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            node=db.execute("SELECT payload FROM node_observations WHERE radio=? AND key=?",(radio,key)).fetchone()
            if not node or json.loads(node[0]).get("type")!=2:
                return jsonify(error="Select a discovered repeater on this radio"),404
            if db.execute("SELECT 1 FROM repeater_jobs WHERE radio=? AND state IN ('queued','running')",(radio,)).fetchone():
                return jsonify(error="A repeater request is already active on this radio"),409
            ident=db.execute("""INSERT INTO repeater_jobs(radio,target,command,sealed_secret,state,created)
                               VALUES(?,?,?,?,'queued',?)""",
                             (radio,key,command,None if command.startswith("route ") else seal_secret(password.encode().hex(),token),time.time())).lastrowid
        return jsonify(id=ident,state="queued"),202

    @app.get("/api/repeater/<radio>/history/<key>")
    def repeater_history(radio,key):
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        if radio not in radios or not re.fullmatch("[a-f0-9]{64}",key):
            return jsonify(error="Invalid repeater"),400
        with connect() as db:
            values=[dict(row,payload=json.loads(row["payload"])) for row in db.execute(
                "SELECT at,kind,payload FROM repeater_samples WHERE radio=? AND target=? ORDER BY id DESC LIMIT 40",(radio,key))]
        return jsonify(samples=values)

    @app.get("/api/repeater/<radio>/<int:ident>")
    def repeater_result(radio,ident):
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        with connect() as db:
            expire(db)
            job=db.execute("SELECT id,state,result FROM repeater_jobs WHERE radio=? AND id=?",(radio,ident)).fetchone()
        if not job:
            return jsonify(error="Repeater job not found"),404
        return jsonify(id=ident,state=job["state"],result=json.loads(job["result"]) if job["result"] else None)


def expire(db):
    db.execute("UPDATE repeater_jobs SET state='expired',sealed_secret=NULL WHERE state='queued' AND created<?",(time.time()-25,))
    db.execute("DELETE FROM repeater_jobs WHERE state NOT IN ('queued','running') AND created<?",(time.time()-3600,))


async def login(mc,key,password):
    loop=asyncio.get_running_loop()
    event=loop.create_future()
    prefix=key[:12]
    async def check(response):
        if response.payload.get("pubkey_prefix")==prefix and not event.done():
            event.set_result(response.payload)
    subscriptions=[mc.subscribe(kind,check) for kind in (EventType.LOGIN_SUCCESS,EventType.LOGIN_FAILED)]
    try:
        result=await mc.commands.send_login(bytes.fromhex(key),password)
        if result.type!=EventType.MSG_SENT:
            return None
        return await asyncio.wait_for(event,timeout=15)
    finally:
        for subscription in subscriptions:
            subscription.unsubscribe()


async def cli(mc,key,command):
    loop=asyncio.get_running_loop()
    event=loop.create_future()
    async def check(response):
        info=response.payload
        if info.get("pubkey_prefix")==key[:12] and info.get("txt_type")==1 and not event.done():
            event.set_result(info.get("text",""))
    subscription=mc.subscribe(EventType.CONTACT_MSG_RECV,check)
    try:
        result=await mc.commands.send_cmd(bytes.fromhex(key),command,dst_type=2)
        if result.type!=EventType.MSG_SENT:
            return "rejected",None
        if command=="reboot":
            return "submitted",None
        deadline=loop.time()+18
        while not event.done() and loop.time()<deadline:
            await mc.commands.get_msg(timeout=2)
            if not event.done():
                await asyncio.sleep(.2)
        return ("response",event.result()) if event.done() else ("unconfirmed",None)
    finally:
        subscription.unsubscribe()


def region_pattern(name):
    return re.compile(re.escape(name)+r"(?: \([^)]+\))?( F)?")


async def create_or_remove_region(mc,key,command,match,create):
    name=match[1]
    if name=="*":
        return "wildcard cannot be created or removed",None
    query="region get "+name
    state,before=await cli(mc,key,query)
    exact=state=="response" and isinstance(before,str) and bool(region_pattern(name).fullmatch(before.strip()))
    if create:
        if state!="response" or not isinstance(before,str) or before.strip()!="Err - unknown region":
            return "new region unavailable; no change sent",dict(readback=before,readback_state=state)
        parent=match[2]
        if parent:
            parent_state,parent_readback=await cli(mc,key,"region get "+parent)
            if parent_state!="response" or not isinstance(parent_readback,str) or not region_pattern(parent).fullmatch(parent_readback.strip()):
                return "parent not confirmed; no change sent",dict(readback=parent_readback,readback_state=parent_state)
    elif not exact:
        return "region name not confirmed; no change sent",dict(readback=before,readback_state=state)
    state,response=await cli(mc,key,command)
    if state!="response":
        return state,response
    state,after=await cli(mc,key,query)
    expected_parent=match[2] if create else None
    expected=name+(" ("+expected_parent+")" if expected_parent and expected_parent!="*" else "")+" F"
    verified=state=="response" and isinstance(after,str) and (after.strip()==expected if create else after.strip()=="Err - unknown region")
    return ("region verified" if verified else "region readback unconfirmed"),dict(
        response=response,readback=after,readback_state=state)


async def update_region(mc,key,command,region_change):
    operation,name=region_change.groups()
    query="region get "+name
    pattern=region_pattern(name)
    state,before=await cli(mc,key,query)
    if state!="response" or not isinstance(before,str) or not pattern.fullmatch(before.strip()):
        return "region name not confirmed; no change sent",dict(readback=before,readback_state=state)
    state,response=await cli(mc,key,command)
    if state!="response":
        return state,response
    query="region "+operation if operation in ("home","default") else query
    readback_state,readback=await cli(mc,key,query)
    verified=False
    if readback_state=="response" and isinstance(readback,str):
        if operation in ("home","default"):
            verified=readback.strip()==("home is " if operation=="home" else "default scope is ")+name
        else:
            match=pattern.fullmatch(readback.strip())
            verified=bool(match and bool(match[1])==(operation=="allowf"))
    return ("region verified" if verified else "region readback unconfirmed"),dict(
        response=response,readback=readback,readback_state=readback_state)


async def local_route(mc,key,command):
    address=bytes.fromhex(key)
    if command=="route discover":
        discovery=await asyncio.wait_for(mc.commands.send_path_discovery_sync(address,timeout=12),timeout=16)
        if discovery is None or discovery.type!=EventType.PATH_RESPONSE or discovery.payload.get("pubkey_pre")!=key[:12]:
            return "route discovery unconfirmed",None
        return "discovery response",discovery.payload
    contact=await mc.commands.get_contact_by_key(address)
    if contact.type!=EventType.NEXT_CONTACT or contact.payload.get("public_key")!=key:
        return "contact readback unavailable",None
    if command=="route show":
        result=contact
    elif command=="route flood":
        change=await mc.commands.reset_path(address)
        expected=(-1,-1,"")
        result=await mc.commands.get_contact_by_key(address)
    else:
        width,path=(1,"") if command=="route direct" else manual_route(command)
        change=await mc.commands.change_contact_path(dict(contact.payload),path,path_hash_mode=width-1)
        expected=(len(path)//(2*width),width-1,path)
        result=await mc.commands.get_contact_by_key(address)
    if result.type!=EventType.NEXT_CONTACT or result.payload.get("public_key")!=key:
        return "contact readback unavailable",None
    length,mode,path=(result.payload.get(field) for field in ("out_path_len","out_path_hash_mode","out_path"))
    reading=dict(route="flood" if length==-1 else "direct" if length==0 else "manual",
                 hops=length,hash_bytes=mode+1 if type(mode) is int and mode>=0 else None,path=path)
    if command=="route show":
        return "route readback",reading
    return ("route verified" if change.type==EventType.OK and (length,mode,path)==expected else "route unconfirmed"),reading


async def run(mc,radio,connect):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        expire(db)
        job=db.execute("SELECT * FROM repeater_jobs WHERE radio=? AND state='queued' ORDER BY id LIMIT 1",(radio,)).fetchone()
        if not job:
            return
        db.execute("UPDATE repeater_jobs SET state='running',sealed_secret=NULL WHERE id=?",(job["id"],))
    key,command=job["target"],job["command"]
    state,value="unconfirmed",None
    try:
        # MeshCore's login and CLI replies identify the peer by a six-byte prefix.
        targets=[k for k in mc.contacts if isinstance(k,str) and k.startswith(key[:12])]
        if targets != [key]:
            state="contact unavailable or ambiguous"
        elif command.startswith("route "):
            state,value=await local_route(mc,key,command)
        else:
            password=decode_secret(dict(sealed_secret=job["sealed_secret"])).decode()
            auth=await login(mc,key,password)
            if not auth or "is_admin" not in auth:
                state="login rejected"
            elif command=="login":
                state,value="authenticated",dict(access="administrator" if auth["is_admin"] else "guest")
            elif changes(command) and not auth["is_admin"]:
                state="administrator required"
            elif command in ("status","telemetry"):
                reader=mc.commands.req_status_sync if command=="status" else mc.commands.req_telemetry_sync
                started=time.monotonic()
                value=await asyncio.wait_for(reader(mc.contacts[key],timeout=12),timeout=18)
                if command=="status" and isinstance(value,dict):
                    value=dict(value,round_trip_ms=round((time.monotonic()-started)*1000))
                if command=="telemetry" and value is not None and not isinstance(value,dict):
                    value=dict(sensors=json.loads(json.dumps(value,default=lpp_json_encoder)))
                state="response" if value is not None else "unconfirmed"
            elif region_change:=REGION_WRITE.fullmatch(command):
                state,value=await update_region(mc,key,command,region_change)
            elif region_create:=REGION_CREATE.fullmatch(command):
                state,value=await create_or_remove_region(mc,key,command,region_create,True)
            elif region_remove:=REGION_REMOVE.fullmatch(command):
                state,value=await create_or_remove_region(mc,key,command,region_remove,False)
            else:
                state,value=await cli(mc,key,command)
                if state=="response" and command=="get radio":
                    reading=read_radio(value)
                    value=dict(response=value,radio=reading)
                if state=="response" and command.startswith("neighbor.remove "):
                    readback_state,readback=await cli(mc,key,"neighbors")
                    value=dict(response=value,readback=readback,readback_state=readback_state)
                if state=="response" and ACL_WRITE.fullmatch(command):
                    state="firmware response; ACL readback requires serial access"
                if state=="response" and command.startswith("set "):
                    readback_state,readback=await cli(mc,key,"get "+command.split(" ",2)[1])
                    value=dict(response=value,readback=readback,readback_state=readback_state)
                    if command.startswith("set radio "):
                        reading=read_radio(readback)
                        proposed=read_radio("> "+command[10:])
                        confirmed=bool(reading and proposed and abs(reading["radio_freq"]-proposed["radio_freq"])<=0.0005
                                       and abs(reading["radio_bw"]-proposed["radio_bw"])<=0.0005
                                       and all(reading[key]==proposed[key] for key in ("radio_sf","radio_cr")))
                        value.update(radio=reading,persisted_settings_verified=confirmed)
                        state="persisted settings verified; reboot required" if confirmed else "radio readback unconfirmed"
    except (Exception,asyncio.TimeoutError):
        # Never retry a possibly delivered command or expose exception arguments.
        state="unconfirmed"
    with connect() as db:
        if state=="response" and command in ("status","telemetry") and isinstance(value,dict):
            db.execute("INSERT INTO repeater_samples(radio,target,at,kind,payload) VALUES(?,?,?,?,?)",
                       (radio,key,time.time(),command,json.dumps(value,default=str)))
            db.execute("""DELETE FROM repeater_samples WHERE radio=? AND target=? AND id <
                  COALESCE((SELECT id FROM repeater_samples WHERE radio=? AND target=? ORDER BY id DESC LIMIT 1 OFFSET 39),0)""",
                  (radio,key,radio,key))
        db.execute("UPDATE repeater_jobs SET state=?,result=? WHERE id=?",
                   (state,json.dumps(value,default=lambda item: item.hex() if isinstance(item,bytes) else str(item)),job["id"]))
