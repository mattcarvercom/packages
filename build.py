#!/usr/bin/env python3
"""Builds the Package Center source for these Synology packages (standard library only).

For every repository in apps.json it takes the newest GitHub release, downloads the .spk files, checks them against the
release's SHA256SUMS, reads each package's INFO file and icons, and writes a static site: index.json (the catalog DSM
reads), spk/, images/ and index.html (instructions for people).

Versions are immutable: DSM offers an update only when the version string changes, so a version that is already in the
published catalog must not come back with different bytes. --previous points at the live catalog (a file or URL) and the
build fails if any package/version/file there now has another md5.

Download counts: GitHub counts every fetch of a release asset, including this build's own. So a file that is already on
the live site with the digest GitHub reports for the asset is taken from the site instead of the release, and the
files that are fetched are recorded in downloads.json (the ledger, kept on the site). The page shows GitHub's count minus
the count when the ledger first saw the file minus this build's own fetches, for this version and for all versions.
"""
import argparse
import hashlib
import html
import io
import json
import os
import re
import shutil
import sys
import struct
import tarfile
import urllib.error
import urllib.request
import zlib

DEFAULT_BASE = "https://mattcarvercom.github.io/packages"


class BuildError(Exception):
    pass


def parse_info(text):
    """INFO is a file of key="value" lines."""
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and value.startswith('"') and value.endswith('"') and len(value) >= 2:
            info[key.strip()] = value[1:-1]
    return info


def read_spk(data):
    """Returns (INFO dict, {72|256: png bytes}, set of tar member names) of an .spk (a tar archive)."""
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = set(tar.getnames())

        def member(name):
            if name not in names:
                return None
            return tar.extractfile(name).read()

        info_raw = member("INFO")
        if info_raw is None:
            raise BuildError("no INFO file in the package")
        info = parse_info(info_raw.decode("utf-8"))
        icons = {}
        for size, name in ((72, "PACKAGE_ICON.PNG"), (256, "PACKAGE_ICON_256.PNG")):
            raw = member(name)
            if raw:
                icons[size] = raw
    return info, icons, names


def entry_for(info, icons, names, filename, data, base, repo, downloads):
    """One catalog entry (the fields DSM's Package Center reads) for one .spk."""
    for key in ("package", "version", "os_min_ver", "displayname"):
        if not info.get(key):
            raise BuildError(f"{filename}: INFO has no {key}")
    name = info["package"]
    arch = info.get("arch", "noarch").split()
    wizard_install = any(n.startswith("WIZARD_UIFILES/install_uifile") for n in names)
    wizard_upgrade = any(n.startswith("WIZARD_UIFILES/upgrade_uifile") for n in names)
    startable = info.get("startable", "yes") != "no"
    thumbs = [f"{base}/images/{name}_{size}.png" for size in (72, 256) if size in icons]
    entry = {
        "package": name,
        "version": info["version"],
        "dname": info["displayname"],
        "desc": info.get("description", ""),
        "price": 0,
        "download_count": downloads,
        "link": f"{base}/spk/{filename}",
        "size": len(data),
        "md5": hashlib.md5(data).hexdigest(),
        "thumbnail": thumbs,
        "thumbnail_retina": [t for t in thumbs if t.endswith("_256.png")],
        "snapshot": [],
        "qinst": not wizard_install,
        "qstart": not wizard_install and startable,
        "qupgrade": not wizard_upgrade,
        "depsers": None,
        "deppkgs": info.get("install_dep_packages") or None,
        "conflictpkgs": info.get("install_conflict_packages") or None,
        "start": startable,
        "startable": "yes" if startable else "no",
        "maintainer": info.get("maintainer", ""),
        "maintainer_url": info.get("maintainer_url", ""),
        "distributor": info.get("distributor") or info.get("maintainer", ""),
        "distributor_url": info.get("distributor_url") or info.get("maintainer_url", ""),
        "support_url": f"https://github.com/{repo}/issues",
        "changelog": info.get("changelog", ""),
        "thirdparty": True,
        "category": 0,
        "subcategory": 0,
        "type": 0,
        "silent_install": False,
        "silent_uninstall": False,
        "silent_upgrade": False,
        "auto_upgrade_from": None,
        "os_min_ver": info["os_min_ver"],
        "firmware": info["os_min_ver"],
        "beta": False,
    }
    if arch != ["noarch"]:
        entry["arch"] = arch
    return entry


def verify_sums(sums_text, files):
    """files: {name: bytes}. Every file must be listed in SHA256SUMS ('<hash>  <name>') and match."""
    listed = {}
    for line in sums_text.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            listed[parts[1].lstrip("*").strip()] = parts[0].lower()
    for name, data in files.items():
        want = listed.get(name)
        if want is None:
            raise BuildError(f"{name} is not listed in SHA256SUMS")
        if hashlib.sha256(data).hexdigest() != want:
            raise BuildError(f"{name} does not match SHA256SUMS")


def check_immutable(previous, entries):
    """A package/version/file already published must keep its md5."""
    def key(e):
        return (e["package"], e["version"], e["link"].rsplit("/", 1)[-1])

    old = {key(e): e.get("md5") for e in previous.get("packages", [])}
    for e in entries:
        was = old.get(key(e))
        if was is not None and was != e["md5"]:
            raise BuildError(
                f"{e['package']} {e['version']} ({key(e)[2]}) is already published with another md5: "
                "versions are immutable (DSM would never offer the changed file); bump the version"
            )


def build_catalog(releases, base, previous=None):
    """releases: [{repo, downloads: {asset: n}, files: {asset name: bytes}}]. Returns (catalog, spk files, icons)."""
    entries, spks, images = [], {}, {}
    for rel in releases:
        files = rel["files"]
        sums = files.get("SHA256SUMS")
        if sums is None:
            raise BuildError(f"{rel['repo']}: the release has no SHA256SUMS")
        spk_files = {n: d for n, d in files.items() if n.endswith(".spk")}
        if not spk_files:
            raise BuildError(f"{rel['repo']}: the release has no .spk")
        verify_sums(sums.decode("utf-8"), spk_files)
        for filename in sorted(spk_files):
            data = spk_files[filename]
            info, icons, names = read_spk(data)
            entries.append(entry_for(info, icons, names, filename, data, base, rel["repo"],
                                     rel.get("downloads", {}).get(filename, 0)))
            spks[filename] = data
            for size, png in icons.items():
                images[f"{info['package']}_{size}.png"] = png
    entries.sort(key=lambda e: (e["dname"].lower(), e["link"]))
    if previous:
        check_immutable(previous, entries)
    return {"packages": entries}, spks, images


PAGE_CSS = """
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1c2128;--muted:#5d6672;--line:#e1e5ea;--accent:#2878e6;--code:#eef1f5}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1d2127;--fg:#e6e9ee;--muted:#9aa4b0;--line:#2c323a;--accent:#6aa5ff;--code:#252a31}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 Roboto,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:56rem;margin:0 auto;padding:3rem 1.25rem 4rem}
h1{font-size:2rem;margin:0 0 .35rem;letter-spacing:-.01em}
.lead{color:var(--muted);margin:0 0 2rem;font-size:1.05rem}
h2{font-size:1.15rem;margin:2.2rem 0 .8rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:1.1rem 1.25rem}
.url{display:flex;gap:.6rem;align-items:center;flex-wrap:wrap}
.url code{flex:1 1 18rem;background:var(--code);border-radius:8px;padding:.6rem .8rem;font:.95rem ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;overflow-wrap:anywhere}
button{font:inherit;background:var(--accent);color:#fff;border:0;border-radius:8px;padding:.55rem 1rem;cursor:pointer}
button:hover{filter:brightness(1.1)}
ol{margin:1rem 0 0;padding-left:1.3rem}
li{margin:.35rem 0}
.note{color:var(--muted);font-size:.9rem;margin:.9rem 0 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(17rem,1fr));gap:1rem}
.pkg{display:flex;flex-direction:column;gap:.5rem}
.head{display:flex;gap:.8rem;align-items:center}
.ico{display:block;width:48px;height:48px;border-radius:10px;overflow:hidden;flex:none}
.ico img{display:block;max-width:none}
.head b{display:block;font-size:1.05rem}
.head span{display:block;color:var(--muted);font-size:.85rem}
.pkg p{margin:0;color:var(--muted);font-size:.92rem;flex:1}
.links{display:flex;gap:.3rem .9rem;flex-wrap:wrap;font-size:.9rem;margin-top:.3rem}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
footer{margin-top:2.5rem;color:var(--muted);font-size:.85rem}
"""


def png_alpha_bbox(data):
    """(left, top, right, bottom) of the non-transparent pixels of an 8-bit RGBA or gray+alpha PNG, or None if it is another
    kind of PNG. Used to crop the empty margin some icons carry, so every card shows its icon at the same size."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, header = 8, [], None
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        pos += 12 + length
    if not header:
        return None
    width, height, depth, ctype, _, _, interlace = header
    if depth != 8 or ctype not in (4, 6) or interlace:
        return None
    bpp = 4 if ctype == 6 else 2
    raw = zlib.decompress(b"".join(idat))
    stride = width * bpp
    prev = bytearray(stride)
    left, top, right, bottom = width, height, -1, -1
    for y in range(height):
        start = y * (stride + 1)
        ftype = raw[start]
        row = bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ftype == 1:
                row[i] = (row[i] + a) & 255
            elif ftype == 2:
                row[i] = (row[i] + b) & 255
            elif ftype == 3:
                row[i] = (row[i] + ((a + b) >> 1)) & 255
            elif ftype == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                row[i] = (row[i] + pred) & 255
        for x in range(width):
            if row[x * bpp + bpp - 1] > 16:
                left, right = min(left, x), max(right, x)
                top, bottom = min(top, y), max(bottom, y)
        prev = row
    if right < 0:
        return None
    return left, top, right + 1, bottom + 1


def _short(text, limit=200):
    """The first sentences of a description that fit in limit characters (at least one, whole)."""
    text = " ".join(text.split())
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = ""
    for sent in sentences:
        if out and len(out) + 1 + len(sent) > limit:
            break
        out = (out + " " + sent).strip()
    return out


def _file_label(entry):
    """'x64', 'aarch64' ... from a per-CPU file name such as wetty_x64-7.2_4.2.1-1.spk; '.spk' for a package for any CPU."""
    m = re.search(r"_(x64|aarch64|armv7|armv5|ppc)-", entry["link"].rsplit("/", 1)[-1])
    return m.group(1) if m else ".spk"


def _icon_html(url, png):
    """The icon at 48 px, with any transparent margin cropped away (a square window onto the opaque part)."""
    box = png_alpha_bbox(png) if png else None
    src = html.escape(url, quote=True)
    if not box:
        return f'<span class="ico"><img src="{src}" alt="" loading="lazy" style="width:48px"></span>'
    side = max(box[2] - box[0], box[3] - box[1])
    scale = 48 / side
    full = round(256 * scale, 2) if png else 48
    x, y = round(box[0] * scale, 2), round(box[1] * scale, 2)
    return (f'<span class="ico"><img src="{src}" alt="" loading="lazy" '
            f'style="width:{full}px;margin:-{y}px 0 0 -{x}px"></span>')


def _downloads_html(entries, total=None):
    """A second line, '12 downloads', summed over the per-CPU files of one package (nothing while it is zero). With the
    count of all versions of the package it reads '12 downloads &middot; 40 in all versions' while that is larger."""
    n = sum(int(x.get("download_count") or 0) for x in entries)
    plural = "" if n == 1 else "s"
    if total and total > n:
        return (f'<span title="Downloads of this version, and of all versions">{n} download{plural} &middot; '
                f'{total} in all versions</span>')
    if not n:
        return ""
    return f'<span title="Downloads of this version">{n} download{plural}</span>'


def index_html(catalog, base, images=None, totals=None):
    groups = {}
    for e in catalog["packages"]:
        groups.setdefault(e["package"], []).append(e)
    cards = []
    for name, entries in groups.items():
        e = entries[0]
        repo = e["support_url"].rsplit("/issues", 1)[0]
        icon = next((t for t in e["thumbnail"] if t.endswith("_256.png")), "")
        img = _icon_html(icon, (images or {}).get(f"{name}_256.png")) if icon else ""
        files = " &middot; ".join(
            f'<a href="{html.escape(x["link"], quote=True)}">{html.escape(_file_label(x))}</a>' for x in entries
        )
        cards.append(
            '<article class="card pkg">'
            f'<div class="head">{img}<div><b>{html.escape(e["dname"])}</b><span>version {html.escape(e["version"])}</span>{_downloads_html(entries, (totals or {}).get(repo.replace("https://github.com/", "")))}</div></div>'
            f'<p>{html.escape(_short(e["desc"]))}</p>'
            f'<div class="links"><a href="{html.escape(repo, quote=True)}">Source</a><span>Download: {files}</span></div>'
            "</article>"
        )
    url = html.escape(base + "/index.json")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Package source for Synology DSM</title>
<style>{PAGE_CSS}</style>
</head><body><main>
<h1>Package source for Synology DSM</h1>
<p class="lead">Add this source to Package Center once and these packages show up under <b>Community</b>, with update notices.</p>
<section class="card">
<div class="url"><code id="u">{url}</code><button type="button" id="c">Copy address</button></div>
<ol>
<li>In DSM open <b>Package Center &rarr; Settings &rarr; Package Sources</b> and choose <b>Add</b>.</li>
<li>Name it anything and paste the address above. It must be the <code>index.json</code> address.</li>
<li>In the same window, <b>Trust level</b> must allow publishers other than Synology.</li>
<li>Open <b>Community</b>, pick a package and choose <b>Install</b>.</li>
</ol>
<p class="note">DSM warns that these packages are not from Synology, as it does for every package that is not. It checks sources about once a day; the refresh button in Package Center checks right away.</p>
</section>
<h2>Packages</h2>
<div class="grid">
{chr(10).join(cards)}
</div>
<footer>Each package is built from the newest release of its repository. Nothing is rebuilt or changed here. <a href="https://github.com/mattcarvercom/packages">How this source works</a>.</footer>
</main>
<script>document.getElementById("c").onclick=function(){{var t=document.getElementById("u").textContent,b=this;(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(function(){{b.textContent="Copied"}},function(){{var r=document.createRange();r.selectNode(document.getElementById("u"));getSelection().removeAllRanges();getSelection().addRange(r);b.textContent="Press Ctrl+C"}})}}</script>
</body></html>
"""


def write_site(out, catalog, spks, images, base, ledger=None, totals=None):
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "spk"))
    os.makedirs(os.path.join(out, "images"))
    for name, data in spks.items():
        with open(os.path.join(out, "spk", name), "wb") as f:
            f.write(data)
    for name, data in images.items():
        with open(os.path.join(out, "images", name), "wb") as f:
            f.write(data)
    with open(os.path.join(out, "index.json"), "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2, ensure_ascii=False)
        f.write("\n")
    with open(os.path.join(out, "index.html"), "w", encoding="utf-8") as f:
        f.write(index_html(catalog, base, images, totals))
    if ledger is not None:
        with open(os.path.join(out, LEDGER), "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=1, sort_keys=True)
            f.write("\n")
    open(os.path.join(out, ".nojekyll"), "w").close()


def _request(url):
    req = urllib.request.Request(url, headers={"User-Agent": "packages-build"})
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        req.add_header("Authorization", f"Bearer {token}")
    return req


def fetch(url):
    with urllib.request.urlopen(_request(url), timeout=120) as resp:
        return resp.read()


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def fetch_published(base, name):
    """The copy of a package file that is already on the live site, or None. Fetching it is not a download of the release."""
    try:
        return fetch(f"{base}/spk/{name}")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def fetch_releases(repos, base):
    """The newest release of every repository (its .spk files and SHA256SUMS), plus the GitHub download count of every
    .spk of every release. A file that is already on the live site and has the digest GitHub reports for the release asset
    is taken from the site, because fetching a release asset counts as a download and this build would otherwise count
    itself (every run, every six hours). The files fetched from the release are listed in "fetched" so the ledger can
    subtract them."""
    out = []
    for repo in repos:
        latest = json.loads(fetch(f"https://api.github.com/repos/{repo}/releases/latest"))
        counts, page = {}, 1
        while True:
            batch = json.loads(fetch(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"))
            for rel in batch:
                for a in rel["assets"]:
                    if a["name"].endswith(".spk"):
                        counts[a["name"]] = a.get("download_count", 0)
            if len(batch) < 100:
                break
            page += 1
        assets = {a["name"]: a for a in latest["assets"]}
        files, fetched, from_release = {}, {}, False
        for name, a in assets.items():
            if not name.endswith(".spk"):
                continue
            digest = a.get("digest") or ""
            want = digest[len("sha256:"):] if digest.startswith("sha256:") else None
            data = fetch_published(base, name) if want else None
            if data is None or _sha256(data) != want:
                data = fetch(a["browser_download_url"])
                fetched[name] = fetched.get(name, 0) + 1
                from_release = True
            files[name] = data
        if "SHA256SUMS" in assets:
            if from_release or not files:
                files["SHA256SUMS"] = fetch(assets["SHA256SUMS"]["browser_download_url"])
            else:   # nothing was fetched from the release: every file already matches the digest GitHub reports for it
                files["SHA256SUMS"] = "".join(f"{_sha256(d)}  {n}\n" for n, d in sorted(files.items())).encode()
        print(f"{repo}: {latest['tag_name']}, {len(files) - 1} package file(s), {len(fetched)} fetched from the release")
        out.append({"repo": repo, "files": files, "counts": counts, "fetched": fetched, "downloads": {}})
    return out


LEDGER = "downloads.json"


def update_ledger(previous, releases):
    """The download ledger, kept on the site as downloads.json: for every .spk of every release, GitHub's count when this
    ledger first saw the file ("base", so what happened before is not claimed), how many times this build fetched the file
    itself ("own", subtracted), and the resulting count of other downloads ("last"). The ledger starts at zero the first
    time it is made. A file that GitHub no longer lists keeps the count it had."""
    prev = (previous or {}).get("assets", {})
    assets = {}
    for rel in releases:
        for name, count in rel["counts"].items():
            key = f"{rel['repo']}/{name}"
            now = rel["fetched"].get(name, 0)
            old = prev.get(key)
            if old is None:
                assets[key] = {"base": count, "own": now, "last": 0}
            else:
                assets[key] = {"base": old["base"], "own": old["own"] + now, "last": max(0, count - old["base"] - old["own"])}
    for key, old in prev.items():
        assets.setdefault(key, old)
    return {"version": 1, "assets": assets}


def ledger_counts(ledger, releases):
    """Sets each release's per-file "downloads" from the ledger, and returns {repo: downloads of all its versions}."""
    assets = ledger["assets"]
    for rel in releases:
        rel["downloads"] = {n: assets[f"{rel['repo']}/{n}"]["last"] for n in rel["files"] if n.endswith(".spk")}
    totals = {}
    for key, v in assets.items():
        repo = key.rsplit("/", 1)[0]
        totals[repo] = totals.get(repo, 0) + v["last"]
    return totals


def load_previous(where):
    if not where:
        return None
    try:
        raw = fetch(where) if where.startswith("https://") else open(where, "rb").read()
    except urllib.error.HTTPError as err:
        if err.code == 404:  # first publish
            return None
        raise
    except FileNotFoundError:
        return None
    return json.loads(raw)


def site_unchanged(live_catalog, live_page, catalog, page):
    """True when publishing would change nothing a user can see: the same catalog and the same page."""
    if live_catalog is None or live_page is None:
        return False
    return live_catalog == catalog and live_page == page


def load_live_page(base):
    try:
        return fetch(base + "/index.html").decode("utf-8")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apps", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps.json"))
    ap.add_argument("--out", default="_site")
    ap.add_argument("--base-url", default=DEFAULT_BASE, help="public address of the site, no trailing slash")
    ap.add_argument("--previous", help="the live index.json (file or https URL) for the immutability check")
    ap.add_argument("--force", action="store_true", help="report the site as changed even when it matches the live one")
    args = ap.parse_args(argv)
    base = args.base_url.rstrip("/")
    with open(args.apps, encoding="utf-8") as f:
        repos = json.load(f)["repos"]
    try:
        previous = load_previous(args.previous)
        live_ledger = load_previous(args.previous.rsplit("/", 1)[0] + "/" + LEDGER) if args.previous else None
        releases = fetch_releases(repos, base)
        ledger = update_ledger(live_ledger, releases)
        totals = ledger_counts(ledger, releases)
        catalog, spks, images = build_catalog(releases, base, previous)
    except BuildError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    write_site(args.out, catalog, spks, images, base, ledger, totals)
    print(f"wrote {len(catalog['packages'])} catalog entries to {args.out}")
    if args.previous:
        # lets the workflow skip the Pages deploy when nothing a user can see would change
        live_page = load_live_page(base) if previous is not None and args.previous.startswith("https://") else None
        changed = args.force or live_ledger != ledger or not site_unchanged(previous, live_page, catalog, index_html(catalog, base, images, totals))
        print("changed: the site will be published" if changed else "unchanged: same as the live site, nothing to publish")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write(f"changed={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
