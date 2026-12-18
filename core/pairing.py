"""HTTPS device pairing with local approval and independently revocable devices."""
import argparse
import base64
import binascii
from contextlib import closing
import hashlib
import os
import pwd
from pathlib import Path
import re
import sqlite3
import time
import stat
import tempfile
import struct
import uuid

from flask import g, jsonify, request

SCHEMA = """
CREATE TABLE IF NOT EXISTS paired_devices (
    id TEXT PRIMARY KEY,
    proof TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    requested INTEGER NOT NULL,
    approved INTEGER,
    revoked INTEGER
);
CREATE TABLE IF NOT EXISTS paired_ssh (
    device TEXT PRIMARY KEY,
    public_key TEXT NOT NULL,
    account TEXT,
    fingerprint TEXT
);
"""
DEVICE_PREFIX = "dm-device-v1."
PENDING_SECONDS = 600


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def proof_header():
    value = request.headers.get("Authorization", "")
    prefix = "Bearer " + DEVICE_PREFIX
    return value[len(prefix):] if value.startswith(prefix) else ""


def valid_proof(value):
    return re.fullmatch(r"[a-f0-9]{64}", value) is not None


def ssh_public_key(value):
    """Validate a canonical RSA key and reject authorized_keys options and comments."""
    match = re.fullmatch(r"ssh-rsa ([A-Za-z0-9+/]{100,1400}={0,2})", value) if isinstance(value, str) else None
    if not match:
        raise ValueError("A canonical RSA SSH public key is required")
    try:
        raw = base64.b64decode(match[1], validate=True)
    except binascii.Error as error:
        raise ValueError("Invalid SSH public key") from error
    if base64.b64encode(raw).decode("ascii") != match[1]:
        raise ValueError("Invalid SSH public key encoding")
    fields = []
    for _ in range(3):
        if len(raw) < 4:
            raise ValueError("Incomplete RSA public key")
        size = struct.unpack(">I", raw[:4])[0]
        if not size or size > len(raw) - 4:
            raise ValueError("Invalid RSA field length")
        fields.append(raw[4:4 + size])
        raw = raw[4 + size:]
    modulus = int.from_bytes(fields[2], "big", signed=True)
    if raw or fields[0] != b"ssh-rsa" or fields[1] != b"\x01\x00\x01" or not 2048 <= modulus.bit_length() <= 8192 or modulus < 0:
        raise ValueError("Use a 2048–8192 bit RSA key with exponent 65537")
    return value


def ssh_host_fingerprint():
    value = Path("/etc/ssh/ssh_host_rsa_key.pub").read_text().split()
    key = ssh_public_key(" ".join(value[:2]))
    digest_bytes = hashlib.sha256(base64.b64decode(key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest_bytes).decode("ascii").rstrip("=")


def update_authorized_keys(device, key):
    account = pwd.getpwuid(os.getuid())
    if account.pw_uid == 0 or os.getuid() != os.geteuid():
        raise ValueError("Run this command as the non-root Pi SSH account")
    folder = Path(account.pw_dir) / ".ssh"
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o022:
        raise ValueError("The account .ssh directory must be owned by the account and protected from other writers")
    target = folder / "authorized_keys"
    if target.exists() or target.is_symlink():
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != account.pw_uid or info.st_mode & 0o022:
            raise ValueError("authorized_keys must be an account-owned regular file")
        old = target.read_bytes()
    else:
        old = b""
    tag = (" dualmesh-device-" + device).encode("ascii")
    lines = [line for line in old.splitlines() if not line.endswith(tag)]
    if key is not None:
        lines.append(b"no-agent-forwarding,no-port-forwarding,no-X11-forwarding " + key.encode("ascii") + tag)
    fd, temporary = tempfile.mkstemp(prefix=".dualmesh-keys-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            if lines:
                stream.write(b"\n".join(lines) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return account.pw_name


def install(app, connect):
    @app.before_request
    def authenticate_device():
        g.paired_device = None
        if not request.path.startswith("/api/") or request.path.startswith("/api/pairing/"):
            return None
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("Bearer " + DEVICE_PREFIX):
            proof = proof_header()
            if valid_proof(proof):
                with connect() as db:
                    record = db.execute(
                        "SELECT id FROM paired_devices WHERE proof=? AND approved IS NOT NULL AND revoked IS NULL",
                        (digest(proof),),
                    ).fetchone()
                    if record:
                        g.paired_device = record["id"]
            if not g.paired_device:
                return jsonify(error="This device pairing is unavailable or revoked"), 403
        if (app.config.get("DUALMESH_REQUIRE_PAIRING") and request.method not in ("GET", "HEAD", "OPTIONS")
                and not g.paired_device):
            from monitoring import admin_token, authorize
            if not authorize(admin_token()):
                return jsonify(error="Pair this phone in DualMesh settings"), 403
        return None

    @app.route("/api/device/ssh", methods=("GET", "POST"))
    def device_ssh():
        if not g.paired_device:
            return jsonify(error="Device authorization required"), 403
        with connect() as db:
            if request.method == "POST":
                body = request.get_json(silent=True)
                try:
                    key = ssh_public_key(body.get("public_key") if isinstance(body, dict) else None)
                except ValueError as error:
                    return jsonify(error=str(error)), 400
                db.execute("BEGIN IMMEDIATE")
                entry = db.execute("SELECT public_key FROM paired_ssh WHERE device=?", (g.paired_device,)).fetchone()
                if entry is not None and entry["public_key"] != key:
                    return jsonify(error="Revoke the registered SSH key on the Pi before replacing it"), 409
                db.execute("INSERT OR IGNORE INTO paired_ssh(device,public_key) VALUES(?,?)", (g.paired_device, key))
            entry = db.execute("SELECT account,fingerprint FROM paired_ssh WHERE device=?", (g.paired_device,)).fetchone()
            return jsonify(status="none" if entry is None else "authorized" if entry["account"] else "pending",
                           device=g.paired_device, account=entry["account"] if entry else None,
                           fingerprint=entry["fingerprint"] if entry else None)

    @app.post("/api/device/revoke")
    def revoke_self():
        if not g.paired_device:
            return jsonify(error="Device authorization required"), 403
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM paired_ssh WHERE device=? AND account IS NOT NULL", (g.paired_device,)).fetchone():
                return jsonify(error="Run pairing.py revoke on the Pi SSH account to revoke SSH and pairing together"), 409
            db.execute("DELETE FROM paired_ssh WHERE device=?", (g.paired_device,))
            db.execute("UPDATE paired_devices SET revoked=? WHERE id=? AND revoked IS NULL",
                       (int(time.time()), g.paired_device))
        return jsonify(revoked=True)

    @app.post("/api/pairing/request")
    def pair_request():
        proof = proof_header()
        if not valid_proof(proof):
            return jsonify(error="Invalid device credential"), 400
        now = int(time.time())
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM paired_devices WHERE approved IS NULL AND requested<?", (now-PENDING_SECONDS,))
            existing = db.execute("SELECT id,approved,revoked FROM paired_devices WHERE proof=?", (digest(proof),)).fetchone()
            if existing:
                status = "revoked" if existing["revoked"] else "approved" if existing["approved"] else "pending"
                return jsonify(id=existing["id"], status=status)
            if db.execute("SELECT COUNT(*) FROM paired_devices WHERE approved IS NULL").fetchone()[0] >= 10:
                return jsonify(error="Too many pending pairing requests. Try again in ten minutes."), 429
            body = request.get_json(silent=True)
            label = body.get("label") if isinstance(body, dict) else ""
            label = "".join(c for c in label if c.isprintable())[:64] if isinstance(label, str) else ""
            device_id = uuid.uuid4().hex
            db.execute("INSERT INTO paired_devices(id,proof,label,requested) VALUES(?,?,?,?)",
                       (device_id, digest(proof), label or "Android phone", now))
            return jsonify(id=device_id, status="pending"), 201


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("list", "approve", "revoke", "authorize-ssh", "revoke-ssh"))
    parser.add_argument("device", nargs="?")
    args = parser.parse_args()
    if args.command != "list" and not re.fullmatch(r"[a-f0-9]{32}", args.device or ""):
        parser.error("Use the exact request ID displayed on your phone.")
    database = Path(__file__).with_name("dualmesh.db")
    with closing(sqlite3.connect(database)) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        now = int(time.time())
        if args.command == "list":
            for row in db.execute("SELECT id,label,approved,revoked FROM paired_devices WHERE approved IS NOT NULL OR requested>=?", (now-PENDING_SECONDS,)):
                status = "revoked" if row["revoked"] else "approved" if row["approved"] else "pending"
                print(row["id"], status, row["label"])
        elif args.command == "approve":
            from monitoring import admin_token, TOKEN_FILE
            if not admin_token():
                import secrets
                try:
                    with os.fdopen(os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as token_file:
                        token_file.write(secrets.token_hex(32) + "\n")
                except FileExistsError:
                    parser.error("The existing command encryption key is unavailable. Restore it before approval.")
            if not db.execute("UPDATE paired_devices SET approved=? WHERE id=? AND approved IS NULL AND requested>=?",
                              (now, args.device, now-PENDING_SECONDS)).rowcount:
                parser.error("No active pending request matches this ID.")
            print("Device approved.")
        else:
            db.execute("BEGIN IMMEDIATE")
            account = pwd.getpwuid(os.getuid()).pw_name
            entry = db.execute("""SELECT s.public_key,s.account FROM paired_ssh s JOIN paired_devices d ON d.id=s.device
                                  WHERE s.device=? AND d.approved IS NOT NULL AND d.revoked IS NULL""", (args.device,)).fetchone()
            if args.command == "authorize-ssh":
                if entry is None or entry["account"] not in (None, account):
                    parser.error("No eligible key request for this SSH account")
                fingerprint = ssh_host_fingerprint()
                update_authorized_keys(args.device, ssh_public_key(entry["public_key"]))
                db.execute("UPDATE paired_ssh SET account=?,fingerprint=? WHERE device=?", (account, fingerprint, args.device))
                print("SSH key authorized for", account)
                return
            if entry and entry["account"]:
                if entry["account"] != account:
                    parser.error("Run this command as the authorized SSH account")
                update_authorized_keys(args.device, None)
            db.execute("DELETE FROM paired_ssh WHERE device=?", (args.device,))
            if args.command == "revoke-ssh":
                print("SSH authorization removed.")
                return
            if not db.execute("UPDATE paired_devices SET revoked=? WHERE id=? AND approved IS NOT NULL AND revoked IS NULL",
                              (now, args.device)).rowcount:
                parser.error("No approved device matches this ID.")
            print("Device revoked.")


if __name__ == "__main__":
    main()
