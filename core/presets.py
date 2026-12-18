"""Published and deployment-local radio presets."""
import json
import math
from pathlib import Path
import uuid
import urllib.request
from datetime import date

from flask import jsonify, request

from monitoring import admin_token, authorize, parse_command

SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_presets(id TEXT PRIMARY KEY,payload TEXT);
CREATE TABLE IF NOT EXISTS preset_catalog(id INTEGER PRIMARY KEY,contents TEXT);
CREATE TABLE IF NOT EXISTS preset_favorites(id TEXT PRIMARY KEY);
"""
OFFBAND="https://raw.githubusercontent.com/OffbandMesh/config-profiles/main/radio-presets/offband.json"
BUILTINS=tuple(json.loads(Path(__file__).with_name("radio-presets.json").read_text()))


def validate(preset):
    if not isinstance(preset,dict):
        raise ValueError("Expected a preset object")
    name=preset.get("name")
    if not isinstance(name,str) or not name.strip() or len(name)>80:
        raise ValueError("Name must contain 1–80 characters")
    freq,bw,sf,cr=(preset.get(key) for key in ("freq","bw","sf","cr"))
    if (type(freq) not in (int,float) or not math.isfinite(freq) or not 150<=freq<=960
            or type(bw) not in (int,float) or bw not in (62.5,125,250,500)
            or type(sf) is not int or not 5<=sf<=12 or type(cr) is not int or not 5<=cr<=8):
        raise ValueError("Unsupported LoRa values")
    return dict(name=name.strip(),freq=freq,bw=bw,sf=sf,cr=cr)


def fetch_offband():
    request=urllib.request.Request(OFFBAND,headers={"User-Agent":"DualMesh HUB/7"})
    with urllib.request.urlopen(request,timeout=8) as response:
        body=json.loads(response.read(256*1024))
    if body.get("format")!="offband-radio-presets" or body.get("format_version")!=1:
        raise ValueError("Unexpected Offband format")
    entries=body["presets"]
    if not isinstance(entries,list) or not 1<=len(entries)<=150:
        raise ValueError("Unexpected Offband catalog length")
    result=[]
    for entry in entries:
        if entry.get("status")!="published":
            continue
        identifier=entry["id"]
        if not isinstance(identifier,str) or not identifier or len(identifier)>72:
            raise ValueError("Invalid Offband preset identifier")
        item=validate(dict(name=entry["title"],freq=entry["frequency"],bw=entry["bandwidth"],
                           sf=entry["spreading_factor"],cr=entry["coding_rate"]))
        item.update(id="offband-"+identifier,source=OFFBAND,retrieved=date.today().isoformat(),
                    region=entry["region"],catalog="Offband")
        if entry.get("path_hash_size") in (1,2,3):
            item["path_hash_size"]=entry["path_hash_size"]
        result.append(item)
    if not result or len({item["id"] for item in result})!=len(result):
        raise ValueError("Invalid published Offband presets")
    return result


def published_catalog(db):
    row=db.execute("SELECT contents FROM preset_catalog WHERE id=1").fetchone()
    if not row:
        return list(BUILTINS)
    values=json.loads(row[0])
    if not any(preset.get("source")==OFFBAND for preset in values):
        values.extend(preset for preset in BUILTINS if preset["source"]==OFFBAND)
    return values


def install(app,connect):
    @app.get("/api/presets")
    def get_presets():
        with connect() as db:
            values=published_catalog(db)+[{**json.loads(row["payload"]),"id":row["id"],"custom":True}
                                   for row in db.execute("SELECT * FROM custom_presets ORDER BY id")]
            favorites={row[0] for row in db.execute("SELECT id FROM preset_favorites")}
        result=[]
        for value in values:
            try:
                parse_command(dict(value,action="radio",confirm=True))
                applicable=True
            except ValueError:
                applicable=False
            result.append(dict(value,favorite=value["id"] in favorites,applicable=applicable))
        return jsonify(presets=result,schema_version=1)

    @app.post("/api/presets/refresh")
    def refresh_presets():
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        upstream="https://api.meshcore.nz/api/v1/config"
        try:
            req=urllib.request.Request(upstream,headers={"User-Agent":"DualMesh HUB/6"})
            with urllib.request.urlopen(req,timeout=8) as response:
                body=json.loads(response.read(256*1024))
            entries=body["config"]["suggested_radio_settings"]["entries"]
            if not 1<=len(entries)<=150:raise ValueError("Unexpected catalog length")
            previous={item["name"]:item["id"] for item in BUILTINS}
            values=[]
            for entry in entries:
                name=entry["title"]
                item=validate(dict(name=name,freq=float(entry["frequency"]),bw=float(entry["bandwidth"]),
                                   sf=int(entry["spreading_factor"]),cr=int(entry["coding_rate"])))
                item.update(id=previous.get(name,uuid.uuid5(uuid.NAMESPACE_URL,upstream+"#"+name).hex),
                            source=upstream,retrieved=date.today().isoformat())
                mode=entry.get("network_settings",{}).get("path_hash_size")
                if mode in (1,2,3):item["path_hash_size"]=mode
                values.append(item)
            values.extend(item for item in BUILTINS if item["source"] not in (upstream,OFFBAND))
            offband_refreshed=False
            try:
                values.extend(fetch_offband())
                offband_refreshed=True
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                with connect() as db:
                    cached=published_catalog(db)
                values.extend(item for item in cached if item["source"]==OFFBAND)
            with connect() as db:
                db.execute("INSERT OR REPLACE INTO preset_catalog VALUES(1,?)",(json.dumps(values),))
            return jsonify(count=len(values),offband_refreshed=offband_refreshed)
        except (OSError,ValueError,TypeError,KeyError) as error:
            return jsonify(error="Official preset catalog unavailable or invalid"),502

    @app.post("/api/presets")
    def edit_presets():
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        body=request.get_json(silent=True)
        if not isinstance(body,dict):
            return jsonify(error="Invalid request"),400
        action,key=body.get("action"),body.get("id","")
        if not isinstance(key,str) or len(key)>80:
            return jsonify(error="Invalid preset identifier"),400
        try:
            with connect() as db:
                current=db.execute("SELECT payload FROM custom_presets WHERE id=?",(key,)).fetchone()
                if action=="delete":
                    if not current:
                        return jsonify(error="Only custom presets can be deleted"),404
                    db.execute("DELETE FROM custom_presets WHERE id=?",(key,))
                    db.execute("DELETE FROM preset_favorites WHERE id=?",(key,))
                elif action=="favorite":
                    available=published_catalog(db)
                    if not current and not any(v["id"]==key for v in available):
                        return jsonify(error="Unknown preset"),404
                    if body.get("enabled") is True:
                        db.execute("INSERT OR IGNORE INTO preset_favorites VALUES(?)",(key,))
                    else:
                        db.execute("DELETE FROM preset_favorites WHERE id=?",(key,))
                elif action=="import":
                    values=body.get("presets")
                    if not isinstance(values,list) or len(values)>500:
                        raise ValueError("Import up to 500 preset objects per request")
                    validated=[validate(v) for v in values]
                    db.executemany("INSERT INTO custom_presets VALUES(?,?)",
                                   [(uuid.uuid4().hex,json.dumps(v)) for v in validated])
                elif action=="save":
                    values=validate(body.get("preset"))
                    if key and not current:
                        return jsonify(error="Only custom presets can be edited"),404
                    key=key or uuid.uuid4().hex
                    db.execute("INSERT OR REPLACE INTO custom_presets VALUES(?,?)",(key,json.dumps(values)))
                else:
                    raise ValueError("Unsupported preset action")
        except ValueError as error:
            return jsonify(error=str(error)),400
        return jsonify(ok=True,id=key)
