"""aq: Alpine package debugging VMs on any architecture."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import arches, images, net
from .config import Config
from .qmp import QMPError
from .vm import GUEST_HOME, VM


def _vm(cfg: Config, name: str) -> VM:
    v = VM(cfg, name)
    v.conf()  # raises if missing
    return v


def _need_running(v: VM) -> None:
    if not v.running:
        raise SystemExit(f"{v.name} is not running (aq start {v.name})")


# ------------------------------------------------------------------ commands
def cmd_bake(cfg, a):
    from .bake import bake
    arch = arches.get(a.arch)
    bake(cfg, arch, a.release or cfg["defaults"]["release"], method=a.method,
         provision=Path(a.provision) if a.provision else None, disk=a.disk,
         mem=a.mem, verbose=a.verbose)


def _default_cpus(cfg, arch) -> int:
    d = cfg["defaults"]
    if arch.kvm_ok():
        return int(d["cpus"])
    return max(1, min(int(d.get("cpus_tcg", 4)), (os.cpu_count() or 2) // 2))


def cmd_create(cfg, a):
    from .bake import bake
    cfg.ensure_dirs()
    arch = arches.get(a.arch)
    d = cfg["defaults"]
    release = a.release or d["release"]
    branch, _ = images.resolve_release(cfg, release)
    base = images.sdk_current(cfg, branch, arch.name)
    if base is None:
        print(f"No SDK base for {arch.name} {branch} yet; baking one first.", file=sys.stderr)
        base = bake(cfg, arch, release)
    v = VM(cfg, a.name)
    v.create(arch, release, mem=a.mem or d["mem"], cpus=a.cpus or _default_cpus(cfg, arch), disk=a.disk,
             shares=a.share, lan=a.lan, lan_mode=a.lan_mode, bridge=a.bridge, lan_ip=a.lan_ip,
             fwds=a.fwd, gdb=a.gdb, shared=not a.no_shared, files=a.file,
             provision=a.provision, base=base)
    c = v.conf()
    if a.cpu:
        c["cpu"] = a.cpu
        v.save_conf(c)
    print(f"Created {a.name}: {arch.name} {c['version']}, ssh port {c['ssh_port']}"
          + (f", lan {c['lan']} {c['lan_ip']}" if c.get("lan") else "")
          + (f", gdb :{c['gdb_port']}" if c.get("gdb_port") else ""), flush=True)
    if a.start:
        v.start()
        _hint(v)


def _hint(v: VM):
    print(f"\n  aq ssh {v.name}            # log in as dev (doas for root)")
    print(f"  aq build {v.name} <APKBUILD dir>")


def cmd_start(cfg, a):
    v = _vm(cfg, a.name)
    v.start(wait=not a.no_wait)
    if not a.no_wait:
        _hint(v)


def cmd_stop(cfg, a):
    for n in a.names:
        _vm(cfg, n).stop(force=a.force)


def cmd_restart(cfg, a):
    v = _vm(cfg, a.name)
    v.stop()
    v.start()


def cmd_rm(cfg, a):
    for n in a.names:
        v = _vm(cfg, n)
        if v.running and not a.force:
            raise SystemExit(f"{n} is running; stop it first or pass -f")
        v.remove()
        print(f"Removed {n}")


def cmd_ls(cfg, a):
    rows = [("NAME", "ARCH", "VERSION", "STATE", "SSH", "LAN", "FORWARDS")]
    for v in VM.all(cfg):
        c = v.conf()
        fw = c.get("fwd", []) + v.state().get("fwd_runtime", [])
        fws = ",".join(str(net.parse_fwd(f)).replace("127.0.0.1:", "") for f in fw)
        rows.append((v.name, c["arch"], c["version"], "running" if v.running else "stopped",
                     str(c["ssh_port"]), f"{c['lan']} {c['lan_ip']}" if c.get("lan") else "-",
                     fws or "-"))
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(x.ljust(w[i]) for i, x in enumerate(r)).rstrip())


def cmd_info(cfg, a):
    v = _vm(cfg, a.name)
    c = v.conf()
    print(f"name      {v.name}  ({'running' if v.running else 'stopped'})")
    print(f"arch      {c['arch']}  ({'kvm' if v.arch.kvm_ok() else 'tcg'})")
    print(f"release   {c['version']}  base {c['base']}")
    print(f"resources {c['mem']} RAM, {c['cpus']} cpus, {c['disk_mb']} MiB disk")
    print(f"ssh       {shlex.join(v.ssh_argv())}")
    if c.get("gdb_port"):
        print(f"gdbstub   127.0.0.1:{c['gdb_port']}")
    if c.get("lan"):
        print(f"lan       {c['lan']} ({c.get('lan_mode')}) {c['lan_ip']}")
    for f in c.get("fwd", []):
        print(f"fwd       {net.parse_fwd(f)}  (persistent)")
    for f in v.state().get("fwd_runtime", []):
        print(f"fwd       {net.parse_fwd(f)}  (runtime)")
    for m in v.mounts():
        print(f"share     {m['host']} -> {m['guest']}{' (ro)' if m.get('ro') else ''}")
    print(f"dir       {v.dir}")
    if a.qemu:
        print("\n" + shlex.join(v.argv()))


def cmd_ssh(cfg, a):
    v = _vm(cfg, a.name)
    _need_running(v)
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    # like ssh(1): extra args are joined with spaces and run by the remote shell
    argv = v.ssh_argv(" ".join(cmd) if cmd else None, tty=None if cmd else True)
    os.execvp(argv[0], argv)


def cmd_console(cfg, a):
    v = _vm(cfg, a.name)
    _need_running(v)
    sock = v.sock("serial.sock")
    print("Serial console (login dev/dev or root via doas). Ctrl-] to detach.", file=sys.stderr)
    if shutil.which("socat"):
        os.execvp("socat", ["socat", "-,raw,echo=0,escape=0x1d", f"UNIX-CONNECT:{sock}"])
    _console_relay(sock)


def _console_relay(sock: Path):
    import select
    import socket
    import termios
    import tty
    s = socket.socket(socket.AF_UNIX)
    s.connect(str(sock))
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            r, _, _ = select.select([fd, s], [], [])
            if fd in r:
                data = os.read(fd, 1024)
                if b"\x1d" in data:
                    break
                s.sendall(data)
            if s in r:
                data = s.recv(4096)
                if not data:
                    break
                os.write(sys.stdout.fileno(), data)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def cmd_fwd(cfg, a):
    v = _vm(cfg, a.name)
    c = v.conf()
    st = v.state()
    rt = st.setdefault("fwd_runtime", [])
    if a.op == "ls":
        print(f"tcp:127.0.0.1:{c['ssh_port']}->22  (ssh)")
        for f in c.get("fwd", []):
            print(f"{net.parse_fwd(f)}  (persistent)")
        for f in rt:
            print(f"{net.parse_fwd(f)}  (runtime)")
        if v.running:
            with v.qmp() as q:
                live = q.hmp("info usernet")
            if a.verbose:
                print("\n" + live)
        return
    if not a.spec:
        raise SystemExit("fwd add/rm needs a spec, e.g. tcp:8080:80")
    f = net.parse_fwd(a.spec)
    if a.op == "add":
        if not v.running and not a.persist:
            raise SystemExit(f"{v.name} is not running; use --persist to save it for next start")
        if v.running:
            if f.host_addr in ("127.0.0.1", "0.0.0.0") and not net.port_free(f.host_port, f.host_addr, f.proto):
                raise SystemExit(f"host port {f.host_port}/{f.proto} is already in use")
            with v.qmp() as q:
                out = q.hmp(f"hostfwd_add n0 {f.qemu()}")
            if out.strip():
                raise SystemExit(f"qemu: {out.strip()}")
        if a.persist:
            c["fwd"] = [x for x in c.get("fwd", []) if net.parse_fwd(x).remove_key() != f.remove_key()]
            c["fwd"].append(f.spec())
            v.save_conf(c)
        else:
            rt[:] = [x for x in rt if net.parse_fwd(x).remove_key() != f.remove_key()] + [f.spec()]
            v.save_state(st)
        print(f"added {f}" + ("  (persistent)" if a.persist else ""))
    elif a.op == "rm":
        if v.running:
            with v.qmp() as q:
                out = q.hmp(f"hostfwd_remove n0 {f.remove_key()}")
            if out.strip() and "removed" not in out:
                print(f"qemu: {out.strip()}", file=sys.stderr)
        rt[:] = [x for x in rt if net.parse_fwd(x).remove_key() != f.remove_key()]
        v.save_state(st)
        before = len(c.get("fwd", []))
        c["fwd"] = [x for x in c.get("fwd", []) if net.parse_fwd(x).remove_key() != f.remove_key()]
        if len(c["fwd"]) != before:
            v.save_conf(c)
        print(f"removed {f.remove_key()}")


def cmd_gdb(cfg, a):
    v = _vm(cfg, a.name)
    c = v.conf()
    if not c.get("gdb_port"):
        raise SystemExit(f"{v.name} has no gdbstub; recreate with --gdb, or run `aq set {v.name} gdb on` "
                         "then restart")
    gdb = shutil.which("gdb-multiarch") or shutil.which("gdb") or "gdb"
    argv = [gdb, "-q", "-ex", f"set architecture {v.arch.gdb_arch}",
            "-ex", f"target remote 127.0.0.1:{c['gdb_port']}"] + (a.args or [])
    print(shlex.join(argv), file=sys.stderr)
    if not a.print:
        _need_running(v)
        os.execvp(argv[0], argv)


def cmd_set(cfg, a):
    """Change mem/cpus/gdb/lan settings (applied at next start)."""
    v = _vm(cfg, a.name)
    c = v.conf()
    k, val = a.key, a.value
    if k in ("mem",):
        c["mem"] = val
    elif k == "cpus":
        c["cpus"] = int(val)
    elif k == "append":
        c["append"] = "" if val in ("none", "off") else val
    elif k == "cpu":
        if val in ("default", ""):
            c.pop("cpu", None)
        else:
            c["cpu"] = val
    elif k == "gdb":
        if val in ("off", "0", "no"):
            c["gdb_port"] = 0
        else:
            taken = {x.conf().get("gdb_port") for x in VM.all(cfg)}
            c["gdb_port"] = int(val) if val.isdigit() else net.alloc_port(11234, taken)
    elif k == "lan":
        c["lan"] = "" if val in ("off", "none") else val
        if c["lan"]:
            used = {x.conf().get("lan_ip", "").split("/")[0] for x in VM.all(cfg)
                    if x.name != v.name and x.conf().get("lan") == val}
            sub = net.lan_subnet(val)
            c["lan_ip"] = f"{sub}.{next(h for h in range(2, 255) if f'{sub}.{h}' not in used)}/24"
    elif k == "lan_ip":
        c["lan_ip"] = val if "/" in val else val + "/24"
    else:
        raise SystemExit("settable keys: mem, cpus, cpu, append, gdb, lan, lan_ip")
    v.save_conf(c)
    print(f"{v.name}: {k} = {val}" + ("  (restart to apply)" if v.running else ""))


def _guest_path(cfg: Config, v: VM, host: Path) -> str | None:
    """Map a host path to its guest path through the VM's 9p shares, if shared."""
    for m in v.mounts():
        hp = Path(m["host"]).resolve()
        try:
            rel = host.relative_to(hp)
        except ValueError:
            continue
        return str(Path(m["guest"]) / rel)
    return None


def _split_build_opts(a):
    """Our flags may also appear after PATH; everything after `--` goes to abuild."""
    rest = list(a.abuild_args or [])
    extra = []
    while rest:
        x = rest.pop(0)
        if x == "--":
            extra = rest
            break
        if x == "--debug":
            a.debug = True
        elif x == "--checksum":
            a.checksum = True
        elif x == "--repo" and rest:
            a.repo = rest.pop(0)
        else:
            extra = [x] + rest
            break
    a.abuild_args = extra


def _resolve_src(cfg, path: str) -> Path:
    """An APKBUILD dir: a host path, or repo/pkg relative to the aports tree."""
    src = Path(os.path.expanduser(path)).resolve()
    if (src / "APKBUILD").exists():
        return src
    alt = cfg.aports_dir / path
    if (alt / "APKBUILD").exists():
        return alt.resolve()
    raise SystemExit(f"no APKBUILD in {src}")


def _in_aports(cfg, src: Path) -> bool:
    return src.is_relative_to(cfg.aports_dir.resolve())


def _warn_branch(cfg, src: Path, branch: str, who: str, flag: str = "-r") -> None:
    """Warn when an aport comes from a checkout of a different Alpine branch."""
    if not _in_aports(cfg, src):
        return
    gb = images.aports_git_branch(cfg)
    want = images.branch_from_git(gb)
    if want and want != branch:
        hint = "edge" if want == "edge" else want[1:]
        other = branch[1:] + "-stable" if branch != "edge" else "master"
        print(f"warning: aports is on {gb} ({want}) but {who} runs {branch}; "
              f"dependencies may be missing or too old.\n"
              f"         Use one created with {flag} {hint} (or {flag} aports), or check out {other}.",
              file=sys.stderr, flush=True)


def _aq_build_args(a, repo: str, guest: str) -> list[str]:
    args = ["aq-build", "--repo", repo]
    if a.debug:
        args.append("--debug")
    if a.checksum:
        args.append("--checksum")
    args.append(guest)
    if a.abuild_args:
        args += ["--", *a.abuild_args]
    return args


def cmd_build(cfg, a):
    _split_build_opts(a)
    v = _vm(cfg, a.name)
    _need_running(v)
    c = v.conf()
    src = _resolve_src(cfg, a.path)
    guest = _guest_path(cfg, v, src)
    pushed = guest is None
    repo = a.repo
    if pushed:
        guest = f"{GUEST_HOME}/incoming/{src.name}"
        v.run(f"rm -rf {shlex.quote(guest)} && mkdir -p {GUEST_HOME}/incoming")
        v.scp([str(src)], f"{GUEST_HOME}/incoming/", to_guest=True)
        repo = repo or "custom"
    elif not repo:
        repo = src.parent.name if _in_aports(cfg, src) else "custom"
    _warn_branch(cfg, src, c["branch"], v.name)
    args = _aq_build_args(a, repo, guest)
    r = subprocess.run(v.ssh_argv(shlex.join(args), tty=sys.stdout.isatty()))
    if r.returncode != 0:
        raise SystemExit(r.returncode)
    if pushed and a.checksum:
        v.scp([f"{guest}/APKBUILD"], str(src / "APKBUILD"), to_guest=False)
    if not c.get("shared", True):
        dest = cfg.shared / "packages" / repo / v.arch.name
        dest.mkdir(parents=True, exist_ok=True)
        v.scp([f"{GUEST_HOME}/packages/{repo}/{v.arch.name}/*.apk"], str(dest), to_guest=False)
    print(f"\nPackages on host: {cfg.shared / 'packages' / repo / v.arch.name}")
    print(f"Install with:     aq install {v.name} <pkgname>")


def cmd_install(cfg, a):
    v = _vm(cfg, a.name)
    _need_running(v)
    local = [p for p in a.pkgs if p.endswith(".apk") and Path(p).exists()]
    names = [p for p in a.pkgs if p not in local]
    targets = list(names)
    if local:
        v.run("rm -rf /tmp/aq-install && mkdir -p /tmp/aq-install")
        v.scp([str(Path(p).resolve()) for p in local], "/tmp/aq-install/", to_guest=True)
        targets += [f"/tmp/aq-install/{Path(p).name}" for p in local]
    cmd = "aq-build --repos && doas apk update -q; doas apk add " + " ".join(shlex.quote(t) for t in targets)
    if a.reinstall:
        cmd = cmd.replace("apk add", "apk fix --reinstall" if not local else "apk add --force-overwrite")
    r = subprocess.run(v.ssh_argv(cmd, tty=sys.stdout.isatty()))
    raise SystemExit(r.returncode)


def cmd_push(cfg, a):
    v = _vm(cfg, a.name)
    _need_running(v)
    dst = a.dest or f"{GUEST_HOME}/"
    v.scp([str(Path(os.path.expanduser(p)).resolve()) for p in a.paths], dst, to_guest=True)
    print(f"pushed {len(a.paths)} item(s) to {v.name}:{dst}")


def cmd_pull(cfg, a):
    v = _vm(cfg, a.name)
    _need_running(v)
    v.scp([a.path], a.dest or ".", to_guest=False)


def cmd_snapshot(cfg, a):
    v = _vm(cfg, a.name)
    disk = str(v.dir / "disk.qcow2")
    qimg = shutil.which("qemu-img") or "qemu-img"
    if a.op == "ls":
        info = json.loads(subprocess.run([qimg, "info", "-U", "--output=json", disk],
                                         capture_output=True, text=True, check=True).stdout)
        for s in info.get("snapshots", []):
            t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.get("date-sec", 0)))
            print(f"{s['name']:20} {t}  vm-size={s.get('vm-state-size', 0)}")
        return
    if not a.tag:
        raise SystemExit("snapshot needs a tag")
    if a.op == "save":
        if v.running:
            v.run("sync", check=False)
            with v.qmp() as q:
                q.cmd("blockdev-snapshot-internal-sync", device="hd0", name=a.tag)
        else:
            subprocess.run([qimg, "snapshot", "-c", a.tag, disk], check=True)
        print(f"saved snapshot '{a.tag}' (disk only)")
    elif a.op == "load":
        was = v.running
        if was:
            print(f"stopping {v.name} to restore...", file=sys.stderr)
            v.stop()
        subprocess.run([qimg, "snapshot", "-a", a.tag, disk], check=True)
        print(f"restored {a.tag!r}", flush=True)
        if was or a.start:
            v.start()
    elif a.op == "rm":
        if v.running:
            with v.qmp() as q:
                q.cmd("blockdev-snapshot-delete-internal-sync", device="hd0", name=a.tag)
        else:
            subprocess.run([qimg, "snapshot", "-d", a.tag, disk], check=True)
        print(f"deleted '{a.tag}'")


def cmd_images(cfg, a):
    cfg.ensure_dirs()
    if a.op == "pull":
        if not a.arch:
            raise SystemExit("images pull needs an arch")
        arch = arches.get(a.arch)
        branch, _ = images.resolve_release(cfg, a.release or cfg["defaults"]["release"])
        p = images.cloud_image(cfg, arch, branch)
        if p:
            print(p)
        else:
            for f in images.netboot_files(cfg, arch, branch, refresh=a.refresh).values():
                print(f)
        return
    used = {str(Path(v.conf()["base"]).resolve()) for v in VM.all(cfg)}
    if a.op == "ls":
        for b in images.sdk_all(cfg):
            m = images.sdk_meta(b)
            cur = images.sdk_current(cfg, m["branch"], m["arch"]) == b.resolve()
            users = [v.name for v in VM.all(cfg) if Path(v.conf()["base"]).resolve() == b.resolve()]
            size = sum(f.stat().st_size for f in b.iterdir()) >> 20
            print(f"sdk  {m['arch']:8} {m['version']:8} {m['created']}  {m['mode']:7} {size:6} MiB"
                  f"{'  current' if cur else ''}{'  used by ' + ','.join(users) if users else ''}")
        for p in sorted((cfg.images_dir / "cloud").glob("*.qcow2")):
            print(f"cloud {p.name}  {p.stat().st_size >> 20} MiB")
        for p in sorted((cfg.images_dir / "netboot").glob("*")):
            print(f"netboot {p.name}")
        return
    if a.op == "prune":
        for b in images.sdk_all(cfg):
            m = images.sdk_meta(b)
            cur = images.sdk_current(cfg, m["branch"], m["arch"])
            if str(b.resolve()) in used or (cur and cur == b.resolve()):
                continue
            print(f"removing {b}")
            if not a.dry_run:
                shutil.rmtree(b)
        for t in (cfg.images_dir / "sdk").glob("*/*.tmp"):
            print(f"removing failed bake {t}")
            if not a.dry_run:
                shutil.rmtree(t)


def cmd_lan_bridge_help(cfg, a):
    print("Bridge mode uses qemu-bridge-helper. One-time root setup (example br0):\n"
          "  sudo ip link add br0 type bridge && sudo ip addr add 10.78.0.1/24 dev br0 && sudo ip link set br0 up\n"
          "  echo 'allow br0' | sudo tee -a /etc/qemu/bridge.conf\n"
          "  sudo chmod u+s /usr/lib/qemu/qemu-bridge-helper   # if not already setuid\n"
          "Then: aq create NAME --lan mynet --lan-mode bridge --bridge br0 --lan-ip 10.78.0.10")

# ---------------------------------------------------------------------- box
def _box(cfg, name: str):
    from .box import Box
    b = Box(cfg, name)
    b.conf()  # raises if missing
    return b


def cmd_box_create(cfg, a):
    from .box import Box
    cfg.ensure_dirs()
    arch = arches.get(a.arch)
    release = a.release or cfg["defaults"]["release"]
    branch, _ = images.resolve_release(cfg, release)
    Box(cfg, a.name or f"{arch.name}-{branch}").create(arch, release)


def cmd_box_shell(cfg, a):
    b = _box(cfg, a.name)
    b.refresh()
    cmd = ["/bin/sh", "-c", " ".join(a.cmd)] if a.cmd else ["/bin/sh", "-l"]
    argv = b.argv(cmd, cwd=a.cwd)
    os.execvp(argv[0], argv)


def cmd_box_build(cfg, a):
    from .box import HOME
    _split_build_opts(a)
    b = _box(cfg, a.name)
    b.refresh()
    c = b.conf()
    src = _resolve_src(cfg, a.path)
    guest = b.guest_path(src)
    binds = []
    repo = a.repo
    if guest is None:  # outside the shared workspace: bind it in (rw, for --checksum)
        guest = f"{HOME}/incoming/{src.name}"
        binds.append((src, guest, False))
        repo = repo or "custom"
    elif not repo:
        repo = src.parent.name if _in_aports(cfg, src) else "custom"
    _warn_branch(cfg, src, c["branch"], f"box {b.name}", flag="aq box create -r")
    r = b.run(_aq_build_args(a, repo, guest), check=False, binds=binds)
    if r.returncode != 0:
        print(f"\nBuild failed in box {b.name}. If it failed in check(), the failure may come from "
              f"qemu-user\n(host kernel, no ptrace); confirm with `aq build <{b.arch.name} vm> {a.path}`.",
              file=sys.stderr)
        raise SystemExit(r.returncode)
    print(f"\nPackages on host: {cfg.shared / 'packages' / repo / b.arch.name}")
    print(f"Install in a VM:  aq install <{b.arch.name} vm> <pkgname>")


def cmd_box_install(cfg, a):
    b = _box(cfg, a.name)
    b.refresh()
    binds, targets = [], []
    for p in a.pkgs:
        if p.endswith(".apk") and Path(p).exists():
            g = f"/tmp/aq-install-{Path(p).name}"
            binds.append((Path(p).resolve(), g, True))
            targets.append(g)
        else:
            targets.append(p)
    script = "aq-build --repos && apk update -q; apk add " + " ".join(shlex.quote(t) for t in targets)
    r = b.sh(script, check=False, binds=binds)
    raise SystemExit(r.returncode)


def cmd_box_ls(cfg, a):
    from .box import Box
    rows = [("NAME", "ARCH", "VERSION", "SIZE")]
    for b in Box.all(cfg):
        c = b.conf()
        rows.append((b.name, c["arch"], c["version"], f"{b.size_mb()}M"))
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(x.ljust(w[i]) for i, x in enumerate(r)).rstrip())


def cmd_box_rm(cfg, a):
    b = _box(cfg, a.name)
    b.remove()
    print(f"removed box {a.name}")



# -------------------------------------------------------------------- parser
RELEASE_HELP = ("edge, stable, 3.24, 3.24-stable, 3.24.4, or aports (match the aports checkout); "
                "default from aq.toml (latest-stable)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aq", description=__doc__)
    sp = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, help, **kw):
        s = sp.add_parser(name, help=help, description=help, **kw)
        s.set_defaults(fn=fn)
        return s

    s = add("bake", cmd_bake, "build (or refresh) the golden SDK base image for an arch")
    s.add_argument("arch")
    s.add_argument("-r", "--release", help=RELEASE_HELP)
    s.add_argument("--method", choices=["auto", "cloud", "netboot"], default="auto")
    s.add_argument("--provision", help="extra script run as dev at the end of baking")
    s.add_argument("--disk", help="base disk size (default 16G)")
    s.add_argument("--mem", default="1536M")
    s.add_argument("-v", "--verbose", action="store_true", help="show the serial console")

    s = add("create", cmd_create, "create a VM (bakes the SDK base first if needed)")
    s.add_argument("name")
    s.add_argument("-a", "--arch", default="x86_64", help=f"one of {', '.join(arches.ARCHES)}")
    s.add_argument("-r", "--release", help=RELEASE_HELP)
    s.add_argument("--mem")
    s.add_argument("--cpus", type=int)
    s.add_argument("--cpu", help="QEMU -cpu model (emulated arches), e.g. neoverse-n1")
    s.add_argument("--disk", help="grow disk beyond the base size, e.g. 32G")
    s.add_argument("--share", action="append", default=[], metavar="HOST[:GUEST[:ro]]")
    s.add_argument("--no-shared", action="store_true", help="don't mount the shared workspace")
    s.add_argument("--file", action="append", default=[], metavar="LOCAL:GUEST[:MODE]",
                   help="copy a file/dir into the guest on first start")
    s.add_argument("--provision", help="script run as dev on first start")
    s.add_argument("--fwd", action="append", default=[], metavar="SPEC",
                   help="port forward, e.g. tcp:8080:80 or udp:0.0.0.0:5353:53")
    s.add_argument("--lan", help="join an inter-VM network by name")
    s.add_argument("--lan-mode", choices=["mcast", "bridge"], default="mcast")
    s.add_argument("--bridge", default="br0")
    s.add_argument("--lan-ip", help="static LAN address (default auto 10.77.x.y/24)")
    s.add_argument("--gdb", nargs="?", type=int, const=0, help="enable QEMU gdbstub [port]")
    s.add_argument("--start", action="store_true", help="start right away")

    s = add("start", cmd_start, "start a VM and wait for ssh")
    s.add_argument("name")
    s.add_argument("--no-wait", action="store_true")
    s = add("stop", cmd_stop, "shut a VM down (ACPI, then force)")
    s.add_argument("names", nargs="+")
    s.add_argument("-f", "--force", action="store_true")
    s = add("restart", cmd_restart, "stop + start")
    s.add_argument("name")
    s = add("rm", cmd_rm, "delete a VM")
    s.add_argument("names", nargs="+")
    s.add_argument("-f", "--force", action="store_true")
    add("ls", cmd_ls, "list VMs")
    s = add("info", cmd_info, "show VM details")
    s.add_argument("name")
    s.add_argument("--qemu", action="store_true", help="also print the qemu command line")
    s = add("set", cmd_set, "change mem/cpus/cpu/gdb/lan/lan_ip (next start)")
    s.add_argument("name")
    s.add_argument("key")
    s.add_argument("value")

    s = add("ssh", cmd_ssh, "ssh into a VM as dev, or run a command")
    s.add_argument("name")
    s.add_argument("cmd", nargs=argparse.REMAINDER)
    s = add("console", cmd_console, "attach to the serial console (Ctrl-] detaches)")
    s.add_argument("name")
    s = add("push", cmd_push, "copy host files into the guest")
    s.add_argument("name")
    s.add_argument("paths", nargs="+")
    s.add_argument("-d", "--dest", help=f"guest directory (default {GUEST_HOME}/)")
    s = add("pull", cmd_pull, "copy a guest path to the host")
    s.add_argument("name")
    s.add_argument("path")
    s.add_argument("dest", nargs="?")

    s = add("build", cmd_build, "build an APKBUILD dir (aports path or anywhere) in the VM")
    s.add_argument("name")
    s.add_argument("path", help="APKBUILD dir, or repo/pkg inside the aports tree")
    s.add_argument("--repo", help="target repo name (default: parent dir name, or 'custom')")
    s.add_argument("--debug", action="store_true", help="-g -O1 and -dbg subpackages")
    s.add_argument("--checksum", action="store_true", help="run abuild checksum first and write back")
    s.add_argument("abuild_args", nargs=argparse.REMAINDER)
    s = add("install", cmd_install, "apk add packages (local repo names or host .apk files)")
    s.add_argument("name")
    s.add_argument("pkgs", nargs="+")
    s.add_argument("--reinstall", action="store_true")

    s = add("fwd", cmd_fwd, "manage port forwards (live via QMP)")
    s.add_argument("op", choices=["add", "rm", "ls"])
    s.add_argument("name")
    s.add_argument("spec", nargs="?")
    s.add_argument("--persist", action="store_true", help="save in vm.toml for future starts")
    s.add_argument("-v", "--verbose", action="store_true")
    s = add("gdb", cmd_gdb, "attach gdb to the QEMU gdbstub")
    s.add_argument("name")
    s.add_argument("--print", action="store_true", help="only print the command")
    s.add_argument("args", nargs=argparse.REMAINDER)
    add("bridge-help", cmd_lan_bridge_help, "how to set up bridge-mode LANs")

    s = add("snapshot", cmd_snapshot, "disk snapshots: save (live ok), load, rm, ls")
    s.add_argument("op", choices=["save", "load", "rm", "ls"])
    s.add_argument("name")
    s.add_argument("tag", nargs="?")
    s.add_argument("--start", action="store_true")

    s = add("box", None, "fast qemu-user build environments (see README: aq box)")
    bsp = s.add_subparsers(dest="bcmd", required=True, metavar="BOXCMD")

    def badd(name, fn, help):
        x = bsp.add_parser(name, help=help, description=help)
        x.set_defaults(fn=fn)
        return x

    x = badd("create", cmd_box_create, "create a box: Alpine minirootfs + build toolchain")
    x.add_argument("name", nargs="?", help="default: <arch>-<branch>")
    x.add_argument("-a", "--arch", default="aarch64", help=f"one of {', '.join(arches.ARCHES)}")
    x.add_argument("-r", "--release", help=RELEASE_HELP)
    x = badd("shell", cmd_box_shell, "open a shell (or run CMD) in a box")
    x.add_argument("--cwd", help="working directory inside the box (default /home/dev)")
    x.add_argument("name")
    x.add_argument("cmd", nargs=argparse.REMAINDER)
    x = badd("build", cmd_box_build, "build an APKBUILD dir in a box and publish to shared/packages")
    x.add_argument("name")
    x.add_argument("path")
    x.add_argument("--debug", action="store_true")
    x.add_argument("--checksum", action="store_true")
    x.add_argument("--repo")
    x.add_argument("abuild_args", nargs=argparse.REMAINDER)
    x = badd("install", cmd_box_install, "apk add packages (or host .apk files) in a box")
    x.add_argument("name")
    x.add_argument("pkgs", nargs="+")
    badd("ls", cmd_box_ls, "list boxes")
    x = badd("rm", cmd_box_rm, "delete a box")
    x.add_argument("name")

    s = add("images", cmd_images, "list / download / prune cached images")
    s.add_argument("op", choices=["ls", "pull", "prune"], nargs="?", default="ls")
    s.add_argument("arch", nargs="?")
    s.add_argument("-r", "--release", help=RELEASE_HELP)
    s.add_argument("--refresh", action="store_true")
    s.add_argument("-n", "--dry-run", action="store_true")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    cfg = Config()
    try:
        a.fn(cfg, a)
    except QMPError as e:
        raise SystemExit(f"qmp: {e}")
    except subprocess.CalledProcessError as e:
        raise SystemExit(e.returncode or 1)
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
