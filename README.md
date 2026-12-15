# Package source for Synology DSM

> **Setup instructions and the package list, as a web page: [mattcarvercom.github.io/packages](https://mattcarvercom.github.io/packages/).**

One Package Center source for these DSM 7 packages. Add it once and they appear under **Community**, with update notices.

| Package | What it does |
|---|---|
| [Custom Shortcuts](https://github.com/mattcarvercom/custom-shortcuts-spk) | Your own shortcuts in the DSM main menu |
| [File Light](https://github.com/mattcarvercom/file-light-spk) | A disk usage map for the DSM desktop |
| [Dark Filter](https://github.com/mattcarvercom/dark-filter-spk) | A dark filter for the DSM desktop |
| [Package Status](https://github.com/mattcarvercom/package-status-widget-spk) | A widget that tells you when a package is stopped |
| [Container Manager widget](https://github.com/mattcarvercom/container-manager-widget-spk) | Your containers at a glance |
| [WeTTY Edge](https://github.com/mattcarvercom/wetty-spk) | A web terminal as a DSM desktop window. The edge build, next to the SynoCommunity WeTTY |
| [WeTTY Extensions Edge](https://github.com/mattcarvercom/wetty-exts-spk) | Password-less sign-in for WeTTY Edge (optional) |

## Add it to DSM

1. Open **Package Center → Settings → Package Sources** and choose **Add**.
2. Enter `https://mattcarvercom.github.io/packages/index.json`. It must be the `index.json` address: the bare site address is a web page, and DSM then lists nothing.
3. In the same Settings window, **Trust level** must allow publishers other than Synology.
4. Open **Community**, choose a package and **Install**. DSM warns that it is not from Synology; that is expected for every package that is not.

DSM checks sources about once a day; the refresh button in Package Center checks right away.

## How it works

- `apps.json` lists the repositories. The newest GitHub release of each (its `.spk` files and `SHA256SUMS`) is what gets published.
- `build.py` (standard library only) checks every `.spk` against the release's `SHA256SUMS`, reads its `INFO` and icons, and writes the catalog (`index.json`), the files and a small instruction page.
- A GitHub Action runs the tests and the build when this repo changes, every six hours, and on demand, then publishes to GitHub Pages.
- **Versions are immutable.** DSM offers an update only when the version string changes, so a published version must never come back with different bytes. The build compares against the live catalog and fails if a package/version/file there has another md5. Publish a change as a new version (`SPK_VERS` or `SPK_REV`) in the package's repository.
- To add a package, add its repository to `apps.json`. Nothing changes for people who already added the source.

```sh
python3 -m unittest test_build
python3 build.py --out _site --base-url https://mattcarvercom.github.io/packages
```

## Notes

- **Download counts** on the page are GitHub's download counts of the release files, minus what this build causes itself. Fetching a release file counts as a download, so the build takes a file from the live site when it is unchanged (checked against the digest GitHub reports) and records every file it does fetch in `downloads.json` on the site, and the page shows the rest: for the newest version and, once it is larger, for all versions. The counts started at zero when the ledger was introduced; what was counted before is not claimed. They count downloads of the release files only. A Package Center install downloads the copy hosted on this site, which GitHub does not count, so they miss installs from the Package Center source.

- A static site cannot answer per CPU the way a package server does. The WeTTY entries therefore carry an `arch` list each, and DSM picks the one for its own CPU (checked on DSM 7.4.1, an x86-64 `epyc7002` NAS: it listed only the x64 build). The other packages run on any CPU.
- Packages are the ones built from each repository's release; nothing is rebuilt or modified here.

## License

MIT, see [LICENSE](LICENSE).
