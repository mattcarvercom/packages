import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest

import build

BASE = "https://example.test/packages"


def make_spk(package="demo", version="1.0.0-1", arch="noarch", extra=(), png=b"\x89PNG"):
    info = (
        f'package="{package}"\nversion="{version}"\ndescription="A demo."\narch="{arch}"\n'
        f'os_min_ver="7.2-63134"\ndisplayname="Demo"\nmaintainer="m"\nmaintainer_url="https://m.test"\n'
        f'changelog="Initial."\ninstall_dep_packages="Node.js_v22>=22.13.0"\n'
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in (("INFO", info), ("PACKAGE_ICON.PNG", png), ("PACKAGE_ICON_256.PNG", png), *extra):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def release(repo, spks):
    sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in spks.items())
    return {"repo": repo, "files": {**spks, "SHA256SUMS": sums.encode()}, "downloads": {n: 3 for n in spks}}


class BuildTest(unittest.TestCase):
    def test_parse_info(self):
        self.assertEqual(build.parse_info('a="1"\nb="x=y"\njunk\n'), {"a": "1", "b": "x=y"})

    def test_entry_fields(self):
        data = make_spk()
        cat, spks, images = build.build_catalog([release("o/demo-spk", {"demo_1.spk": data})], BASE)
        (e,) = cat["packages"]
        self.assertEqual((e["package"], e["version"], e["dname"]), ("demo", "1.0.0-1", "Demo"))
        self.assertEqual(e["link"], f"{BASE}/spk/demo_1.spk")
        self.assertEqual(e["md5"], hashlib.md5(data).hexdigest())
        self.assertEqual(e["size"], len(data))
        self.assertEqual(e["deppkgs"], "Node.js_v22>=22.13.0")
        self.assertEqual(e["thumbnail"], [f"{BASE}/images/demo_72.png", f"{BASE}/images/demo_256.png"])
        self.assertNotIn("arch", e)  # noarch entries carry no arch list
        self.assertTrue(e["qinst"] and e["qupgrade"] and e["qstart"])
        self.assertEqual(set(images), {"demo_72.png", "demo_256.png"})
        self.assertEqual(set(spks), {"demo_1.spk"})

    def test_install_wizard_disables_quick_install(self):
        data = make_spk(extra=(("WIZARD_UIFILES/install_uifile", b"[]"),))
        cat, _, _ = build.build_catalog([release("o/demo-spk", {"d.spk": data})], BASE)
        e = cat["packages"][0]
        self.assertFalse(e["qinst"])
        self.assertFalse(e["qstart"])
        self.assertTrue(e["qupgrade"])

    def test_per_arch_entries(self):
        files = {"d_x64.spk": make_spk(arch="x86_64 epyc7002"), "d_arm.spk": make_spk(arch="aarch64")}
        cat, _, _ = build.build_catalog([release("o/demo-spk", files)], BASE)
        self.assertEqual([e["arch"] for e in cat["packages"]], [["aarch64"], ["x86_64", "epyc7002"]])

    def test_sha256sums_mismatch_and_missing(self):
        rel = release("o/demo-spk", {"d.spk": make_spk()})
        rel["files"]["d.spk"] = make_spk(version="9.9.9-1")
        with self.assertRaisesRegex(build.BuildError, "does not match"):
            build.build_catalog([rel], BASE)
        rel = release("o/demo-spk", {"d.spk": make_spk()})
        del rel["files"]["SHA256SUMS"]
        with self.assertRaisesRegex(build.BuildError, "no SHA256SUMS"):
            build.build_catalog([rel], BASE)
        rel = release("o/demo-spk", {"d.spk": make_spk()})
        rel["files"]["SHA256SUMS"] = b"abc  other.spk\n"
        with self.assertRaisesRegex(build.BuildError, "not listed"):
            build.build_catalog([rel], BASE)

    def test_release_without_spk(self):
        with self.assertRaisesRegex(build.BuildError, "no .spk"):
            build.build_catalog([{"repo": "o/x", "files": {"SHA256SUMS": b""}}], BASE)

    def test_immutable_versions(self):
        first, _, _ = build.build_catalog([release("o/demo-spk", {"d.spk": make_spk(png=b"a")})], BASE)
        same = release("o/demo-spk", {"d.spk": make_spk(png=b"a")})
        build.build_catalog([same], BASE, first)  # identical bytes: fine
        changed = release("o/demo-spk", {"d.spk": make_spk(png=b"b")})
        with self.assertRaisesRegex(build.BuildError, "immutable"):
            build.build_catalog([changed], BASE, first)
        bumped = release("o/demo-spk", {"d.spk": make_spk(version="1.0.1-1", png=b"b")})
        build.build_catalog([bumped], BASE, first)  # a new version may differ

    def test_write_site(self):
        cat, spks, images = build.build_catalog([release("o/demo-spk", {"d.spk": make_spk()})], BASE)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "site")
            build.write_site(out, cat, spks, images, BASE)
            self.assertEqual(json.load(open(os.path.join(out, "index.json"))), cat)
            self.assertTrue(os.path.isfile(os.path.join(out, "spk", "d.spk")))
            self.assertTrue(os.path.isfile(os.path.join(out, "images", "demo_256.png")))
            page = open(os.path.join(out, "index.html")).read()
            self.assertIn(BASE + "/index.json", page)
            self.assertIn("Demo", page)

    def test_short_description_keeps_whole_sentences(self):
        self.assertEqual(build._short("One. Two. Three.", limit=8), "One.")
        self.assertEqual(build._short("One. Two. Three.", limit=9), "One. Two.")
        self.assertEqual(build._short("A very long single sentence without a stop", limit=5), "A very long single sentence without a stop")

    def test_load_previous_missing_file(self):
        self.assertIsNone(build.load_previous("/nonexistent/index.json"))
        self.assertIsNone(build.load_previous(None))


if __name__ == "__main__":
    unittest.main()
