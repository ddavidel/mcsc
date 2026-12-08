"""Fake Java executables, runtimes and Adoptium responses for the tests."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
import threading
import zipfile
from pathlib import Path

from mcsc import JavaManager, JavaRequirements
from mcsc.exceptions import DownloadError, InstallCancelledError
from mcsc.java import JAVA_EXECUTABLE

FAKE_JAVA_SCRIPT = '''\
import os, sys
MAJOR = {major}
VERSION = {version!r}
CALLS = {calls!r}
args = sys.argv[1:]
if CALLS:
    with open(CALLS, "a") as f:
        f.write(" ".join(args) + "\\n")
if "-XshowSettings:properties" in args:
    spec = "1.8" if MAJOR == 8 else str(MAJOR)
    sys.stderr.write("Property settings:\\n")
    sys.stderr.write("    java.home = {home}\\n")
    sys.stderr.write("    java.specification.version = " + spec + "\\n")
    sys.stderr.write("    java.runtime.version = " + VERSION + "\\n")
    sys.stderr.write("    java.vendor = Fake Vendor\\n\\n")
    sys.stderr.write('openjdk version "' + VERSION + '"\\n')
    sys.exit(0)
if "--installServer" in args:
    print("Installing server", flush=True)
    print("Downloading library net/minecraftforge/forge", flush=True)
    if os.environ.get("FAKE_FORGE_FAIL"):
        print("Something broke", flush=True)
        sys.exit(3)
    target = os.path.join(args[-1], "libraries", "net", "minecraftforge", "forge",
                          os.environ.get("FAKE_FORGE_VERSION", "unknown"))
    os.makedirs(target, exist_ok=True)
    for name in ("win_args.txt", "unix_args.txt"):
        open(os.path.join(target, name), "w").write("args")
    print("The server installed successfully", flush=True)
    sys.exit(0)
sys.exit(0)
'''


def make_fake_java(folder: Path, major: int, version: str | None = None) -> Path:
    """An executable answering like ``java`` (probe) and the Forge installer. Returns its path."""
    folder.mkdir(parents=True, exist_ok=True)
    version = version or ("1.8.0_432" if major == 8 else f"{major}.0.1+1")
    calls = folder / "calls.txt"
    script = folder / "fake_java.py"
    script.write_text(
        FAKE_JAVA_SCRIPT.format(
            major=major, version=version, calls=str(calls), home=str(folder).replace("\\", "/")
        ),
        encoding="utf-8",
    )
    if sys.platform == "win32":
        exe = folder / "java.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = folder / "java"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    return exe


def install_fake_runtime(java_dir: Path, major: int, version: str | None = None) -> Path:
    """A runtime as :class:`JavaManager` installs it. Returns its java executable."""
    folder = java_dir / f"{JavaManager.PREFIX}{major}"
    home = folder / f"jdk-{major}-jre"
    (home / "bin").mkdir(parents=True)
    exe = home / "bin" / JAVA_EXECUTABLE
    exe.write_bytes(b"fake java")
    (folder / JavaManager.METADATA).write_text(
        json.dumps(
            {"major": major, "version": version or f"{major}.0.5+11", "home": home.name}
        ),
        encoding="utf-8",
    )
    return exe


def offline_requirements() -> JavaRequirements:
    """Requirements that never reach Mojang (fallback table)."""

    def fail(url, params):
        raise DownloadError("offline")

    return JavaRequirements(None, fetch_json=fail)


# ----------------------------------------------------------- fake Adoptium


def build_jre_archive(folder: Path, feature: int, *, evil: bool = False) -> tuple[Path, str]:
    """A JRE archive (zip on Windows, tar.gz elsewhere). Returns ``(path, sha256)``."""
    import hashlib

    folder.mkdir(parents=True, exist_ok=True)
    root = f"jdk-{feature}.0.13+11-jre"
    files = {
        f"{root}/bin/{JAVA_EXECUTABLE}": b"fake java",
        f"{root}/release": f'JAVA_VERSION="{feature}.0.13"\n'.encode(),
        f"{root}/lib/modules": os.urandom(2048),
    }
    if evil:
        files["../evil.txt"] = b"outside"
    if sys.platform == "win32":
        path = folder / f"OpenJDK{feature}U-jre_x64_windows_hotspot_{feature}.zip"
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in files.items():
                zf.writestr(name, data)
    else:
        path = folder / f"OpenJDK{feature}U-jre_x64_linux_hotspot_{feature}.tar.gz"
        with tarfile.open(path, "w:gz") as tf:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(data))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


class FakeAdoptium:
    """``fetch_json`` + ``download_file`` replacement serving local archives.

    ``builds`` maps feature releases to archives; features without one have no JRE.
    ``gate`` (if set) blocks downloads until it is set.
    """

    def __init__(self, tmp: Path, features=(8, 11, 17, 21, 25), builds=(8, 17, 21, 25)):
        self.tmp = tmp
        self.features = list(features)
        self.archives = {f: build_jre_archive(tmp / "adoptium", f) for f in builds}
        self.checksums: dict[int, str] = {}
        self.downloads: list[str] = []
        self.gate: threading.Event | None = None
        self.started = threading.Event()

    def fetch_json(self, url, params):
        if url.endswith("/v3/info/available_releases"):
            return {"available_releases": self.features}
        feature = int(url.split("/latest/")[1].split("/")[0])
        if feature not in self.archives:
            return []
        path, digest = self.archives[feature]
        return [
            {
                "binary": {
                    "package": {
                        "name": path.name,
                        "link": f"https://example.invalid/{path.name}",
                        "checksum": self.checksums.get(feature, digest),
                        "size": path.stat().st_size,
                    },
                    "image_type": "jre",
                },
                "release_name": f"jdk-{feature}.0.13+11",
                "version": {"openjdk_version": f"{feature}.0.13+11"},
            }
        ]

    def download_file(self, url, destination, *, progress=None, cancel=None, **_):
        self.downloads.append(url)
        self.started.set()
        name = url.rsplit("/", 1)[-1]
        source = next(p for p, _ in self.archives.values() if p.name == name)
        part = Path(destination).with_name(Path(destination).name + ".part")
        part.write_bytes(b"partial")
        if self.gate is not None:
            while not self.gate.wait(0.02):
                if cancel is not None and cancel.is_set():
                    part.unlink(missing_ok=True)
                    raise InstallCancelledError("cancelled")
        if cancel is not None and cancel.is_set():
            part.unlink(missing_ok=True)
            raise InstallCancelledError("cancelled")
        size = source.stat().st_size
        if progress is not None:
            progress(0, size)
            progress(size // 2, size)
            progress(size, size)
        shutil.copyfile(source, part)
        os.replace(part, destination)
        return Path(destination)

    def manager(self, java_dir: Path, monkeypatch) -> JavaManager:
        monkeypatch.setattr("mcsc.java.download_file", self.download_file)
        monkeypatch.setattr(JavaManager, "platform", staticmethod(lambda: ("windows", "x64")))
        return JavaManager(
            java_dir, requirements=offline_requirements(), fetch_json=self.fetch_json
        )
