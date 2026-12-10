# -*- coding: utf-8 -*-
"""A4-P4 read-only idmapped views (deploy/a4/a4_views.py): source-level tests. TEST_ONLY; no real mount is made.

mount(8) and /proc/self/mountinfo are stand-ins here; the real mounts, the service identity and the sandbox are covered
by deploy/dev/a4/a4_views_validation.py on a systemd host. These tests pin the fail-closed rules: a source must be the
writer's real directory, every view is made private and verified before the service may start, and anything mounted
is removed when a check fails (including the plain bind util-linux leaves when attaching the idmapping fails).
"""
import errno
import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
A4 = HERE.parent.parent.parent / "deploy" / "a4"
posix_only = unittest.skipUnless(os.name == "posix", "the helper uses pwd/grp and runs as root on Linux")


def load():
    spec = importlib.util.spec_from_file_location("a4_views", A4 / "a4_views.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@posix_only
class Views(unittest.TestCase):
    def setUp(self):
        self.v = load()
        self.tmp = Path(tempfile.mkdtemp())
        self.src = self.tmp / "memories"
        self.src.mkdir()
        self.root = self.tmp / "views"
        self.me = os.getuid()
        self.mounted = {}          # mount point -> options, the fake mount table
        self.calls = []

    def tearDown(self):
        for p in sorted(self.tmp.rglob("*"), reverse=True):
            p.rmdir() if p.is_dir() and not p.is_symlink() else p.unlink()
        self.tmp.rmdir()

    def fake_run(self, opts, rc=0, private_takes=True):
        def run(cmd, **kw):
            self.calls.append(cmd)
            if cmd[0] == self.v.MOUNT and cmd[1] == "--make-private":
                if private_takes:
                    self.mounted[cmd[-1]] = {o for o in self.mounted[cmd[-1]] if not o.startswith(("shared:", "master:"))}
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0] == self.v.MOUNT:
                self.mounted[cmd[-1]] = set(opts) | {"shared:1"}   # a bind of a dir on the shared / joins its group
                return subprocess.CompletedProcess(cmd, rc, "", "" if rc == 0 else "failed to attach idmapping")
            self.mounted.pop(cmd[-1], None)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return run

    def mount(self, opts=("ro", "relatime", "idmapped"), rc=0, owner=None, probe_errno=errno.EROFS, src=None,
              private_takes=True):
        real_open = os.open

        def fake_open(path, flags, mode=0o777, **kw):
            if str(path).endswith(".a4-views-write-probe"):
                if probe_errno is None:
                    return real_open(path, flags, mode)
                raise OSError(probe_errno, os.strerror(probe_errno))
            return real_open(path, flags, mode, **kw)
        st = os.stat(self.src)
        view_stat = os.stat_result((st.st_mode, 0, 0, 0, owner if owner is not None else 995, 986, 0, 0, 0, 0))
        real_stat = os.stat

        def fake_stat(p, *a, **kw):
            return view_stat if str(p) in self.mounted else real_stat(p, *a, **kw)
        ids = {"lilith": (self.me, os.getgid()), "lilith-core": (995, 986)}
        with mock.patch.object(self.v.os, "geteuid", return_value=0), \
                mock.patch.object(self.v, "_ids", side_effect=lambda u: ids[u]), \
                mock.patch.object(self.v, "_root_dir", side_effect=lambda r: r.mkdir(exist_ok=True)), \
                mock.patch.object(self.v, "_mountinfo", side_effect=lambda: dict(self.mounted)), \
                mock.patch.object(self.v.subprocess, "run", side_effect=self.fake_run(opts, rc, private_takes)), \
                mock.patch.object(self.v.os, "open", side_effect=fake_open), \
                mock.patch.object(self.v.os, "stat", side_effect=fake_stat):
            return self.v.mount("lilith", "lilith-core", [f"memories={src or self.src}"], self.root)

    def test_a_verified_view_is_read_only_idmapped_and_maps_only_the_writer(self):
        out = self.mount()
        self.assertEqual(out["mounted"], {"memories": str(self.root / "memories")})
        mount_cmd = next(c for c in self.calls if c[0] == self.v.MOUNT)
        self.assertEqual(mount_cmd[:3], [self.v.MOUNT, "--bind", "-o"])      # --bind: not recursive (no --rbind)
        self.assertEqual(mount_cmd[3], f"ro,X-mount.idmap=u:{self.me}:995:1 g:{os.getgid()}:986:1")
        self.assertEqual(mount_cmd[4:], [str(self.src), str(self.root / "memories")])

    def test_each_view_is_made_private_so_later_mounts_under_a_source_never_propagate_into_it(self):
        self.mount()
        point = str(self.root / "memories")
        mounts = [c for c in self.calls if c[0] == self.v.MOUNT]
        self.assertEqual(mounts[1], [self.v.MOUNT, "--make-private", point])
        self.assertEqual(self.mounted[point], {"ro", "relatime", "idmapped"})

    def test_a_view_that_stays_shared_is_refused_and_removed(self):
        with self.assertRaises(self.v.ViewError):
            self.mount(private_takes=False)
        self.assertEqual(self.mounted, {})
        self.assertFalse((self.root / "memories").exists())

    def test_a_plain_bind_left_by_a_failed_idmapping_is_removed_and_refused(self):
        with self.assertRaises(self.v.ViewError):
            self.mount(opts=("ro", "relatime"))
        self.assertEqual(self.mounted, {})
        self.assertFalse((self.root / "memories").exists())

    def test_mount_failure_refuses_and_leaves_nothing(self):
        with self.assertRaises(self.v.ViewError):
            self.mount(rc=32)
        self.assertEqual(self.mounted, {})

    def test_a_writable_view_is_refused(self):
        for opts in (("rw", "idmapped"),):
            with self.assertRaises(self.v.ViewError):
                self.mount(opts=opts)
        with self.assertRaises(self.v.ViewError):
            self.mount(probe_errno=None)
        self.assertEqual(self.mounted, {})

    def test_a_view_not_owned_by_the_reader_is_refused(self):
        with self.assertRaises(self.v.ViewError):
            self.mount(owner=0)
        self.assertEqual(self.mounted, {})

    def test_a_source_reached_through_a_symlink_is_refused(self):
        link = self.tmp / "link"
        link.symlink_to(self.src)
        with self.assertRaises(self.v.ViewError):
            self.mount(src=link)
        self.assertEqual(self.calls, [])

    def test_a_source_not_owned_by_the_writer_is_refused(self):
        with mock.patch.object(self.v.os, "lstat", return_value=os.stat_result((0o40700, 0, 0, 0, 12345, 0, 0, 0, 0, 0))):
            with self.assertRaises(self.v.ViewError):
                self.mount()
        self.assertEqual(self.calls, [])

    def test_bad_view_names_are_refused(self):
        for spec in ("../x=/tmp", "memories", "Memories=/tmp"):
            with mock.patch.object(self.v.os, "geteuid", return_value=0), \
                    mock.patch.object(self.v, "_ids", return_value=(self.me, os.getgid())):
                with self.assertRaises(self.v.ViewError, msg=spec):
                    self.v.mount("lilith", "lilith-core", [spec], self.root)

    def test_a_stale_view_is_unmounted_before_a_fresh_one(self):
        self.mounted[str(self.root / "memories")] = {"rw"}
        (self.root).mkdir()
        (self.root / "memories").mkdir()
        self.mount()
        kinds = [c[0] for c in self.calls]
        self.assertEqual(kinds, [self.v.UMOUNT, self.v.MOUNT, self.v.MOUNT])
        self.assertEqual(self.mounted[str(self.root / "memories")], {"ro", "relatime", "idmapped"})

    def test_umount_removes_every_view_and_the_root(self):
        self.root.mkdir()
        for n in ("memories", "productivity"):
            (self.root / n).mkdir()
            self.mounted[str(self.root / n)] = {"ro", "idmapped"}
        with mock.patch.object(self.v.os, "geteuid", return_value=0), \
                mock.patch.object(self.v, "_mountinfo", side_effect=lambda: dict(self.mounted)), \
                mock.patch.object(self.v.subprocess, "run", side_effect=self.fake_run(())):
            out = self.v.umount(self.root)
        self.assertEqual(sorted(out["removed"]), ["memories", "productivity"])
        self.assertFalse(self.root.exists())
        self.assertEqual(self.mounted, {})

    def test_mountinfo_decodes_escaped_mount_points(self):
        line = "289 80 8:48 /src /run/a\\040b ro,relatime,idmapped - ext4 /dev/sdd rw\n"
        with mock.patch.object(self.v.Path, "read_text", return_value=line):
            self.assertEqual(self.v._mountinfo(), {"/run/a b": {"ro", "relatime", "idmapped"}})

    def test_mountinfo_carries_propagation_tags(self):
        line = "289 80 8:1 /src /run/v ro,relatime,idmapped shared:1 master:7 - ext4 /dev/sda1 rw\n"
        with mock.patch.object(self.v.Path, "read_text", return_value=line):
            self.assertEqual(self.v._mountinfo(), {"/run/v": {"ro", "relatime", "idmapped", "shared:1", "master:7"}})


if __name__ == "__main__":
    unittest.main()
