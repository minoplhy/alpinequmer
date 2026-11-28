"""Download, verify and cache Alpine images; registry of baked SDK base images."""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import iso9660
from .arches import Arch
from .config import Config

UA = "alpinequmer/0.1"


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def _get_text(url: str) -> str:
    return _get(url).decode()


def download(url: str, dest: Path, sha512: str | None = None, sha256: str | None = None,
             quiet: bool = False) -> Path:
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    h512, h256 = hashlib.sha512(), hashlib.sha256()
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while chunk := r.read(1 << 20):
            out.write(chunk)
            h512.update(chunk)
            h256.update(chunk)
            done += len(chunk)
            if not quiet and time.time() - last > 0.5:
                last = time.time()
                pct = f"{done * 100 // total:3d}%" if total else ""
                print(f"\r  {dest.name}: {done >> 20} MiB {pct}", end="", file=sys.stderr)
    if not quiet:
        print(f"\r  {dest.name}: {done >> 20} MiB done      ", file=sys.stderr)
    if sha512 and h512.hexdigest() != sha512.lower():
        tmp.unlink()
        raise SystemExit(f"sha512 mismatch for {url}")
    if sha256 and h256.hexdigest() != sha256.lower():
        tmp.unlink()
        raise SystemExit(f"sha256 mismatch for {url}")
    tmp.rename(dest)
    return dest


# ------------------------------------------------------------------ releases
RELEASE_FORMS = ("edge | master | stable | latest-stable | 3.24 | v3.24 | 3.24-stable | "
                 "3.24.4 | aports (branch of the shared aports checkout)")


def branch_from_git(name: str | None) -> str | None:
    """aports git branch -> Alpine branch: master -> edge, 3.24-stable -> v3.24."""
    if not name:
        return None
    if name == "master":
        return "edge"
    m = re.fullmatch(r"(\d+\.\d+)-stable", name)
    return f"v{m.group(1)}" if m else None


def aports_git_branch(cfg: Config) -> str | None:
    import subprocess
    try:
        r = subprocess.run(["git", "-C", str(cfg.aports_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _latest_version(cfg: Config, path: str, fallback: str | None) -> str:
    """Newest point release in {mirror}/{path}/releases, cached for a day."""
    cache = cfg.images_dir / "releases" / f"{path}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        return json.loads(cache.read_text())["version"]
    try:
        y = _get_text(f"{cfg.mirror}/{path}/releases/x86_64/latest-releases.yaml")
        m = re.search(r"version:\s*([0-9.]+)", y)
        ver = m.group(1) if m else None
    except (urllib.error.URLError, OSError):
        ver = None
    if ver is None:
        if fallback is None:
            raise SystemExit(f"could not determine the Alpine version for {path}")
        return fallback
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"version": ver}))
    return ver


def _branch_exists(cfg: Config, branch: str) -> bool | None:
    """True/False if the mirror answers, None if it can't be reached."""
    req = urllib.request.Request(f"{cfg.mirror}/{branch}/main/", method="HEAD",
                                 headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return True
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except (urllib.error.URLError, OSError):
        return None


def resolve_release(cfg: Config, release: str) -> tuple[str, str]:
    """Return (branch, version), e.g. ('v3.24', '3.24.4') or ('edge', 'edge')."""
    spec = str(release or "").strip().lower()
    if spec == "aports":
        gb = aports_git_branch(cfg)
        br = branch_from_git(gb)
        if br is None:
            raise SystemExit(f"-r aports: {cfg.aports_dir} is on "
                             f"{gb or 'no git branch'}, expected master or X.Y-stable")
        spec = br
    if spec in ("edge", "master"):
        return "edge", "edge"
    if spec in ("", "stable", "latest", "latest-stable"):
        ver = _latest_version(cfg, "latest-stable", None)
        return "v" + ".".join(ver.split(".")[:2]), ver
    m = re.fullmatch(r"v?(\d+)\.(\d+)(?:-stable|\.(\d+))?", spec)
    if not m:
        raise SystemExit(f"unknown Alpine release {release!r}; use one of: {RELEASE_FORMS}")
    branch = f"v{m.group(1)}.{m.group(2)}"
    if m.group(3) is not None:
        return branch, f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    if not (cfg.images_dir / "releases" / f"{branch}.json").exists() \
            and _branch_exists(cfg, branch) is False:
        raise SystemExit(f"Alpine {branch} not found on {cfg.mirror}")
    return branch, _latest_version(cfg, branch, branch[1:])


def repo_urls(cfg: Config, branch: str) -> list[str]:
    repos = ["main", "community"] + (["testing"] if branch == "edge" else [])
    return [f"{cfg.mirror}/{branch}/{r}" for r in repos]


def _vkey(v: str):
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[._]", v))


# --------------------------------------------------------------- cloud image
def cloud_image(cfg: Config, arch: Arch, branch: str) -> Path | None:
    """Newest official cloudinit qcow2 for this branch/arch, or None if not published."""
    if not arch.cloud or branch == "edge":
        return None
    base = f"{cfg.mirror}/{branch}/releases/cloud/"
    try:
        listing = _get_text(base)
    except urllib.error.HTTPError:
        return None
    pat = re.compile(rf'alpine-([0-9.]+)-{re.escape(arch.name)}-cloudinit-r(\d+)\.qcow2"')
    found = sorted({(m.group(1), int(m.group(2))) for m in pat.finditer(listing)},
                   key=lambda t: (_vkey(t[0]), t[1]))
    if not found:
        return None
    ver, rev = found[-1]
    name = f"alpine-{ver}-{arch.name}-cloudinit-r{rev}.qcow2"
    dest = cfg.images_dir / "cloud" / name
    if dest.exists():
        return dest
    sha = _get_text(base + name + ".sha512").split()[0]
    print(f"Downloading {name}", file=sys.stderr)
    return download(base + name, dest, sha512=sha)


# ------------------------------------------------------------ netboot files
def netboot_files(cfg: Config, arch: Arch, branch: str, refresh: bool = False) -> dict[str, Path]:
    """vmlinuz / initramfs / modloop for a diskless network install."""
    d = cfg.images_dir / "netboot" / f"{branch}-{arch.name}"
    fl = arch.flavor
    out = {"vmlinuz": d / f"vmlinuz-{fl}", "initramfs": d / f"initramfs-{fl}",
           "modloop": d / f"modloop-{fl}"}
    if not refresh and all(p.exists() for p in out.values()):
        return out
    d.mkdir(parents=True, exist_ok=True)
    for p in out.values():
        p.unlink(missing_ok=True)
    rel = f"{cfg.mirror}/{branch}/releases/{arch.name}/"
    if arch.netboot_src == "netboot":
        print(f"Downloading netboot files for {arch.name} ({branch})", file=sys.stderr)
        for p in out.values():
            download(rel + f"netboot/{p.name}", p)
        return out
    # Extract from the newest standard ISO
    listing = _get_text(rel)
    isos = sorted(set(re.findall(rf'alpine-standard-([0-9.]+)-{re.escape(arch.name)}\.iso"', listing)),
                  key=_vkey)
    if not isos:
        raise SystemExit(f"no netboot files or standard ISO for {arch.name} on {branch}")
    name = f"alpine-standard-{isos[-1]}-{arch.name}.iso"
    sha = None
    try:
        sha = _get_text(rel + name + ".sha256").split()[0]
    except urllib.error.HTTPError:
        pass
    iso = download(rel + name, cfg.images_dir / "iso" / name, sha256=sha)
    print(f"Extracting boot files from {name}", file=sys.stderr)
    iso9660.extract(iso, {f"/boot/{p.name}": p for p in out.values()})
    return out


# --------------------------------------------------------------- minirootfs
def parse_releases_yaml(text: str) -> list[dict]:
    """The flat list-of-maps in latest-releases.yaml, without a YAML library."""
    out: list[dict] = []
    for line in text.splitlines():
        if line.strip() in ("---", ""):
            continue
        if line.startswith("-"):
            out.append({})
            line = line[1:]
        m = re.match(r"\s*([A-Za-z0-9_]+):\s*(.*?)\s*$", line)
        if m and out:
            out[-1][m.group(1)] = m.group(2).strip("'\"")
    return out


def minirootfs(cfg: Config, arch: Arch, branch: str) -> tuple[Path, str]:
    """Download (cached) the Alpine minirootfs tarball; returns (path, version)."""
    rel = f"{cfg.mirror}/{branch}/releases/{arch.name}/"
    try:
        entries = parse_releases_yaml(_get_text(rel + "latest-releases.yaml"))
    except urllib.error.URLError as e:
        raise SystemExit(f"could not fetch {rel}latest-releases.yaml: {e}")
    ent = next((e for e in entries if e.get("flavor") == "alpine-minirootfs"), None)
    if not ent or "file" not in ent:
        raise SystemExit(f"no minirootfs for {arch.name} on {branch}")
    dest = cfg.images_dir / "minirootfs" / ent["file"]
    if not dest.exists():
        print(f"Downloading {ent['file']}", file=sys.stderr)
        download(rel + ent["file"], dest, sha256=ent.get("sha256") or None)
    return dest, ent.get("version", branch)


# ----------------------------------------------------------- SDK base images
def sdk_dir(cfg: Config, branch: str, arch: str) -> Path:
    return cfg.images_dir / "sdk" / f"{branch}-{arch}"


def sdk_current(cfg: Config, branch: str, arch: str) -> Path | None:
    cur = sdk_dir(cfg, branch, arch) / "current"
    if cur.is_symlink() and (cur.resolve() / "meta.json").exists():
        return cur.resolve()
    return None


def sdk_meta(build: Path) -> dict:
    return json.loads((build / "meta.json").read_text())


def sdk_all(cfg: Config) -> list[Path]:
    root = cfg.images_dir / "sdk"
    if not root.exists():
        return []
    return sorted(p for p in root.glob("*/*")
                  if p.is_dir() and not p.is_symlink() and (p / "meta.json").exists())
