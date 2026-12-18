import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time

from meshcore import EventType, MeshCore

from messaging import RADIOS, connect, enqueue, initialize
from monitoring import channel_snapshot, decode_secret, save_node
import traffic
import repeater
import bot_library

CHANNEL = EventType.CHANNEL_MSG_RECV
DIRECT = EventType.CONTACT_MSG_RECV
EVENTS = (EventType.SELF_INFO, EventType.RAW_DATA, EventType.LOG_DATA,
          EventType.DEVICE_INFO, EventType.BATTERY, EventType.STATS_CORE, EventType.STATS_RADIO, EventType.STATS_PACKETS, EventType.RX_LOG_DATA,
          EventType.ADVERTISEMENT, EventType.NEW_CONTACT, DIRECT, CHANNEL, EventType.ACK)


def radio_paths():
    config = Path(os.environ.get("DUALMESH_RADIOS", Path(__file__).with_name("radios.json")))
    paths = json.loads(config.read_text())
    if set(paths) != set(RADIOS) or any(not path.startswith("/dev/serial/by-id/") for path in paths.values()):
        raise ValueError("Configure one stable USB path each for USA and Philly")
    if len({Path(path).resolve() for path in paths.values()}) != len(RADIOS):
        raise ValueError("The radios must use separate USB devices")
    return paths


def encode(value):
    return value.hex() if isinstance(value, bytes) else str(value)


def set_online(radio, online):
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO radio_state VALUES(?,?,?)", (radio, online, time.time()))


def save_contact(db, radio, key, name):
    key = encode(key).lower()
    if re.fullmatch("[0-9a-f]{64}", key):
        db.execute("""INSERT INTO contacts(radio,key,name) VALUES(?,?,?)
                      ON CONFLICT(radio,key) DO UPDATE SET name=excluded.name
                      WHERE excluded.name != ''""", (radio, key, str(name or "")))


def run_bot(db, radio, payload, now, peer=None):
    text = str(payload.get("text", "")).strip()
    channel = payload.get("channel_idx") if peer is None else None
    if peer is None and (type(channel) is not int or not 0 <= channel <= 7):
        return
    if peer is not None and (payload.get("txt_type") != 0 or not bot_library.direct_enabled(db,radio)):
        return
    command_line = text if peer is not None or text.startswith("!") else text.split(": ", 1)[-1]
    parts=command_line.split(maxsplit=1)
    if not parts or not parts[0].startswith("!"):
        return
    command=parts[0]
    argument=parts[1].strip() if len(parts)>1 else ""
    rule = db.execute("""SELECT reply FROM bot_rules LEFT JOIN bot_channels USING(radio,trigger)
                         WHERE radio=? AND trigger=? AND enabled=1 AND (channel IS NULL OR channel=?)""", (radio, command, channel)).fetchone()
    if not rule:
        return
    db.execute("DELETE FROM bot_seen WHERE seen<?", (now - 86400,))
    fingerprint = hashlib.sha256(json.dumps([channel if peer is None else peer, payload.get("sender_timestamp"), text]).encode()).hexdigest()
    if not db.execute("INSERT OR IGNORE INTO bot_seen VALUES(?,?,?)", (radio, fingerprint, now)).rowcount:
        return
    last = db.execute("SELECT sent FROM bot_last WHERE radio=?", (radio,)).fetchone()
    cooldown,burst=bot_library.rate_limits(db,radio)
    if last and now - last["sent"] < cooldown:
        return
    # Cap bursts per network in addition to the existing durable cooldown and deduplication.
    if db.execute("SELECT COUNT(*) FROM bot_activity WHERE radio=? AND at>?", (radio,now-600)).fetchone()[0] >= burst:
        return
    reply = bot_library.render(db,radio,command,rule["reply"],now,payload,argument=argument)
    reply = bot_library.mesh_reply(reply)
    ident = enqueue(db, radio, "channel", str(channel), reply) if peer is None else enqueue(db, radio, "direct", peer, reply)
    db.execute("INSERT INTO bot_activity VALUES(?,?,?,?,?)",(ident,radio,command,channel,now))
    db.execute("INSERT OR REPLACE INTO bot_last VALUES(?,?)", (radio, now))


def record(radio, event):
    now = time.time()
    payload = event.payload
    with connect() as db:
        if event.type==CHANNEL and type(payload.get("channel_idx")) is int:
            name,generation=channel_snapshot(db,radio,payload["channel_idx"])
            payload=dict(payload,channel_generation=generation,channel_name=name)
        db.execute("INSERT INTO events(timestamp,radio,event_type,payload) VALUES(?,?,?,?)",
                   (datetime.now(timezone.utc).isoformat(), radio, event.type.value,
                    json.dumps(payload, default=encode)))
        if event.type == EventType.ACK and isinstance(payload, dict):
            ack = payload.get("code")
            if ack:
                db.execute("""UPDATE outbox SET status='acknowledged',detail=''
                              WHERE id=(SELECT id FROM outbox WHERE radio=? AND ack=?
                              AND status='awaiting ACK' AND deadline>=? ORDER BY id DESC LIMIT 1)""",
                           (radio, ack, now))
        elif event.type == DIRECT:
            prefix = payload.get("pubkey_prefix","")
            if isinstance(prefix,str) and re.fullmatch("[0-9a-f]{12,64}",prefix):
                keys = db.execute("SELECT key FROM contacts WHERE radio=? AND key LIKE ? LIMIT 2",(radio,prefix+"%")).fetchall()
                if len(keys)==1:
                    observation = {"observed_at":now,"observed_snr":payload.get("SNR",payload.get("snr"))}
                    hops = payload.get("path_len")
                    if type(hops) is int and (0 <= hops <= 63 or hops == 255):
                        observation["observed_hops"] = 0 if hops == 255 else hops
                    save_node(db,radio,keys[0]["key"],observation)
                    run_bot(db,radio,payload,now,peer=keys[0]["key"])
        elif event.type == CHANNEL:
            run_bot(db, radio, payload, now)
        elif event.type in (EventType.ADVERTISEMENT, EventType.NEW_CONTACT, EventType.RX_LOG_DATA) and isinstance(payload, dict):
            save_contact(db, radio, payload.get("public_key") or payload.get("adv_key"),
                         payload.get("adv_name") or payload.get("name"))


def claim(radio):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE outbox SET status='ACK timed out' WHERE radio=?
                      AND status='awaiting ACK' AND deadline<?""", (radio,time.time()))
        job = db.execute("SELECT * FROM outbox WHERE radio=? AND status='queued' ORDER BY id LIMIT 1", (radio,)).fetchone()
        if job and job["kind"]=="channel":
            name,generation=channel_snapshot(db,radio,int(job["target"]))
            if name=="" or generation!=(job["channel_generation"] or 0):
                db.execute("UPDATE outbox SET status='failed',detail='Channel slot changed' WHERE id=?",(job["id"],))
                return None
        if job:
            db.execute("UPDATE outbox SET status='sending' WHERE id=?", (job["id"],))
        return job


async def dispatch(mc, radio, job):
    started = datetime.now(timezone.utc).isoformat()
    ack = deadline = None
    detail = ""
    try:
        if job["kind"] == "channel":
            result = await asyncio.wait_for(mc.commands.send_chan_msg(int(job["target"]), job["body"]), 15)
        else:
            result = await asyncio.wait_for(mc.commands.send_msg(bytes.fromhex(job["target"]), job["body"]), 15)
        if result.type == EventType.MSG_SENT and job["kind"] == "direct":
            ack = result.payload["expected_ack"].hex()
            deadline = time.time() + max(5, result.payload["suggested_timeout"] * .0012)
            state = "awaiting ACK"
        elif result.type in (EventType.MSG_SENT, EventType.OK):
            state = "submitted"
        else:
            reason = result.payload.get("reason") if isinstance(result.payload, dict) else None
            state = "unconfirmed" if not result.payload or reason == "timeout" else "failed"
            detail = str(result.payload)
    except Exception as exc:
        state, detail = "unconfirmed", str(exc) or type(exc).__name__
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if ack and db.execute("""SELECT 1 FROM events WHERE radio=? AND event_type=? AND timestamp>=?
                                AND json_extract(payload,'$.code')=? LIMIT 1""",
                              (radio, EventType.ACK.value, started, ack)).fetchone():
            state = "acknowledged"
        db.execute("UPDATE outbox SET status=?,detail=?,ack=?,deadline=? WHERE id=?",
                   (state,detail,ack,deadline,job["id"]))


async def monitor(radio, port, paths):
    delay = 1
    while True:
        mc = None
        try:
            if any(other != port and Path(other).resolve() == Path(port).resolve()
                   for other in paths.values()):
                raise ValueError("Conflicting USB device assignment")
            mc = await MeshCore.create_serial(port, 115200)
            if not mc:
                raise RuntimeError("Serial connection failed")

            decoder, last_names = None, None

            async def receive(event):
                nonlocal decoder, last_names
                if event.type == EventType.RX_LOG_DATA and isinstance(event.payload,dict):
                    raw = event.payload.get("payload")
                    if isinstance(raw,str):
                        with connect() as db:
                            names = traffic.candidates(db)
                        if names != last_names:
                            decoder = await traffic.parser(names)
                            last_names = names
                        decoded = await traffic.decode(raw,decoder)
                        with connect() as db:
                            traffic.record(db,radio,event.payload,decoded)
                record(radio, event)

            for event in EVENTS:
                mc.subscribe(event, receive)
            info = await mc.commands.send_appstart()
            if info.type != EventType.SELF_INFO:
                raise RuntimeError("Companion handshake failed")
            next_contacts = next_stats = next_device = 0
            next_slot = 0
            next_channel_read = 0
            delay = 1
            consecutive_timeouts = 0
            while mc.is_connected:
                set_online(radio, True)
                now = time.monotonic()
                if now >= next_contacts:
                    await mc.ensure_contacts(follow=True)
                    with connect() as db:
                        for key, contact in mc.contacts.items():
                            save_contact(db, radio, key, contact.get("adv_name"))
                            save_node(db,radio,encode(key),contact)
                    next_contacts = now + 30
                if now >= next_device:
                    await mc.commands.send_device_query()
                    await mc.commands.get_bat()
                    next_device=now+45
                if now >= next_stats:
                    await mc.commands.get_stats_core()
                    await mc.commands.get_stats_radio()
                    await mc.commands.get_stats_packets()
                    next_stats = now + 15
                for _ in range(10):
                    incoming = await mc.commands.get_msg()
                    timeout = incoming.type == EventType.ERROR and isinstance(incoming.payload, dict) and incoming.payload.get("reason") == "timeout"
                    consecutive_timeouts = consecutive_timeouts + 1 if timeout else 0
                    if consecutive_timeouts >= 3:
                        raise ConnectionError("Companion stopped responding")
                    if incoming.type in (EventType.NO_MORE_MSGS, EventType.ERROR):
                        break
                if next_slot < 8 or now >= next_channel_read:
                    slot=next_slot%8
                    await read_channel(mc,radio,slot)
                    next_slot+=1
                    next_channel_read=now+4
                await configure(mc,radio)
                await repeater.run(mc,radio,connect)
                job = claim(radio)
                if job:
                    await dispatch(mc, radio, job)
                await asyncio.sleep(1)
        except Exception as exc:
            print(f"[{radio}] {type(exc).__name__}: {exc}", flush=True)
        finally:
            set_online(radio, False)
            if mc:
                try:
                    await mc.disconnect()
                except Exception as exc:
                    print(f"[{radio}] Disconnect: {exc}", flush=True)
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)


async def read_channel(mc,radio,slot):
    result = await mc.commands.get_channel(slot)
    if result.type == EventType.CHANNEL_INFO and result.payload.get("channel_idx") == slot:
        with connect() as db:
            name=result.payload.get("channel_name","")
            secret=result.payload.get("channel_secret")
            if name=="" and secret!=bytes(16):
                return None
            fingerprint=hashlib.sha256(secret).hexdigest() if isinstance(secret,bytes) else None
            db.execute("BEGIN IMMEDIATE")
            previous,generation=channel_snapshot(db,radio,slot)
            known=db.execute("SELECT fingerprint FROM channel_generation WHERE radio=? AND slot=?",(radio,slot)).fetchone()
            changed=previous is not None and (previous!=name or known and known[0] and fingerprint and known[0]!=fingerprint)
            db.execute("INSERT OR REPLACE INTO channel_generation VALUES(?,?,?,?)",
                       (radio,slot,generation+int(bool(changed)),fingerprint))
            db.execute("INSERT OR REPLACE INTO radio_channels VALUES(?,?,?)",(radio,slot,name))
        return result.payload
    return None


async def configure(mc,radio):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE radio_commands SET state='expired',payload='{}' WHERE state='queued' AND created<?",(time.time()-30,))
        job = db.execute("SELECT * FROM radio_commands WHERE radio=? AND state='queued' ORDER BY id LIMIT 1",(radio,)).fetchone()
        if not job:
            return
        db.execute("UPDATE radio_commands SET state='applying',payload='{}' WHERE id=?", (job["id"],))
    try:
        args = json.loads(job["payload"])
        action=job["action"]
        if action=="local_restart":
            # Reboot often interrupts transport before an acknowledgement is possible.
            await mc.commands.reboot()
            state="unconfirmed"
        elif action in ("local_advert","local_flood_advert"):
            result=await mc.commands.send_advert(flood=action=="local_flood_advert")
            state="submitted" if result.type==EventType.OK else "unconfirmed"
        elif action in ("local_name","local_position"):
            result=await (mc.commands.set_name(args["name"]) if action=="local_name"
                          else mc.commands.set_coords(args["lat"],args["lon"]))
            readback=await mc.commands.send_appstart()
            actual=readback.payload if readback.type==EventType.SELF_INFO else {}
            if action=="local_name":
                matches=actual.get("name")==args["name"]
            else:
                matches=all(type(actual.get(field)) in (int,float) and abs(actual[field]-args[key])<=0.0000011
                            for field,key in (("adv_lat","lat"),("adv_lon","lon")))
            state="applied" if result.type==EventType.OK and matches else "unconfirmed"
        elif action in ("local_path","local_location","local_power"):
            value=args["value"]
            if action=="local_path":
                before=await mc.commands.send_device_query()
                if before.type!=EventType.DEVICE_INFO or "path_hash_mode" not in before.payload:
                    return finish_radio_command(job["id"],"unsupported")
                result=await mc.commands.set_path_hash_mode(value)
                readback=await mc.commands.send_device_query()
                field="path_hash_mode"
            else:
                before=await mc.commands.send_appstart()
                if before.type!=EventType.SELF_INFO or (action=="local_power" and value>before.payload.get("max_tx_power",0)):
                    return finish_radio_command(job["id"],"unsupported")
                result=await (mc.commands.set_advert_loc_policy(value) if action=="local_location" else mc.commands.set_tx_power(value))
                readback=await mc.commands.send_appstart()
                field="adv_loc_policy" if action=="local_location" else "tx_power"
            state="applied" if result.type==EventType.OK and readback.payload.get(field)==value else "unconfirmed"
        else:
            state=await configure_channels_or_radio(mc,radio,job,args)
    except Exception:
        state="unconfirmed"
    finish_radio_command(job["id"],state)


def finish_radio_command(ident,state):
    with connect() as db:
        db.execute("UPDATE radio_commands SET state=? WHERE id=?",(state,ident))


async def configure_channels_or_radio(mc,radio,job,args):
    if job["action"] == "radio":
        result = await mc.commands.set_radio(**args)
    else:
        if args.get("require_empty"):
            # Recheck the radio itself in case another client changed the slot since queueing.
            current=await read_channel(mc,radio,args["slot"])
            if current is None or current.get("channel_name")!="":
                return "rejected"
        if job["action"]=="remove_channel":
            with connect() as db:
                if channel_snapshot(db,radio,args["slot"])[0] in (None,"","Public"):
                    raise ValueError("Protected or unavailable slot")
            args["name"]=""
            channel_key=bytes(16)
        else:
            channel_key=decode_secret(args)
        result=await mc.commands.set_channel(args["slot"],args["name"],channel_key)
    timeout = result.type == EventType.ERROR and isinstance(result.payload,dict) and result.payload.get("reason")=="timeout"
    state = "applied" if result.type == EventType.OK else "unconfirmed" if timeout else "rejected"
    if state == "applied":
        if job["action"] == "radio":
            readback = await mc.commands.send_appstart()
            fields={"freq":"radio_freq","bw":"radio_bw","sf":"radio_sf","cr":"radio_cr"}
            if readback.type != EventType.SELF_INFO or not all(
                    isinstance(readback.payload.get(field),(int,float)) and
                    abs(readback.payload[field]-args[name]) <= 0.001 for name,field in fields.items()):
                state = "unconfirmed"
        else:
            readback = await read_channel(mc,radio,args["slot"])
            expected = channel_key or hashlib.sha256(args["name"].encode()).digest()[:16]
            if not readback or readback.get("channel_name") != args["name"] or readback.get("channel_secret") != expected:
                state = "unconfirmed"
    return state


def recover():
    with connect() as db:
        db.execute("UPDATE outbox SET status='unconfirmed' WHERE status='sending'")
        db.execute("UPDATE outbox SET status='ACK timed out' WHERE status='awaiting ACK' AND deadline<?", (time.time(),))
        db.execute("UPDATE radio_state SET online=0")
        db.execute("UPDATE repeater_jobs SET state='unconfirmed',sealed_secret=NULL WHERE state='running'")
        db.execute("UPDATE repeater_jobs SET state='expired',sealed_secret=NULL WHERE state='queued'")
        db.execute("UPDATE radio_commands SET state='unconfirmed',payload='{}' WHERE state='applying'")
        db.execute("UPDATE radio_commands SET state='expired',payload='{}' WHERE state='queued'")


async def main(paths):
    initialize()
    recover()
    await asyncio.gather(bot_library.weather_worker(connect), bot_library.solar_worker(connect), *(monitor(radio, port, paths) for radio, port in paths.items()))


if __name__ == "__main__":
    asyncio.run(main(radio_paths()))
