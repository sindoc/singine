"""The Decision Hub root certificate and the certificates it signs, one per party.

    singine cert root               where the root is, how long it lasts, how to trust it
    singine cert list               parties, expiry, address
    singine cert issue mule         certificate, key and Java keystores for another system
    singine cert revoke mule        refuse it from now on

The root can vouch only for localhost and 127.0.0.1 (name constraints), so a
leaked key cannot impersonate a website. It lasts ten years and you trust it
once; party certificates last a year and `singine up` renews singine's and
silkpage's in their last 30 days.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import shutil
import ssl
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from . import message as m

ROOT_DAYS, PARTY_DAYS = 3650, 397
RENEW_BEFORE = 30 * 86400
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
BUILT_IN = ("singine", "silkpage")
NEW_KEY = ("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out")


@contextlib.contextmanager
def private():
    """Files created here are readable by you alone."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


@contextlib.contextmanager
def registry_open():
    """The registry of parties, locked; saved on leaving."""
    with private():
        m.tls().mkdir(parents=True, exist_ok=True)
        with open(m.tls() / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = m.registry()
            yield data
            part = m.tls() / "parties.json.part"
            part.write_text(json.dumps(data, indent=2) + "\n")
            part.rename(m.tls() / "parties.json")


def expires(cert: Path) -> float:
    end = m.openssl("x509", "-in", str(cert), "-noout", "-enddate").decode().strip().split("=", 1)[1]
    return ssl.cert_time_to_seconds(end)


def fresh(cert: Path) -> bool:
    return cert.exists() and expires(cert) - time.time() > RENEW_BEFORE


def make_root() -> None:
    folder = m.tls()
    with private():
        shutil.rmtree(folder, ignore_errors=True)      # everything in it hangs on the old root
        folder.mkdir(parents=True)
        config = folder / "root.cnf"
        config.write_text(
            "[req]\ndistinguished_name=dn\nx509_extensions=ca\nprompt=no\n"
            "[dn]\nCN=Decision Hub Root\n"
            "[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier=hash\n"
            "nameConstraints=critical,permitted;DNS:localhost,permitted;IP:127.0.0.1/255.255.255.255\n")
        m.openssl(*NEW_KEY, str(folder / "root.key"))
        m.openssl("req", "-x509", "-new", "-key", str(folder / "root.key"), "-days", str(ROOT_DAYS),
                  "-config", str(config), "-out", str(folder / "root.crt"))
        config.unlink()
        # mandates are signed with a key of their own
        m.openssl(*NEW_KEY, str(folder / "mandate.key"))
        m.openssl("pkey", "-in", str(folder / "mandate.key"), "-pubout", "-out", str(folder / "mandate.pub"))


def issue(name: str, revoke_old: bool = True) -> Path:
    """Key and certificate for a party; replaces the ones it had."""
    if not NAME.fullmatch(name):
        raise m.Refused("A party name is lower-case letters, digits and hyphens.")
    root = m.tls()
    server = name in BUILT_IN
    with private(), tempfile.TemporaryDirectory(dir=root) as tmp:
        new = Path(tmp) / name
        new.mkdir()
        san = f"URI:{m.PARTY}{name}" + (",DNS:localhost,IP:127.0.0.1" if server else "")
        (new / "ext").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            f"extendedKeyUsage={'serverAuth,' if server else ''}clientAuth\nsubjectAltName={san}\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        (new / "cnf").write_text("[req]\ndistinguished_name=dn\nprompt=no\n"
                                 f"[dn]\nCN=Decision Hub party {name}\n")
        m.openssl(*NEW_KEY, str(new / "key.pem"))
        m.openssl("req", "-new", "-key", str(new / "key.pem"), "-config", str(new / "cnf"), "-out", str(new / "csr"))
        serial = f"{0x40 | secrets.randbelow(0x40):02X}" + secrets.token_hex(15).upper()
        m.openssl("x509", "-req", "-in", str(new / "csr"), "-CA", str(root / "root.crt"),
                  "-CAkey", str(root / "root.key"), "-set_serial", "0x" + serial, "-days", str(PARTY_DAYS),
                  "-extfile", str(new / "ext"), "-out", str(new / "cert.pem"))
        for spent in ("ext", "cnf", "csr"):
            (new / spent).unlink()
        if not server:                  # Mule and Camel read PKCS#12 stores
            (new / "password").write_text(secrets.token_urlsafe(24))
            key_from = ("-passout", f"file:{new / 'password'}")
            m.openssl("pkcs12", "-export", "-inkey", str(new / "key.pem"), "-in", str(new / "cert.pem"),
                      "-name", name, "-out", str(new / "keystore.p12"), *key_from)
            m.openssl("pkcs12", "-export", "-nokeys", "-in", str(root / "root.crt"), "-caname", "decision-hub-root",
                      "-jdktrust", "anyExtendedKeyUsage", "-out", str(new / "truststore.p12"), *key_from)
            shutil.copy(root / "root.crt", new / "root.crt")
        with registry_open() as data:
            old = data["parties"].get(name, {})
            if old and revoke_old:
                data["revoked"].append(old["serial"])
            data["parties"][name] = {"serial": serial, **({"url": old["url"]} if "url" in old else {})}
            shutil.rmtree(root / name, ignore_errors=True)
            new.rename(root / name)
    m.record("singine", "certificate-issued", party=name, serial=serial)
    return root / name


def revoke(name: str) -> None:
    if name in BUILT_IN:
        raise m.Refused(f"The hub cannot run without {name}. To replace its key: singine cert issue {name}")
    with registry_open() as data:
        party = data["parties"].pop(name, None)
        if not party:
            raise m.Refused(f"There is no party called {name}.")
        data["revoked"].append(party["serial"])
    shutil.rmtree(m.tls() / name, ignore_errors=True)
    m.record("singine", "certificate-revoked", party=name, serial=party["serial"])


def announce(name: str, url: str) -> None:
    """A party says where its inbox is."""
    if not isinstance(url, str) or not m.ADDRESS.fullmatch(url):
        raise m.Refused("An address must be on this machine: https://localhost:PORT/… or http(s)://127.0.0.1:PORT/…")
    with registry_open() as data:
        if name not in data["parties"]:
            raise m.Refused(f"There is no party called {name}.")
        data["parties"][name]["url"] = url


def ensure() -> str:
    """What `singine up` does about certificates; says what changed."""
    said = []
    if not (m.tls() / "root.key").exists() or not fresh(m.tls() / "root.crt"):
        make_root()
        said.append("new root, to be trusted once")
    for name in BUILT_IN:
        if not fresh(m.tls() / name / "cert.pem"):
            issue(name, revoke_old=False)
            said.append(f"issued {name}")
    return ", ".join(said)


def trust_command() -> str:
    return ("security add-trusted-cert -r trustRoot -p ssl \\\n"
            f"      -k ~/Library/Keychains/login.keychain-db {m.tls() / 'root.crt'}")


def day(cert: Path) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(expires(cert)))


def cmd_cert(args) -> int:
    try:
        if not (m.tls() / "root.key").exists():
            raise m.Refused("there is no root certificate yet; run: singine up")
        if args.cert_command == "root":
            root = m.tls() / "root.crt"
            print(f"{m.openssl('x509', '-in', str(root), '-noout', '-fingerprint', '-sha256').decode().strip()}\n"
                  f"certificate  {root}\nexpires      {day(root)}\nvouches for  localhost, 127.0.0.1\n\n"
                  f"To make browsers on this Mac trust it, once:\n    {trust_command()}")
        elif args.cert_command == "list":
            for name, party in sorted(m.registry()["parties"].items()):
                print(f"{name:<14} expires {day(m.tls() / name / 'cert.pem')}  {party.get('url', 'no address')}")
        elif args.cert_command == "issue":
            if args.url and not m.ADDRESS.fullmatch(args.url):
                announce(args.name, args.url)           # refuses, before anything is replaced
            folder = issue(args.name)
            if args.url:
                announce(args.name, args.url)
            print(f"{folder}")
            if args.name in BUILT_IN:
                print("Restart the hub to use it: singine down && singine up", file=sys.stderr)
        else:
            revoke(args.name)
            print(f"singine: {args.name} is refused from now on")
    except (m.Refused, RuntimeError, OSError) as exc:
        print(f"singine: {exc}", file=sys.stderr)
        return 1
    return 0


def add_cert_parser(sub) -> None:
    top = sub.add_parser("cert", help="The Decision Hub root certificate and the parties it vouches for")
    top.set_defaults(func=cmd_cert)
    cmds = top.add_subparsers(dest="cert_command", required=True)
    cmds.add_parser("root", help="Show the root certificate and how to trust it")
    cmds.add_parser("list", help="List parties")
    p = cmds.add_parser("issue", help="Issue a certificate for a party, replacing the one it had")
    p.add_argument("name")
    p.add_argument("--url", help="Where the party receives messages, e.g. http://127.0.0.1:8460/inbox")
    cmds.add_parser("revoke", help="Refuse a party from now on").add_argument("name")
