"""Built-in templates and documented remote command reference."""
import asyncio
import json
import math
import os
import re
import time
import urllib.request
from datetime import datetime,timezone

from flask import jsonify, request
from monitoring import admin_token, authorize

SCHEMA="""
CREATE TABLE IF NOT EXISTS bot_direct_policy(radio TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS bot_policy(radio TEXT PRIMARY KEY,cooldown INTEGER NOT NULL,burst INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bot_templates(radio TEXT,trigger TEXT,id TEXT, PRIMARY KEY(radio,trigger));
CREATE TABLE IF NOT EXISTS bot_solar(id INTEGER PRIMARY KEY,observed REAL,flux REAL);
CREATE TABLE IF NOT EXISTS bot_observations(radio TEXT PRIMARY KEY,station TEXT NOT NULL,observed REAL NOT NULL,summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bot_weather_places(radio TEXT, place TEXT, kind TEXT, at REAL, report TEXT, source TEXT, PRIMARY KEY(radio,place,kind));
CREATE TABLE IF NOT EXISTS bot_weather(id INTEGER PRIMARY KEY,at REAL,forecast TEXT);
"""
SOURCE="https://github.com/agessaman/meshcore-bot/blob/main/docs/command-reference.md"
LIBRARY=(
    ("ping","Check bot reachability",""),("help","List commands",""),("version","Show the bot version",""),
    ("wx","Request weather for a location","<location>"),("gwx","Request a forecast from the configured provider","<location>"),
    ("aqi","Request air quality for a location","<location>"),("sun","Request sunrise and sunset","<location>"),
    ("path","Show the observed path",""),("stats","Show bot statistics",""),("dice","Roll dice",""),
    ("joke","Get a joke",""),("channels","List accessible channels",""),
)
TEMPLATES={
    "ping": "Reception details", "health": "DualMesh collector is responding", "signal":"Radio signal",
    "stats":"Radio statistics", "uptime":"Pi system uptime", "neighbors":"Recently observed radio neighbors", "nodes":"Known nodes",
    "time":"UTC time", "help":"Available commands", "about":"DualMesh HUB auto-responder",
    "weather":"Current conditions or local forecast", "forecast":"Weather forecast", "wx":"Current conditions or local forecast", "custom":"Enter a custom response",
    "version":"DualMesh HUB Build 7", "info":"DualMesh HUB Pi companion",
    "healthcheck":"Live USB and collector health", "solar":"Observed NOAA 10.7 cm solar flux",
    "battery":"Reported battery voltage", "status":"Live collector status", "path":"Observed incoming hop count", "trace":"Observed incoming route",
}
SOLAR_URL="https://services.swpc.noaa.gov/products/summary/10cm-flux.json"
WEATHER_URL=os.environ.get("DUALMESH_WEATHER_FORECAST_URL","")
WEATHER_PATTERN=r"https://api\.weather\.gov/gridpoints/[A-Z]{3}/[0-9]{1,4},[0-9]{1,4}/forecast"


def weather_station(radio):
    value=os.environ.get("DUALMESH_WEATHER_STATION_"+radio.upper(),"").strip().upper()
    return value if re.fullmatch("[A-Z0-9]{3,8}",value) else ""


def weather_places(radio):
    """Configured aliases keep mesh input from selecting arbitrary upstream URLs."""
    try:
        config=json.loads(os.environ.get("DUALMESH_WEATHER_PLACES_"+radio.upper(),"{}"))
    except ValueError:
        return {}
    if not isinstance(config,dict):
        return {}
    places={}
    for alias,value in list(config.items())[:8]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{0,31}",alias) or not isinstance(value,dict):
            continue
        accepted={}
        for field,pattern in (("station",r"[A-Z0-9]{3,8}"),("forecast",WEATHER_PATTERN)):
            source=value.get(field)
            if isinstance(source,str) and re.fullmatch(pattern,source):
                accepted[field]=source
        if accepted:
            places[alias.casefold()]=accepted
    return places


def weather_available(kind,radio=None):
    forecast=bool(re.fullmatch(WEATHER_PATTERN,WEATHER_URL))
    networks=(radio,) if radio else ("USA","Philly")
    places=[place for net in networks for place in weather_places(net).values()]
    if kind=="forecast":
        return forecast or any("forecast" in place for place in places)
    if kind in ("weather","wx"):
        return forecast or any("station" in place for place in places) or any(weather_station(net) for net in networks)
    return True



def install(app,connect,radios):
    @app.get("/api/bot-library")
    def bot_library():
        return jsonify(source=SOURCE,commands=[dict(command=c,description=d,parameters=p) for c,d,p in LIBRARY],
                       templates=[dict(id=k,reply=v,enabled=False,available=weather_available(k))
                                  for k,v in TEMPLATES.items()])

    @app.post("/api/bot-library/<radio>")
    def create_bot_template(radio):
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        data=request.get_json(silent=True)
        if radio not in radios or not isinstance(data,dict):
            return jsonify(error="Invalid network or request"),400
        name,trigger=data.get("id"),data.get("trigger")
        reply=data.get("reply")
        if (not isinstance(name,str) or name not in TEMPLATES or not isinstance(trigger,str) or
                not re.fullmatch(r"![\w-]{1,40}",trigger) or (name=="custom" and
                (not isinstance(reply,str) or not reply.strip() or reply.startswith("!") or len(reply.encode())>120))):
            return jsonify(error="Invalid template, trigger or custom reply"),400
        if not weather_available(name,radio):
            return jsonify(error="Configure a supported weather.gov station or forecast source first"),409
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM bot_rules WHERE radio=? AND trigger=?",(radio,trigger)).fetchone():
                return jsonify(error="An existing rule uses that trigger"),409
            if db.execute("SELECT COUNT(*) FROM bot_rules WHERE radio=?",(radio,)).fetchone()[0]>=30:
                return jsonify(error="This network already has 30 rules"),409
            db.execute("INSERT INTO bot_rules VALUES(?,?,?,0)",(radio,trigger,reply if name=="custom" else TEMPLATES[name]))
            if name!="custom":
                db.execute("INSERT OR REPLACE INTO bot_templates VALUES(?,?,?)",(radio,trigger,name))
        return jsonify(ok=True,enabled=False)


    @app.route("/api/bot-policy/<radio>",methods=["GET","POST"])
    def bot_policy(radio):
        if radio not in radios:
            return jsonify(error="Invalid network"),400
        if request.method=="GET":
            with connect() as db:
                cooldown,burst=rate_limits(db,radio)
                return jsonify(cooldown=cooldown,burst=burst,direct=direct_enabled(db,radio))
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        body=request.get_json(silent=True)
        if not isinstance(body,dict):
            return jsonify(error="Invalid policy"),400
        cooldown,burst=body.get("cooldown"),body.get("burst")
        if type(cooldown) is not int or not 30<=cooldown<=600 or type(burst) is not int or not 1<=burst<=8:
            return jsonify(error="Use a 30–600 second cooldown and 1–8 replies per 10 minutes"),400
        direct=body.get("direct")
        if "direct" in body and type(direct) is not bool:
            return jsonify(error="Direct replies must be enabled or disabled explicitly"),400
        with connect() as db:
            db.execute("INSERT OR REPLACE INTO bot_policy VALUES(?,?,?)",(radio,cooldown,burst))
            if direct is True:
                db.execute("INSERT OR IGNORE INTO bot_direct_policy VALUES(?)",(radio,))
            elif direct is False:
                db.execute("DELETE FROM bot_direct_policy WHERE radio=?",(radio,))
            return jsonify(cooldown=cooldown,burst=burst,direct=direct_enabled(db,radio))

    @app.post("/api/bot-preview/<radio>")
    def preview_bot(radio):
        if not authorize(admin_token()):
            return jsonify(error="Valid Pi radio admin token required"),403
        data=request.get_json(silent=True)
        if radio not in radios or not isinstance(data,dict):
            return jsonify(error="Invalid network or request"),400
        trigger,reply=data.get("trigger"),data.get("reply")
        if not isinstance(trigger,str) or not re.fullmatch(r"![\w-]{1,40}",trigger):
            return jsonify(error="Invalid bot command"),400
        if not isinstance(reply,str) or not reply.strip() or reply.startswith("!") or len(reply.encode())>120:
            return jsonify(error="Invalid reply text"),400
        argument=data.get("argument","")
        if not isinstance(argument,str) or len(argument)>64 or (argument and not argument.isprintable()):
            return jsonify(error="Invalid command argument"),400
        with connect() as db:
            result=render(db,radio,trigger,reply,time.time(),argument=argument.strip())
        return jsonify(reply=mesh_reply(result))


def direct_enabled(db,radio):
    return db.execute("SELECT 1 FROM bot_direct_policy WHERE radio=?",(radio,)).fetchone() is not None


def rate_limits(db,radio):
    row=db.execute("SELECT cooldown,burst FROM bot_policy WHERE radio=?",(radio,)).fetchone()
    return tuple(row) if row else (30,8)


def mesh_reply(reply):
    return reply.encode("utf-8")[:120].decode("utf-8","ignore")


def pi_uptime():
    with open("/proc/uptime",encoding="ascii") as uptime:
        return int(float(uptime.read(128).split()[0]))


def render(db,radio,trigger,reply,now,packet=None,argument=""):
    template=db.execute("SELECT id FROM bot_templates WHERE radio=? AND trigger=?",(radio,trigger)).fetchone()
    packet=packet or {}
    if not template:
        if argument:return f"Usage: {trigger}"
        return (reply.replace("{network}",radio).replace("{time}",datetime.now(timezone.utc).strftime("%H:%M UTC"))
                     .replace("{snr}",str(packet.get("SNR",packet.get("snr","unavailable")))))

    kind=template[0]
    if argument:
        if kind=="help":
            requested="!"+argument.removeprefix("!").casefold()
            rule=db.execute("""SELECT t.id FROM bot_rules r LEFT JOIN bot_templates t USING(radio,trigger)
                               WHERE r.radio=? AND r.trigger=? AND r.enabled=1""",(radio,requested)).fetchone()
            if not rule:
                return f"Unknown command. Use {trigger} to list enabled commands."
            syntax=" [location]" if rule[0] in ("weather","wx","forecast") else ""
            return requested+syntax+" · "+TEMPLATES.get(rule[0],"Custom reply")
        if kind not in ("weather","wx","forecast"):
            return f"Usage: {trigger}"
        alias=argument.casefold()
        source="forecast" if kind=="forecast" else "weather"
        field="forecast" if source=="forecast" else "station"
        places=weather_places(radio)
        eligible={name:place[field] for name,place in places.items() if field in place}
        if alias not in eligible:
            return f"Usage: {trigger} <location>. Locations: "+(", ".join(eligible) or "none configured")
        row=db.execute("SELECT at,report FROM bot_weather_places WHERE radio=? AND place=? AND kind=? AND source=?",
                       (radio,alias,source,eligible[alias])).fetchone()
        return f"{alias}: {row[1]}" if row and 0<=now-row[0]<7200 else f"{alias}: recent {source} unavailable"
    if kind=="time":
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if kind=="uptime":
        try:
            seconds=pi_uptime()
        except (OSError,ValueError,IndexError,OverflowError):
            return "Pi uptime unavailable"
        days,remaining=divmod(seconds,86400)
        hours,remaining=divmod(remaining,3600)
        return f"Pi uptime: {days}d {hours}h {remaining//60}m"
    if kind=="neighbors":
        from traffic import enrich, identities
        known=identities(db,(radio,))[radio]
        rows=db.execute("SELECT * FROM rx_packets WHERE radio=? AND at BETWEEN ? AND ? ORDER BY id DESC LIMIT 200",
                        (radio, now-900, now))
        heard={}
        for row in rows:
            station=enrich(dict(row),known)["transmitter"]
            if station and station.get("name"):
                heard.setdefault(station["identifier"],station["name"])
        return f"{radio} heard: "+", ".join(heard.values()) if heard else f"{radio}: no identified neighbors in 15 min"
    if kind=="nodes":
        count=db.execute("SELECT COUNT(*) FROM contacts WHERE radio=?",(radio,)).fetchone()[0]
        return f"{radio}: {count} known nodes"
    if kind=="help":
        names=[row[0] for row in db.execute("SELECT trigger FROM bot_rules WHERE radio=? AND enabled=1 ORDER BY trigger",(radio,))]
        return "Commands: "+", ".join(names)
    if kind in ("status","health","healthcheck"):
        row=db.execute("SELECT online,updated FROM radio_state WHERE radio=?",(radio,)).fetchone()
        if not row or row[1] is None or not 0<=now-row[1]<30:
            return f"{radio}: USB state unavailable or stale"
        state="online" if row[0] else "offline"
        return f"{radio}: USB {state}; collector updated {int(now-row[1])}s ago"
    if kind=="solar":
        row=db.execute("SELECT observed,flux FROM bot_solar WHERE id=1").fetchone()
        if not row or not 0<=now-row[0]<48*3600:
            return "NOAA solar flux unavailable"
        observed=datetime.fromtimestamp(row[0],timezone.utc).strftime("%d %b %H:%M UTC")
        return f"NOAA F10.7: {row[1]:g} sfu · {observed}"
    if kind=="ping":
        parts=["pong",radio]
        for key,label,unit in (("SNR","SNR","dB"),("RSSI","RSSI","dBm")):
            value=packet.get(key,packet.get(key.lower()))
            if type(value) in (int,float) and math.isfinite(value):
                parts.append(f"{label} {value:g} {unit}")
        hops=packet.get("path_len")
        if hops==255:
            parts.append("direct")
        elif type(hops) is int and 0<=hops<=63:
            parts.append(f"{hops} hops")
        return " · ".join(parts)
    if kind=="info":
        description=os.environ.get("DUALMESH_BOT_INFO_"+radio.upper(),"").strip()
        return f"{radio}: {description}" if description else f"{radio}: DualMesh HUB radio companion"
    if kind in ("path","trace"):
        hops=packet.get("path_len")
        if hops==255:return f"{radio}: direct reception reported"
        if type(hops) is int and 0<=hops<=63:
            return f"{radio}: {hops} observed hops; full path unavailable in companion message"
        return f"{radio}: path unavailable for this message"
    if kind in ("weather","wx"):
        station=weather_station(radio)
        if station:
            observation=db.execute("SELECT observed,summary FROM bot_observations WHERE radio=? AND station=?",
                                   (radio,station)).fetchone()
            if not observation or not 0<=now-observation["observed"]<7200:
                return f"NWS {station}: recent conditions unavailable"
            return observation["summary"]
    if kind in ("weather","wx","forecast"):
        row=db.execute("SELECT at,forecast FROM bot_weather WHERE id=1").fetchone()
        return row[1] if row and now-row[0]<3600 else "Weather data unavailable"
    fields={
        "signal":("stats_radio",("last_rssi","last_snr","noise_floor")),
        "stats":("stats_packets",("recv","sent","recv_errors")),
        "battery":("stats_core",("battery_mv",)),
    }
    if kind not in fields:
        return reply
    event,keys=fields[kind]
    sample=db.execute("SELECT timestamp,payload FROM events WHERE radio=? AND event_type=? ORDER BY id DESC LIMIT 1",(radio,event)).fetchone()
    if not sample:
        return f"{radio}: radio telemetry unavailable"
    try:
        if now-datetime.fromisoformat(sample["timestamp"]).timestamp()>60:
            return f"{radio}: radio telemetry stale"
        data=json.loads(sample["payload"])
        values=[key+" "+str(data[key]) for key in keys if isinstance(data.get(key),(int,float))]
        return f"{radio}: "+(", ".join(values) or "radio telemetry unavailable")
    except (ValueError,TypeError):
        return f"{radio}: radio telemetry unavailable"


def fetch_weather(url=None):
    request=urllib.request.Request(url or WEATHER_URL,headers={"User-Agent":"DualMesh HUB (github.com/BlackRabbitMesh/DualMesh-Android)",
                                                      "Accept":"application/geo+json"})
    with urllib.request.urlopen(request,timeout=8) as response:
        data=json.loads(response.read(512_000))
    current=data["properties"]["periods"][0]
    return f"NWS {current['name']}: {current['temperature']} {current['temperatureUnit']}, {current['shortForecast']}"


def fetch_observation(station):
    if not re.fullmatch("[A-Z0-9]{3,8}",station):
        raise ValueError("Invalid NWS station")
    url=f"https://api.weather.gov/stations/{station}/observations/latest"
    req=urllib.request.Request(url,headers={"User-Agent":"DualMesh HUB (github.com/BlackRabbitMesh/DualMesh-Android)",
                                           "Accept":"application/geo+json"})
    with urllib.request.urlopen(req,timeout=8) as response:
        data=json.loads(response.read(512_000))["properties"]
    instant=datetime.fromisoformat(data["timestamp"])
    if instant.tzinfo is None:
        raise ValueError("Observation timestamp requires a zone")
    temperature=data.get("temperature") or {}
    measured=temperature.get("value")
    temp=f"{measured:g}°C" if temperature.get("unitCode")=="wmoUnit:degC" and type(measured) in (float,int) and math.isfinite(measured) else ""
    description=data.get("textDescription") or ""
    if not isinstance(description,str) or not (temp or description.strip()):
        raise ValueError("No measured conditions")
    return instant.timestamp(),f"NWS {station} {instant.astimezone(timezone.utc):%H:%MZ}: "+", ".join(
        part for part in (temp,description.strip()) if part)


async def weather_worker(connect):
    while True:
        if re.fullmatch(WEATHER_PATTERN,WEATHER_URL):
            try:
                forecast=await asyncio.to_thread(fetch_weather)
                with connect() as db:
                    db.execute("INSERT OR REPLACE INTO bot_weather VALUES(1,?,?)",(time.time(),forecast))
            except (OSError,ValueError,KeyError,IndexError,TypeError):
                pass
        for radio in ("USA","Philly"):
            station=weather_station(radio)
            if not station:
                continue
            try:
                observed,summary=await asyncio.to_thread(fetch_observation,station)
                with connect() as db:
                    db.execute("""INSERT INTO bot_observations VALUES(?,?,?,?) ON CONFLICT(radio) DO UPDATE
                                  SET station=excluded.station,observed=excluded.observed,summary=excluded.summary
                                  WHERE excluded.station!=bot_observations.station OR excluded.observed>=bot_observations.observed""",
                               (radio,station,observed,summary))
            except (OSError,ValueError,KeyError,IndexError,TypeError):
                pass
        for radio in ("USA","Philly"):
            for alias,place in weather_places(radio).items():
                station,forecast=place.get("station"),place.get("forecast")
                for kind,source,loader,pattern in (
                    ("weather",station,fetch_observation,r"[A-Z0-9]{3,8}"),
                    ("forecast",forecast,fetch_weather,WEATHER_PATTERN),
                ):
                    if not isinstance(source,str) or not re.fullmatch(pattern,source):
                        continue
                    try:
                        value=await asyncio.to_thread(loader,source)
                        observed,report=value if kind=="weather" else (time.time(),value)
                        with connect() as db:
                            db.execute("""INSERT INTO bot_weather_places(radio,place,kind,at,report,source) VALUES(?,?,?,?,?,?)
                               ON CONFLICT(radio,place,kind) DO UPDATE SET at=excluded.at,
                               report=excluded.report,source=excluded.source
                               WHERE excluded.source IS NOT bot_weather_places.source OR excluded.at>=bot_weather_places.at""",
                               (radio,alias,kind,observed,report,source))
                    except (OSError,ValueError,KeyError,TypeError,IndexError):
                        pass
        await asyncio.sleep(900)


def fetch_solar():
    request=urllib.request.Request(SOLAR_URL,headers={"User-Agent":"DualMesh HUB","Accept":"application/json"})
    with urllib.request.urlopen(request,timeout=8) as response:
        report=json.loads(response.read(16_384))[0]
    observed=datetime.fromisoformat(report["time_tag"]).replace(tzinfo=timezone.utc).timestamp()
    flux=report["flux"]
    if type(flux) not in (int,float) or not math.isfinite(flux) or flux<=0:
        raise ValueError("Invalid reported solar flux")
    return observed,flux


async def solar_worker(connect):
    while True:
        with connect() as db:
            in_use=db.execute("""SELECT 1 FROM bot_templates t JOIN bot_rules r USING (radio,trigger)
                                 WHERE t.id='solar' AND r.enabled=1 LIMIT 1""").fetchone()
        if in_use:
            try:
                observation=await asyncio.to_thread(fetch_solar)
                with connect() as db:
                    db.execute("""INSERT INTO bot_solar VALUES(1,?,?) ON CONFLICT(id) DO UPDATE
                                  SET observed=excluded.observed,flux=excluded.flux WHERE excluded.observed>=bot_solar.observed""",
                               observation)
            except (OSError,ValueError,KeyError,TypeError,IndexError):
                pass
        await asyncio.sleep(300)
