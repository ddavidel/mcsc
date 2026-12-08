import threading

import pytest
from java_helpers import FakeAdoptium, install_fake_runtime, make_fake_java

from mcsc import (
    DownloadError,
    InstallCancelledError,
    InstallError,
    JavaManager,
    JavaRequirements,
    UnsupportedPlatformError,
    diagnose_java_error,
    probe_java,
)
from mcsc.java import fallback_java_major

# ------------------------------------------------------------ requirements


@pytest.mark.parametrize(
    ("version", "major"),
    [
        ("1.8.9", 8),
        ("1.12.2", 8),
        ("1.16.5", 8),
        ("1.17", 16),
        ("1.17.1", 16),
        ("1.18", 17),
        ("1.20.4", 17),
        ("1.20.5", 21),
        ("1.21", 21),
        ("1.21.4", 21),
        ("26.1", 25),
        ("26.1.2", 25),
        ("1.20.6-50.1.39", 21),  # Forge
        ("1.20.1-47.3.0", 17),  # Forge
        ("1.21.5-rc1", 21),
        ("24w14a", 21),
        ("23w31a", 17),
        ("21w20a", 16),
        ("20w45a", 8),
        ("26w01a", 25),
    ],
)
def test_fallback_table(version, major):
    assert fallback_java_major(version) == major


def mojang(versions: dict[str, int | None]):
    """fetch_json serving a fake Mojang manifest; ``None`` = no javaVersion (very old)."""
    calls: list[str] = []

    def fetch(url, params):
        calls.append(url)
        if url.endswith("version_manifest_v2.json"):
            return {
                "versions": [{"id": v, "url": f"https://example.invalid/{v}.json"} for v in versions]
            }
        version = url.rsplit("/", 1)[-1].removesuffix(".json")
        major = versions[version]
        return {"id": version} if major is None else {"javaVersion": {"majorVersion": major}}

    return fetch, calls


def test_requirement_from_manifest_is_cached_on_disk(tmp_path):
    fetch, calls = mojang({"1.21.4": 21, "1.20.6": 21, "1.6.4": None})
    cache = tmp_path / "java" / "requirements.json"
    requirements = JavaRequirements(cache, fetch_json=fetch)

    req = requirements.required("1.20.6-50.1.39")
    assert (req.minecraft_version, req.major, req.source) == ("1.20.6", 21, "manifest")
    assert requirements.required("1.6.4").major == 8
    assert requirements.required("1.20.6").source == "cache"
    assert len(calls) == 3  # manifest once + two versions

    def offline(url, params):
        raise DownloadError("offline")

    reloaded = JavaRequirements(cache, fetch_json=offline)
    assert reloaded.required("1.20.6").source == "cache"


def test_requirement_unknown_or_offline_uses_fallback(tmp_path):
    fetch, _ = mojang({"1.21.4": 21})
    requirements = JavaRequirements(tmp_path / "r.json", fetch_json=fetch)
    req = requirements.required("1.21.99")
    assert (req.major, req.source) == (21, "fallback")

    calls = []

    def offline(url, params):
        calls.append(url)
        raise DownloadError("offline")

    requirements = JavaRequirements(tmp_path / "r2.json", fetch_json=offline)
    assert requirements.required("1.16.5").source == "fallback"
    assert requirements.required("1.17.1").major == 16
    assert len(calls) == 1  # not retried right away after a failure


# ------------------------------------------------------------------- probe


@pytest.mark.parametrize(("major", "version"), [(21, "21.0.5+11"), (8, "1.8.0_432")])
def test_probe_fake_java(tmp_path, major, version):
    exe = make_fake_java(tmp_path / f"j{major}", major, version)
    runtime = probe_java(exe)
    assert runtime is not None
    assert runtime.major == major
    assert runtime.version == version
    assert runtime.vendor == "Fake Vendor"
    assert not runtime.managed
    assert runtime.path == exe.resolve()

    calls = (exe.parent / "calls.txt").read_text().splitlines()
    assert probe_java(str(exe)) == runtime
    assert (exe.parent / "calls.txt").read_text().splitlines() == calls  # cached


def test_probe_missing_java(tmp_path):
    assert probe_java(tmp_path / "nope" / "java.exe") is None
    assert probe_java("definitely-not-a-java-command") is None


def test_diagnose_java_error():
    lines = [
        "Error: LinkageError occurred while loading main class net.minecraft.bundler.Main",
        "\tjava.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been "
        "compiled by a more recent version of the Java Runtime (class file version 65.0), "
        "this version of the Java Runtime only recognizes class file versions up to 61.0",
    ]
    assert diagnose_java_error(lines) == 21
    assert diagnose_java_error(["Done (1.0s)!", "Stopping"]) is None


# ----------------------------------------------------------------- manager


@pytest.fixture
def adoptium(tmp_path):
    return FakeAdoptium(tmp_path)


def test_install_picks_lowest_available_release(tmp_path, adoptium, monkeypatch):
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    events, lines = [], []
    java.add_install_listener(events.append)

    assert java.find(16) is None
    runtime = java.ensure(16, log=lines.append)  # no JRE 16: 17 is installed

    assert runtime.major == 17
    assert runtime.managed
    assert runtime.version == "17.0.13+11"
    assert runtime.path.is_file()
    assert runtime.path.is_relative_to(tmp_path / "java" / "temurin-17")
    assert java.find(16) == runtime
    assert java.find(17) == runtime
    assert java.find(8) is None  # Java 8 must be exact
    assert [r.major for r in java.installed()] == [17]
    assert sorted(p.name for p in (tmp_path / "java").iterdir()) == ["temurin-17"]

    assert lines[0] == "Downloading Java 17 (Temurin 17.0.13+11)… 0% (0.0/0.0 MB)"
    assert any("100%" in line for line in lines)
    assert lines[-1] == "Java 17 (Temurin 17.0.13+11) installed"
    assert [(e.major, e.feature, e.os, e.arch, e.success) for e in events] == [
        (16, 17, "windows", "x64", True)
    ]

    # Already installed: no new download.
    assert java.ensure(17) == runtime
    assert len(adoptium.downloads) == 1


def test_java_8_is_exact(tmp_path, adoptium, monkeypatch):
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    install_fake_runtime(tmp_path / "java", 17)
    assert java.ensure(8).major == 8
    assert java.find(8).major == 8


def test_checksum_mismatch(tmp_path, adoptium, monkeypatch):
    adoptium.checksums[21] = "0" * 64
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    events = []
    java.add_install_listener(events.append)

    with pytest.raises(DownloadError, match="Checksum"):
        java.ensure(21)
    assert list((tmp_path / "java").iterdir()) == []
    assert not events[0].success


def test_unsafe_archive_refused(tmp_path, adoptium, monkeypatch):
    from java_helpers import build_jre_archive

    adoptium.archives[21] = build_jre_archive(tmp_path / "evil", 21, evil=True)
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    with pytest.raises(InstallError):
        java.ensure(21)
    assert list((tmp_path / "java").iterdir()) == []
    assert not (tmp_path / "evil.txt").exists()


def test_cancel_download(tmp_path, adoptium, monkeypatch):
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InstallCancelledError):
        java.ensure(21, cancel=cancel)
    assert list((tmp_path / "java").iterdir()) == []


def test_concurrent_ensure_downloads_once(tmp_path, adoptium, monkeypatch):
    java = adoptium.manager(tmp_path / "java", monkeypatch)
    adoptium.gate = threading.Event()
    results, logs = [], [[], []]

    def run(i):
        results.append(java.ensure(21, log=logs[i].append))

    first = threading.Thread(target=run, args=(0,))
    first.start()
    assert adoptium.started.wait(5)
    second = threading.Thread(target=run, args=(1,))
    second.start()
    for _ in range(100):
        if logs[1]:
            break
        threading.Event().wait(0.02)
    adoptium.gate.set()
    first.join(5)
    second.join(5)

    assert len(adoptium.downloads) == 1
    assert results[0] == results[1]
    assert logs[1] == ["Waiting for the download of Java 21…"]


def test_unsupported_platform(tmp_path, adoptium, monkeypatch):
    monkeypatch.setattr("mcsc.java.platform.machine", lambda: "sparc64")
    java = JavaManager(tmp_path / "java", fetch_json=adoptium.fetch_json)
    with pytest.raises(UnsupportedPlatformError):
        java.platform()
    with pytest.raises(UnsupportedPlatformError):
        java.ensure(21)

    no_builds = FakeAdoptium(tmp_path / "other", builds=())
    java = no_builds.manager(tmp_path / "java2", monkeypatch)
    with pytest.raises(UnsupportedPlatformError):
        java.ensure(21)


def test_cleanup_partial_keeps_runtimes(tmp_path):
    java_dir = tmp_path / "java"
    exe = install_fake_runtime(java_dir, 21)
    (java_dir / "temurin-17.part" / "bin").mkdir(parents=True)
    (java_dir / "OpenJDK17U-jre.zip.part").write_bytes(b"x")
    (java_dir / "OpenJDK17U-jre.zip").write_bytes(b"x")

    removed = JavaManager(java_dir).cleanup_partial()

    assert sorted(p.name for p in removed) == [
        "OpenJDK17U-jre.zip",
        "OpenJDK17U-jre.zip.part",
        "temurin-17.part",
    ]
    assert exe.is_file()
    assert [p.name for p in java_dir.iterdir()] == ["temurin-21"]
