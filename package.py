#!/usr/bin/env python3
"""Package Torus into an installable zip and a Kodi repository.

Produces, under docs/:
    index.html (from site/index.html), sitemap.xml, addons.xml, addons.xml.md5
    plugin.video.torus/plugin.video.torus-<version>.zip
    repository.torus.<owner>/repository.torus.<owner>-<REPO_VERSION>.zip

Run `python3 package.py` after bumping the addon version, then commit docs/.
Users who installed the repository addon get the new version automatically.
"""
import hashlib
import os
import shutil
import xml.etree.ElementTree as ET
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ADDON = "plugin.video.torus"
# Which GitHub repo this is published from. GitHub Actions sets GITHUB_REPOSITORY,
# so a fork or rename publishes under its own address without editing this file.
GH_USER, GH_REPO = os.environ.get("GITHUB_REPOSITORY", "NamasteIndia/Torus").split("/", 1)
# The repository addon needs its own id: sharing "repository.torus" with the
# original project would let either one replace the other. The plugin keeps its id
# so existing users keep their TorBox link, resume points and My List.
REPO = f"repository.torus.{GH_USER.lower()}"
REPO_NAME = f"Torus Repository ({GH_USER})"
REPO_VERSION = "1.0.0"
PUBLISH_DIR = "docs"
# The install page and the source people add in Kodi (GitHub Pages).
SOURCE_URL = f"https://{GH_USER.lower()}.github.io/{GH_REPO}/"
# The repository fetches UPDATES from raw.githubusercontent: github.io's CDN
# behaviour makes Kodi's checksum read fail, while raw works reliably (it's what
# other working repos use). Same files, different host.
DATADIR = f"https://raw.githubusercontent.com/{GH_USER}/{GH_REPO}/main/{PUBLISH_DIR}/"

# Dev-only paths that must never ship inside the addon zip.
EXCLUDE_DIRS = {".git", "repo", "docs", "build", "__pycache__", ".devprofile",
                ".claude", ".github", "tests", "site", ".pytest_cache"}
EXCLUDE_FILES = {"deploy.sh", "package.py", "dev.config.json",
                 "dev.config.example.json", ".DS_Store", "pytest.ini"}

def addon_version() -> str:
    return ET.parse(os.path.join(ROOT, "addon.xml")).getroot().get("version")


def stage_addon() -> str:
    """Copy the addon files into build/plugin.video.torus/ (excluding dev files)."""
    dst_parent = os.path.join(ROOT, "build")
    dst = os.path.join(dst_parent, ADDON)
    if os.path.exists(dst):
        shutil.rmtree(dst)
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for name in files:
            if name in EXCLUDE_FILES:
                continue
            src = os.path.join(base, name)
            rel = os.path.relpath(src, ROOT)
            out = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(src, out)
    return dst_parent


def write_repository_addon(build_parent: str) -> None:
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<addon id="{REPO}" name="{REPO_NAME}" version="{REPO_VERSION}" provider-name="{GH_USER}">
    <extension point="xbmc.addon.repository" name="{REPO_NAME}">
        <dir>
            <info compressed="false">{DATADIR}addons.xml</info>
            <checksum>{DATADIR}addons.xml.md5</checksum>
            <datadir zip="true">{DATADIR}</datadir>
        </dir>
    </extension>
    <extension point="xbmc.addon.metadata">
        <summary lang="en_GB">Install and auto-update Torus</summary>
        <description lang="en_GB">Repository for the Torus addon.</description>
        <platform>all</platform>
    </extension>
</addon>
"""
    path = os.path.join(build_parent, REPO, "addon.xml")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(xml)


def zip_addon(build_parent: str, addon_id: str, version: str) -> None:
    out_dir = os.path.join(ROOT, PUBLISH_DIR, addon_id)
    os.makedirs(out_dir, exist_ok=True)
    out_zip = os.path.join(out_dir, f"{addon_id}-{version}.zip")
    base = os.path.join(build_parent, addon_id)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for b, _, files in os.walk(base):
            for f in files:
                fp = os.path.join(b, f)
                arc = os.path.join(addon_id, os.path.relpath(fp, base))
                zf.write(fp, arc)
    # Keep only the current version's zip — a repo just needs the version that's
    # in addons.xml; stale zips are dead weight (that's how 0.7.0–0.7.3 piled up).
    keep = os.path.basename(out_zip)
    for f in os.listdir(out_dir):
        if f.endswith(".zip") and f != keep:
            os.remove(os.path.join(out_dir, f))
    print(f"  wrote {os.path.relpath(out_zip, ROOT)}")


def addon_xml_element(path: str) -> str:
    root = ET.parse(path).getroot()  # ET drops comments; root is <addon>
    return ET.tostring(root, encoding="unicode").strip()


def write_addons_xml(build_parent: str) -> None:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<addons>"]
    parts.append(addon_xml_element(os.path.join(build_parent, ADDON, "addon.xml")))
    parts.append(addon_xml_element(os.path.join(build_parent, REPO, "addon.xml")))
    parts.append("</addons>\n")
    xml = "\n".join(parts)
    repo_dir = os.path.join(ROOT, PUBLISH_DIR)
    os.makedirs(repo_dir, exist_ok=True)
    with open(os.path.join(repo_dir, "addons.xml"), "w", encoding="utf-8") as fh:
        fh.write(xml)
    md5 = hashlib.md5(xml.encode("utf-8")).hexdigest()
    # Trailing newline is required — Kodi's checksum reader fails on a bare hash.
    with open(os.path.join(repo_dir, "addons.xml.md5"), "w", encoding="utf-8") as fh:
        fh.write(md5 + "\n")
    print(f"  wrote docs/addons.xml (md5 {md5})")


def write_dir_indexes(version: str) -> None:
    """Directory listing pages so Kodi can browse into each folder (GitHub Pages
    doesn't auto-index directories)."""
    for folder, zip_name in ((ADDON, f"{ADDON}-{version}.zip"),
                             (REPO, f"{REPO}-{REPO_VERSION}.zip")):
        path = os.path.join(ROOT, PUBLISH_DIR, folder, "index.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f'<!doctype html><html><body>\n'
                     f'<a href="{zip_name}">{zip_name}</a>\n'
                     f'</body></html>\n')
    print("  wrote directory index pages")


def write_index_html(version: str) -> None:
    with open(os.path.join(ROOT, "site", "index.html"), encoding="utf-8") as fh:
        html = fh.read()
    for key, value in {
        "__SOURCE_URL__": SOURCE_URL,
        "__ADDON_ZIP__": f"{ADDON}/{ADDON}-{version}.zip",
        "__REPO_ZIP__": f"{REPO}/{REPO}-{REPO_VERSION}.zip",
        "__REPO_NAME__": REPO_NAME,
        "__REPO__": REPO,
        "__ADDON__": ADDON,
        "__OWNER__": GH_USER,
        "__GH__": f"https://github.com/{GH_USER}/{GH_REPO}",
        "__VERSION__": version,
    }.items():
        html = html.replace(key, value)
    with open(os.path.join(ROOT, PUBLISH_DIR, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(html)
    with open(os.path.join(ROOT, PUBLISH_DIR, "sitemap.xml"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                 f"  <url><loc>{SOURCE_URL}</loc></url>\n</urlset>\n")
    print("  wrote docs/index.html, docs/sitemap.xml")


def main() -> None:
    version = addon_version()
    print(f"Packaging {ADDON} {version} + {REPO} {REPO_VERSION}")
    build_parent = stage_addon()
    write_repository_addon(build_parent)
    zip_addon(build_parent, ADDON, version)
    zip_addon(build_parent, REPO, REPO_VERSION)
    write_addons_xml(build_parent)
    write_index_html(version)
    write_dir_indexes(version)
    shutil.rmtree(os.path.join(build_parent))
    print("Done. Commit the docs/ folder to publish.")


if __name__ == "__main__":
    main()
