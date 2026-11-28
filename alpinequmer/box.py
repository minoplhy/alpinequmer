"""`aq box`: fast build environments that run an arch's Alpine rootfs through qemu-user.

A box is an Alpine minirootfs entered with bubblewrap in an unprivileged user namespace
(you appear as root inside; files stay owned by you on the host). Foreign binaries run
via the host's binfmt_misc + qemu-user-static, so only userspace instructions are
emulated and syscalls/IO are native: much faster than a TCG VM for compiling.

Boxes mount the same shared workspace at the same paths as VMs and sign with the same
abuild key, so a package built in a box installs in any VM of that arch.
Limits: no ptrace (gdb/strace/valgrind), and the host kernel answers syscalls (page
size, /proc/cpuinfo, ioctls). Debug in a VM.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import arches, images, keys
from .arches import Arch
from .config import SCRIPTS_DIR, Config, dump_toml, load_toml

HOME = "/home/dev"
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DOAS_SHIM = '#!/bin/sh\n# aq box: everything already runs as (namespaced) root\nexec "$@"\n'


def _subid_range(path: str) -> tuple[int, int] | None:
    """(start, count) of this user's subordinate ids from /etc/subuid or /etc/subgid."""
    import pwd
    names = {str(os.getuid())}
    try:
        names.add(pwd.getpwuid(os.getuid()).pw_name)
    except KeyError:
        pass
    try:
        for line in Path(path).read_text().splitlines():
            parts = line.strip().split(":")
            if len(parts) == 3 and parts[0] in names and int(parts[2]) > 0:
                return int(parts[1]), int(parts[2])
    except (OSError, ValueError):
        pass
    return None


def userns_prefix() -> list[str] | None:
    """`unshare` prefix that maps root to you and uids/gids 1..N to your subordinate ids.

    With only a single-uid mapping, chown to any other user fails with EINVAL, which
    breaks package() functions that `install -o someuser`. None if unavailable.
    """
    su, sg = _subid_range("/etc/subuid"), _subid_range("/etc/subgid")
    if not (su and sg and shutil.which("newuidmap") and shutil.which("newgidmap")
            and shutil.which("unshare")):
        return None
    n = min(su[1], sg[1], 65536)
    return ["unshare", "--user",
            f"--map-users=0:{os.getuid()}:1", f"--map-users=1:{su[0]}:{n}",
            f"--map-groups=0:{os.getgid()}:1", f"--map-groups=1:{sg[0]}:{n}",
            "--setuid", "0", "--setgid", "0", "--"]


_warned_userns = False


def binfmt_interpreter(arch: Arch) -> Path | None:
    """Host path of the qemu-user interpreter to bind into the box (None if not needed)."""
    if arch.native():
        return None
    entry = Path(f"/proc/sys/fs/binfmt_misc/qemu-{arch.user}")
    hint = ("Install and register qemu-user-static binfmt handlers, e.g. on Arch Linux:\n"
            "  sudo pacman -S qemu-user-static qemu-user-static-binfmt\n"
            "  (or: sudo systemctl restart systemd-binfmt)")
    if not entry.exists():
        raise SystemExit(f"no binfmt_misc handler for {arch.name} (qemu-{arch.user}).\n{hint}")
    text = entry.read_text()
    if not text.startswith("enabled"):
        raise SystemExit(f"binfmt handler qemu-{arch.user} is disabled.\n{hint}")
    flags = re.search(r"^flags:\s*(\S*)", text, re.M)
    if flags and "F" in flags.group(1):
        return None  # the kernel keeps the interpreter open; nothing to bind
    m = re.search(r"^interpreter\s+(\S+)", text, re.M)
    if not m:
        raise SystemExit(f"cannot read the interpreter of qemu-{arch.user}")
    interp = Path(m.group(1))
    if not _is_static(interp):
        raise SystemExit(f"{interp} is dynamically linked, so it can't run inside the box.\n{hint}")
    return interp


def _is_static(path: Path) -> bool:
    """ELF without a PT_INTERP program header."""
    try:
        with open(path, "rb") as f:
            hdr = f.read(64)
            if hdr[:4] != b"\x7fELF":
                return False
            is64, le = hdr[4] == 2, hdr[5] == 1
            order = "little" if le else "big"
            if is64:
                phoff, phentsize, phnum = (int.from_bytes(hdr[32:40], order),
                                           int.from_bytes(hdr[54:56], order),
                                           int.from_bytes(hdr[56:58], order))
            else:
                phoff, phentsize, phnum = (int.from_bytes(hdr[28:32], order),
                                           int.from_bytes(hdr[42:44], order),
                                           int.from_bytes(hdr[44:46], order))
            f.seek(phoff)
            for _ in range(phnum):
                ph = f.read(phentsize)
                if int.from_bytes(ph[0:4], order) == 3:  # PT_INTERP
                    return False
            return True
    except OSError:
        return False


class Box:
    def __init__(self, cfg: Config, name: str):
        self.cfg = cfg
        self.name = name
        self.dir = cfg.state / "boxes" / name
        self.root = self.dir / "root"
        self.conf_path = self.dir / "box.toml"

    @staticmethod
    def all(cfg: Config) -> list[Box]:
        d = cfg.state / "boxes"
        if not d.exists():
            return []
        return [Box(cfg, p.name) for p in sorted(d.iterdir()) if (p / "box.toml").exists()]

    @property
    def exists(self) -> bool:
        return self.conf_path.exists()

    def conf(self) -> dict:
        if not self.exists:
            raise SystemExit(f"no such box '{self.name}' (see `aq box ls`)")
        return load_toml(self.conf_path)

    @property
    def arch(self) -> Arch:
        return arches.get(self.conf()["arch"])

    # ---------------------------------------------------------------- mounts
    def mounts(self) -> list[tuple[Path, str]]:
        """Shared workspace, at the same guest paths the VMs use."""
        sh = self.cfg.shared
        return [
            (self.cfg.aports_dir, f"{HOME}/aports"),
            (sh / "packages", f"{HOME}/packages"),
            (sh / "distfiles", f"{HOME}/distfiles"),
            (sh / "ccache" / self.conf()["arch"], f"{HOME}/.ccache"),
            (sh / "files", f"{HOME}/files"),
        ]

    def guest_path(self, host: Path) -> str | None:
        for hp, guest in self.mounts():
            try:
                return str(Path(guest) / host.relative_to(Path(hp).resolve()))
            except ValueError:
                continue
        return None

    def argv(self, cmd: list[str], binds: list[tuple[Path, str, bool]] = (),
             cwd: str | None = None, env: dict[str, str] | None = None) -> list[str]:
        """bwrap command line running `cmd` inside the box as namespaced root."""
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise SystemExit("bubblewrap (bwrap) is required for `aq box`; install the 'bubblewrap' package")
        prefix = userns_prefix()
        # 32-bit x86 runs natively on x86_64: make uname(2) report i686, not the host's
        # x86_64, so configure scripts pick the right target (the personality is inherited)
        p32 = (["setarch", "i686"]
               if self.arch.name == "x86" and arches.platform.machine() == "x86_64" and shutil.which("setarch")
               else [])
        if prefix:
            a = [*p32, *prefix, bwrap]  # bwrap runs as root of the mapped user namespace
        else:
            global _warned_userns
            if not _warned_userns:
                _warned_userns = True
                print("warning: no /etc/subuid range for your user (or newuidmap missing); the box "
                      "maps only root,\n         so package() steps that chown to other users will fail.",
                      file=sys.stderr)
            a = [*p32, bwrap, "--unshare-user", "--uid", "0", "--gid", "0"]
        a += ["--unshare-pid", "--unshare-ipc", "--unshare-uts", "--hostname", self.name,
             "--share-net", "--die-with-parent",
             "--bind", str(self.root), "/",
             "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
             "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"]
        interp = binfmt_interpreter(self.arch)
        if interp:
            a += ["--ro-bind", str(interp), str(interp)]
        for host, guest in self.mounts():
            Path(host).mkdir(parents=True, exist_ok=True)
            a += ["--bind", str(host), guest]
        for host, guest, ro in binds:
            a += ["--ro-bind" if ro else "--bind", str(host), guest]
        full_env = {
            "PATH": PATH, "HOME": HOME, "USER": "root", "LOGNAME": "root",
            "TERM": os.environ.get("TERM", "xterm"), "LANG": "C.UTF-8",
            "AQ_ABUILD_FLAGS": "-F",  # abuild refuses to run as root without it
            "AQ_MAX_JOBS": str(self.cfg["box"].get("jobs", 4)),
            "PS1": f"[box {self.name}] \\w \\$ ",
        }
        full_env.update(env or {})
        a.append("--clearenv")
        for k, v in full_env.items():
            a += ["--setenv", k, v]
        a += ["--chdir", cwd or HOME]
        return a + cmd

    def run(self, cmd: list[str], check: bool = True, **kw) -> subprocess.CompletedProcess:
        return subprocess.run(self.argv(cmd, **{k: kw.pop(k) for k in ("binds", "cwd", "env") if k in kw}),
                              check=check, **kw)

    def sh(self, script: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
        return self.run(["/bin/sh", "-c", script], check=check, **kw)

    # ----------------------------------------------------------------- setup
    def refresh(self) -> None:
        """Host-side rewrite of aq-managed files (cheap; done before every entry)."""
        r = self.root
        for d in ("usr/local/bin", "etc/apk/keys", "home/dev/.abuild", "home/dev/build",
                  "home/dev/incoming", "home/dev/.cache"):
            (r / d).mkdir(parents=True, exist_ok=True)
        keyname, priv, pub = keys.abuild_key(self.cfg)
        shutil.copyfile(priv, r / "home/dev/.abuild" / keyname)
        os.chmod(r / "home/dev/.abuild" / keyname, 0o600)
        shutil.copyfile(pub, r / "home/dev/.abuild" / (keyname + ".pub"))
        shutil.copyfile(pub, r / "etc/apk/keys" / (keyname + ".pub"))
        (r / "home/dev/.abuild/abuild.conf").write_text(keys.abuild_conf(self.cfg))
        for name, body in (("aq-build", (SCRIPTS_DIR / "aq-build.sh").read_text()),
                           ("doas", DOAS_SHIM), ("sudo", DOAS_SHIM)):
            p = r / "usr/local/bin" / name
            p.write_text(body)
            os.chmod(p, 0o755)

    def create(self, arch: Arch, release: str) -> None:
        if self.exists:
            raise SystemExit(f"box '{self.name}' already exists")
        binfmt_interpreter(arch)  # fail early with the setup hint
        branch, _ = images.resolve_release(self.cfg, release)
        tarball, version = images.minirootfs(self.cfg, arch, branch)
        if self.dir.exists():
            self.remove()  # leftover of a failed create
        self.root.mkdir(parents=True)
        subprocess.run(["tar", "-xzf", str(tarball), "-C", str(self.root), "--no-same-owner"],
                       check=True)
        repos = images.repo_urls(self.cfg, branch)
        (self.root / "etc/apk/repositories").write_text("\n".join(repos) + "\n")
        self.conf_path.write_text(dump_toml({
            "name": self.name, "arch": arch.name, "branch": branch, "version": version,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }))
        self.refresh()
        pk = self.cfg["box"]["packages"] + self.cfg["packages"].get("extra", [])
        print(f"Installing the build toolchain into box {self.name} ({arch.name} {branch})...",
              file=sys.stderr, flush=True)
        try:
            self.sh("set -e; apk update -q; apk upgrade -q -a; apk add " + " ".join(pk))
        except subprocess.CalledProcessError:
            print(f"setup failed; remove with `aq box rm {self.name}`", file=sys.stderr)
            raise
        print(f"Box {self.name} ready: {arch.name} {version}", file=sys.stderr)

    def remove(self) -> None:
        # files owned by mapped subordinate ids can only be removed from inside the namespace
        prefix = userns_prefix()
        if prefix:
            subprocess.run([*prefix, "rm", "-rf", str(self.dir)], check=False)
        if self.dir.exists():
            _rmtree(self.dir)

    def size_mb(self) -> int:
        total = 0
        for dp, _, fns in os.walk(self.root):
            for fn in fns:
                try:
                    total += os.lstat(os.path.join(dp, fn)).st_size
                except OSError:
                    pass
        return total >> 20


def _rmtree(path: Path) -> None:
    """rmtree that also handles read-only directories from the rootfs."""
    def onerror(func, p, _exc):
        parent = os.path.dirname(p)
        for q in (parent, p):
            try:
                os.chmod(q, os.lstat(q).st_mode | stat.S_IWUSR | stat.S_IXUSR)
            except OSError:
                pass
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=onerror)
    else:
        shutil.rmtree(path, onerror=onerror)
