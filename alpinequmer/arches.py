"""Per-architecture QEMU profiles."""
from __future__ import annotations

import glob
import os
import platform
import shutil
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Arch:
    name: str                 # Alpine arch name
    qemu: str                 # qemu-system-* binary
    machine: str
    cpu_tcg: str
    console: str              # guest serial console device
    flavor: str               # kernel flavour used for netboot-based installs
    kvm_hosts: tuple = ()     # host machines that can run this guest with KVM
    bus: str = "pci"          # virtio transport: pci | ccw | mmio
    cloud: bool = False       # Alpine publishes a cloudinit qcow2 for this arch
    bake: str = "auto"        # default bake method; aarch64 prefers netboot (direct kernel boot, no UEFI)
    netboot_src: str = "netboot"   # netboot | iso (extract kernel from standard ISO)
    firmware: tuple = ()      # candidate -bios files for cloud-image boot
    gdb_arch: str = ""
    extra: tuple = field(default_factory=tuple)
    pkg: str = ""             # Arch Linux package providing the qemu binary
    user: str = ""            # qemu-user / binfmt_misc name for `aq box`

    def dev(self, base: str) -> str:
        """virtio device name for this transport (virtio-net -> virtio-net-pci)."""
        return f"{base}-{'device' if self.bus == 'mmio' else self.bus}"

    def kvm_ok(self) -> bool:
        return (platform.machine() in self.kvm_hosts and os.access("/dev/kvm", os.R_OK | os.W_OK))

    def qemu_path(self) -> str:
        p = shutil.which(self.qemu)
        if not p:
            raise SystemExit(f"{self.qemu} not found. Install the '{self.pkg or self.qemu}' package.")
        return p

    def find_firmware(self) -> str | None:
        for pat in self.firmware:
            hits = sorted(glob.glob(pat))
            if hits:
                return hits[0]
        return None

    def native(self) -> bool:
        """Host CPU executes this arch's binaries directly (no emulation needed)."""
        return platform.machine() in self.kvm_hosts

    def accel_args(self, cpu: str | None = None) -> list[str]:
        if self.kvm_ok():
            return ["-accel", "kvm", "-cpu", cpu or "host"]
        return ["-accel", "tcg,thread=multi", "-cpu", cpu or self.cpu_tcg]


ARCHES: dict[str, Arch] = {a.name: a for a in [
    Arch("x86_64", "qemu-system-x86_64", "q35", "max", "ttyS0", "virt",
         kvm_hosts=("x86_64",), cloud=True, gdb_arch="i386:x86-64",
         pkg="qemu-system-x86", user="x86_64"),
    Arch("x86", "qemu-system-i386", "pc", "max", "ttyS0", "lts",
         kvm_hosts=("x86_64",), gdb_arch="i386", pkg="qemu-system-x86", user="i386"),
    Arch("aarch64", "qemu-system-aarch64", "virt", "neoverse-n1", "ttyAMA0", "virt",
         kvm_hosts=("aarch64",), cloud=True, bake="netboot", gdb_arch="aarch64", user="aarch64",
         firmware=("/usr/share/edk2/aarch64/QEMU_EFI.fd", "/usr/share/edk2/aa64/QEMU_EFI.fd",
                   "/usr/share/edk2-armvirt/aarch64/QEMU_EFI.fd",
                   "/usr/share/qemu/edk2-aarch64-code.fd", "/usr/share/AAVMF/AAVMF_CODE.fd"),
         pkg="qemu-system-aarch64"),
    # armv7 netboot initramfs has no PCIe host driver, so use virtio-mmio
    Arch("armv7", "qemu-system-arm", "virt,highmem=off", "cortex-a15", "ttyAMA0", "lts",
         kvm_hosts=(), bus="mmio", gdb_arch="arm", pkg="qemu-system-arm",
         user="arm"),
    Arch("riscv64", "qemu-system-riscv64", "virt", "rv64", "ttyS0", "lts",
         netboot_src="iso", gdb_arch="riscv:rv64", extra=("-bios", "default"),
         pkg="qemu-system-riscv", user="riscv64"),
    Arch("ppc64le", "qemu-system-ppc64",
         "pseries,cap-cfpc=broken,cap-sbbc=broken,cap-ibs=broken,cap-ccf-assist=off,cap-fwnmi=off",
         "power9", "hvc0", "lts", gdb_arch="powerpc:common64", pkg="qemu-system-ppc",
         user="ppc64le"),
    Arch("s390x", "qemu-system-s390x", "s390-ccw-virtio", "max", "ttysclp0", "lts",
         bus="ccw", gdb_arch="s390:64-bit", pkg="qemu-system-s390x",
         user="s390x"),
]}

ALIASES = {"amd64": "x86_64", "arm64": "aarch64", "i386": "x86", "i686": "x86",
           "armhf": "armv7", "arm": "armv7", "ppc64el": "ppc64le", "rv64": "riscv64"}


def get(name: str) -> Arch:
    name = ALIASES.get(name, name)
    if name not in ARCHES:
        raise SystemExit(f"unknown arch '{name}'. Choose from: {', '.join(ARCHES)}")
    return ARCHES[name]
