"""Bake a golden SDK base image for an arch+release.

A short-lived HTTP server on 127.0.0.1 (reachable from the guest as 10.0.2.2 through
slirp) serves the provisioning payload, receives progress/status posts and, for
netboot installs, the uploaded kernel + initramfs.
"""
from __future__ import annotations

import base64
import gzip
import io
import json
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import images, keys
from .arches import Arch
from .config import SCRIPTS_DIR, Config, parse_size_mb
from .vm import qemu_base_args

GUEST_HOST = "10.0.2.2"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, files: dict[str, bytes], upload_dir: Path):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.files = files
        self.upload_dir = upload_dir
        self.result: str | None = None
        self.done = threading.Event()
        self.uploads: set[str] = set()
        self.got_status = False


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *a):
        pass

    def do_GET(self):
        name = self.path.lstrip("/")
        data = self.server.files.get(name)
        if name == "time":  # guests without an RTC driver set their clock from this
            data = str(int(time.time())).encode()
        if data is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        name = self.path.lstrip("/")
        if name.startswith("upload/"):
            fname = Path(name).name
            b64 = fname.endswith(".b64")
            target = self.server.upload_dir / fname.removesuffix(".b64")
            body = bytearray()
            while len(body) < n:
                chunk = self.rfile.read(min(n - len(body), 1 << 20))
                if not chunk:
                    break
                body += chunk
            target.write_bytes(base64.b64decode(bytes(body)) if b64 else bytes(body))
            self.server.uploads.add(target.name)
            print(f"  [bake] received {target.name} ({target.stat().st_size >> 10} KiB)", file=sys.stderr)
        else:
            body = self.rfile.read(n).decode(errors="replace").strip()
            if name == "status":
                self.server.got_status = True
                print(f"  [bake] {body}", file=sys.stderr)
            elif name == "done":
                self.server.result = body
                self.server.done.set()
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _raw_kernel(path: Path) -> Path:
    """QEMU can't boot gzip-compressed Image kernels on every arch (riscv64): unpack them."""
    with open(path, "rb") as f:
        if f.read(2) != b"\x1f\x8b":
            return path
    raw = path.with_name(path.name + ".raw")
    if not raw.exists() or raw.stat().st_mtime < path.stat().st_mtime:
        with gzip.open(path) as src, open(raw, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return raw


def _apkovl(srv: str, repos: list[str]) -> bytes:
    """Overlay for the diskless netboot system: runs bake-netboot.sh from local.d."""
    script = (SCRIPTS_DIR / "bake-netboot.sh").read_text().replace("@SRV@", srv)
    entries = {
        "etc/.default_boot_services": ("", 0o644),
        "etc/hostname": ("aqbake\n", 0o644),
        "etc/network/interfaces": ("auto lo\niface lo inet loopback\n\nauto eth0\niface eth0 inet dhcp\n", 0o644),
        "etc/apk/world": ("alpine-base\n", 0o644),
        "etc/apk/repositories": ("\n".join(repos) + "\n", 0o644),
        "etc/local.d/aq-bake.start": (script, 0o755),
    }
    links = {
        "etc/runlevels/default/local": "/etc/init.d/local",
        "etc/runlevels/boot/networking": "/etc/init.d/networking",
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        dirs = set()
        for p in list(entries) + list(links):
            parts = p.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                dirs.add("/".join(parts[:i]))
        for d in sorted(dirs):
            ti = tarfile.TarInfo(d)
            ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
            tar.addfile(ti)
        for p, (content, mode) in entries.items():
            data = content.encode()
            ti = tarfile.TarInfo(p)
            ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
        for p, target in links.items():
            ti = tarfile.TarInfo(p)
            ti.type, ti.linkname, ti.mtime = tarfile.SYMTYPE, target, int(time.time())
            tar.addfile(ti)
    return buf.getvalue()


def bake(cfg: Config, arch: Arch, release: str, method: str = "auto",
         provision: Path | None = None, disk: str | None = None, mem: str = "1536M",
         cpus: int | None = None, verbose: bool = False) -> Path:
    cfg.ensure_dirs()
    branch, version = images.resolve_release(cfg, release)
    if method == "auto":
        method = arch.bake
    cloud = images.cloud_image(cfg, arch, branch) if method in ("auto", "cloud") else None
    if method == "cloud" and cloud is None:
        raise SystemExit(f"no official cloud image for {arch.name} on {branch}")
    mode = "cloud" if cloud else "netboot"
    nb = None if cloud else images.netboot_files(cfg, arch, branch)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    sdir = images.sdk_dir(cfg, branch, arch.name)
    build = sdir / f"{stamp}.tmp"
    build.mkdir(parents=True)
    disk_mb = parse_size_mb(disk or cfg["defaults"]["disk"])
    qimg = shutil.which("qemu-img") or "qemu-img"
    img = build / "disk.qcow2"
    if cloud:
        subprocess.run([qimg, "convert", "-O", "qcow2", str(cloud), str(img)], check=True)
        subprocess.run([qimg, "resize", "-q", str(img), f"{disk_mb}M"], check=True)
    else:
        subprocess.run([qimg, "create", "-q", "-f", "qcow2", str(img), f"{disk_mb}M"], check=True)

    keyname, priv, pub = keys.abuild_key(cfg)
    name, email = cfg.packager()
    pk = cfg["packages"]
    env = {
        "AQ_MODE": "cloud" if cloud else "chroot",
        "AQ_ARCH": arch.name,
        "AQ_FLAVOR": arch.flavor,
        "AQ_CONSOLE": arch.console,
        "AQ_PACKAGER": f"{name} <{email}>",
        "AQ_KEYNAME": keyname,
    }
    repos = images.repo_urls(cfg, branch)
    files: dict[str, bytes] = {
        "aq.env": "".join(f"{k}='{v}'\n" for k, v in env.items()).encode(),
        "repositories": ("\n".join(repos) + "\n").encode(),
        "packages-core": " ".join(pk["core"] + pk.get("extra", [])).encode(),
        "packages-optional": " ".join(pk["optional"]).encode(),
        "authorized_keys": keys.authorized_keys(cfg).encode(),
        "abuild.rsa": priv.read_bytes(),
        "abuild.rsa.pub": pub.read_bytes(),
        "abuild.conf": keys.abuild_conf(cfg).encode(),
        "sdk-setup.sh": (SCRIPTS_DIR / "sdk-setup.sh").read_bytes(),
        "bake-cloud.sh": (SCRIPTS_DIR / "bake-cloud.sh").read_bytes(),
        "meta-data": f"instance-id: aqbake-{stamp}\nlocal-hostname: aqbake\n".encode(),
        "vendor-data": b"",
    }
    if provision:
        files["provision.sh"] = Path(provision).read_bytes()

    server = _Server(files, build)
    port = server.server_address[1]
    srv = f"http://{GUEST_HOST}:{port}"
    files["user-data"] = (
        "#cloud-config\nusers: []\nssh_pwauth: false\nruncmd:\n"
        f"  - [sh, -c, \"wget -q -O /tmp/aq-bake.sh {srv}/bake-cloud.sh && sh /tmp/aq-bake.sh {srv}\"]\n"
    ).encode()
    files["aq.apkovl.tar.gz"] = _apkovl(srv, repos)
    if nb:
        files["modloop"] = nb["modloop"].read_bytes()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    log = build / "bake.log"
    argv = qemu_base_args(arch, name=f"aqbake-{arch.name}", mem=mem,
                          cpus=cpus or cfg["defaults"]["cpus"])
    argv += ["-no-reboot", "-serial", f"file:{log}" if not verbose else "stdio",
             "-drive", f"file={img},if=none,id=hd0,format=qcow2,discard=unmap",
             "-device", arch.dev("virtio-blk") + ",drive=hd0",
             "-netdev", "user,id=n0", "-device", arch.dev("virtio-net") + ",netdev=n0"]
    if cloud:
        argv += ["-smbios", f"type=1,serial=ds=nocloud;s={srv}/"]
        fw = arch.find_firmware()
        if arch.firmware and not fw:
            raise SystemExit(f"UEFI firmware for {arch.name} not found (install edk2-aarch64 / edk2-armvirt)")
        if fw:
            argv += ["-bios", fw]
    else:
        # plain http: guests without RTC boot in 1970 and fail TLS; apk checks signatures
        repo0 = repos[0].replace("https://", "http://", 1)
        cmdline = (f"console={arch.console} ip=dhcp alpine_repo={repo0} "
                   f"modloop={srv}/modloop apkovl={srv}/aq.apkovl.tar.gz "
                   f"modules=loop,squashfs,virtio_{arch.bus},virtio_net,virtio_blk,ext4 quiet")
        argv += ["-kernel", str(_raw_kernel(nb["vmlinuz"])), "-initrd", str(nb["initramfs"]), "-append", cmdline]

    tmo = cfg["timeouts"]["bake_kvm" if arch.kvm_ok() else "bake_tcg"]
    print(f"Baking SDK base: {arch.name} {version} via {mode} "
          f"({'kvm' if arch.kvm_ok() else 'tcg'}, timeout {tmo}s)", file=sys.stderr)
    print(f"  serial log: {log}", file=sys.stderr)
    (build / "qemu.cmd").write_text(" ".join(argv) + "\n")
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL)
    t0 = time.time()
    # Fail fast when the guest never gets to provisioning (no network, panic, rescue shell)
    first_stage = 600 if arch.kvm_ok() else 3600
    fatal = ("emergency recovery shell", "Kernel panic", "/sbin/init not found")

    def _fail(msg):
        proc.kill()
        server.shutdown()
        tail = log.read_text(errors="replace").splitlines()[-30:] if log.exists() else []
        print("\n".join(tail), file=sys.stderr)
        raise SystemExit(f"{msg}; full log: {log}")

    try:
        while proc.poll() is None:
            el = time.time() - t0
            if el > tmo:
                _fail("bake timed out")
            if not server.got_status and el > first_stage:
                _fail(f"guest never reached provisioning within {first_stage}s")
            if not verbose and log.exists() and int(el) % 5 == 0:
                txt = log.read_text(errors="replace")
                if any(f in txt for f in fatal):
                    _fail("guest boot failed")
            time.sleep(1)
    except KeyboardInterrupt:
        proc.kill()
        server.shutdown()
        raise SystemExit("bake interrupted; partial build left in " + str(build))
    server.shutdown()

    if server.result != "ok":
        tail = log.read_text(errors="replace").splitlines()[-40:] if log.exists() else []
        print("\n".join(tail), file=sys.stderr)
        raise SystemExit(f"bake failed (result={server.result!r}); full log: {log}")
    meta = {
        "arch": arch.name, "branch": branch, "version": version, "mode": mode,
        "created": stamp, "disk_mb": disk_mb,
        "source": str(cloud.name if cloud else nb["vmlinuz"].parent.name),
        "boot": "disk" if cloud else "kernel",
    }
    if not cloud:
        for k in ("vmlinuz", "initramfs"):
            if k not in server.uploads or (build / k).stat().st_size < 1 << 20:
                raise SystemExit(f"bake finished but {k} upload is missing or truncated; see {log}")
        raw = _raw_kernel(build / "vmlinuz")
        if raw != build / "vmlinuz":
            raw.replace(build / "vmlinuz")
        meta["cmdline"] = (f"root=/dev/vda rootfstype=ext4 modules=ext4,virtio_blk,virtio_{arch.bus} "
                           f"console={arch.console} quiet")
    (build / "meta.json").write_text(json.dumps(meta, indent=2))
    final = sdir / stamp
    build.rename(final)
    cur = sdir / "current"
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    cur.symlink_to(stamp)
    print(f"SDK base ready: {final}", file=sys.stderr)
    return final
