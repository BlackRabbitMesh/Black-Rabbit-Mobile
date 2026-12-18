"""Build 4 monitoring and serial command queue. Existing API contracts are additive."""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import time

from flask import jsonify, request
from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

SCHEMA = """
CREATE TABLE IF NOT EXISTS node_observations(radio TEXT, key TEXT, payload TEXT, PRIMARY KEY(radio,key));
CREATE TABLE IF NOT EXISTS bot_activity(outbox_id INTEGER PRIMARY KEY, radio TEXT, trigger TEXT, channel INTEGER, at REAL);
CREATE INDEX IF NOT EXISTS bot_activity_radio ON bot_activity(radio,at);
CREATE TABLE IF NOT EXISTS radio_channels(radio TEXT, slot INTEGER, name TEXT, PRIMARY KEY(radio,slot));
CREATE TABLE IF NOT EXISTS radio_commands(id INTEGER PRIMARY KEY, radio TEXT, action TEXT, payload TEXT, state TEXT, created REAL);
CREATE INDEX IF NOT EXISTS radio_commands_state ON radio_commands(radio,state);
"""
TOKEN_FILE = Path(__file__).with_name("radio-admin.token")


def save_node(db, radio, key, payload):
    if not re.fullmatch("[0-9a-f]{64}", key):
        return
    # out_path_len describes the stored outgoing route, not the last packet's path.
    allowed = ("type", "last_advert", "adv_lat", "adv_lon", "out_path_len", "observed_at", "observed_snr", "observed_hops")
    previous = db.execute("SELECT payload FROM node_observations WHERE radio=? AND key=?", (radio,key)).fetchone()
    details = json.loads(previous[0]) if previous else {}
    details.update({name: payload[name] for name in allowed if type(payload.get(name)) in (int,float)})
    db.execute("INSERT OR REPLACE INTO node_observations VALUES(?,?,?)", (radio,key,json.dumps(details)))


def details(db, radio, key):
    row = db.execute("SELECT payload FROM node_observations WHERE radio=? AND key=?", (radio,key)).fetchone()
    return json.loads(row[0]) if row else {}


def channel_snapshot(db,radio,slot):
    item=db.execute("SELECT c.name,COALESCE(g.generation,0) generation FROM radio_channels c "
                    "LEFT JOIN channel_generation g USING(radio,slot) WHERE c.radio=? AND c.slot=?",(radio,slot)).fetchone()
    return (item["name"],item["generation"]) if item else (None,0)


def channel_list(db,radio):
    return [dict(row) for row in db.execute("SELECT c.slot,c.name,COALESCE(g.generation,0) generation FROM radio_channels c "
                    "LEFT JOIN channel_generation g USING(radio,slot) WHERE c.radio=? ORDER BY c.slot",(radio,))]


def parse_command(body):
    if body.get("confirm") is not True:
        raise ValueError("Explicit confirmation required")
    action = body.get("action")
    if action == "radio":
        freq, bw, sf, cr = (body.get(key) for key in ("freq","bw","sf","cr"))
        if (type(freq) not in (int,float) or not math.isfinite(freq) or not 902 <= freq <= 928
                or type(bw) not in (int,float) or bw not in (62.5,125,250,500)
                or type(sf) is not int or not 7 <= sf <= 12 or type(cr) is not int or not 5 <= cr <= 8):
            raise ValueError("Use 902–928 MHz, bandwidth 62.5/125/250/500 kHz, SF 7–12 and CR 5–8")
        return action, dict(freq=freq,bw=bw,sf=sf,cr=cr)
    if action in ("local_advert","local_flood_advert","local_restart"):
        return action,{}
    if action=="local_name":
        name=body.get("name")
        if not isinstance(name,str) or not name.strip() or not name.isprintable() or len(name.encode())>23:
            raise ValueError("Use a node name of 1–23 UTF-8 bytes")
        return action,dict(name=name.strip())
    if action=="local_position":
        lat,lon=body.get("lat"),body.get("lon")
        if type(lat) not in (int,float) or type(lon) not in (int,float) or not (-90<=lat<=90 and -180<=lon<=180):
            raise ValueError("Use valid latitude and longitude in decimal degrees")
        return action,dict(lat=lat,lon=lon)
    if action in ("local_path","local_location","local_power"):
        value=body.get("value")
        lo,hi=(1,22) if action=="local_power" else (0,2)
        if type(value) is not int or not lo<=value<=hi:
            raise ValueError("Invalid or unsupported radio setting")
        return action,dict(value=value)
    if action == "remove_channel":
        slot=body.get("slot")
        if type(slot) is not int or not 1<=slot<=7:
            raise ValueError("Public or invalid slot cannot be removed")
        return action,dict(slot=slot)
    if action == "channel":
        slot, name, key = body.get("slot"), body.get("name"), body.get("secret","")
        if (type(slot) is not int or not 0 <= slot <= 7 or not isinstance(name,str)
                or not name.strip() or "\x00" in name or len(name.encode("utf-8")) > 31):
            raise ValueError("Use a slot from 0 to 7 and a channel name of 1–31 bytes")
        if not isinstance(key,str) or (name.startswith("#") and (len(name)==1 or key)) or (
                not name.startswith("#") and not re.fullmatch("[a-fA-F0-9]{32}",key)):
            raise ValueError("Use a #name for a derived key or a private name with a 32-digit hex key")
        require_empty=body.get("require_empty",False)
        if type(require_empty) is not bool:
            raise ValueError("Invalid empty-slot condition")
        return action, dict(slot=slot,name=name,secret=key,require_empty=require_empty)
    raise ValueError("Unsupported radio command")


def admin_token():
    try:
        token = TOKEN_FILE.read_text().strip()
    except OSError:
        return ""
    return token if len(token) >= 32 else ""


def authorize(token):
    from flask import g
    if getattr(g, "paired_device", None):
        return True
    value = request.headers.get("Authorization","")
    return bool(token) and hmac.compare_digest(value.encode(), ("Bearer " + token).encode())


def secret_cipher(token,nonce):
    if not token:
        raise ValueError("Radio admin token is unavailable")
    key = hashlib.sha256(b"dualmesh-channel-secret-v1:" + token.encode()).digest()
    return AES.new(key,AES.MODE_GCM,nonce=nonce)


def seal_secret(secret,token):
    nonce = get_random_bytes(12)
    encrypted,tag = secret_cipher(token,nonce).encrypt_and_digest(bytes.fromhex(secret))
    return (nonce+tag+encrypted).hex()


def decode_secret(payload):
    encoded = payload.get("sealed_secret")
    if not encoded:
        return None
    value = bytes.fromhex(encoded)
    return secret_cipher(admin_token(),value[:12]).decrypt_and_verify(value[28:],value[12:28])


def install(app, connect, radios):
    @app.get("/api/monitor")
    def monitor():
        data = {}
        kinds = {"self_info":"info", "stats_core":"core", "stats_radio":"signal", "stats_packets":"packets", "device_info":"device", "battery_info":"battery"}
        fields = {"info":("name","radio_freq","radio_bw","radio_sf","radio_cr","tx_power","max_tx_power","public_key","adv_loc_policy","adv_lat","adv_lon"),
                  "device":("fw ver","fw_build","ver","model","path_hash_mode","max_channels"),
                  "battery":("level","used_kb","total_kb"),
                  "core":("battery_mv","uptime_secs"),"signal":("noise_floor","last_rssi","last_snr"),
                  "packets":("recv","sent","recv_errors")}
        with connect() as db:
            for radio in radios:
                state = db.execute("SELECT * FROM radio_state WHERE radio=?", (radio,)).fetchone()
                online = bool(state and state["online"] and time.time() - state["updated"] < 30)
                info = dict(online=online,nodes=db.execute("SELECT COUNT(*) FROM contacts WHERE radio=?", (radio,)).fetchone()[0])
                for kind, name in kinds.items():
                    row = db.execute("SELECT payload,timestamp FROM events WHERE radio=? AND event_type=? ORDER BY id DESC LIMIT 1",
                                     (radio,kind)).fetchone()
                    if not row:
                        continue
                    try:
                        if name not in ("info","device") and (not online or (datetime.now(timezone.utc)-datetime.fromisoformat(row["timestamp"])).total_seconds()>60):
                            continue
                        payload = json.loads(row["payload"])
                        info[name] = {key: payload[key] for key in fields[name] if key in payload}
                    except (ValueError, TypeError):
                        continue
                data[radio] = info
        return jsonify(radios=data)

    @app.get("/api/admin/session")
    def session_check():
        return (jsonify(authenticated=True),200) if authorize(admin_token()) else (jsonify(error="Pi credentials rejected"),403)

    @app.get("/api/radio/<radio>")
    def channels(radio):
        if radio not in radios:
            return jsonify(error="Invalid network"),400
        with connect() as db:
            slots = channel_list(db,radio)
            jobs = [dict(row) for row in db.execute("SELECT id,action,state,created FROM radio_commands WHERE radio=? ORDER BY id DESC LIMIT 8",(radio,))]
        return jsonify(channels=slots, commands=jobs)

    @app.post("/api/radio/<radio>")
    def configure(radio):
        if radio not in radios:
            return jsonify(error="Invalid network"),400
        token = admin_token()
        if not authorize(token):
            return jsonify(error="Radio admin token missing or invalid"),403
        try:
            body = request.get_json(silent=True)
            action, payload = parse_command(body if isinstance(body,dict) else {})
            secret = payload.pop("secret","")
            if secret:
                payload["sealed_secret"] = seal_secret(secret,token)
        except (ValueError,UnicodeError) as error:
            return jsonify(error=str(error)),400
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("UPDATE radio_commands SET state='expired',payload='{}' WHERE state='queued' AND created<?",(now-30,))
            state = db.execute("SELECT * FROM radio_state WHERE radio=?", (radio,)).fetchone()
            if not state or not state["online"] or now - state["updated"] > 30:
                return jsonify(error="Radio is offline"),409
            if db.execute("SELECT 1 FROM radio_commands WHERE radio=? AND state IN ('queued','applying')",(radio,)).fetchone():
                return jsonify(error="A configuration change is already pending"),409
            if "slot" in payload:
                entry=db.execute("SELECT payload FROM events WHERE radio=? AND event_type='device_info' ORDER BY id DESC LIMIT 1",(radio,)).fetchone()
                maximum=json.loads(entry[0]).get("max_channels") if entry else None
                if type(maximum) is int and payload["slot"]>=maximum:
                    return jsonify(error="Slot exceeds the firmware channel capacity"),400
            if payload.get("require_empty") and channel_snapshot(db,radio,payload["slot"])[0]!="":
                return jsonify(error="Channel slot is no longer confirmed empty"),409
            if action=="remove_channel" and channel_snapshot(db,radio,payload["slot"])[0] in (None,"","Public"):
                return jsonify(error="Only confirmed non-Public channels can be removed"),409
            ident = db.execute("INSERT INTO radio_commands(radio,action,payload,state,created) VALUES(?,?,?,'queued',?)",
                               (radio,action,json.dumps(payload),now)).lastrowid
        return jsonify(id=ident,state="queued"),202

    @app.get("/api/bot-activity/<radio>")
    def bot_activity(radio):
        if radio not in radios:
            return jsonify(error="Invalid network"),400
        with connect() as db:
            totals = [dict(row) for row in db.execute(
                "SELECT trigger,COUNT(*) AS count, MAX(at) AS last FROM bot_activity WHERE radio=? GROUP BY trigger",(radio,))]
            recent = [dict(row) for row in db.execute(
                """SELECT b.trigger,b.channel,b.at,o.status FROM bot_activity b JOIN outbox o ON o.id=b.outbox_id
                   WHERE b.radio=? ORDER BY b.at DESC LIMIT 50""",(radio,))]
        return jsonify(totals=totals,recent=recent)
