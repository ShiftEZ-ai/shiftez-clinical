"""Install the CI image's system and browser dependencies from pinned inputs."""

from hashlib import file_digest
from importlib.metadata import version
import json
import os
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import urlopen


def sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def https_url(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or any(char.isspace() for char in url):
        raise ValueError("Expected an HTTPS toolchain input URL")
    return url


def locked_sha256(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError(f"Invalid SHA-256 for {label}")
    return value


def install_system(lock):
    sources = []
    release_digests = []
    for row in lock["sources"]:
        suite = row["suite"]
        if not re.fullmatch(r"[a-z][a-z0-9-]*", suite):
            raise ValueError("Invalid locked APT suite")
        # APT still validates Debian's signature and package hashes for these archived indexes.
        sources.append(f"deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] "
                       f"{https_url(row['snapshot'])} {suite} main\n")
        release_digests.append(locked_sha256(row["inrelease_sha256"], f"APT suite {suite}"))

    packages = lock["packages"]
    if not sources or not packages or any(not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", pkg) for pkg in packages):
        raise ValueError("Invalid locked APT inputs")

    with TemporaryDirectory(prefix="ci-apt-") as folder:
        directory = Path(folder)
        directory.chmod(0o755)
        source_file = directory / "sources.list"
        source_file.write_text("".join(sources), encoding="utf-8")
        indexes = directory / "lists"
        indexes.mkdir()
        apt = ["apt-get", "-o", f"Dir::Etc::sourcelist={source_file}", "-o", "Dir::Etc::sourceparts=-",
               "-o", f"Dir::State::lists={indexes}", "-o", "Acquire::Languages=none"]
        subprocess.run([*apt, "-o", "APT::Update::Error-Mode=any", "update"], check=True, timeout=120)
        if sorted(sha256(path) for path in indexes.glob("*_InRelease")) != sorted(release_digests):
            raise ValueError("APT indexes do not match the signed snapshot lock")
        subprocess.run([*apt, "install", "-y", "--no-install-recommends", *packages], check=True, timeout=180)


def install_browsers(lock):
    if version("playwright") != lock["playwright_version"]:
        raise ValueError("Browser archives do not match the locked Playwright version")
    browser_root = Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    archives = lock["archives"]
    digests = [locked_sha256(row["sha256"], f"{row['name']} archive") for row in archives]
    for row, digest in zip(archives, digests, strict=True):
        name, revision = row["name"], row["revision"]
        executable = PurePosixPath(row["executable"])
        if (not re.fullmatch(r"[a-z][a-z0-9-]*", name) or not re.fullmatch(r"[0-9]+", revision)
                or executable.is_absolute() or ".." in executable.parts):
            raise ValueError("Invalid locked browser path")
        destination = browser_root / f"{name}-{revision}"
        with TemporaryDirectory(prefix="ci-browser-") as folder:
            archive = Path(folder) / "browser.zip"
            with urlopen(https_url(row["url"]), timeout=20) as source, archive.open("wb") as output:
                copyfileobj(source, output)
            if sha256(archive) != digest:
                raise ValueError(f"{name} archive does not match its lock")
            destination.mkdir(parents=True)
            subprocess.run(["unzip", "-q", str(archive), "-d", str(destination)], check=True, timeout=60)
        binary = destination / executable
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError(f"{name} archive is missing its executable")
        (destination / "INSTALLATION_COMPLETE").touch()


if __name__ == "__main__":
    command = sys.argv[1]
    lock = json.loads(Path("requirements/ci-toolchain.lock.json").read_text(encoding="utf-8"))
    {"apt": install_system, "browser": install_browsers}[command](lock[command])
