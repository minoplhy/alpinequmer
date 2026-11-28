"""Configuration, paths and a tiny TOML writer.

Everything is project-local by default:
  <project>/aq.toml        optional user config
  <project>/shared/        workspace mounted into every VM
  <project>/state/         images, VM dirs, keys
"""
from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
PKG_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = PKG_DIR / "scripts"

DEFAULTS: dict = {
    "defaults": {
        "release": "latest-stable",
        "mem": "1G",
        "cpus": 2,        # vCPUs for KVM guests
        "cpus_tcg": 4,    # vCPUs for emulated guests (multi-threaded TCG scales with host cores)
        "disk": "16G",
        "mirror": "https://dl-cdn.alpinelinux.org/alpine",
    },
    # Per-arch QEMU -cpu override for emulated guests, e.g. aarch64 = "neoverse-n1"
    "cpu": {},
    "paths": {
        "state": "state",
        "shared": "shared",
    },
    "shared": {
        # Host directory exported as ~/aports in every VM. Empty = <shared>/aports
        "aports": "",
    },
    "packager": {
        "name": "",
        "email": "",
    },
    "ssh": {
        # Extra public keys (host paths) authorised for user `dev` in baked images
        "pubkeys": [],
    },
    "packages": {
        # Installed in every baked SDK image (must exist on the arch)
        "core": [
            "alpine-sdk", "abuild-rootbld", "atools", "git", "bash", "doas", "sudo",
            "openssh", "rsync", "gdb", "strace", "ccache", "e2fsprogs-extra",
            "cloud-utils-growpart", "pax-utils", "file", "less", "util-linux-misc",
        ],
        # Installed when available on the arch; failures are ignored
        "optional": [
            "lldb", "valgrind", "ltrace", "perf", "musl-dbg", "tmux", "vim",
            "lua-aports", "gdb-multiarch",
        ],
        "extra": [],
    },
    "box": {
        # `aq box`: packages installed in a new box (qemu-user build environment)
        "packages": [
            "alpine-sdk", "atools", "git", "bash", "rsync", "ccache", "pax-utils",
            "file", "less", "lua-aports",
        ],
        # Upper bound on parallel build jobs in a box (it shares the host's memory)
        "jobs": 4,
    },
    "timeouts": {
        "boot_kvm": 180,
        "boot_tcg": 1200,
        "bake_kvm": 1800,
        "bake_tcg": 14400,
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _git(key: str) -> str:
    try:
        return subprocess.run(["git", "config", "--get", key], capture_output=True,
                              text=True, check=False).stdout.strip()
    except OSError:
        return ""


class Config:
    def __init__(self, path: Path | None = None):
        path = path or Path(os.environ.get("AQ_CONFIG", PROJECT_DIR / "aq.toml"))
        data: dict = {}
        if path.exists():
            with open(path, "rb") as f:
                data = tomllib.load(f)
        self.data = _merge(DEFAULTS, data)
        self.config_path = path

    def __getitem__(self, k):
        return self.data[k]

    def _p(self, rel: str) -> Path:
        p = Path(os.path.expanduser(rel))
        return p if p.is_absolute() else (PROJECT_DIR / p).resolve()

    @property
    def state(self) -> Path:
        return self._p(os.environ.get("AQ_STATE", self.data["paths"]["state"]))

    @property
    def shared(self) -> Path:
        return self._p(os.environ.get("AQ_SHARED", self.data["paths"]["shared"]))

    @property
    def images_dir(self) -> Path:
        return self.state / "images"

    @property
    def vms_dir(self) -> Path:
        return self.state / "vms"

    @property
    def keys_dir(self) -> Path:
        return self.state / "keys"

    @property
    def aports_dir(self) -> Path:
        a = self.data["shared"].get("aports") or ""
        return self._p(a) if a else self.shared / "aports"

    @property
    def mirror(self) -> str:
        return self.data["defaults"]["mirror"].rstrip("/")

    def packager(self) -> tuple[str, str]:
        name = self.data["packager"]["name"] or _git("user.name") or "Alpine Dev"
        email = self.data["packager"]["email"] or _git("user.email") or "dev@localhost"
        return name, email

    def ensure_dirs(self) -> None:
        for d in (self.images_dir, self.vms_dir, self.keys_dir):
            d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- TOML writer
def _tval(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_tval(x) for x in v) + "]"
    if v is None:
        return '""'
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def dump_toml(d: dict) -> str:
    """Write a dict of scalars/lists plus one level of tables (and arrays of tables)."""
    lines: list[str] = []
    tables, arrays = [], []
    for k, v in d.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            arrays.append((k, v))
        else:
            lines.append(f"{k} = {_tval(v)}")
    for k, v in tables:
        lines.append(f"\n[{k}]")
        lines.extend(f"{kk} = {_tval(vv)}" for kk, vv in v.items())
    for k, items in arrays:
        for it in items:
            lines.append(f"\n[[{k}]]")
            lines.extend(f"{kk} = {_tval(vv)}" for kk, vv in it.items())
    return "\n".join(lines) + "\n"


def load_toml(path: Path) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def parse_size_mb(s: str | int) -> int:
    if isinstance(s, int):
        return s
    s = s.strip().upper().rstrip("B")
    mult = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}
    if s and s[-1] in mult:
        return int(float(s[:-1]) * mult[s[-1]])
    return int(s)
