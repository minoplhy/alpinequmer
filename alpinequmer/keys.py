"""Persistent keys shared by every VM: aq's SSH key and the abuild signing key."""
from __future__ import annotations

import os
import secrets
import subprocess
from pathlib import Path

from .config import SCRIPTS_DIR, Config


def ssh_key(cfg: Config) -> Path:
    cfg.keys_dir.mkdir(parents=True, exist_ok=True)
    key = cfg.keys_dir / "aq_ed25519"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "alpinequmer",
                        "-f", str(key)], check=True)
    return key


def authorized_keys(cfg: Config) -> str:
    keys = [(ssh_key(cfg).with_suffix(".pub")).read_text().strip()]
    for p in cfg["ssh"]["pubkeys"]:
        p = Path(os.path.expanduser(p))
        if p.exists():
            keys.append(p.read_text().strip())
    return "\n".join(keys) + "\n"


def abuild_key(cfg: Config) -> tuple[str, Path, Path]:
    """Return (keyname, private, public). Name looks like 'me@x.org-6745a1b2.rsa'."""
    d = cfg.keys_dir / "abuild"
    d.mkdir(parents=True, exist_ok=True)
    existing = sorted(d.glob("*.rsa"))
    if existing:
        priv = existing[0]
    else:
        _, email = cfg.packager()
        priv = d / f"{email}-{secrets.token_hex(4)}.rsa"
        subprocess.run(["openssl", "genrsa", "-out", str(priv), "4096"], check=True,
                       capture_output=True)
        os.chmod(priv, 0o600)
    pub = priv.with_name(priv.name + ".pub")
    if not pub.exists():
        subprocess.run(["openssl", "rsa", "-in", str(priv), "-pubout", "-out", str(pub)],
                       check=True, capture_output=True)
    return priv.name, priv, pub


def abuild_conf(cfg: Config) -> str:
    """~/.abuild/abuild.conf for VMs, boxes and baked images (one template for all)."""
    keyname, _, _ = abuild_key(cfg)
    name, email = cfg.packager()
    return ((SCRIPTS_DIR / "abuild.conf.in").read_text()
            .replace("@PACKAGER@", f"{name} <{email}>").replace("@KEYNAME@", keyname))
