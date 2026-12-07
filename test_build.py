import hashlib
import io
import json
import os
import struct
import tarfile
import tempfile
import unittest
import zlib

import build

BASE = "https://example.test/packages"


def make_png(width, height, opaque_box, filt=0):
    """An 8-bit RGBA PNG, transparent except for opaque_box = (l, t, r, b)."""
    rows = b""
    for y in range(height):
        row = b"".join(
            b"\x10\x20\x30\xff" if opaque_box[0] <= x < opaque_box[2] and opaque_box[1] <= y < opaque_box[3] else b"\0\0\0\0"
            for x in range(width)
        )
        rows += bytes([filt]) + row  # filter type 0: raw rows
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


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

    def test_png_alpha_bbox(self):
        self.assertEqual(build.png_alpha_bbox(make_png(20, 10, (3, 2, 15, 8))), (3, 2, 15, 8))
        self.assertEqual(build.png_alpha_bbox(make_png(4, 4, (0, 0, 4, 4))), (0, 0, 4, 4))
        self.assertIsNone(build.png_alpha_bbox(make_png(4, 4, (9, 9, 10, 10))))  # fully transparent
        self.assertIsNone(build.png_alpha_bbox(b"not a png"))

    def test_icons_with_margin_are_cropped_on_the_page(self):
        spk = make_spk(png=make_png(256, 256, (32, 32, 224, 224)))
        cat, spks, images = build.build_catalog([release("o/demo-spk", {"d.spk": spk})], BASE)
        page = build.index_html(cat, BASE, images)
        self.assertIn("width:64.0px;margin:-8.0px 0 0 -8.0px", page.replace("64px", "64.0px"))  # 48/192*256 = 64, 32*0.25 = 8

    def test_site_unchanged_compares_catalog_and_page(self):
        cat = {"packages": [{"package": "a", "version": "1-1", "download_count": 3}]}
        counted = {"packages": [{"package": "a", "version": "1-1", "download_count": 9}]}
        bumped = {"packages": [{"package": "a", "version": "1-2", "download_count": 3}]}
        self.assertTrue(build.site_unchanged(cat, "<p>x</p>", dict(cat), "<p>x</p>"))
        self.assertFalse(build.site_unchanged(cat, "<p>x</p>", counted, "<p>x</p>"), "the page shows counts, so a new count is a change")
        self.assertFalse(build.site_unchanged(cat, "<p>x</p>", bumped, "<p>x</p>"), "a new version must publish")
        self.assertFalse(build.site_unchanged(cat, "<p>x</p>", cat, "<p>y</p>"), "a changed page must publish")
        self.assertFalse(build.site_unchanged(cat, "<p>x</p>", {"packages": []}, "<p>x</p>"), "a removed package must publish")

    def test_page_shows_download_counts(self):
        def e(link, n):
            return {"package": "w", "dname": "W", "version": "1-1", "support_url": "https://github.com/x/y/issues", "desc": "d.",
                    "thumbnail": [], "link": link, "download_count": n}
        page = build.index_html({"packages": [e("https://h/w_x64-7.2_1-1.spk", 3), e("https://h/w_aarch64-7.2_1-1.spk", 4)]}, BASE)
        self.assertIn("<span>version 1-1</span><span title=\"Downloads of this version\">7 downloads</span>", page, "summed over the CPU files")
        one = build.index_html({"packages": [e("https://h/w_x64-7.2_1-1.spk", 1)]}, BASE)
        self.assertIn("1 download<", one, "singular")
        none = build.index_html({"packages": [e("https://h/w_x64-7.2_1-1.spk", 0)]}, BASE)
        self.assertNotIn("download</span>", none)
        self.assertNotIn("downloads</span>", none, "nothing shown while the count is zero")

    def test_site_unchanged_is_false_without_a_live_site(self):
        cat = {"packages": []}
        self.assertFalse(build.site_unchanged(None, "<p>x</p>", cat, "<p>x</p>"), "first publish")
        self.assertFalse(build.site_unchanged(cat, None, cat, "<p>x</p>"), "live page missing")

    def test_load_previous_missing_file(self):
        self.assertIsNone(build.load_previous("/nonexistent/index.json"))
        self.assertIsNone(build.load_previous(None))


if __name__ == "__main__":
    unittest.main()
