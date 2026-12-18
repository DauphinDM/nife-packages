#!/usr/bin/env python3
"""Build the signed Nife package repository GitHub Pages site.

Inputs are the release assets for one Nife version, a public signing key plus
fingerprint under ``site-src/``, and a GNUPGHOME containing the matching secret
key. The complete site is built in a temporary directory and swapped into place
only after every repository and signature has been verified.

Requires Python 3 stdlib plus the external tools gpg, dpkg-deb, rpm/rpmsign,
rpmkeys, createrepo_c, repo-add and gpgconf.
"""

from __future__ import annotations

import argparse
import email.utils
import gzip
import hashlib
import html
import os
import re
import shlex
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

SITE_URL = "https://dauphindm.github.io/nife-packages/"

APT_COMPONENT = "main"
APT_SUITE = "stable"
APT_ARCH = "amd64"


def log(message: str) -> None:
    print(f"[build_repo] {message}", flush=True)


def fail(message: str) -> "NoReturn":
    raise SystemExit(f"[build_repo] error: {message}")


def run(
    cmd: list[str | Path],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    argv = [str(part) for part in cmd]
    pretty = " ".join(shlex.quote(part) for part in argv)
    log(f"$ {pretty}")
    proc_env = os.environ.copy()
    proc_env.setdefault("LC_ALL", "C")
    if env:
        proc_env.update(env)
    result = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=proc_env,
        text=True,
        capture_output=True,
    )
    if check and result.returncode != 0:
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if output:
            print(output[-8000:], file=sys.stderr)
        fail(f"command failed ({result.returncode}): {pretty}")
    if not capture and result.stdout:
        print(result.stdout, end="")
    return result


def gpg_cmd() -> list[str]:
    return [
        "gpg",
        "--batch",
        "--yes",
        "--no-tty",
        "--pinentry-mode",
        "loopback",
    ]


def gpg_sign(*args: str, cwd: Path | None = None) -> None:
    run(gpg_cmd() + list(args), cwd=cwd, capture=True)


def gpg_verify(*args: str, fingerprint: str) -> None:
    result = run(
        gpg_cmd() + ["--status-fd", "1", "--verify", *args], capture=True
    )
    valid = [
        line
        for line in result.stdout.splitlines()
        if line.startswith("[GNUPG:] VALIDSIG ")
    ]
    if not any(fingerprint in line.split() for line in valid):
        fail(
            f"gpg verification did not report a valid signature from {fingerprint}: "
            f"{' '.join(args)}"
        )


def colon_fingerprints(text: str) -> list[str]:
    return [line.split(":")[9] for line in text.splitlines() if line.startswith("fpr:")]


def resolve_signing_key(requested_key: str) -> str:
    result = run(
        [
            "gpg",
            "--batch",
            "--no-tty",
            "--with-colons",
            "--list-secret-keys",
            requested_key,
        ],
        capture=True,
    )
    fingerprints = colon_fingerprints(result.stdout)
    if not fingerprints:
        fail(f"no secret signing key matched {requested_key}")
    fingerprint = fingerprints[0]
    if not any(line.startswith("sec:") for line in result.stdout.splitlines()):
        fail(f"key {fingerprint} has no secret material in the active GNUPGHOME")
    return fingerprint


def check_public_key(public_key: Path, fingerprint: str) -> None:
    if not public_key.is_file():
        fail(f"missing public key: {public_key}")
    result = run(
        ["gpg", "--batch", "--no-tty", "--with-colons", "--show-keys", str(public_key)],
        capture=True,
    )
    fingerprints = colon_fingerprints(result.stdout)
    if fingerprint not in fingerprints:
        fail(
            f"public key {public_key} does not contain fingerprint {fingerprint}"
        )


def check_tracked_fingerprint(fingerprint_file: Path, fingerprint: str) -> None:
    if not fingerprint_file.is_file():
        fail(f"missing fingerprint file: {fingerprint_file}")
    tracked = fingerprint_file.read_text(encoding="utf-8").strip().splitlines()
    if not tracked or tracked[0].strip().upper() != fingerprint.upper():
        fail(
            f"{fingerprint_file} does not match signing key fingerprint {fingerprint}"
        )


def pick_asset(assets_dir: Path, patterns: list[str], description: str) -> Path:
    for pattern in patterns:
        matches = sorted(
            path for path in assets_dir.glob(pattern) if path.is_file()
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and pattern == patterns[-1]:
            names = ", ".join(path.name for path in matches)
            fail(f"multiple {description} assets matched {pattern}: {names}")
    fail(f"missing {description} asset in {assets_dir} (tried {', '.join(patterns)})")


def file_digests(path: Path) -> tuple[int, dict[str, str]]:
    hashes = {
        "md5": hashlib.md5(),
        "sha1": hashlib.sha1(),
        "sha256": hashlib.sha256(),
        "sha512": hashlib.sha512(),
    }
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            size += len(chunk)
            for digest in hashes.values():
                digest.update(chunk)
    return size, {name: digest.hexdigest() for name, digest in hashes.items()}


def bytes_digests(data: bytes) -> dict[str, str]:
    return {
        "md5": hashlib.md5(data).hexdigest(),
        "sha1": hashlib.sha1(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "sha512": hashlib.sha512(data).hexdigest(),
    }


def parse_control(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[0] in " \t":
            if current is None:
                fail(f"unexpected continuation line in control data: {line!r}")
            fields[current] += "\n" + line
            continue
        if ":" not in line:
            fail(f"malformed control field: {line!r}")
        name, value = line.split(":", 1)
        current = name.strip()
        if current in fields:
            fail(f"duplicate control field: {current}")
        fields[current] = value[1:] if value.startswith(" ") else value
    return fields


def deb_installed_size(deb: Path) -> str:
    result = run(["dpkg-deb", "-c", str(deb)], capture=True)
    total = 0
    for line in result.stdout.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6 or parts[0].startswith("d"):
            continue
        try:
            total += int(parts[2])
        except ValueError:
            continue
    return str(max(1, (total + 1023) // 1024))


def apt_packages_stanza(deb: Path, repo_filename: str) -> tuple[str, str]:
    result = run(["dpkg-deb", "-f", str(deb)], capture=True)
    control = parse_control(result.stdout)
    for required in ("Package", "Version", "Architecture", "Maintainer", "Description"):
        value = control.get(required, "").strip()
        if not value:
            fail(f"{deb.name} is missing required control field {required}")

    version = control["Version"]
    if "-" not in version:
        fail(f"{deb.name} has an unexpected Version field: {version}")

    installed_size = control.get("Installed-Size", "").strip()
    if not installed_size:
        installed_size = deb_installed_size(deb)

    size, digests = file_digests(deb)
    lines: list[str] = []
    for field in (
        "Package",
        "Version",
        "Architecture",
        "Maintainer",
    ):
        lines.append(f"{field}: {control[field]}")
    lines.append(f"Installed-Size: {installed_size}")
    for field in ("Depends", "Section", "Priority", "Homepage"):
        value = control.get(field, "").strip()
        if value:
            lines.append(f"{field}: {value}")
    lines.append(f"Description: {control['Description']}")
    lines.append(f"Filename: {repo_filename}")
    lines.append(f"Size: {size}")
    lines.append(f"MD5sum: {digests['md5']}")
    lines.append(f"SHA1: {digests['sha1']}")
    lines.append(f"SHA256: {digests['sha256']}")
    lines.append(f"SHA512: {digests['sha512']}")
    return "\n".join(lines) + "\n", version


def release_date() -> str:
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    timestamp = int(epoch) if epoch and epoch.isdigit() else int(time.time())
    stamp = email.utils.formatdate(timestamp, usegmt=True)
    return stamp.replace(" GMT", " UTC")


def check_package_version(actual: str, expected: str, kind: str, name: str) -> None:
    if actual != expected and not actual.startswith(expected + "-"):
        fail(
            f"{kind} asset {name} has version {actual}, expected {expected} (or {expected}-<release>)"
        )


def write_apt_repo(
    site: Path, deb_src: Path, fingerprint: str, expected_version: str
) -> None:
    apt_dir = site / "apt"
    pool_dir = apt_dir / "pool" / "main" / "n" / "nife"
    dist_dir = apt_dir / "dists" / APT_SUITE
    binary_dir = dist_dir / APT_COMPONENT / f"binary-{APT_ARCH}"
    pool_dir.mkdir(parents=True, exist_ok=True)
    binary_dir.mkdir(parents=True, exist_ok=True)

    deb_dest = pool_dir / deb_src.name
    shutil.copyfile(deb_src, deb_dest)
    os.chmod(deb_dest, 0o644)

    repo_filename = f"pool/{APT_COMPONENT}/n/nife/{deb_dest.name}"
    stanza, deb_version = apt_packages_stanza(deb_dest, repo_filename)
    check_package_version(deb_version, expected_version, "Debian", deb_dest.name)
    packages = stanza.encode("utf-8")
    packages_gz = gzip.compress(packages, compresslevel=9, mtime=0)

    packages_path = binary_dir / "Packages"
    packages_gz_path = binary_dir / "Packages.gz"
    packages_path.write_bytes(packages)
    packages_gz_path.write_bytes(packages_gz)

    index_entries = [
        (f"{APT_COMPONENT}/binary-{APT_ARCH}/Packages", packages),
        (f"{APT_COMPONENT}/binary-{APT_ARCH}/Packages.gz", packages_gz),
    ]
    release_lines = [
        "Origin: nife",
        "Label: nife",
        f"Suite: {APT_SUITE}",
        f"Codename: {APT_SUITE}",
        f"Date: {release_date()}",
        f"Architectures: {APT_ARCH}",
        f"Components: {APT_COMPONENT}",
        "Description: Nife package repository",
    ]
    for field, algorithm in (
        ("MD5Sum", "md5"),
        ("SHA1", "sha1"),
        ("SHA256", "sha256"),
        ("SHA512", "sha512"),
    ):
        release_lines.append(f"{field}:")
        for relative_path, data in index_entries:
            digest = bytes_digests(data)[algorithm]
            release_lines.append(f" {digest} {len(data)} {relative_path}")
    release_text = "\n".join(release_lines) + "\n"
    release_path = dist_dir / "Release"
    release_path.write_text(release_text, encoding="utf-8")

    inrelease_path = dist_dir / "InRelease"
    release_gpg_path = dist_dir / "Release.gpg"
    gpg_sign(
        "--local-user",
        fingerprint,
        "--digest-algo",
        "SHA512",
        "--clearsign",
        "--output",
        str(inrelease_path),
        str(release_path),
    )
    gpg_sign(
        "--local-user",
        fingerprint,
        "--digest-algo",
        "SHA512",
        "--armor",
        "--detach-sign",
        "--output",
        str(release_gpg_path),
        str(release_path),
    )
    gpg_verify(str(inrelease_path), fingerprint=fingerprint)
    gpg_verify(str(release_gpg_path), str(release_path), fingerprint=fingerprint)
    log(f"apt repository built for nife {deb_version} ({deb_dest.name})")


def sign_rpm(rpm_path: Path, fingerprint: str, public_key: Path) -> None:
    gpg_path = shutil.which("gpg")
    if not gpg_path:
        fail("gpg not found in PATH")
    gpg_home = run(
        ["gpgconf", "--list-dirs", "homedir"], capture=True
    ).stdout.strip()
    sign_binary = "rpmsign" if shutil.which("rpmsign") else "rpm"
    defines = [
        "--define",
        f"__gpg {gpg_path}",
        "--define",
        f"_gpg_name {fingerprint}",
        "--define",
        f"_gpg_path {gpg_home}",
        "--define",
        "_gpg_sign_cmd_extra_args --batch --no-tty --pinentry-mode loopback",
    ]
    run([sign_binary, "--addsign", *defines, str(rpm_path)])

    with tempfile.TemporaryDirectory(prefix="nife-rpmdb-") as rpmdb:
        run(["rpmkeys", "--dbpath", rpmdb, "--import", str(public_key)], capture=True)
        result = run(
            ["rpmkeys", "--dbpath", rpmdb, "--checksig", "-v", str(rpm_path)],
            capture=True,
        )
    output = result.stdout + result.stderr
    if "Signature, key ID" not in output or "OK" not in output:
        fail(f"rpm signature verification failed for {rpm_path}:\n{output}")


def write_rpm_repo(
    site: Path,
    rpm_src: Path,
    fingerprint: str,
    public_key: Path,
    expected_version: str,
) -> None:
    rpm_dir = site / "rpm" / "x86_64"
    rpm_dir.mkdir(parents=True, exist_ok=True)
    rpm_dest = rpm_dir / rpm_src.name
    shutil.copyfile(rpm_src, rpm_dest)
    os.chmod(rpm_dest, 0o644)

    query = run(
        [
            "rpm",
            "-qp",
            "--nosignature",
            "--queryformat",
            "%{VERSION}-%{RELEASE}",
            str(rpm_dest),
        ],
        capture=True,
    ).stdout.strip()
    check_package_version(query, expected_version, "RPM", rpm_dest.name)

    sign_rpm(rpm_dest, fingerprint, public_key)
    run(["createrepo_c", "--quiet", str(rpm_dir)], capture=True)

    repomd = rpm_dir / "repodata" / "repomd.xml"
    if not repomd.is_file():
        fail("createrepo_c did not create repodata/repomd.xml")
    repomd_sig = rpm_dir / "repodata" / "repomd.xml.asc"
    gpg_sign(
        "--local-user",
        fingerprint,
        "--digest-algo",
        "SHA512",
        "--armor",
        "--detach-sign",
        "--output",
        str(repomd_sig),
        str(repomd),
    )
    gpg_verify(str(repomd_sig), str(repomd), fingerprint=fingerprint)
    log(f"rpm repository built ({rpm_dest.name})")


def write_arch_repo(
    site: Path, arch_src: Path, fingerprint: str, expected_version: str
) -> None:
    arch_dir = site / "arch" / "x86_64"
    arch_dir.mkdir(parents=True, exist_ok=True)
    pkg_dest = arch_dir / arch_src.name
    shutil.copyfile(arch_src, pkg_dest)
    os.chmod(pkg_dest, 0o644)

    pkg_sig = Path(str(pkg_dest) + ".sig")
    gpg_sign(
        "--local-user",
        fingerprint,
        "--digest-algo",
        "SHA512",
        "--detach-sign",
        "--output",
        str(pkg_sig),
        str(pkg_dest),
    )
    gpg_verify(str(pkg_sig), str(pkg_dest), fingerprint=fingerprint)

    run(
        [
            "repo-add",
            "--sign",
            "--key",
            fingerprint,
            "nife.db.tar.gz",
            pkg_dest.name,
        ],
        cwd=arch_dir,
        capture=True,
    )

    for base in ("nife.db", "nife.files"):
        source = arch_dir / f"{base}.tar.gz"
        source_sig = arch_dir / f"{base}.tar.gz.sig"
        if not source.is_file() or not source_sig.is_file():
            fail(f"repo-add did not produce {source.name} and its signature")
        gpg_verify(str(source_sig), str(source), fingerprint=fingerprint)
        for suffix, original in (("", source), (".sig", source_sig)):
            target = arch_dir / f"{base}{suffix}"
            if target.is_symlink() or target.exists():
                target.unlink()
            shutil.copyfile(original, target)
            os.chmod(target, 0o644)
        gpg_verify(
            str(arch_dir / f"{base}.sig"),
            str(arch_dir / base),
            fingerprint=fingerprint,
        )

    with tarfile.open(arch_dir / "nife.db.tar.gz", "r:gz") as archive:
        desc_member = next(
            (member for member in archive.getmembers() if member.name.endswith("/desc")),
            None,
        )
        if desc_member is None:
            fail("Arch repository database has no desc entry")
        extracted = archive.extractfile(desc_member)
        if extracted is None:
            fail("could not read Arch repository desc entry")
        desc_lines = extracted.read().decode("utf-8").splitlines()
    try:
        version_index = desc_lines.index("%VERSION%")
        arch_version = desc_lines[version_index + 1]
    except (ValueError, IndexError):
        fail("Arch repository desc entry is missing %VERSION%")
    check_package_version(arch_version, expected_version, "Arch", pkg_dest.name)

    log(f"arch repository built ({pkg_dest.name})")


INDEX_TEMPLATE = string.Template(
    """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nife package repositories</title>
<style>
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  line-height: 1.55;
  background: #f7f7f8;
  color: #1d1d20;
}
main { max-width: 860px; margin: 0 auto; padding: 2.5rem 1.25rem 4rem; }
h1 { margin: 0 0 0.25rem; font-size: 2rem; }
h2 { margin-top: 2.25rem; font-size: 1.25rem; }
p { margin: 0.65rem 0; }
a { color: #2457c5; }
code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
pre {
  overflow-x: auto;
  padding: 0.9rem 1rem;
  border-radius: 8px;
  background: #1e1f24;
  color: #f2f2f4;
  font-size: 0.88rem;
  line-height: 1.45;
}
pre code { color: inherit; }
.key {
  padding: 0.8rem 1rem;
  border-radius: 8px;
  background: #e9eaf0;
  overflow-wrap: anywhere;
}
.muted { color: #5b5d68; }
footer { margin-top: 3rem; font-size: 0.85rem; }
@media (prefers-color-scheme: dark) {
  body { background: #141519; color: #e8e8ee; }
  a { color: #8ab4ff; }
  .key { background: #23252d; }
  .muted { color: #a3a6b5; }
}
</style>
</head>
<body>
<main>
<h1>Nife packages</h1>
<p class="muted">Signed apt, dnf/rpm, and pacman repositories for Nife. Current release: <strong>$version</strong>.</p>

<p>All packages and repository metadata are signed with the Nife Package Signing key.</p>
<p class="key"><strong>Fingerprint:</strong> <code>$fingerprint</code><br>
<strong>Public key:</strong> <a href="nife-packages.asc">nife-packages.asc</a> &middot; <a href="fingerprint.txt">fingerprint.txt</a></p>

<h2>Debian / Ubuntu (apt)</h2>
<pre><code>$apt_commands</code></pre>

<h2>Fedora / RHEL (dnf)</h2>
<pre><code>$dnf_commands</code></pre>

<h2>Arch Linux (pacman)</h2>
<pre><code>$pacman_commands</code></pre>

<h2>Repository layout</h2>
<ul>
<li><a href="apt/">apt/</a> &mdash; Debian pool and signed <code>dists/stable</code> indexes</li>
<li><a href="rpm/x86_64/">rpm/x86_64/</a> &mdash; signed RPM and <code>repodata/</code> metadata with <code>repomd.xml.asc</code></li>
<li><a href="arch/x86_64/">arch/x86_64/</a> &mdash; signed Arch package, database, and files indexes</li>
<li><a href="nife-packages.asc">nife-packages.asc</a> &mdash; public signing key</li>
<li><a href="README.md">README.md</a> &mdash; repository documentation</li>
</ul>

<footer class="muted">Built automatically from the latest <a href="https://github.com/DauphinDM/nife/releases">DauphinDM/nife</a> release.</footer>
</main>
</body>
</html>
"""
)


def write_index(site: Path, version: str, fingerprint: str) -> None:
    apt_commands = "\n".join(
        [
            "sudo install -d -m 0755 /etc/apt/keyrings",
            f"curl -fsSL {SITE_URL}nife-packages.asc | sudo tee /etc/apt/keyrings/nife-packages.asc >/dev/null",
            f'echo "deb [signed-by=/etc/apt/keyrings/nife-packages.asc] {SITE_URL}apt stable main" | sudo tee /etc/apt/sources.list.d/nife.list',
            "sudo apt-get update",
            "sudo apt-get install nife",
        ]
    )
    dnf_commands = "\n".join(
        [
            "sudo tee /etc/yum.repos.d/nife.repo >/dev/null <<'EOF'",
            "[nife]",
            "name=Nife",
            f"baseurl={SITE_URL}rpm/x86_64/",
            "enabled=1",
            "gpgcheck=1",
            "repo_gpgcheck=1",
            f"gpgkey={SITE_URL}nife-packages.asc",
            "EOF",
            "sudo dnf install nife",
        ]
    )
    pacman_commands = "\n".join(
        [
            f"curl -fsSL {SITE_URL}nife-packages.asc -o /tmp/nife-packages.asc",
            "sudo pacman-key --add /tmp/nife-packages.asc",
            f"sudo pacman-key --lsign-key {fingerprint}",
            "sudo tee -a /etc/pacman.conf >/dev/null <<'EOF'",
            "",
            "[nife]",
            "SigLevel = Required DatabaseRequired",
            f"Server = {SITE_URL}arch/x86_64",
            "EOF",
            "sudo pacman -Syu nife",
        ]
    )
    page = INDEX_TEMPLATE.substitute(
        version=html.escape(version),
        fingerprint=html.escape(fingerprint),
        apt_commands=html.escape(apt_commands),
        dnf_commands=html.escape(dnf_commands),
        pacman_commands=html.escape(pacman_commands),
    )
    (site / "index.html").write_text(page, encoding="utf-8")


def validate_site(site: Path) -> None:
    required = [
        "index.html",
        "nife-packages.asc",
        "fingerprint.txt",
        "apt/dists/stable/InRelease",
        "apt/dists/stable/Release",
        "apt/dists/stable/Release.gpg",
        "apt/dists/stable/main/binary-amd64/Packages",
        "apt/dists/stable/main/binary-amd64/Packages.gz",
        "rpm/x86_64/repodata/repomd.xml",
        "rpm/x86_64/repodata/repomd.xml.asc",
        "arch/x86_64/nife.db",
        "arch/x86_64/nife.db.sig",
        "arch/x86_64/nife.files",
        "arch/x86_64/nife.files.sig",
    ]
    for relative in required:
        path = site / relative
        if not path.is_file() or path.is_symlink():
            fail(f"missing expected site file: {relative}")
    for path in site.rglob("*"):
        if path.is_symlink():
            fail(f"site contains a symlink, which Pages artifacts may not preserve: {path}")
        if path.name.endswith((".tmp", ".part")):
            fail(f"site contains a temporary file: {path}")
    if not any((site / "apt" / "pool" / "main" / "n" / "nife").glob("*.deb")):
        fail("apt pool is missing the .deb package")
    if not any((site / "rpm" / "x86_64").glob("*.rpm")):
        fail("rpm/x86_64 is missing the .rpm package")
    if not any((site / "arch" / "x86_64").glob("*.pkg.tar.zst")):
        fail("arch/x86_64 is missing the Arch package")


def build_site(
    *,
    assets_dir: Path,
    site: Path,
    version: str,
    key_id: str,
    site_src: Path,
    readme: Path | None,
) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        fail(f"version must be X.Y.Z, got {version!r}")
    if not assets_dir.is_dir():
        fail(f"assets directory not found: {assets_dir}")

    fingerprint = resolve_signing_key(key_id)
    public_key = site_src / "nife-packages.asc"
    fingerprint_file = site_src / "fingerprint.txt"
    check_public_key(public_key, fingerprint)
    check_tracked_fingerprint(fingerprint_file, fingerprint)
    log(f"signing key: {fingerprint}")

    deb_src = pick_asset(
        assets_dir,
        [
            f"nife_{version}-1_amd64.deb",
            f"nife_{version}-*_amd64.deb",
            f"nife_{version}_*_amd64.deb",
            "*.deb",
        ],
        "Debian",
    )
    rpm_src = pick_asset(
        assets_dir,
        [
            f"nife-{version}-1.x86_64.rpm",
            f"nife-{version}-*.x86_64.rpm",
            f"nife-{version}-1.*.rpm",
            "*.rpm",
        ],
        "RPM",
    )
    arch_src = pick_asset(
        assets_dir,
        [
            f"nife-{version}-1-x86_64.pkg.tar.zst",
            f"nife-{version}-*-x86_64.pkg.tar.zst",
            f"nife-{version}-1-*.pkg.tar.zst",
            "*.pkg.tar.zst",
        ],
        "Arch",
    )
    log(f"assets: {deb_src.name}, {rpm_src.name}, {arch_src.name}")

    os.umask(0o022)
    site_parent = site.parent
    site_parent.mkdir(parents=True, exist_ok=True)
    temp_site = Path(
        tempfile.mkdtemp(prefix=f".{site.name}.build-", dir=str(site_parent))
    )
    temp_site.chmod(0o755)
    try:
        shutil.copyfile(public_key, temp_site / "nife-packages.asc")
        os.chmod(temp_site / "nife-packages.asc", 0o644)
        shutil.copyfile(fingerprint_file, temp_site / "fingerprint.txt")
        os.chmod(temp_site / "fingerprint.txt", 0o644)
        if readme and readme.is_file():
            shutil.copyfile(readme, temp_site / "README.md")
            os.chmod(temp_site / "README.md", 0o644)

        # The repo signing checks use the staged public key as well.
        staged_public_key = temp_site / "nife-packages.asc"
        write_apt_repo(temp_site, deb_src, fingerprint, version)
        write_rpm_repo(temp_site, rpm_src, fingerprint, staged_public_key, version)
        write_arch_repo(temp_site, arch_src, fingerprint, version)
        write_index(temp_site, version, fingerprint)
        validate_site(temp_site)

        if site.is_symlink() or site.is_file():
            fail(f"refusing to replace non-directory site path: {site}")
        if site.exists():
            shutil.rmtree(site)
        os.replace(temp_site, site)
    except BaseException:
        shutil.rmtree(temp_site, ignore_errors=True)
        raise

    log(f"site written to {site}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--assets-dir",
        required=True,
        type=Path,
        help="directory containing the .deb, .rpm, and .pkg.tar.zst release assets",
    )
    parser.add_argument(
        "--site",
        required=True,
        type=Path,
        help="output site directory (replaced only after a successful build)",
    )
    parser.add_argument("--version", required=True, help="release version X.Y.Z")
    parser.add_argument(
        "--key-id",
        required=True,
        help="fingerprint or key id of the secret signing key in GNUPGHOME",
    )
    parser.add_argument(
        "--site-src",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "site-src",
        help="directory with nife-packages.asc and fingerprint.txt",
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "README.md",
        help="README copied to the site root when present",
    )
    args = parser.parse_args()
    build_site(
        assets_dir=args.assets_dir.resolve(),
        site=args.site.resolve(),
        version=args.version,
        key_id=args.key_id,
        site_src=args.site_src.resolve(),
        readme=args.readme.resolve(),
    )


if __name__ == "__main__":
    main()
