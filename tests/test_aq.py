"""Unit tests that need no VM: run with `python3 -m unittest discover -s tests`."""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alpinequmer import arches, net  # noqa: E402
from alpinequmer.config import Config, dump_toml, load_toml, parse_size_mb  # noqa: E402


class FwdTests(unittest.TestCase):
    def test_short_forms(self):
        f = net.parse_fwd("8080:80")
        self.assertEqual(f.qemu(), "tcp:127.0.0.1:8080-:80")
        self.assertEqual(net.parse_fwd("udp:5353:53").qemu(), "udp:127.0.0.1:5353-:53")
        self.assertEqual(net.parse_fwd("tcp:0.0.0.0:2222:22").qemu(), "tcp:0.0.0.0:2222-:22")
        self.assertEqual(net.parse_fwd("tcp:8080:10.0.2.15:80").qemu(), "tcp:127.0.0.1:8080-10.0.2.15:80")

    def test_raw_qemu_roundtrip(self):
        for s in ["tcp:127.0.0.1:8080-:80", "udp:0.0.0.0:53-10.0.2.15:53"]:
            self.assertEqual(net.parse_fwd(s).qemu(), s)
            self.assertEqual(net.parse_fwd(net.parse_fwd(s).spec()).qemu(), s)

    def test_remove_key(self):
        self.assertEqual(net.parse_fwd("tcp:8080:80").remove_key(), "tcp:127.0.0.1:8080")

    def test_bad(self):
        for s in ["abc", "tcp:99999:80", "1:2:3:4:5"]:
            with self.assertRaises(SystemExit):
                net.parse_fwd(s)

    def test_lan(self):
        self.assertEqual(net.lan_id("dev"), net.lan_id("dev"))
        self.assertTrue(net.lan_subnet("dev").startswith("10.77."))
        self.assertRegex(net.lan_mac("dev", 5), r"^52:54:00:77:[0-9a-f]{2}:05$")


class ConfigTests(unittest.TestCase):
    def test_toml_roundtrip(self):
        d = {"name": "x", "cpus": 2, "shared": True, "fwd": ["tcp:127.0.0.1:1-:2"],
             "shares": [{"tag": "aq_s0", "host": "/a b", "guest": "/g", "ro": False}]}
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x.toml"
            p.write_text(dump_toml(d))
            self.assertEqual(load_toml(p), d)

    def test_sizes(self):
        self.assertEqual(parse_size_mb("1G"), 1024)
        self.assertEqual(parse_size_mb("512M"), 512)
        self.assertEqual(parse_size_mb("16GB"), 16384)


class ArgvTests(unittest.TestCase):
    """Golden-ish checks of the generated QEMU command lines for each arch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AQ_STATE"] = self.tmp.name + "/state"
        os.environ["AQ_SHARED"] = self.tmp.name + "/shared"
        self.cfg = Config(Path(self.tmp.name) / "none.toml")
        self.cfg.ensure_dirs()
        # never touch the real qemu binary path in tests
        self.p = mock.patch.object(arches.Arch, "qemu_path", lambda s: s.qemu)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()
        os.environ.pop("AQ_STATE")
        os.environ.pop("AQ_SHARED")

    def _base(self, arch, boot):
        b = self.cfg.images_dir / "sdk" / f"v3.24-{arch}" / "20260101-000000"
        b.mkdir(parents=True)
        meta = {"arch": arch, "branch": "v3.24", "version": "3.24.4", "mode": "x",
                "created": "now", "disk_mb": 64, "boot": boot,
                "cmdline": "root=/dev/vda console=X"}
        (b / "meta.json").write_text(json.dumps(meta))
        os.system(f"qemu-img create -q -f qcow2 {b}/disk.qcow2 64M")
        return b

    def _vm(self, arch, boot, **kw):
        from alpinequmer.vm import VM
        v = VM(self.cfg, f"t-{arch}")
        args = dict(release="3.24", mem="1G", cpus=2, disk=None, shares=[], lan="dev",
                    lan_mode="mcast", bridge="br0", lan_ip=None, fwds=["tcp:8080:80"], gdb=0,
                    shared=True, files=[], provision=None)
        args.update(kw)
        v.create(arches.get(arch), base=self._base(arch, boot), **args)
        return v

    def test_all_arches(self):
        for name, a in arches.ARCHES.items():
            boot = "disk" if a.cloud else "kernel"
            v = self._vm(name, boot)
            argv = v.argv()
            s = " ".join(argv)
            self.assertEqual(argv[0], a.qemu)
            self.assertIn(a.dev("virtio-blk") + ",drive=hd0", s)
            self.assertIn(a.dev("virtio-9p"), s)
            self.assertIn("hostfwd=tcp:127.0.0.1:8080-:80", s)
            self.assertIn(f"hostfwd=tcp:127.0.0.1:{v.conf()['ssh_port']}-:22", s)
            self.assertIn("mcast=230.0.0.1:", s)
            self.assertIn("-gdb tcp:127.0.0.1:", s)
            self.assertIn("mount_tag=aq_packages", s)
            self.assertIn(f"/ccache/{name},", s)
            if boot == "kernel":
                self.assertIn("-kernel", argv)
            if name == "s390x":
                self.assertNotIn("-pci", s)

    def test_lan_ips_unique(self):
        v1 = self._vm("x86_64", "disk")
        from alpinequmer.vm import VM
        v2 = VM(self.cfg, "t2")
        v2.create(arches.get("x86_64"), release="3.24", mem="1G", cpus=1, disk=None, shares=[],
                  lan="dev", lan_mode="mcast", bridge="br0", lan_ip=None, fwds=[], gdb=None,
                  shared=False, files=[], provision=None,
                  base=Path(v1.conf()["base"]))
        self.assertNotEqual(v1.conf()["lan_ip"], v2.conf()["lan_ip"])
        self.assertNotEqual(v1.conf()["ssh_port"], v2.conf()["ssh_port"])
        self.assertNotIn("aq_packages", " ".join(v2.argv()))


class ApkovlTests(unittest.TestCase):
    def test_overlay(self):
        from alpinequmer.bake import _apkovl
        data = _apkovl("http://10.0.2.2:1234", ["https://x/main"])
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            names = t.getnames()
            self.assertIn("etc/local.d/aq-bake.start", names)
            self.assertIn("etc/.default_boot_services", names)
            m = t.getmember("etc/local.d/aq-bake.start")
            self.assertEqual(m.mode & 0o777, 0o755)
            body = t.extractfile(m).read().decode()
            self.assertIn('SRV="http://10.0.2.2:1234"', body)
            self.assertTrue(t.getmember("etc/runlevels/default/local").issym())


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AQ_STATE"] = self.tmp.name
        self.cfg = Config()
        from alpinequmer import images
        self.images = images
        p = mock.patch.multiple(images, _latest_version=lambda cfg, path, fb: (
                                    "3.24.4" if path in ("latest-stable", "v3.24") else fb),
                                _branch_exists=lambda cfg, b: b != "v3.42")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.environ.pop, "AQ_STATE", None)

    def test_forms(self):
        r = self.images.resolve_release
        for spec in ("edge", "master", "EDGE"):
            self.assertEqual(r(self.cfg, spec), ("edge", "edge"))
        for spec in ("", "stable", "latest", "latest-stable"):
            self.assertEqual(r(self.cfg, spec), ("v3.24", "3.24.4"))
        for spec in ("3.24", "v3.24", "3.24-stable", "v3.24-stable"):
            self.assertEqual(r(self.cfg, spec), ("v3.24", "3.24.4"))
        self.assertEqual(r(self.cfg, "3.24.1"), ("v3.24", "3.24.1"))
        self.assertEqual(r(self.cfg, "3.23"), ("v3.23", "3.23"))

    def test_bad(self):
        for spec in ("3.42", "foo", "3", "3.24-beta"):
            with self.assertRaises(SystemExit):
                self.images.resolve_release(self.cfg, spec)

    def test_aports(self):
        bf = self.images.branch_from_git
        self.assertEqual(bf("master"), "edge")
        self.assertEqual(bf("3.24-stable"), "v3.24")
        self.assertIsNone(bf("my-feature"))
        with mock.patch.object(self.images, "aports_git_branch", return_value="3.24-stable"):
            self.assertEqual(self.images.resolve_release(self.cfg, "aports"), ("v3.24", "3.24.4"))
        with mock.patch.object(self.images, "aports_git_branch", return_value="wip"):
            with self.assertRaises(SystemExit):
                self.images.resolve_release(self.cfg, "aports")


if __name__ == "__main__":
    unittest.main()
