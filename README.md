# nife-packages

Signed apt, dnf/rpm, and pacman package repositories for
[Nife](https://github.com/DauphinDM/nife), published with GitHub Pages at
<https://dauphindm.github.io/nife-packages/>.

The `publish.yml` workflow builds the site from the latest `DauphinDM/nife`
release. Packages and repository metadata are signed with the Nife Package
Signing key:

- UID: `Nife Package Signing <53043033+DauphinDM@users.noreply.github.com>`
- Fingerprint: `6956B753A5C1751DA32C42AB6CB270459AF64E01`
- Public key: <https://dauphindm.github.io/nife-packages/nife-packages.asc>

## Install

### Debian / Ubuntu (apt)

```sh
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://dauphindm.github.io/nife-packages/nife-packages.asc | sudo tee /etc/apt/keyrings/nife-packages.asc >/dev/null
echo "deb [signed-by=/etc/apt/keyrings/nife-packages.asc] https://dauphindm.github.io/nife-packages/apt stable main" | sudo tee /etc/apt/sources.list.d/nife.list
sudo apt-get update
sudo apt-get install nife
nifec --version
```

### Fedora / RHEL (dnf)

```sh
sudo tee /etc/yum.repos.d/nife.repo >/dev/null <<'EOF'
[nife]
name=Nife
baseurl=https://dauphindm.github.io/nife-packages/rpm/x86_64/
enabled=1
gpgcheck=1
repo_gpgcheck=1
gpgkey=https://dauphindm.github.io/nife-packages/nife-packages.asc
EOF
sudo dnf install nife
nifec --version
```

### Arch Linux (pacman)

```sh
curl -fsSL https://dauphindm.github.io/nife-packages/nife-packages.asc -o /tmp/nife-packages.asc
sudo pacman-key --add /tmp/nife-packages.asc
sudo pacman-key --lsign-key 6956B753A5C1751DA32C42AB6CB270459AF64E01
sudo tee -a /etc/pacman.conf >/dev/null <<'EOF'

[nife]
SigLevel = Required DatabaseRequired
Server = https://dauphindm.github.io/nife-packages/arch/x86_64
EOF
sudo pacman -Syu nife
nifec --version
```

On an Arch system whose pacman keyring has never been initialized, run
`sudo pacman-key --init && sudo pacman-key --populate archlinux` once before
adding the Nife key. `pacman-key --lsign-key` marks the fingerprint as locally
trusted for this machine.

## Repository layout

- `apt/pool/main/n/nife/nife_<version>-1_amd64.deb` — package pool.
- `apt/dists/stable/` — `Release`, clearsigned `InRelease`, detached
  `Release.gpg`, and `main/binary-amd64/Packages(.gz)`.
- `rpm/x86_64/nife-<version>-1.x86_64.rpm`, signed with `rpmsign`, plus
  `createrepo_c` metadata in `rpm/x86_64/repodata/` with detached
  `repomd.xml.asc`.
- `arch/x86_64/nife-<version>-1-x86_64.pkg.tar.zst` and `.sig`, plus
  `nife.db.tar.gz`, `nife.files.tar.gz` and their signatures. `nife.db`,
  `nife.db.sig`, `nife.files`, and `nife.files.sig` are regular-file copies so
  GitHub Pages does not depend on symlinks.
- `nife-packages.asc`, `fingerprint.txt`, `index.html`, `README.md`.

## How the workflow works

`.github/workflows/publish.yml` runs on manual `workflow_dispatch` and daily at
`04:23 UTC`.

1. Resolves the latest release tag of `DauphinDM/nife` with `gh`. The tag must
   match `vX.Y.Z`; the workflow downloads
   `nife_X.Y.Z-1_amd64.deb`, `nife-X.Y.Z-1.x86_64.rpm`, and
   `nife-X.Y.Z-1-x86_64.pkg.tar.zst` into `incoming/`.
2. Installs `gnupg`, `rpm`, `createrepo-c`, `dpkg-dev`,
   `pacman-package-manager`, `makepkg`, `libarchive-tools`, and `zstd` on
   `ubuntu-24.04`. `makepkg` provides libmakepkg for `repo-add`; `libarchive-tools`
   provides `bsdtar`.
3. Imports `NIFE_GPG_PRIVATE_KEY` into a temporary `GNUPGHOME` (mode 0700) and
   checks that it contains the expected fingerprint.
4. Runs `scripts/build_repo.py`, which stages the complete site in a temporary
   directory, signs and verifies every repository and signature, and only then
   replaces `site/`.
5. Removes the temporary GNUPGHOME and incoming assets, uploads `site/` with
   `actions/upload-pages-artifact@v3`, and deploys with
   `actions/deploy-pages@v4` to the `github-pages` environment.

Required repository setup:

- Actions secret `NIFE_GPG_PRIVATE_KEY` containing the ASCII-armored private
  key for `6956B753A5C1751DA32C42AB6CB270459AF64E01` (stored only in the
  secret and a protected backup outside git).
- **Settings → Pages → Build and deployment → Source: GitHub Actions**.
- The workflow needs `contents: read`, `pages: write`, and `id-token: write`.

Run it manually with:

```sh
gh workflow run publish.yml --repo DauphinDM/nife-packages
```

## Local build and test

On Ubuntu 24.04 (or a container using those packages):

```sh
sudo apt-get update
sudo apt-get install -y gnupg rpm createrepo-c dpkg-dev \
  pacman-package-manager makepkg libarchive-tools zstd python3
```

With the private signing key available in the active `GNUPGHOME` (the default
keyring locally) and release assets in `incoming/`:

```sh
mkdir -p incoming
cp ../nife/dist/deb/nife_0.5.0-1_amd64.deb incoming/
cp ../nife/dist/rpm/nife-0.5.0-1.x86_64.rpm incoming/
cp ../nife/dist/arch/nife-0.5.0-1-x86_64.pkg.tar.zst incoming/

python3 scripts/build_repo.py \
  --assets-dir incoming \
  --site site \
  --version 0.5.0 \
  --key-id 6956B753A5C1751DA32C42AB6CB270459AF64E01
```

The build signs noninteractively (the key has no passphrase), verifies the
signatures, and fails without replacing an existing `site/` if anything is
missing or invalid. To test locally:

```sh
gpg --verify site/apt/dists/stable/InRelease
gpg --verify site/apt/dists/stable/Release.gpg site/apt/dists/stable/Release
gpg --verify site/rpm/x86_64/repodata/repomd.xml.asc site/rpm/x86_64/repodata/repomd.xml
gpg --verify site/arch/x86_64/nife.db.sig site/arch/x86_64/nife.db
gpg --verify site/arch/x86_64/nife.files.sig site/arch/x86_64/nife.files
gpg --verify site/arch/x86_64/nife-0.5.0-1-x86_64.pkg.tar.zst.sig \
  site/arch/x86_64/nife-0.5.0-1-x86_64.pkg.tar.zst

python3 -m http.server 8765 --bind 127.0.0.1 -d site
```

## Key rotation

1. Generate a new signing key with no passphrase for CI use (the workflow
   imports the secret directly without a passphrase):

   ```sh
   gpg --batch --pinentry-mode loopback --passphrase '' \
     --quick-generate-key "Nife Package Signing <53043033+DauphinDM@users.noreply.github.com>" \
     rsa4096 sign 0
   ```

2. Export the new public key to `site-src/nife-packages.asc` and write the new
   full fingerprint plus a trailing newline to `site-src/fingerprint.txt`.
3. Update the fingerprint in `.github/workflows/publish.yml`,
   `scripts/build_repo.py` docs/README, and the install snippets in
   `scripts/build_repo.py`'s `index.html` template.
4. Update the private key secret on `DauphinDM/nife-packages` without printing
   or committing the key, for example by piping a protected backup directly to:

   ```sh
   gh secret set NIFE_GPG_PRIVATE_KEY --repo DauphinDM/nife-packages < /path/to/protected-private-key.asc
   ```

   Delete any temporary export afterwards.
5. Run the workflow and verify the new signatures with `gpg --verify`. Existing
   pacman users must import the new public key and run `pacman-key --lsign-key`
   for the new fingerprint; apt and dnf users get the new key from the
   published `nife-packages.asc`.
