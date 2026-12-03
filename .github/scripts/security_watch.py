#!/usr/bin/env python3
"""Daily security watch for a published image.

Opens one GitHub issue per finding and never builds, tags or releases
anything. Four checks, then the release pull request:

1. Trivy report (HIGH/CRITICAL with a fix), read from TRIVY_JSON.
2. Distribution updates: security updates (Debian) or updates of the big
   packages (Alpine) that the distribution already ships but the image
   doesn't have yet.
3. Upstream: a security release of nginx, Node.js, PHP, Python, OpenSSL,
   curl or Git that is newer than what the image has, before the
   distribution ships it. Alpine images only: Debian backports fixes without
   changing the version, so comparing versions would raise false alarms.
4. Bundled libraries: C libraries that Python wheels carry in their own
   `<package>.libs/` folder (Pillow's brotli, libpng, FreeType ...), which
   neither Trivy nor the distribution sees. Their version is read from the
   library itself and compared with Alpine's security database (edge), which
   lists the upstream version of every fix. Any distribution.

Release pull request: when the distribution already ships a fix (checks
   1 and 2), or when main has unreleased changes (an `[Unreleased]` entry
   in the changelog, or Dependabot updates since the last tag that change
   more than `.github/`), a pull request `security-release` prepares the
   next release (changelog entry, version files). Closing it without a
   merge skips the unreleased changes until main changes again; security
   fixes open it anyway. Merging it is the approval:
   .github/workflows/security-release.yml then tags and publishes. Needs
   RELEASE_TOKEN, a token that can push and open pull requests, because
   what GITHUB_TOKEN pushes or opens starts no other workflow (no tests on
   the pull request, no build for the tag).

An issue is opened once per finding: if an issue with the same title exists,
open or closed, nothing happens. Closing an issue without fixing it
therefore silences that finding for good. An "available" issue (checks 1
and 2) is closed by the watch itself once the published image no longer
has the finding, so only a fixed image closes it, never the merge alone.

A source that can't be reached only gives a warning. After three runs in a
row without it, an issue says so. The count is kept in STATE_DIR, which the
workflow carries from one run to the next as an artifact.

Environment: IMAGE (required), TRIVY_JSON, STATE_DIR, GH_TOKEN,
GITHUB_REPOSITORY, DRY_RUN=1 (print the issues instead of opening them);
for the release pull request RELEASE_TOKEN, CHANGELOG (default
CHANGELOG.md), VERSION_FILES (space separated), TAG_PREFIX (default "v").
`security_watch.py release` (run after the merge) tags and publishes.
Standard library only.
"""

import base64
import functools
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

IMAGE = os.environ.get("IMAGE", "")
# github.com in GitHub Actions; a Forgejo instance when the watch runs there.
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
TRIVY_JSON = os.environ.get("TRIVY_JSON", "")
STATE_DIR = os.environ.get("STATE_DIR", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
LABEL = "security"
FAILURE_RUNS = 3
CVE_RE = re.compile(r"CVE-\d{4}-\d+")

# Alpine packages that count as "big": their updates are reported even when
# Trivy doesn't know a CVE for them yet. Debian marks security updates, so
# there every security update counts.
ALPINE_TRACKED = re.compile(
    r"^(nginx|nodejs(-current)?|php\d+|python3|openssl|libssl\d+|libcurl|"
    r"git|sqlite-libs|ffmpeg-libavcodec|ghostscript|busybox|musl)$"
)

failed_sources = set()
checked_sources = set()


def warn(msg):
    print(f"::warning::{msg}")


def fetch(url, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": "security-watch"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            return data if binary else data.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 - any failure counts
            err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{url}: {err}")


def source(name):
    """Decorator: run a check, record the source as failed if it raises."""

    def wrap(fn):
        def run(*args):
            checked_sources.add(name)
            try:
                return fn(*args) or []
            except Exception as e:  # noqa: BLE001
                failed_sources.add(name)
                warn(f"{name} not reachable or not readable: {e}")
                return []

        return run

    return wrap


# --- versions ---------------------------------------------------------------


def vt(v):
    """'1.30.4-r1' -> (1, 30, 4); 'v24.22.1' -> (24, 22, 1)."""
    v = v.split("-r")[0].lstrip("v")
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4])


def apk_key(v):
    """Alpine version with its -rN release, for comparing secfixes."""
    m = re.match(r"(.*?)(?:-r(\d+))?$", v)
    return vt(m.group(1)), int(m.group(2) or 0)


def deb_cmp(a, b):
    """Compare two Debian versions (epoch:upstream-revision) like dpkg."""
    def split(v):
        epoch, _, rest = v.rpartition(":")
        upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "0")
        return int(epoch or 0), upstream, revision

    def order(c):
        if c == "~":
            return -1
        if c.isalpha():
            return ord(c)
        return ord(c) + 256

    def part(x, y):
        while x or y:
            nx = re.match(r"^[^0-9]*", x).group(0)
            ny = re.match(r"^[^0-9]*", y).group(0)
            for i in range(max(len(nx), len(ny))):
                cx = order(nx[i]) if i < len(nx) else 0
                cy = order(ny[i]) if i < len(ny) else 0
                if cx != cy:
                    return -1 if cx < cy else 1
            x, y = x[len(nx):], y[len(ny):]
            dx = re.match(r"^[0-9]*", x).group(0)
            dy = re.match(r"^[0-9]*", y).group(0)
            if int(dx or 0) != int(dy or 0):
                return -1 if int(dx or 0) < int(dy or 0) else 1
            x, y = x[len(dx):], y[len(dy):]
        return 0

    ea, ua, ra = split(a)
    eb, ub, rb = split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    return part(ua, ub) or part(ra, rb)


def pkg_key(distro):
    """Sort key for the distribution's package versions: Debian revisions
    (+deb13u7, +deb13u8) differ only after the numbers vt() keeps."""
    return functools.cmp_to_key(deb_cmp) if distro == "debian" else apk_key


def branch(v, parts=2):
    return vt(v)[:parts]


# --- the image ---------------------------------------------------------------

INVENTORY = r"""
cat /etc/os-release
echo ---PKG
if command -v apk >/dev/null; then apk info -v 2>/dev/null
else dpkg-query -W -f '${Package} ${Version}\n' 2>/dev/null; fi
echo ---NODE
node -v 2>/dev/null
echo ---PY
python3 -c 'import platform; print(platform.python_version())' 2>/dev/null
echo ---BUNDLED
PY=$(command -v python3 || ls /lsiopy/bin/python3 2>/dev/null)
if [ -n "$PY" ]; then
cat > /tmp/bundled.py <<'PYEOF'
import ctypes, os, re, sys
# file name prefix -> (Alpine source package, how to read the version)
LIBS = {
    "libbrotlidec": ("brotli", "brotli"), "liblzma": ("xz", "lzma_version_string"),
    "libz": ("zlib", "zlibVersion"), "libopenjp2": ("openjpeg", "opj_version"),
    "libpng16": ("libpng", "png"), "libzstd": ("zstd", "ZSTD_versionString"),
    "liblcms2": ("lcms2", "lcms"), "libtiff": ("tiff", "tiff"),
    "libfreetype": ("freetype", "freetype"), "libharfbuzz": ("harfbuzz", "hb_version_string"),
    "libwebp": ("libwebp", "webp"), "libavif": ("libavif", "avifVersion"),
    "libqpdf": ("qpdf", "qpdf_get_qpdf_version"),
}
def version(lib, how):
    if how == "brotli":
        v = lib.BrotliDecoderVersion(); return f"{v >> 24}.{(v >> 12) & 0xfff}.{v & 0xfff}"
    if how == "webp":
        v = lib.WebPGetDecoderVersion(); return f"{v >> 16}.{(v >> 8) & 0xff}.{v & 0xff}"
    if how == "lcms":
        v = lib.cmsGetEncodedCMMversion(); return f"{v // 1000}.{v % 1000 // 10}" + (f".{v % 10}" if v % 10 else "")
    if how == "freetype":
        h, a, b, c = ctypes.c_void_p(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        lib.FT_Init_FreeType(ctypes.byref(h))
        lib.FT_Library_Version(h, ctypes.byref(a), ctypes.byref(b), ctypes.byref(c))
        return f"{a.value}.{b.value}.{c.value}"
    fn = getattr(lib, "png_get_libpng_ver" if how == "png" else "TIFFGetVersion" if how == "tiff" else how)
    fn.restype = ctypes.c_char_p
    text = (fn(None) if how == "png" else fn()).decode()
    return re.search(r"\d+\.\d+(\.\d+)*", text).group(0)
for path in sys.stdin.read().split():
    m = re.match(r"(lib[a-z0-9]+?)(-[0-9a-f]{8})?\.so", os.path.basename(path))
    if not m or m.group(1) not in LIBS:
        continue
    project, how = LIBS[m.group(1)]
    try:
        v = version(ctypes.CDLL(path), how)
    except Exception:
        continue
    owner = os.path.basename(os.path.dirname(path)).removesuffix(".libs")
    print(owner, os.path.basename(path), project, v, sep="\t")
PYEOF
find / -xdev \( -path /proc -o -path /sys \) -prune -o -type f -path '*-packages/*.libs/*.so*' -print 2>/dev/null \
  | "$PY" /tmp/bundled.py 2>/dev/null
fi
echo ---UPGRADES
# The last command decides the script's exit code: a failed index update is
# reported as a line, not as an error that would end the whole run.
if command -v apk >/dev/null; then
  if apk update -q >/dev/null 2>&1; then apk list -u 2>/dev/null; else echo INDEX-UNREACHABLE; fi
elif command -v apt-get >/dev/null; then
  if apt-get update -qq >/dev/null 2>&1; then apt list --upgradable 2>/dev/null; else echo INDEX-UNREACHABLE; fi
fi
true
"""


def inventory():
    out = subprocess.run(
        ["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", IMAGE,
         "-c", INVENTORY],
        capture_output=True, text=True, check=True, timeout=600,
    ).stdout
    parts = dict(re.findall(r"(?ms)^---(\w+)\n(.*?)(?=^---\w+\n|\Z)",
                            "---OS\n" + out))
    os_release = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', parts["OS"], re.M))
    pkgs = {}
    for line in parts["PKG"].splitlines():
        m = re.match(r"^(.+)-(\d[^-]*-r\d+)$", line)  # apk: name-1.2.3-r0
        if m:
            pkgs[m.group(1)] = m.group(2)
        elif " " in line:  # dpkg: name version
            name, ver = line.split(" ", 1)
            pkgs[name] = ver
    return {
        "distro": os_release.get("ID", ""),
        "distro_version": os_release.get("VERSION_ID", ""),
        "pkgs": pkgs,
        "node": parts["NODE"].strip(),
        "python": parts["PY"].strip(),
        "bundled": [tuple(line.split("\t")) for line in parts["BUNDLED"].splitlines()
                    if line.count("\t") == 3],
        "upgrades": parts["UPGRADES"],
    }


# --- check 1: Trivy ------------------------------------------------------------


def choose_fix(fixed, installed, key):
    """'1.26.10, 1.27.3' for v1.26.7 -> '1.26.10' (same line first)."""
    opts = [o.strip() for o in fixed.split(",") if o.strip()]
    v = vt(installed)
    same = [o for o in opts if vt(o)[:2] == v[:2]]
    newer = [o for o in opts if key(o) > key(installed)]
    return min(same or newer or opts, key=key)


def cve_line(v):
    return (f"- [{v['VulnerabilityID']}]({v.get('PrimaryURL') or ''}) "
            f"({v.get('Severity', '?')}): `{v['PkgName']}` "
            f"{v['InstalledVersion']} -> {v['FixedVersion']}. "
            f"{(v.get('Title') or '').strip()}")


def newest(ids):
    return max(ids, key=lambda c: tuple(int(x) for x in re.findall(r"\d+", c)) or (0,))


def trivy_findings(inv):
    checked_sources.add("Trivy")
    if not TRIVY_JSON or not os.path.exists(TRIVY_JSON):
        failed_sources.add("Trivy")
        warn("no Trivy report")
        return []
    distro = inv["distro"].capitalize() or "the distribution"
    key = pkg_key(inv["distro"])
    out = []
    for result in json.load(open(TRIVY_JSON)).get("Results") or []:
        vulns = [v for v in result.get("Vulnerabilities") or [] if v.get("FixedVersion")]
        if not vulns:
            continue
        if result.get("Class") == "os-pkgs":
            # One issue per distribution package, named after its fix.
            groups = {}
            for v in vulns:
                groups.setdefault((v["PkgName"], v["InstalledVersion"]), []).append(v)
            for (pkg, installed), vs in sorted(groups.items()):
                fix = max((choose_fix(v["FixedVersion"], installed, key) for v in vs), key=key)
                ids = sorted({v["VulnerabilityID"] for v in vs})
                out.append({
                    "release": f"`{pkg}` {fix} ({', '.join(ids)})",
                    "key": f"{pkg} {fix} available",
                    "title": f"Security: {pkg} {fix} available (image has {installed})",
                    "section": "Trivy (HIGH/CRITICAL with a fix)",
                    "text": "\n".join(cve_line(v) for v in vs),
                    "todo": f"{distro} already ships the fix: rebuild the image "
                            "and publish a patch release.",
                })
        else:
            # Libraries inside a program or language packages (Go binaries,
            # Python, npm): one issue per file, named after its newest CVE.
            target = result.get("Target", "?")
            ids = [v["VulnerabilityID"] for v in vulns]
            out.append({
                "key": f"{target} {newest(ids)}",
                "title": f"Security: fixes for {target} (newest {newest(ids)})",
                "section": f"Trivy: {target} ({result.get('Type', '')}), "
                           f"{len(vulns)} HIGH/CRITICAL with a fix",
                "text": "\n".join(cve_line(v) for v in vulns),
                "todo": "Update the dependency (requirements, lock file) or, if "
                        "the file comes with the base image, the base image; "
                        "then publish a patch release.",
            })
    return out


# --- check 2: distribution updates ----------------------------------------------


@source("package index")
def upgrade_findings(inv):
    if "INDEX-UNREACHABLE" in inv["upgrades"]:
        raise RuntimeError("the index couldn't be updated")
    out = []
    if inv["distro"] == "alpine":
        # nginx-1.30.6-r0 x86_64 {nginx} (BSD-2-Clause) [upgradable from: nginx-1.30.4-r1]
        rx = re.compile(r"^(.+)-(\d[^-]*-r\d+) \S+ \{(.+?)\}.*\[upgradable from: .+-(\d[^-]*-r\d+)\]")
        for line in inv["upgrades"].splitlines():
            m = rx.match(line)
            if m and ALPINE_TRACKED.match(m.group(1)):
                fixes = [c for ver, cves in secdb(inv).get(m.group(3), [])
                         if ver == apk_key(m.group(2)) for c in sorted(cves)]
                out.append((m.group(1), m.group(2), m.group(4), "Alpine", fixes))
    elif inv["distro"] == "debian":
        # curl/stable-security 8.14.1-2+deb13u8 amd64 [upgradable from: 8.14.1-2+deb13u7]
        rx = re.compile(r"^([^/]+)/(\S+) (\S+) \S+ \[upgradable from: (\S+)\]")
        for line in inv["upgrades"].splitlines():
            m = rx.match(line)
            if m and "security" in m.group(2):
                out.append((m.group(1), m.group(3), m.group(4), "Debian security", []))
    return [{
        "key": f"{pkg} {new} available",
        "title": f"Security: {pkg} {new} available (image has {old})",
        "section": f"{origin} package update",
        "text": f"The {origin} repository has `{pkg}` {new}; the image has {old}."
                + (f" It fixes {', '.join(cves)}." if cves else ""),
        "todo": "Rebuild the image and publish a patch release.",
        "release": f"`{pkg}` {new}" + (f" ({', '.join(cves)})" if cves else ""),
    } for pkg, new, old, origin, cves in out]


# --- check 3: upstream ---------------------------------------------------------


def secdb(inv):
    """Alpine secfixes: package -> [(version key, {CVE, ...})]."""
    if inv.get("_secdb") is not None:
        return inv["_secdb"]
    rel = "v" + ".".join(inv["distro_version"].split(".")[:2])
    db = {}
    try:
        for repo in ("main", "community"):
            data = json.loads(fetch(f"https://secdb.alpinelinux.org/{rel}/{repo}.json"))
            for p in data["packages"]:
                for ver, fixes in p["pkg"].get("secfixes", {}).items():
                    cves = set(CVE_RE.findall(" ".join(fixes)))
                    db.setdefault(p["pkg"]["name"], []).append((apk_key(ver), cves))
    except Exception as e:  # noqa: BLE001
        failed_sources.add("Alpine secdb")
        warn(f"Alpine secdb not reachable: {e}")
    checked_sources.add("Alpine secdb")
    inv["_secdb"] = db
    return db


def backported(inv, origin, installed, cves):
    """CVEs the distribution already fixed in the installed version."""
    if not origin or not installed or "-r" not in installed:
        return set()
    have = apk_key(installed)
    return {c for ver, fixed in secdb(inv).get(origin, []) if ver <= have
            for c in fixed} & set(cves)


def upstream_finding(prog, fixed, installed, text, cves=(), origin=None, inv=None):
    if cves and inv is not None:
        open_cves = set(cves) - backported(inv, origin, installed, cves)
        if not open_cves:
            return None  # the distribution backported every fix
        text += ("\n\nAlready fixed by the distribution (backported): "
                 + ", ".join(sorted(set(cves) - open_cves))
                 if open_cves != set(cves) else "")
    return {
        "key": f"{prog} {fixed} released upstream",
        "title": f"Security: {prog} {fixed} released upstream "
                 f"(image has {installed})",
        "section": f"Upstream {prog}",
        "text": text,
        "todo": "The distribution doesn't ship the fix yet. Check whether the "
                "flaw applies to this container (feature used, reachable from "
                "outside); mitigate it if so. Rebuild once the distribution has "
                "the update (a separate issue follows then).",
    }


def pkg_version(inv, pattern):
    for name, ver in inv["pkgs"].items():
        if re.fullmatch(pattern, name):
            return name, ver
    return None, None


@source("nginx.org")
def check_nginx(inv, installed):
    page = fetch("https://nginx.org/en/security_advisories.html")
    v = vt(installed)
    hits, fixed_versions = [], []
    for item in re.findall(r"<li><p>(.*?)</p></li>", page, re.S):
        fields = [html.unescape(re.sub(r"<[^>]+>", "", f)).strip()
                  for f in item.split("<br>")]
        get = lambda k: next((f.split(":", 1)[1].strip() for f in fields
                              if f.startswith(k + ":")), "")
        severity = get("Severity").lower()
        if severity in ("", "low"):
            continue
        vulnerable = False
        for rng in get("Vulnerable").split(","):
            lo, _, hi = rng.strip().partition("-")
            if lo and vt(lo) <= v <= vt(hi or lo):
                vulnerable = True
        safe = [n.strip().rstrip("+") for n in get("Not vulnerable").split(",")
                if n.strip().endswith("+")]
        if any(vt(s)[:2] == v[:2] and v >= vt(s) for s in safe):
            vulnerable = False
        if not vulnerable:
            continue
        same = [s for s in safe if vt(s)[:2] == v[:2]]
        newer = sorted((s for s in safe if vt(s) > v), key=vt)
        fix = same[0] if same else (newer[0] if newer else "?")
        fixed_versions.append(fix)
        cves = list(dict.fromkeys(CVE_RE.findall(item)))
        hits.append((fields[0], severity, cves, fix))
    if not hits:
        return []
    fix = max(fixed_versions, key=lambda s: vt(s) if s != "?" else (0,))
    text = "\n".join(f"- {t} ({s}), {', '.join(c)}, fixed in {f}"
                     for t, s, c, f in hits)
    text += "\n\nSource: https://nginx.org/en/security_advisories.html"
    return [upstream_finding("nginx", fix, installed, text,
                             [c for h in hits for c in h[2]], "nginx", inv)]


@source("nodejs.org")
def check_node(inv, installed):
    releases = json.loads(fetch("https://nodejs.org/dist/index.json"))
    v = vt(installed)
    sec = [r for r in releases if r.get("security")
           and vt(r["version"])[:1] == v[:1] and vt(r["version"]) > v]
    if not sec:
        return []
    latest = max(sec, key=lambda r: vt(r["version"]))
    text = "\n".join(f"- Node.js {r['version']} ({r['date']}), security release"
                     for r in sorted(sec, key=lambda r: vt(r["version"])))
    text += "\n\nSource: https://nodejs.org/en/blog/vulnerability"
    # Node.js lists no CVEs in its index, so backports can't be checked:
    # Alpine updates nodejs to the new release instead of patching.
    return [upstream_finding("Node.js", latest["version"].lstrip("v"),
                             installed, text)]


@source("php.net")
def check_php(inv, installed):
    v = vt(installed)
    data = json.loads(fetch(
        f"https://www.php.net/releases/index.php?json&version={v[0]}.{v[1]}&max=50"))
    sec = [k for k, r in data.items()
           if "security" in (r.get("tags") or []) and vt(k) > v]
    if not sec:
        return []
    sec.sort(key=vt)
    text = "\n".join(f"- PHP {k} ({data[k].get('date', '')}), security release"
                     for k in sec)
    text += f"\n\nSource: https://www.php.net/ChangeLog-{v[0]}.php"
    return [upstream_finding("PHP", sec[-1], installed, text)]


@source("endoflife.date (Python)")
def check_python(inv, installed):
    data = json.loads(fetch("https://endoflife.date/api/v1/products/python/"))
    v = vt(installed)
    for rel in data["result"]["releases"]:
        if vt(rel["name"])[:2] == v[:2]:
            latest = (rel.get("latest") or {}).get("name", "")
            if latest and vt(latest) > v:
                text = (f"- Python {latest} ({rel['latest'].get('date', '')}) "
                        f"is the current {rel['name']} release.\n\n"
                        "Python bugfix and security releases both carry "
                        "security fixes; check the changelog: "
                        f"{rel['latest'].get('link', 'https://www.python.org/downloads/')}")
                return [upstream_finding("Python", latest, installed, text)]
    return []


@source("OpenSSL release metadata")
def check_openssl(inv, installed):
    v = vt(installed)
    hits = []
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        "https://github.com/openssl/release-metadata", d],
                       check=True, timeout=300)
        sec = os.path.join(d, "secjson")
        for name in os.listdir(sec):
            if not name.startswith("CVE-"):
                continue
            cna = json.load(open(os.path.join(sec, name)))["containers"]["cna"]
            sev = next((m.get("other", {}).get("content", {}).get("text", "")
                        for m in cna.get("metrics", [])), "").lower()
            if sev == "low":
                continue
            for aff in cna.get("affected", []):
                for r in aff.get("versions", []):
                    if r.get("status") != "affected" or "lessThan" not in r:
                        continue
                    if vt(r["version"]) <= v < vt(r["lessThan"]):
                        hits.append((name[:-5], sev or "?", r["lessThan"],
                                     cna.get("title", "")))
    if not hits:
        return []
    fix = max((h[2] for h in hits), key=vt)
    text = "\n".join(f"- {c} ({s}): {t}, fixed in {f}" for c, s, f, t in sorted(hits))
    text += "\n\nSource: https://openssl-library.org/news/vulnerabilities/"
    return [upstream_finding("OpenSSL", fix, installed, text,
                             [h[0] for h in hits], "openssl", inv)]


def osv_affected(events, v):
    """OSV SEMVER events: is v in an introduced..fixed range? -> fixed version."""
    intro = None
    for e in events:
        if "introduced" in e:
            intro = e["introduced"]
        elif "fixed" in e and intro is not None:
            if vt(intro or "0") <= v < vt(e["fixed"]):
                return e["fixed"]
            intro = None
        elif "last_affected" in e and intro is not None:
            if vt(intro or "0") <= v <= vt(e["last_affected"]):
                return "?"
            intro = None
    if intro is not None and vt(intro or "0") <= v:
        return "?"  # open range: no fix yet
    return None


@source("curl.se")
def check_curl(inv, installed):
    v = vt(installed)
    hits = []
    for e in json.loads(fetch("https://curl.se/docs/vuln.json")):
        sev = (e.get("database_specific") or {}).get("severity", "").lower()
        if sev == "low":
            continue
        for aff in e.get("affected", []):
            for r in aff.get("ranges", []):
                if r.get("type") == "SEMVER":
                    fix = osv_affected(r.get("events", []), v)
                    if fix:
                        cve = next(iter(e.get("aliases") or []), e["id"])
                        hits.append((cve, sev or "?", fix, e.get("summary", "")))
    if not hits:
        return []
    known = [h[2] for h in hits if h[2] != "?"]
    fix = max(known, key=vt) if known else "?"
    text = "\n".join(f"- {c} ({s}): {t}, fixed in {f}" for c, s, f, t in sorted(hits))
    text += "\n\nSource: https://curl.se/docs/security.html"
    return [upstream_finding("curl", fix, installed, text,
                             [h[0] for h in hits], "curl", inv)]


@source("Git advisories (GitHub)")
def check_git(inv, installed):
    v = vt(installed)
    out = subprocess.run(
        ["gh", "api", "--paginate", "repos/git/git/security-advisories?per_page=100"],
        capture_output=True, text=True, check=True, timeout=300).stdout
    advisories = json.loads(out.replace("][", ","))
    since = datetime.now(timezone.utc) - timedelta(days=3 * 365)
    hits = []
    for a in advisories:
        if datetime.fromisoformat(a["published_at"].replace("Z", "+00:00")) < since:
            continue
        if (a.get("severity") or "").lower() == "low":
            continue
        patched = [vt(p) for vuln in a.get("vulnerabilities") or []
                   for p in re.findall(r"v?(\d+\.\d+\.\d+)", vuln.get("patched_versions") or "")]
        if not patched:
            continue
        same = [p for p in patched if p[:2] == v[:2]]
        if same:
            fix = min(same)
            if v >= fix:
                continue
        elif v[:2] > max(patched)[:2]:
            continue  # a newer line than every patched one: has the fix
        else:
            fix = min(p for p in patched if p > v) if any(p > v for p in patched) else max(patched)
        hits.append((a.get("cve_id") or a["ghsa_id"], a.get("severity") or "?",
                     ".".join(map(str, fix)), a.get("summary", "")))
    if not hits:
        return []
    fix = max((h[2] for h in hits), key=vt)
    text = "\n".join(f"- {c} ({s}): {t}, fixed in {f}" for c, s, f, t in sorted(hits))
    text += "\n\nSource: https://github.com/git/git/security/advisories"
    return [upstream_finding("Git", fix, installed, text,
                             [h[0] for h in hits], "git", inv)]


def upstream_findings(inv):
    if inv["distro"] != "alpine":
        print(f"Upstream check skipped: {inv['distro']} backports fixes "
              "without changing versions.")
        return []
    found = []
    _, nginx = pkg_version(inv, "nginx")
    if nginx:
        found += check_nginx(inv, nginx)
    node = inv["node"] or (pkg_version(inv, r"nodejs(-current)?")[1] or "")
    if node:
        found += check_node(inv, node)
    _, php = pkg_version(inv, r"php\d+")
    if php:
        found += check_php(inv, php)
    python = pkg_version(inv, "python3")[1] or inv["python"]
    if python:
        found += check_python(inv, python)
    _, ssl = pkg_version(inv, r"libssl\d+|openssl")
    if ssl:
        found += check_openssl(inv, ssl)
    _, curl = pkg_version(inv, r"libcurl|curl")
    if curl:
        found += check_curl(inv, curl)
    _, git = pkg_version(inv, "git")
    if git:
        found += check_git(inv, git)
    return [f for f in found if f]


# --- check 5: libraries bundled in Python wheels ---------------------------------


def fixed_after(fix, installed):
    """Alpine fix (version key) not in the installed upstream version: a newer
    upstream version, or a patch (-r1 and up) on the same one."""
    (up, r), have = fix, vt(installed)
    return up > have or (up == have and r > 0)


@source("Alpine secdb (edge)")
def bundled_findings(inv):
    if not inv["bundled"]:
        return []
    db = {}
    for repo in ("main", "community"):
        data = json.loads(fetch(f"https://secdb.alpinelinux.org/edge/{repo}.json"))
        for p in data["packages"]:
            for ver, fixes in p["pkg"].get("secfixes", {}).items():
                db.setdefault(p["pkg"]["name"], []).append(
                    (ver, apk_key(ver), sorted(set(CVE_RE.findall(" ".join(fixes))))))
    out = []
    for owner, files, project, installed in sorted({(o, f, p, v) for o, f, p, v in inv["bundled"]}):
        hits = [(ver, cves) for ver, key, cves in db.get(project, [])
                if cves and fixed_after(key, installed)]
        if not hits:
            continue
        last = newest([c for _, cves in hits for c in cves])
        text = "\n".join(f"- {', '.join(cves)}: fixed in Alpine `{project}` {ver}"
                         for ver, cves in sorted(hits, key=lambda h: apk_key(h[0])))
        text += (f"\n\n`{files}` in the Python package `{owner}` reports {project} "
                 f"{installed}. Source: https://security.alpinelinux.org/srcpkg/{project}")
        out.append({
            "key": f"{owner} bundles {project} without {last}",
            "title": f"Security: {owner} bundles {project} without the fix for "
                     f"{last} (image has {installed})",
            "section": f"Bundled in {owner}",
            "text": text,
            "todo": f"The library comes inside the Python package `{owner}`, not from "
                    "the distribution, so a rebuild doesn't help. Update the package "
                    "once a release bundles the fix (Dependabot proposes it; check its "
                    "changelog) and publish a patch release. Until then check whether "
                    "the vulnerable code is reachable in this container. A fix the "
                    "upstream version already has (Alpine only patched its own build) "
                    "can be dismissed by closing this issue.",
        })
    return out


# --- source failures ------------------------------------------------------------


def failure_findings():
    path = os.path.join(STATE_DIR, "state.json") if STATE_DIR else ""
    state = {}
    if path and os.path.exists(path):
        state = json.load(open(path))
    today = date.today().isoformat()
    out = []
    for name in sorted(checked_sources):
        if name in failed_sources:
            entry = state.get(name) or {"runs": 0, "since": today}
            entry["runs"] += 1
            state[name] = entry
            if entry["runs"] >= FAILURE_RUNS:
                out.append({
                    "key": f"watch: {name} unreachable since {entry['since']}",
                    "title": f"Security watch: {name} unreachable since {entry['since']}",
                    "section": "Security watch",
                    "text": f"The daily security watch couldn't read {name} in "
                            f"{entry['runs']} runs in a row. Its findings are "
                            "missing until it works again; see the run's warnings.",
                    "todo": "Check whether the source moved or changed its "
                            "format and update `.github/scripts/security_watch.py`.",
                })
        else:
            state.pop(name, None)
    if path:
        os.makedirs(STATE_DIR, exist_ok=True)
        json.dump(state, open(path, "w"), indent=2)
    return out


# --- release pull request -------------------------------------------------------

RELEASE_BRANCH = "security-release"
RELEASE_LABEL = "security-release"
CHANGELOG = os.environ.get("CHANGELOG", "CHANGELOG.md")
VERSION_FILES = os.environ.get("VERSION_FILES", "").split()
TAG_PREFIX = os.environ.get("TAG_PREFIX", "v")
# A released version has a date; "## [1.1.0] - Unreleased" is not released.
HEADING = re.compile(r"^## \[?(\d+\.\d+\.\d+)\]? - \d{4}-\d{2}-\d{2}\s*$", re.M)


def bump(version, unreleased):
    major, minor, patch = vt(version)[:3]
    if re.search(r"^### Added", unreleased, re.M):
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


# "## [Unreleased]", or a planned version "## [1.1.0] - Unreleased".
UNRELEASED = re.compile(
    r"^## (?:\[?(\d+\.\d+\.\d+)\]? - )?\[?Unreleased\]?\s*\n(.*?)(?=^## )",
    re.M | re.S | re.I)
UNRELEASED_LINK = re.compile(r"^\[Unreleased\]: \S+\s*\n?", re.M | re.I)


def unreleased_body(text):
    m = UNRELEASED.search(text)
    return m.group(2).strip("\n") if m else ""


def tidy_sections(body):
    """The body with every `### Section` once (a repeated heading's items are
    appended to the first one) and one blank line before each heading. Hand-
    merged [Unreleased] sections have both flaws (ucg-config-backup 2.2.8,
    scanbutler 1.9.2); the release entry shouldn't copy them."""
    head, sections = [], {}
    current = head
    for line in body.splitlines():
        m = re.match(r"### (.+?)\s*$", line)
        if m:
            current = sections.setdefault(m.group(1), [])
        else:
            current.append(line)
    parts = ["\n".join(head).strip("\n")] if "".join(head).strip() else []
    parts += [f"### {name}\n" + "\n".join(lines).strip("\n") for name, lines in sections.items()]
    return "\n\n".join(p.rstrip("\n") for p in parts)


def add_to_section(body, section, intro, lines):
    """Append `intro` with `lines` as sub-items to `### section`."""
    block = intro + "".join(f"  - {l}\n" for l in lines)
    if re.search(rf"^### {section}\s*$", body, re.M):
        return re.sub(rf"^### {section}\s*\n", lambda _: f"### {section}\n" + block,
                      body, count=1, flags=re.M)
    return (body.rstrip("\n") + "\n\n" if body else "") + f"### {section}\n" + block


def dependency_updates(text):
    """Dependabot or Renovate updates on main since the last tag, not yet in
    [Unreleased].

    Updates that only touch .github/, .forgejo/ (workflows) or tools/
    (check scripts) don't change what users get and are left out."""
    tag = subprocess.run(["git", "describe", "--tags", "--abbrev=0",
                          "--match", f"{TAG_PREFIX}[0-9]*"],
                         capture_output=True, text=True)
    if tag.returncode:
        warn("no release tag found: no dependency updates")
        return []
    log = subprocess.run(["git", "log", "--format=%an%x09%s",
                          f"{tag.stdout.strip()}..HEAD", "--", ".",
                          ":(exclude).github", ":(exclude).forgejo",
                          ":(exclude)tools"],
                         capture_output=True, text=True, check=True).stdout
    body = unreleased_body(text)
    out = []
    for line in log.splitlines():
        author, _, subject = line.partition("\t")
        if author == "dependabot[bot]":
            m = re.match(r"(?i)bump (\S+) (.*?)(?: \(#\d+\))?$", subject)
        elif author == "Renovate Bot":  # the bot account on Forgejo
            m = re.match(r"(?i)(?:\w+\(deps\): )?update (?:dependency )?(\S+) "
                         r"((?:\w+ )?(?:digest )?to \S+?)(?: \[SECURITY\])?"
                         r"(?: \(#\d+\))?$", subject)
        else:
            m = None
        if not m:
            continue
        # Already described by hand (or a second bump of the same package).
        if m.group(1) in body or any(o.startswith(m.group(1) + " ") for o in out):
            continue
        out.append(f"{m.group(1)} {m.group(2)}")
    return out


def new_changelog(text, lines, repo, updates=()):
    """Changelog with the next version's entry; (text, old, new, notes)."""
    m = HEADING.search(text)
    if not m:
        raise RuntimeError(f"no released version in {CHANGELOG}")
    old = m.group(1)
    bracket = m.group(0).startswith("## [")
    unrel = UNRELEASED.search(text)
    body = tidy_sections(unreleased_body(text))
    planned = unrel.group(1) if unrel else None
    # A version planned by hand wins when it is newer than the last release.
    new = planned if planned and vt(planned) > vt(old) else bump(old, body)
    if updates:
        body = add_to_section(body, "Changed", "- Updated dependencies:\n", updates)
    if lines:
        body = add_to_section(body, "Security", "- Security updates of the distribution "
                              "packages, picked up by rebuilding the image:\n", lines)
    title = f"## [{new}] - {date.today().isoformat()}" if bracket else \
        f"## {new} - {date.today().isoformat()}"
    entry = f"{title}\n\n{body.strip()}\n\n"
    if unrel:
        text = text[:unrel.start()] + entry + text[unrel.end():]
    else:
        text = text[:m.start()] + entry + text[m.start():]
    # An "[Unreleased]: …compare/vOLD...HEAD" link has no heading any more.
    text = UNRELEASED_LINK.sub("", text)
    # Link definitions go newest first, above the previous version's. When
    # that one is missing, the topmost one marks the place; looking only for
    # the previous version's link stopped all later links once one was gone
    # (scanbutler from 1.6.1, wol-relay-container from 1.0.2).
    if bracket:
        url = (f"{SERVER}/{repo}/compare/"
               f"{TAG_PREFIX}{old}...{TAG_PREFIX}{new}")
        link = (re.search(rf"^\[{re.escape(old)}\]: \S+$", text, re.M)
                or re.search(r"^\[\d[^\]]*\]: \S+$", text, re.M))
        if link:
            text = text[:link.start()] + f"[{new}]: {url}\n" + text[link.start():]
        else:
            text = text.rstrip("\n") + f"\n\n[{new}]: {url}\n"
    return text, old, new, body.strip()


RELEASE_LINE = re.compile(r"^`([^`]+)` (\S+)(?: \((.+)\))?$")


def merge_release_lines(lines):
    """One line per package: the newest version with every advisory ID
    (CVE, GHSA, Debian TEMP-…). Two open
    findings for one package (an older update still open next to a newer
    one) listed the package twice with different versions (ha-addon 1.2.5)."""
    by_pkg, other = {}, []
    for line in lines:
        m = RELEASE_LINE.match(line)
        if not m:
            other.append(line)
            continue
        ver, cves = by_pkg.get(m.group(1), (m.group(2), set()))
        if deb_cmp(m.group(2), ver) > 0:
            ver = m.group(2)
        ids = {x.strip() for x in (m.group(3) or "").split(",") if x.strip()}
        by_pkg[m.group(1)] = (ver, cves | ids)
    merged = [f"`{pkg}` {ver}" + (f" ({', '.join(sorted(cves))})" if cves else "")
              for pkg, (ver, cves) in by_pkg.items()]
    return sorted(merged + other)


def bump_version_files(old, new):
    for path in VERSION_FILES:
        text = open(path).read()
        if os.path.basename(path) == "VERSION":
            text = text.replace(old, new, 1)
        else:
            # Only the line whose key is the version (`__version__ = "1.2.3"`,
            # `VERSION = "1.2.3"`, `version: "1.2.3"`, `"version": "1.2.3"`),
            # and the number as a whole: not `node_version: 21.0.1`.
            text, n = re.subn(
                rf"""^(\s*["']?(?:__version__|version)["']?\s*[:=]\s*["']?){re.escape(old)}(?![\w.])""",
                lambda m: m.group(1) + new, text, count=1, flags=re.M | re.I)
            if not n:
                raise RuntimeError(f"{path}: no version line with {old}")
        open(path, "w").write(text)


def release_pr(items):
    """Release pull request for security fixes (`items`) and unreleased
    changes; does nothing when there is neither."""
    token = os.environ.get("RELEASE_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token:
        warn("no RELEASE_TOKEN: no release pull request")
        return
    env = {**os.environ, "GH_TOKEN": token}
    run = lambda *a: subprocess.run(a, check=True, capture_output=True,
                                    text=True, env=env).stdout
    prs = json.loads(run("gh", "pr", "list", "--head", RELEASE_BRANCH,
                         "--state", "all", "--json", "state,closedAt"))
    if any(p["state"] == "OPEN" for p in prs):
        print("Release pull request already open.")
        return
    text = open(CHANGELOG).read()
    lines = merge_release_lines({i["line"] for i in items})
    updates = dependency_updates(text)
    if not lines:
        if not (unreleased_body(text) or updates):
            print("No unreleased changes.")
            return
        # Closing the pull request skips these changes until main changes.
        head = run("git", "log", "-1", "--format=%cI").strip()
        last = max((p["closedAt"] for p in prs if p["state"] == "CLOSED"), default="")
        closed = last and datetime.fromisoformat(last.replace("Z", "+00:00"))
        if closed and closed > datetime.fromisoformat(head):
            print("Release pull request was closed after the last change on main.")
            return
    text, old, new, notes = new_changelog(text, lines, repo, updates)
    run("git", "checkout", "-B", RELEASE_BRANCH)
    open(CHANGELOG, "w").write(text)
    bump_version_files(old, new)
    run("git", "add", CHANGELOG, *VERSION_FILES)
    run("git", "-c", "user.name=github-actions[bot]",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", f"Release {new}" + (" with security updates" if lines else ""))
    # The token goes to git through the environment, never in the URL or
    # argv (a failed push prints its command). The empty entry first clears
    # actions/checkout's GITHUB_TOKEN header, which can't start the pull
    # request's tests; git applies these entries after its config files.
    key = f"http.{SERVER}/.extraheader"
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    subprocess.run(["git", "push", "--force", f"{SERVER}/{repo}.git",
                    f"HEAD:refs/heads/{RELEASE_BRANCH}"],
                   check=True, capture_output=True, text=True,
                   env={**env, "GIT_CONFIG_COUNT": "2",
                        "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "",
                        "GIT_CONFIG_KEY_1": key,
                        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {auth}"})
    labels = json.loads(run("gh", "label", "list", "--limit", "200", "--json", "name"))
    if RELEASE_LABEL not in {n["name"] for n in labels}:
        run("gh", "label", "create", RELEASE_LABEL, "--color", "0E8A16",
            "--description", "Merging it publishes the release")
    closes = sorted({n for i in items for n in i["issues"]})
    if lines:
        why = ("The distribution already ships these fixes; rebuilding the "
               "image picks them up:\n\n" + "".join(f"- {l}\n" for l in lines))
    else:
        why = "Main has changes that aren't released yet (see the changelog entry).\n"
    body = (f"Release **{new}** (was {old}). " + why
            + "\n**Merging this pull request publishes the release**: the "
            f"release workflow tags `{TAG_PREFIX}{new}`, creates the release and the build "
            "publishes the image. Installations with automatic updates get it "
            "right after.\n\nChangelog entry:\n\n" + notes + "\n\n"
            + ("Fixes the findings in " + ", ".join(f"#{n}" for n in closes)
               + ". They stay open until the published image has the fix; "
               "the next run of the watch closes them then.\n" if closes else "")
            + "\n---\nOpened by the daily security watch. Close it without "
            "merging to skip this release (until main changes again).")
    title = f"Release {new}" + (": security updates" if lines else "")
    url = run("gh", "pr", "create", "--head", RELEASE_BRANCH, "--base", "main",
              "--title", title, "--body", body,
              "--label", RELEASE_LABEL).strip()
    print(f"Release pull request: {url}")


def publish_release():
    """After the release pull request is merged: tag and publish."""
    text = open(CHANGELOG).read()
    m = HEADING.search(text)
    version = m.group(1)
    end = re.compile(r"^## ", re.M).search(text, m.end())
    notes = text[m.end():end.start() if end else len(text)].strip()
    notes = re.sub(r"^\[\d+\.\d+\.\d+\]: \S+\s*$", "", UNRELEASED_LINK.sub("", notes),
                   flags=re.M).strip()
    tag = f"{TAG_PREFIX}{version}"
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                      capture_output=True).returncode == 0:
        print(f"{tag} exists already; nothing to do.")
        return
    git = ["git", "-c", "user.name=github-actions[bot]",
           "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
    subprocess.run(git + ["tag", "-a", tag, "-m", f"Release {version}"], check=True)
    # The checkout's credentials are RELEASE_TOKEN's, so the tag starts the build.
    subprocess.run(["git", "push", "origin", tag], check=True)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(notes + "\n")
    subprocess.run(["gh", "release", "create", tag, "--title", version,
                    "--notes-file", f.name, "--verify-tag"], check=True)
    print(f"Published {tag}")


# --- issues -------------------------------------------------------------------


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True,
                          check=True).stdout


def existing_issues():
    out = gh("issue", "list", "--state", "all", "--label", LABEL,
             "--limit", "1000", "--json", "number,title,state")
    return json.loads(out)


def stem(title):
    # The installed version may differ between runs; match on the rest.
    return title.split(" (image has")[0]


def ensure_label():
    names = json.loads(gh("label", "list", "--limit", "200", "--json", "name"))
    if LABEL not in {n["name"] for n in names}:
        gh("label", "create", LABEL, "--color", "B60205",
           "--description", "Opened by the daily security watch")


def main():
    inv = inventory()
    print(f"{IMAGE}: {inv['distro']} {inv['distro_version']}, "
          f"{len(inv['pkgs'])} packages")
    findings = trivy_findings(inv) + upgrade_findings(inv) + upstream_findings(inv)
    findings += bundled_findings(inv)
    findings += failure_findings()

    merged = {}
    for f in findings:
        if f["key"] in merged:
            merged[f["key"]]["sections"].append((f["section"], f["text"]))
        else:
            merged[f["key"]] = {**f, "sections": [(f["section"], f["text"])]}

    if not merged:
        print("Nothing found.")
    issues = [] if DRY_RUN else existing_issues()
    if not DRY_RUN:
        ensure_label()
    release_items = []
    run_id = os.environ.get("GITHUB_RUN_ID")
    # A run outside a workflow has no run to link to; its caller may name
    # where its log is in WATCH_ORIGIN.
    origin = (f"([run]({SERVER}/{os.environ.get('GITHUB_REPOSITORY', '')}"
              f"/actions/runs/{run_id}))" if run_id
              else os.environ.get("WATCH_ORIGIN", "outside a workflow run"))
    for f in merged.values():
        known = [i for i in issues if stem(i["title"]) == stem(f["title"])]
        if f.get("release"):
            # Fixed by a rebuild: part of the release pull request, unless
            # the issue was closed without a fix (dismissed).
            open_ = [i["number"] for i in known if i["state"] == "OPEN"]
            if open_ or not known:
                release_items.append({"line": f["release"], "issues": open_})
        if known:
            print(f"Already reported: {f['title']}")
            continue
        body = f"Image: `{IMAGE}`\n\n"
        body += "\n\n".join(f"### {s}\n\n{t}" for s, t in f["sections"])
        body += f"\n\n### What to do\n\n{f['todo']}\n\n"
        body += ("---\nOpened by the daily security watch "
                 f"{origin}. Close this issue after the release "
                 "that fixes it; a closed issue isn't opened again.")
        if DRY_RUN:
            print(f"\n=== {f['title']}\n{body}")
        else:
            url = gh("issue", "create", "--title", f["title"], "--label", LABEL,
                     "--body", body).strip()
            print(f"Opened: {f['title']}")
            if f.get("release") and release_items:
                release_items[-1]["issues"].append(int(url.rsplit("/", 1)[1]))
    if not DRY_RUN:
        close_fixed(issues, merged)
        release_pr(release_items)


def close_fixed(issues, merged):
    """Close "available" issues the published image no longer has.

    Only when both sources that open them were read in this run: a missing
    finding is no proof of a fix while Trivy or the package index failed."""
    if failed_sources & {"Trivy", "package index"}:
        return
    current = {stem(f["title"]) for f in merged.values()}
    for i in issues:
        name = stem(i["title"])
        if i["state"] == "OPEN" and name.startswith("Security: ") and name.endswith(" available") \
                and name not in current:
            gh("issue", "close", str(i["number"]), "--reason", "completed", "--comment",
               f"The published image `{IMAGE}` no longer has this finding "
               "(checked by the daily security watch).")
            print(f"Closed (fixed in the image): {i['title']}")


if __name__ == "__main__":
    try:
        publish_release() if sys.argv[1:] == ["release"] else main()
    except subprocess.CalledProcessError as e:
        print(e.stderr or e, file=sys.stderr)
        raise
