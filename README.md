# alpinequmer (`aq`)

QEMU VMs for building and debugging Alpine Linux packages on every Alpine
architecture: x86_64, x86, aarch64, armv7, riscv64, ppc64le and s390x.
Each VM boots with the full build toolchain already installed. You can log in,
run `abuild -r`, install the result and test it right away.

Requirements: Python 3.11+ (stdlib only), `qemu-img`, the `qemu-system-*`
binaries for the arches you want, `ssh`/`scp`, `openssl`. `socat` is optional,
for a nicer serial console. edk2 firmware is only needed for
`aq bake aarch64 --method cloud`. `aq box` needs `bwrap`, `newuidmap` with a
`/etc/subuid` range, and qemu-user-static binfmt handlers for foreign arches.

```sh
./aq create dev64 --arch x86_64 --start   # first run bakes the SDK base (~5 min with KVM)
./aq ssh dev64
dev64:~$ cd aports/main/hello && abuild -r && doas apk add hello
```

## How it works

```
                     ┌──────────── host ─────────────┐
 aq bake <arch> ───► │ state/images/sdk/<rel>-<arch>/ │  golden SDK base, one per arch+release
                     │        ▲ qcow2 backing         │
 aq create <vm> ───► │ state/vms/<vm>/disk.qcow2      │  thin overlay, boots in seconds
                     │                                │
                     │ ./shared/  ──9p──► every VM    │  aports, packages, distfiles, ccache, files
                     └────────────────────────────────┘
```

* **Baking** (`aq bake ARCH`) builds a base image once per arch and release:
  * **x86_64** starts from Alpine's official `cloudinit` qcow2, configured
    through NoCloud over HTTP.
  * **Other arches** (aarch64 included) boot Alpine's netboot kernel
    diskless, install a minimal system onto the disk, and from then on boot
    that system's kernel directly, which skips UEFI firmware. riscv64 takes its
    boot files from the standard ISO. `aq bake aarch64 --method cloud` still
    uses the official aarch64 cloud image.

  Both paths run the same `sdk-setup.sh`. It installs `alpine-sdk`, gdb,
  strace, ccache, valgrind/lldb/ltrace/perf where the arch has them, and
  more. It also creates user `dev` (uid 1000, password `dev`, passwordless
  `doas`/`sudo`) and installs your SSH key and abuild signing key.
* **VMs** are thin qcow2 overlays on the current base, so rebaking never
  breaks existing VMs. On every start, `aq` connects over SSH and sets the
  hostname, 9p mounts, LAN address and root filesystem size, and installs
  the `aq-build` helper.

KVM is used where possible (x86_64 and x86 on an x86_64 host). Other arches
run under TCG emulation. Measured on a 12-thread x86_64 host with Alpine 3.24:

| arch | bake | boot to ssh |
|------|------|-------------|
| x86_64, x86 (KVM) | ~3 min | 7–21 s |
| aarch64, armv7, riscv64, ppc64le, s390x (TCG) | ~5–10 min each | 22–46 s |

Compiling under TCG is still many times slower than native. For builds, an
[`aq box`](#fast-builds-aq-box) is about twice as fast as an emulated VM and
needs no image bake.

Emulated VMs default to `cpus_tcg = 4` vCPUs (capped at half the host threads),
and abuild's `JOBS` is capped at one job per 320 MiB of free guest memory, so a
1 GiB guest doesn't run out of memory. The aarch64 CPU model defaults to
`neoverse-n1`. In a lua build benchmark it averaged 94 s against 104 s for
`max`. `cortex-a72` was faster still (87 s), but it is an ARMv8.0 core without
LSE atomics. Override per VM with `aq create --cpu` / `aq set NAME cpu MODEL`, or
per arch under `[cpu]` in `aq.toml`. `aq set NAME append "..."` adds kernel
arguments for kernel-booted VMs. `mitigations=off` gave no reliable gain.

### Architecture notes

| arch    | base built from        | boots via                | virtio | accel on x86_64 host |
|---------|------------------------|--------------------------|--------|----------------------|
| x86_64  | official cloud qcow2   | its own bootloader (BIOS)| pci    | KVM |
| aarch64 | netboot install        | host-side kernel         | pci    | TCG (`-cpu neoverse-n1`) |
| x86     | netboot install        | host-side kernel         | pci    | KVM |
| armv7   | netboot install        | host-side kernel         | mmio   | TCG |
| riscv64 | standard ISO boot files| host-side kernel (OpenSBI)| pci   | TCG |
| ppc64le | netboot install        | host-side kernel (SLOF)  | pci    | TCG |
| s390x   | netboot install        | host-side kernel         | ccw    | TCG |

* Arches with a "host-side kernel" boot the kernel and initramfs saved next to
  the base image. `linux-<flavor>` is therefore pinned in the guest, because an
  upgrade inside the guest would leave the running kernel without matching
  modules. Rebake to get a newer kernel.
* Some emulated boards have no RTC driver at boot. `aq` sets the guest clock
  on every start.
* armv7 uses virtio-mmio, because Alpine's armv7 netboot initramfs has no PCIe
  host driver.

## The shared workspace (`./shared`)

Every VM mounts the same host directories through virtio-9p
(`security_model=mapped-xattr`, so files stay owned by your user on the host):

| host                      | guest                 | purpose |
|---------------------------|-----------------------|---------|
| `shared/aports/`          | `~/aports`            | APKBUILDs (or set `[shared] aports = "~/src/aports"`) |
| `shared/packages/`        | `~/packages`          | REPODEST: built `.apk`s, `<repo>/<arch>/` |
| `shared/distfiles/`       | `~/distfiles`         | SRCDEST: source tarballs, downloaded once |
| `shared/ccache/<arch>/`   | `~/.ccache`           | per-arch compiler cache |
| `shared/files/`           | `~/files`             | anything you want visible in all VMs |

`aq build` copies the APKBUILD dir to the guest's local disk (`~/build/<repo>/<pkg>`)
and builds there. 9p is slow for compiles, and building on local disk keeps two
VMs building the same package from clashing. It then publishes the packages into
`~/packages/<repo>/<arch>/`, re-indexes and signs the repo while holding a lock,
and adds it to `/etc/apk/repositories`. All VMs use the same abuild key, so any
VM of that arch can `apk add` the result.

`--no-shared` creates a VM without these mounts. `aq build` then copies the
packages back to the host.

## Commands

```
aq bake ARCH [-r RELEASE] [--method auto|cloud|netboot] [--provision script.sh]
aq create NAME -a ARCH [-r REL] [--mem 1G] [--cpus N] [--cpu MODEL] [--disk 32G]
               [--share HOST[:GUEST[:ro]]]... [--file LOCAL:GUEST[:MODE]]... [--provision script.sh]
               [--fwd SPEC]... [--lan NAME [--lan-mode mcast|bridge] [--lan-ip IP]] [--gdb [PORT]]
               [--no-shared] [--start]
aq start|stop|restart|rm NAME          aq ls        aq info NAME [--qemu]
aq ssh NAME [-- CMD...]                aq console NAME          (Ctrl-] detaches)
aq push NAME FILE... [-d GUESTDIR]     aq pull NAME GUESTPATH [HOSTDIR]
aq build NAME DIR|repo/pkg [--debug] [--checksum] [--repo R] [-- ABUILD_ARGS]
aq install NAME PKG|FILE.apk...
aq fwd add|rm|ls NAME [SPEC] [--persist]
aq gdb NAME [--print]                  aq set NAME mem|cpus|cpu|append|gdb|lan|lan_ip VALUE
aq snapshot save|load|rm|ls NAME [TAG]
aq images [ls|pull ARCH|prune]         aq bridge-help

aq box create [NAME] -a ARCH [-r REL]  aq box ls | rm NAME
aq box shell NAME [-- CMD...]          aq box install NAME PKG|FILE.apk...
aq box build NAME DIR|repo/pkg [--debug] [--checksum] [--repo R] [-- ABUILD_ARGS]
```

### Releases (`-r`, or `[defaults] release` in `aq.toml`)

| `-r` value | Alpine branch |
|---|---|
| `edge`, `master` | edge |
| `stable`, `latest-stable` (default) | newest stable release |
| `3.24`, `v3.24`, `3.24-stable` | v3.24, newest point release |
| `3.24.4` | v3.24 |
| `aports` | whatever branch `shared/aports` has checked out (`master` → edge, `3.24-stable` → v3.24) |

Each arch+branch gets its own base image. Alpine publishes no edge cloud
images, so edge bases for x86_64/aarch64 use the netboot path.

## Workflows

**Build an aport and test it**
```sh
git clone --depth 1 https://gitlab.alpinelinux.org/alpine/aports.git shared/aports
./aq build dev64 main/zstd            # or any path to an APKBUILD dir
./aq install dev64 zstd
./aq ssh dev64 -- zstd --version
```
The VM's release must match the aports branch, or makedepends may be missing
or too old. aports `master` is edge: create the VM with `-r edge` (or
`-r aports`), or clone `-b 3.24-stable` for a v3.24 VM. `aq build` warns
when they differ.

**Your own APKBUILD from anywhere**
```sh
./aq build dev64 ~/work/mypkg --checksum   # copied in, checksums written back to your file
./aq install dev64 mypkg                   # from the local repo
./aq install dev64 ./some-other.apk        # or a host .apk file
```

**Same package, several arches**
```sh
./aq create a64 -a aarch64 --start
./aq build dev64 main/zstd && ./aq build a64 main/zstd
ls shared/packages/main/{x86_64,aarch64}/
```

**Debug a crash**
```sh
./aq build dev64 main/foo --debug          # -g -O1 plus -dbg subpackages
./aq install dev64 foo foo-dbg
./aq ssh dev64 -- gdb -batch -ex run -ex bt --args foo --crash
```
To use gdb from the host, run `gdbserver :2345 foo` in the guest, then
`aq fwd add dev64 tcp:2345:2345` and `target remote :2345` in your host gdb.

**Reset to a clean state**
```sh
./aq snapshot save dev64 clean     # works on a running VM (disk only)
...break things...
./aq snapshot load dev64 clean     # stops, restores, restarts
```

## Fast builds: `aq box`

A box is the arch's Alpine minirootfs plus `alpine-sdk`, entered with
[bubblewrap](https://github.com/containers/bubblewrap) in an unprivileged user
namespace. Foreign binaries run through the host's binfmt_misc handlers and
qemu-user-static, so only userspace instructions are emulated. Syscalls and
file I/O run natively, there is no guest kernel to boot, and no memory is
reserved up front.

```sh
sudo pacman -S qemu-user-static qemu-user-static-binfmt   # once (Arch Linux; x86/x86_64 boxes need nothing)
./aq box create a64b -a aarch64 -r edge     # ~20 s: download minirootfs, apk add alpine-sdk
./aq box build a64b community/beszel        # same options as `aq build`
./aq install a64e beszel                    # install the result in an aarch64 VM to test/debug
./aq box shell a64b                         # interactive shell (you are root inside)
```

Measured on this host (aarch64, beszel 0.21.2, a Go and npm build):

| | setup | beszel build |
|---|---|---|
| emulated VM (TCG, 2 vCPUs, JOBS=2) | ~10 min image bake | 23 min 27 s |
| `aq box` (qemu-user, JOBS=4) | 22 s | 11 min 12 s |

* **What a box shares with VMs:** a box mounts the same `shared/` directories
  at the same paths (`~/aports`, `~/packages`, `~/distfiles`, `~/.ccache`,
  `~/files`) and signs with the same abuild key. Packages it builds install in
  any VM of that arch.
* **User IDs:** root inside the box maps to you. uids/gids 1–65536 map to your
  `/etc/subuid` and `/etc/subgid` range through `newuidmap`, so `package()`
  steps that `install -o someuser` work. Without a subuid range a box maps only
  root, and such steps fail.
* **Parallel jobs:** boxes build with `abuild -F` (as root) and cap parallel
  jobs at `[box] jobs` (default 4), because they share the host's memory.
* **32-bit x86:** x86 boxes run natively under `setarch i686`, so `uname -m`
  reports `i686`.

**Which arch-specific problems a box reproduces.** A box runs the real target
binaries: the same compiler, musl, ABI and `.apk` output as a VM. Only the
kernel underneath differs.

| problem | box | VM |
|---|---|---|
| build failures: asm, intrinsics, type sizes, char signedness, endianness (s390x), compiler bugs, missing deps for that arch | same | same |
| runtime crashes and wrong output from arch code paths (SIMD, alignment) | mostly same | same |
| kernel-dependent behaviour: page size (ppc64le uses 64K, a box has 4K), `/proc/cpuinfo`, hwcaps, ioctls, io_uring, seccomp, perf | host kernel | correct |
| gdb, strace, valgrind (ptrace) | don't work | work |
| memory-ordering races that only show on real weakly-ordered hardware | no | no (needs hardware) |

Build in a box, then debug in a VM. If a `check()` fails only in a box, confirm
it with `aq build <vm> ...` before chasing it.

## Networking

* **User-mode NIC** (`eth0`, always on): SSH is forwarded to an automatically
  chosen port, starting at 10022. Forwards bind to `127.0.0.1` unless you give
  an address.
  * Spec forms: `8080:80`, `tcp:8080:80`, `udp:0.0.0.0:5353:53`, `tcp:8080:10.0.2.15:80`,
    or raw QEMU `tcp:127.0.0.1:8080-:80`.
  * `--fwd` at create time, or `aq fwd add NAME SPEC` on a running VM (live, via
    QMP `hostfwd_add`). Add `--persist` to keep it across restarts.
* **Inter-VM LAN** (`eth1`, `--lan NAME`): VMs on the same LAN name share an
  L2 segment.
  * Default `mcast` mode is QEMU socket multicast on 127.0.0.1 and needs no root.
    Each VM gets a static `10.77.<id>.<n>/24` address.
  * `--lan-mode bridge --bridge br0` uses qemu-bridge-helper instead
    (see `aq bridge-help`).
* **gdbstub**: `--gdb [PORT]` (or `aq set NAME gdb on`) exposes QEMU's
  gdbstub on 127.0.0.1. `aq gdb NAME` attaches with the right
  `set architecture`.

## Supplying files

* `--share HOST[:GUEST[:ro]]`: extra 9p mounts (default guest path `~/mnt/<name>`)
* `--file LOCAL:GUEST[:MODE]`: copied in on first start (files or dirs)
* `--provision script.sh`: run as `dev` on first start; `aq bake --provision` bakes it into the base
* `aq push` / `aq pull`: scp in either direction at any time
* `shared/files/`: always mounted in every VM

## Layout

```
aq                    entry point
aq.toml.example       configuration reference (copy to aq.toml)
alpinequmer/          python package (stdlib only)
  arches.py           per-arch QEMU profiles
  images.py           downloads, release resolution, SDK image registry
  bake.py             seed HTTP server + bake runner
  vm.py               VM lifecycle, qemu argv, ssh, per-start sync
  box.py              aq box: qemu-user + bubblewrap build environments
  net.py qmp.py       forwards/LAN, QMP client
  scripts/            guest-side shell: sdk-setup, bake wrappers, aq-sync, aq-build,
                      abuild.conf.in (shared by VMs, boxes and baked images)
state/                images, VM dirs, keys (git-ignored)
shared/               the shared workspace (git-ignored)
tests/                python -m unittest discover -s tests
```

## Development

The checks CI runs (`.github/workflows/ci.yml`) can be run locally. None of
them boot a VM; the unit tests only need `qemu-img` and `ssh-keygen`.

```sh
python3 -m unittest discover -s tests
pipx run ruff check .
shellcheck -s sh aq alpinequmer/scripts/*.sh   # guest scripts run under busybox ash
```

`state/`, `shared/` and your `aq.toml` are git-ignored, so images, VM disks,
keys and your aports checkout never get committed.
