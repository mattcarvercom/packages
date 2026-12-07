#!/usr/bin/env python3
"""Builds the Package Center source for these Synology packages (standard library only).

For every repository in apps.json it takes the newest GitHub release, downloads the .spk files, checks them against the
release's SHA256SUMS, reads each package's INFO file and icons, and writes a static site: index.json (the catalog DSM
reads), spk/, images/ and index.html (instructions for people).

Versions are immutable: DSM offers an update only when the version string changes, so a version that is already in the
published catalog must not come back with different bytes. --previous points at the live catalog (a file or URL) and the
build fails if any package/version/file there now has another md5.
"""
import argparse
import hashlib
import html
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.error
import urllib.request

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


def index_html(catalog, base):
    rows = []
    for e in catalog["packages"]:
        arch = " ".join(e.get("arch", ["any CPU"]))
        rows.append(
            f"<tr><td>{html.escape(e['dname'])}</td><td>{html.escape(e['version'])}</td><td>{html.escape(arch)}</td>"
            f"<td><a href=\"{html.escape(e['link'], quote=True)}\">.spk</a></td></tr>"
        )
    url = html.escape(base + "/")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Package source for Synology DSM</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem}}
code{{background:#8881;padding:.1em .3em;border-radius:3px}}td,th{{text-align:left;padding:.25rem .8rem .25rem 0}}</style>
</head><body>
<h1>Package source for Synology DSM</h1>
<p>Add this source once and the packages below appear in Package Center under <b>Community</b>, with update notices.</p>
<ol>
<li>In DSM open <b>Package Center &rarr; Settings &rarr; Package Sources</b> and choose <b>Add</b>.</li>
<li>Name it anything and enter <code>{url}index.json</code> (the address of the catalog; the bare site address is this page, not a catalog).</li>
<li>Under <b>General</b> in the same Settings window, <b>Trust level</b> must allow publishers other than Synology.</li>
<li>Open <b>Community</b>, pick a package and choose <b>Install</b>. DSM warns once per install that it is not from Synology.</li>
</ol>
<table><tr><th>Package</th><th>Version</th><th>CPU</th><th>File</th></tr>
{chr(10).join(rows)}
</table>
</body></html>
"""


def write_site(out, catalog, spks, images, base):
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
        f.write(index_html(catalog, base))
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


def fetch_releases(repos):
    out = []
    for repo in repos:
        rel = json.loads(fetch(f"https://api.github.com/repos/{repo}/releases/latest"))
        files, downloads = {}, {}
        for asset in rel["assets"]:
            if asset["name"].endswith(".spk") or asset["name"] == "SHA256SUMS":
                files[asset["name"]] = fetch(asset["browser_download_url"])
                downloads[asset["name"]] = asset.get("download_count", 0)
        print(f"{repo}: {rel['tag_name']}, {len(files) - 1} package file(s)")
        out.append({"repo": repo, "files": files, "downloads": downloads})
    return out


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


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apps", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps.json"))
    ap.add_argument("--out", default="_site")
    ap.add_argument("--base-url", default=DEFAULT_BASE, help="public address of the site, no trailing slash")
    ap.add_argument("--previous", help="the live index.json (file or https URL) for the immutability check")
    args = ap.parse_args(argv)
    base = args.base_url.rstrip("/")
    with open(args.apps, encoding="utf-8") as f:
        repos = json.load(f)["repos"]
    try:
        catalog, spks, images = build_catalog(fetch_releases(repos), base, load_previous(args.previous))
    except BuildError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    write_site(args.out, catalog, spks, images, base)
    print(f"wrote {len(catalog['packages'])} catalog entries to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
