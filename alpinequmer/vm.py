"""VM lifecycle: create, build the QEMU command line, start/stop, ssh, sync."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import arches, images, keys, net
from .arches import Arch
from .config import SCRIPTS_DIR, Config, dump_toml, load_toml, parse_size_mb
from .qmp import QMP

GUEST_HOME = "/home/dev"
SUN_PATH_MAX = 107  # AF_UNIX sun_path is 108 bytes including the NUL


def _runtime_dir() -> Path:
    """Short per-user directory for sockets whose VM-dir path would be too long."""
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.access(xdg, os.W_OK):
        return Path(xdg) / "aq"
    return Path(f"/tmp/aq-{os.getuid()}")


def qemu_base_args(arch: Arch, name: str, mem: str, cpus: int, cpu: str | None = None) -> list[str]:
    return [arch.qemu_path(), "-name", f"{name},process={name}",
            "-machine", arch.machine, *arch.accel_args(cpu), *arch.extra,
            "-m", str(mem), "-smp", str(cpus),
            "-nodefaults", "-display", "none",
            "-object", "rng-random,id=rng0,filename=/dev/urandom",
            "-device", arch.dev("virtio-rng") + ",rng=rng0"]


class VM:
    def __init__(self, cfg: Config, name: str):
        self.cfg = cfg
        self.name = name
        self.dir = cfg.vms_dir / name
        self.conf_path = self.dir / "vm.toml"
        self.state_path = self.dir / "state.json"

    # ------------------------------------------------------------- persistence
    @property
    def exists(self) -> bool:
        return self.conf_path.exists()

    def conf(self) -> dict:
        if not self.exists:
            raise SystemExit(f"no such VM '{self.name}' (see `aq ls`)")
        return load_toml(self.conf_path)

    def save_conf(self, c: dict) -> None:
        self.conf_path.write_text(dump_toml(c))

    def state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {}

    def save_state(self, s: dict) -> None:
        self.state_path.write_text(json.dumps(s, indent=2))

    @property
    def arch(self) -> Arch:
        return arches.get(self.conf()["arch"])

    # ------------------------------------------------------------------ create
    @staticmethod
    def all(cfg: Config) -> list[VM]:
        if not cfg.vms_dir.exists():
            return []
        return [VM(cfg, p.name) for p in sorted(cfg.vms_dir.iterdir()) if (p / "vm.toml").exists()]

    def create(self, arch: Arch, release: str, mem: str, cpus: int, disk: str | None,
               shares: list[str], lan: str | None, lan_mode: str, bridge: str,
               lan_ip: str | None, fwds: list[str], gdb: int | None, shared: bool,
               files: list[str], provision: str | None, base: Path) -> None:
        if self.exists:
            raise SystemExit(f"VM '{self.name}' already exists")
        others = [v for v in VM.all(self.cfg)]
        taken = set()
        for v in others:
            c = v.conf()
            taken |= {c.get("ssh_port", 0), c.get("gdb_port", 0)}
            taken |= {net.parse_fwd(f).host_port for f in c.get("fwd", [])}
        meta = images.sdk_meta(base)
        self.dir.mkdir(parents=True)
        ssh_port = net.alloc_port(10022, taken)
        taken.add(ssh_port)
        gdb_port = 0
        if gdb is not None:
            gdb_port = gdb or net.alloc_port(11234, taken)
        fwd_specs = [net.parse_fwd(f).spec() for f in fwds]

        share_list = []
        for i, s in enumerate(shares):
            share_list.append(_parse_share(s, i))
        file_list = []
        for f in files:
            src, _, rest = f.partition(":")
            if not rest:
                raise SystemExit(f"--file wants LOCAL:GUEST[:MODE], got '{f}'")
            dst, _, mode = rest.partition(":")
            p = Path(os.path.expanduser(src)).resolve()
            if not p.exists():
                raise SystemExit(f"--file source not found: {p}")
            file_list.append({"src": str(p), "dst": dst, "mode": mode or ""})

        if lan and not lan_ip:
            used = {v.conf().get("lan_ip", "").split("/")[0] for v in others
                    if v.conf().get("lan") == lan}
            sub = net.lan_subnet(lan)
            host = next(h for h in range(2, 255) if f"{sub}.{h}" not in used)
            lan_ip = f"{sub}.{host}/24"

        disk_mb = parse_size_mb(disk) if disk else meta["disk_mb"]
        disk_mb = max(disk_mb, meta["disk_mb"])
        qimg = shutil.which("qemu-img") or "qemu-img"
        subprocess.run([qimg, "create", "-q", "-f", "qcow2", "-F", "qcow2",
                        "-b", str(base / "disk.qcow2"), str(self.dir / "disk.qcow2"),
                        f"{disk_mb}M"], check=True)
        c = {
            "name": self.name, "arch": arch.name, "branch": meta["branch"],
            "version": meta["version"], "base": str(base), "mem": mem, "cpus": cpus,
            "disk_mb": disk_mb, "ssh_port": ssh_port, "gdb_port": gdb_port,
            "shared": shared, "fwd": fwd_specs,
            "lan": lan or "", "lan_mode": lan_mode, "bridge": bridge, "lan_ip": lan_ip or "",
            "provision": str(Path(provision).resolve()) if provision else "",
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if share_list:
            c["shares"] = share_list
        if file_list:
            c["files"] = file_list
        self.save_conf(c)
        self.save_state({"provisioned": False, "fwd_runtime": []})

    # ------------------------------------------------------------------ shares
    def mounts(self) -> list[dict]:
        """All 9p exports: [{tag, host, guest, ro}]"""
        c = self.conf()
        out = []
        if c.get("shared", True):
            sh = self.cfg.shared
            arch = c["arch"]
            for tag, host, guest in [
                ("aq_aports", self.cfg.aports_dir, f"{GUEST_HOME}/aports"),
                ("aq_packages", sh / "packages", f"{GUEST_HOME}/packages"),
                ("aq_distfiles", sh / "distfiles", f"{GUEST_HOME}/distfiles"),
                ("aq_ccache", sh / "ccache" / arch, f"{GUEST_HOME}/.ccache"),
                ("aq_files", sh / "files", f"{GUEST_HOME}/files"),
            ]:
                out.append({"tag": tag, "host": str(host), "guest": guest, "ro": False})
        out.extend(c.get("shares", []))
        return out

    # ------------------------------------------------------------- QEMU argv
    def argv(self) -> list[str]:
        c = self.conf()
        arch = self.arch
        base = Path(c["base"])
        meta = images.sdk_meta(base)
        d = self.dir
        cpu = c.get("cpu") or self.cfg["cpu"].get(arch.name) or None
        a = qemu_base_args(arch, f"aq-{self.name}", c["mem"], c["cpus"], cpu)
        a += ["-chardev", f"socket,id=ser0,path={self.sock('serial.sock')},server=on,wait=off,"
                          f"logfile={d}/serial.log,logappend=on",
              "-serial", "chardev:ser0",
              "-qmp", f"unix:{self.sock('qmp.sock')},server=on,wait=off",
              "-pidfile", str(d / "qemu.pid"), "-daemonize",
              "-drive", f"file={d}/disk.qcow2,if=none,id=hd0,format=qcow2,discard=unmap,cache=writeback",
              "-device", arch.dev("virtio-blk") + ",drive=hd0"]
        fw = [f"tcp:127.0.0.1:{c['ssh_port']}-:22"]
        seen = set()
        for spec in c.get("fwd", []) + self.state().get("fwd_runtime", []):
            f = net.parse_fwd(spec)
            if f.remove_key() not in seen:
                seen.add(f.remove_key())
                fw.append(f.qemu())
        user = f"user,id=n0,hostname={self.name}," + ",".join(f"hostfwd={x}" for x in fw)
        a += ["-netdev", user, "-device", arch.dev("virtio-net") + f",netdev=n0,mac={net.vm_mac(self.name)}"]
        if c.get("lan"):
            host = int(c["lan_ip"].split("/")[0].rsplit(".", 1)[1]) if c.get("lan_ip") else 1
            mac = net.lan_mac(c["lan"], host)
            if c.get("lan_mode") == "bridge":
                nd = f"bridge,id=n1,br={c.get('bridge') or 'br0'}"
            else:
                nd = (f"socket,id=n1,mcast={net.MCAST_GROUP}:{net.lan_mcast_port(c['lan'])},"
                      "localaddr=127.0.0.1")
            a += ["-netdev", nd, "-device", arch.dev("virtio-net") + f",netdev=n1,mac={mac}"]
        for i, m in enumerate(self.mounts()):
            Path(m["host"]).mkdir(parents=True, exist_ok=True)
            ro = ",readonly=on" if m.get("ro") else ""
            a += ["-fsdev", f"local,id=fs{i},path={m['host']},security_model=mapped-xattr{ro}",
                  "-device", arch.dev("virtio-9p") + f",fsdev=fs{i},mount_tag={m['tag']}"]
        if c.get("gdb_port"):
            a += ["-gdb", f"tcp:127.0.0.1:{c['gdb_port']}"]
        if meta["boot"] == "kernel":
            a += ["-kernel", str(base / "vmlinuz"), "-initrd", str(base / "initramfs"),
                  "-append", " ".join(x for x in (meta["cmdline"], c.get("append", "")) if x)]
        else:
            fwp = arch.find_firmware()
            if fwp:
                a += ["-bios", fwp]
        return a

    # --------------------------------------------------------------- runtime
    def pid(self) -> int | None:
        p = self.dir / "qemu.pid"
        if not p.exists():
            return None
        try:
            pid = int(p.read_text().strip())
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (ValueError, OSError):
            return None
        return pid if f"aq-{self.name}".encode() in cmd else None

    @property
    def running(self) -> bool:
        return self.pid() is not None

    def sock(self, name: str) -> Path:
        """Socket path: in the VM dir when it fits in sun_path, else a short runtime dir.

        Deterministic, so every command finds the same socket without storing it.
        """
        # decide per VM (by the longest socket name) so both sockets stay together
        if len(os.fsencode(str(self.dir / "serial.sock"))) <= SUN_PATH_MAX:
            return self.dir / name
        h = hashlib.sha1(os.fsencode(str(self.dir.resolve()))).hexdigest()[:12]
        d = _runtime_dir() / h
        d.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if d.parent.stat().st_uid != os.getuid():
            raise SystemExit(f"{d.parent} is owned by another user; set XDG_RUNTIME_DIR")
        os.chmod(d.parent, 0o700)
        d.mkdir(exist_ok=True, mode=0o700)
        return d / name

    def qmp(self) -> QMP:
        return QMP(self.sock("qmp.sock"))

    def start(self, wait: bool = True, sync: bool = True) -> None:
        if self.running:
            print(f"{self.name} is already running", file=sys.stderr)
        else:
            for s in ("qmp.sock", "serial.sock"):
                self.sock(s).unlink(missing_ok=True)
            argv = self.argv()
            (self.dir / "qemu.cmd").write_text(shlex.join(argv) + "\n")
            r = subprocess.run(argv, capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit(f"qemu failed to start:\n{r.stderr.strip()}")
            if r.stderr.strip():
                print(r.stderr.strip(), file=sys.stderr)
            print(f"Started {self.name} ({self.arch.name}, "
                  f"{'kvm' if self.arch.kvm_ok() else 'tcg'}), serial log: {self.dir}/serial.log",
                  file=sys.stderr)
        if wait:
            self.wait_ssh()
            if sync:
                self.sync()

    def stop(self, force: bool = False, timeout: int | None = None) -> None:
        pid = self.pid()
        if not pid:
            print(f"{self.name} is not running", file=sys.stderr)
            return
        timeout = timeout or (60 if self.arch.kvm_ok() else 240)
        if not force:
            # Ask the guest over ssh first: kernel-booted guests without ACPI (aarch64,
            # armv7, riscv64, ...) ignore QMP system_powerdown.
            asked = False
            if _banner(self.conf()["ssh_port"]):
                try:
                    r = subprocess.run(self.ssh_argv("doas poweroff", tty=False),
                                       capture_output=True, timeout=30)
                    asked = r.returncode in (0, 255)  # 255: connection dropped by poweroff
                except subprocess.TimeoutExpired:
                    pass
            if not asked:
                try:
                    with self.qmp() as q:
                        q.cmd("system_powerdown")
                except OSError:
                    pass
            t0 = time.time()
            while time.time() - t0 < timeout and self.running:
                time.sleep(1)
        if self.running:
            try:
                with self.qmp() as q:
                    q.cmd("quit")
            except OSError:
                os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if not self.running:
                    break
                time.sleep(0.5)
        print(f"Stopped {self.name}", file=sys.stderr)

    # -------------------------------------------------------------------- ssh
    def ssh_opts(self) -> list[str]:
        c = self.conf()
        return ["-i", str(keys.ssh_key(self.cfg)), "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={self.dir}/known_hosts",
                "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30"], c["ssh_port"]

    def ssh_argv(self, cmd: list[str] | str | None = None, tty: bool | None = None) -> list[str]:
        opts, port = self.ssh_opts()
        a = ["ssh", *opts, "-p", str(port)]
        if tty is True:
            a.append("-t")
        elif tty is False:
            a.append("-T")
        a.append("dev@127.0.0.1")
        if cmd:
            a.append(cmd if isinstance(cmd, str) else shlex.join(cmd))
        return a

    def run(self, cmd: str, input: str | bytes | None = None, check: bool = True,
            capture: bool = False) -> subprocess.CompletedProcess:
        kw: dict = {"check": check}
        if input is not None:
            kw["input"] = input.encode() if isinstance(input, str) else input
        if capture:
            kw["capture_output"] = True
        return subprocess.run(self.ssh_argv(cmd, tty=False), **kw)

    def scp(self, srcs: list[str], dst: str, to_guest: bool) -> None:
        opts, port = self.ssh_opts()
        if to_guest:
            args = [*srcs, f"dev@127.0.0.1:{dst}"]
        else:
            args = [f"dev@127.0.0.1:{s}" for s in srcs] + [dst]
        subprocess.run(["scp", *opts, "-P", str(port), "-r", "-q", *args], check=True)

    def wait_ssh(self) -> None:
        c = self.conf()
        tmo = self.cfg["timeouts"]["boot_kvm" if self.arch.kvm_ok() else "boot_tcg"]
        t0 = time.time()
        print(f"Waiting for ssh on 127.0.0.1:{c['ssh_port']} (timeout {tmo}s)...", file=sys.stderr)
        while True:
            if not self.running:
                raise SystemExit(f"{self.name} exited during boot; see {self.dir}/serial.log")
            if time.time() - t0 > tmo:
                raise SystemExit(f"timed out waiting for ssh; see {self.dir}/serial.log")
            if _banner(c["ssh_port"]):
                r = subprocess.run(self.ssh_argv("true", tty=False), capture_output=True)
                if r.returncode == 0:
                    break
            time.sleep(2)
        print(f"{self.name} is up ({int(time.time() - t0)}s)", file=sys.stderr)

    # ------------------------------------------------------------------- sync
    def sync(self) -> None:
        """Per-start guest configuration plus first-boot files/provisioning."""
        c = self.conf()
        mounts = " ".join(f"{m['tag']}={m['guest']}:{'ro' if m.get('ro') else 'rw'}"
                          for m in self.mounts())
        env = {
            "AQ_HOSTNAME": self.name,
            "AQ_MOUNTS": mounts,
            "AQ_LAN_IP": c.get("lan_ip", "") if c.get("lan") else "",
            "AQ_LAN_IF": "eth1",
            "AQ_EPOCH": str(int(time.time())),
        }
        script = "".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items())
        script += ("cat > /usr/local/bin/aq-build <<'AQ_EOF'\n"
                   + (SCRIPTS_DIR / "aq-build.sh").read_text()
                   + "AQ_EOF\nchmod 755 /usr/local/bin/aq-build\n")
        script += ("cat > /home/dev/.abuild/abuild.conf <<'AQ_EOF'\n" + keys.abuild_conf(self.cfg)
                   + "AQ_EOF\nchown dev:dev /home/dev/.abuild/abuild.conf\n")
        script += (SCRIPTS_DIR / "aq-sync.sh").read_text()
        r = self.run("doas sh -s", input=script, check=False, capture=True)
        if r.returncode != 0:
            sys.stderr.write(r.stdout.decode(errors="replace") + r.stderr.decode(errors="replace"))
            raise SystemExit("guest sync failed")
        st = self.state()
        if not st.get("provisioned"):
            for f in c.get("files", []):
                dst = f["dst"]
                tmp = f"/tmp/aq-file-{Path(f['src']).name}"
                self.scp([f["src"]], tmp, to_guest=True)
                cmd = (f"doas mkdir -p {shlex.quote(str(Path(dst).parent))} && "
                       f"doas rm -rf {shlex.quote(dst)} && doas mv {tmp} {shlex.quote(dst)}")
                if f.get("mode"):
                    cmd += f" && doas chmod -R {shlex.quote(f['mode'])} {shlex.quote(dst)}"
                if dst.startswith(GUEST_HOME):
                    cmd += f" && doas chown -R dev:dev {shlex.quote(dst)}"
                self.run(cmd)
                print(f"  copied {f['src']} -> {dst}", file=sys.stderr)
            if c.get("provision"):
                print(f"  running provision script {c['provision']}", file=sys.stderr)
                self.scp([c["provision"]], "/tmp/aq-provision.sh", to_guest=True)
                self.run("sh /tmp/aq-provision.sh")
            st["provisioned"] = True
            self.save_state(st)

    # -------------------------------------------------------------------- misc
    def remove(self) -> None:
        if self.running:
            self.stop(force=True)
        sockdir = self.sock("qmp.sock").parent
        if sockdir != self.dir:
            shutil.rmtree(sockdir, ignore_errors=True)
        shutil.rmtree(self.dir)


def _banner(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.settimeout(5)
            return s.recv(4).startswith(b"SSH-")
    except OSError:
        return False


def _parse_share(spec: str, idx: int) -> dict:
    """HOST[:GUEST[:ro]] -> share dict; GUEST defaults to ~/mnt/<basename>."""
    parts = spec.split(":")
    ro = False
    if parts[-1] in ("ro", "rw"):
        ro = parts.pop() == "ro"
    host = Path(os.path.expanduser(parts[0])).resolve()
    if not host.is_dir():
        raise SystemExit(f"share source is not a directory: {host}")
    guest = parts[1] if len(parts) > 1 and parts[1] else f"{GUEST_HOME}/mnt/{host.name}"
    return {"tag": f"aq_s{idx}", "host": str(host), "guest": guest, "ro": ro}
