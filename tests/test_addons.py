import json
import zipfile
from datetime import datetime

import pytest

from mcsc import (
    AddonError,
    AddonExistsError,
    AddonKind,
    AddonNotFoundError,
    AddonsNotSupportedError,
    FabricServer,
    ForgeServer,
    InvalidAddonError,
    PaperServer,
    ServerBusyError,
    ServerConfig,
    ServerRunningError,
    ServerState,
    ServerType,
    VanillaServer,
    read_metadata,
)
from mcsc import addons as addons_module


def make_jar(path, files=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as jar:
        for name, data in (files or {"a.class": b"x"}).items():
            jar.writestr(name, data)
    return path


def make_server(cls, tmp_path, server_type):
    config = ServerConfig(
        name="S", version="1.21.4", server_type=server_type, path=tmp_path / "srv"
    )
    return cls(config)


@pytest.fixture
def fabric(tmp_path):
    return make_server(FabricServer, tmp_path, ServerType.FABRIC)


@pytest.fixture
def paper(tmp_path):
    return make_server(PaperServer, tmp_path, ServerType.PAPER)


@pytest.fixture
def downloads(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


def no_partials(folder):
    return not list(folder.glob("*.partial")) if folder.exists() else True


# ------------------------------------------------------------------ kinds


def test_kinds_and_folders(tmp_path):
    vanilla = make_server(VanillaServer, tmp_path / "v", ServerType.VANILLA)
    paper = make_server(PaperServer, tmp_path / "p", ServerType.PAPER)
    fabric = make_server(FabricServer, tmp_path / "f", ServerType.FABRIC)
    forge = make_server(ForgeServer, tmp_path / "g", ServerType.FORGE)

    assert vanilla.addon_kind is None
    assert vanilla.addons_dir is None
    assert not vanilla.supports_addons
    assert paper.addon_kind is AddonKind.PLUGIN
    assert paper.addons_dir == paper.path / "plugins"
    assert fabric.addon_kind is AddonKind.MOD
    assert fabric.addons_dir == fabric.path / "mods"
    assert forge.addon_kind is AddonKind.MOD
    assert forge.addons_dir == forge.path / "server" / "mods"
    assert all(s.supports_addons for s in (paper, fabric, forge))


def test_vanilla_not_supported(tmp_path, downloads):
    vanilla = make_server(VanillaServer, tmp_path, ServerType.VANILLA)
    jar = make_jar(downloads / "x.jar")
    with pytest.raises(AddonsNotSupportedError):
        vanilla.list_addons()
    with pytest.raises(AddonsNotSupportedError):
        vanilla.add_addon(jar)
    with pytest.raises(AddonsNotSupportedError):
        vanilla.remove_addon("x.jar")
    assert not (vanilla.path / "mods").exists()
    assert not (vanilla.path / "plugins").exists()


# ------------------------------------------------------------------- list


def test_list_missing_folder(fabric):
    assert fabric.list_addons() == []


def test_list_ignores_other_files(paper):
    folder = paper.plugins_dir
    make_jar(folder / "b.jar")
    make_jar(folder / "A.JAR")
    (folder / "notes.txt").write_text("x")
    (folder / "old.jar.disabled").write_bytes(b"x")
    (folder / "Essentials").mkdir()
    make_jar(folder / "Essentials" / "nested.jar")
    (folder / "dir.jar").mkdir()

    addons = paper.list_addons()

    assert [a.filename for a in addons] == ["A.JAR", "b.jar"]
    addon = addons[1]
    assert addon.path == folder / "b.jar"
    assert addon.size == (folder / "b.jar").stat().st_size
    assert isinstance(addon.modified, datetime) and addon.modified.tzinfo is not None
    assert addon.name is None and addon.version is None


# -------------------------------------------------------------------- add


def test_add_creates_folder(fabric, downloads):
    source = make_jar(downloads / "sodium.jar")

    addon = fabric.add_addon(source)

    assert addon.filename == "sodium.jar"
    assert addon.path == fabric.mods_dir / "sodium.jar"
    assert addon.path.read_bytes() == source.read_bytes()
    assert source.exists()
    assert [a.filename for a in fabric.list_addons()] == ["sodium.jar"]
    assert no_partials(fabric.mods_dir)


def test_add_accepts_str_path(fabric, downloads):
    source = make_jar(downloads / "sodium.jar")
    assert fabric.add_addon(str(source)).filename == "sodium.jar"


def test_add_forge_goes_to_server_mods(tmp_path, downloads):
    forge = make_server(ForgeServer, tmp_path, ServerType.FORGE)
    forge.add_addon(make_jar(downloads / "jei.jar"))
    assert (forge.path / "server" / "mods" / "jei.jar").is_file()
    assert not (forge.path / "mods").exists()


def test_add_conflict(fabric, downloads):
    make_jar(fabric.mods_dir / "sodium.jar", {"old": b"old"})
    source = make_jar(downloads / "sodium.jar", {"new": b"new"})

    with pytest.raises(AddonExistsError) as info:
        fabric.add_addon(source)
    assert info.value.filename == "sodium.jar"
    assert isinstance(info.value, FileExistsError)
    with zipfile.ZipFile(fabric.mods_dir / "sodium.jar") as jar:
        assert jar.namelist() == ["old"]

    fabric.add_addon(source, overwrite=True)
    with zipfile.ZipFile(fabric.mods_dir / "sodium.jar") as jar:
        assert jar.namelist() == ["new"]
    assert no_partials(fabric.mods_dir)


def test_add_overwrite_same_file(fabric):
    installed = make_jar(fabric.mods_dir / "sodium.jar")
    data = installed.read_bytes()
    addon = fabric.add_addon(installed, overwrite=True)
    assert addon.path == installed
    assert installed.read_bytes() == data


def test_add_not_a_jar(fabric, downloads):
    source = downloads / "readme.txt"
    source.write_text("hello")
    with pytest.raises(InvalidAddonError):
        fabric.add_addon(source)
    assert not fabric.mods_dir.exists()


def test_add_corrupted_jar(fabric, downloads):
    source = downloads / "broken.jar"
    source.write_bytes(b"not a zip at all")
    with pytest.raises(InvalidAddonError) as info:
        fabric.add_addon(source)
    assert info.value.filename == "broken.jar"
    assert not fabric.mods_dir.exists() or not any(fabric.mods_dir.iterdir())


def test_add_missing_source(fabric, downloads):
    with pytest.raises(FileNotFoundError):
        fabric.add_addon(downloads / "missing.jar")


def test_add_failed_copy_leaves_nothing(fabric, downloads, monkeypatch):
    source = make_jar(downloads / "sodium.jar")

    def failing_copy(src, dst):
        with open(dst, "wb") as f:
            f.write(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(addons_module.shutil, "copyfile", failing_copy)
    with pytest.raises(OSError):
        fabric.add_addon(source)
    assert list(fabric.mods_dir.iterdir()) == []


def test_add_failed_overwrite_keeps_old(fabric, downloads, monkeypatch):
    old = make_jar(fabric.mods_dir / "sodium.jar", {"old": b"old"})
    data = old.read_bytes()
    source = make_jar(downloads / "sodium.jar", {"new": b"new"})
    monkeypatch.setattr(
        addons_module.shutil, "copyfile", lambda *a: (_ for _ in ()).throw(OSError("boom"))
    )
    with pytest.raises(OSError):
        fabric.add_addon(source, overwrite=True)
    assert old.read_bytes() == data
    assert [p.name for p in fabric.mods_dir.iterdir()] == ["sodium.jar"]


# ----------------------------------------------------------------- remove


def test_remove(paper):
    make_jar(paper.plugins_dir / "EssentialsX.jar")
    (paper.plugins_dir / "EssentialsX").mkdir()
    (paper.plugins_dir / "EssentialsX" / "config.yml").write_text("a: 1")

    paper.remove_addon("EssentialsX.jar")

    assert paper.list_addons() == []
    assert (paper.plugins_dir / "EssentialsX" / "config.yml").is_file()


def test_remove_missing(paper):
    with pytest.raises(AddonNotFoundError) as info:
        paper.remove_addon("nope.jar")
    assert isinstance(info.value, FileNotFoundError)
    assert info.value.filename == "nope.jar"


@pytest.mark.parametrize(
    "name",
    [
        "../x.jar",
        "..\\x.jar",
        "sub/x.jar",
        "sub\\x.jar",
        "C:x.jar",
        "..",
        ".",
        "",
        " x.jar",
        "x.txt",
        ".jar",
    ],
)
def test_remove_rejects_unsafe_names(fabric, tmp_path, name):
    make_jar(fabric.path / "x.jar")  # outside the mods folder
    make_jar(fabric.mods_dir / "sub" / "x.jar")
    with pytest.raises(InvalidAddonError):
        fabric.remove_addon(name)
    assert (fabric.path / "x.jar").is_file()
    assert (fabric.mods_dir / "sub" / "x.jar").is_file()


def test_remove_does_not_follow_folders(fabric):
    (fabric.mods_dir / "folder.jar").mkdir(parents=True)
    with pytest.raises(AddonNotFoundError):
        fabric.remove_addon("folder.jar")
    assert (fabric.mods_dir / "folder.jar").is_dir()


# ------------------------------------------------------------ server state


@pytest.mark.parametrize(
    "state", [ServerState.INSTALLING, ServerState.RUNNING, ServerState.STOPPING]
)
def test_changes_need_stopped_server(fabric, downloads, state):
    make_jar(fabric.mods_dir / "old.jar")
    source = make_jar(downloads / "new.jar")
    fabric._state = state

    with pytest.raises(ServerRunningError):
        fabric.add_addon(source)
    with pytest.raises(ServerRunningError):
        fabric.remove_addon("old.jar")
    assert [a.filename for a in fabric.list_addons()] == ["old.jar"]


def test_changes_need_idle_server(fabric, downloads):
    make_jar(fabric.mods_dir / "old.jar")
    source = make_jar(downloads / "new.jar")
    fabric._operation = "backup"

    with pytest.raises(ServerBusyError):
        fabric.add_addon(source)
    with pytest.raises(ServerBusyError):
        fabric.remove_addon("old.jar")
    assert [a.filename for a in fabric.list_addons()] == ["old.jar"]


def test_errors_are_addon_errors():
    for error in (InvalidAddonError, AddonExistsError, AddonNotFoundError, AddonsNotSupportedError):
        assert issubclass(error, AddonError)


# --------------------------------------------------------------- metadata


def test_metadata_fabric(tmp_path):
    jar = make_jar(
        tmp_path / "m.jar",
        {"fabric.mod.json": json.dumps({"id": "sodium", "name": "Sodium", "version": "0.6.0"})},
    )
    assert read_metadata(jar) == ("Sodium", "0.6.0")


def test_metadata_fabric_id_fallback(tmp_path):
    jar = make_jar(tmp_path / "m.jar", {"fabric.mod.json": json.dumps({"id": "lithium"})})
    assert read_metadata(jar) == ("lithium", None)


def test_metadata_forge(tmp_path):
    toml = '[[mods]]\nmodId="jei"\ndisplayName="Just Enough Items"\nversion="19.0.1"\n'
    jar = make_jar(tmp_path / "m.jar", {"META-INF/mods.toml": toml})
    assert read_metadata(jar) == ("Just Enough Items", "19.0.1")


def test_metadata_forge_version_from_manifest(tmp_path):
    toml = '[[mods]]\nmodId="jei"\nversion="${file.jarVersion}"\n'
    manifest = "Manifest-Version: 1.0\nImplementation-Version: 19.0.2\n"
    jar = make_jar(
        tmp_path / "m.jar", {"META-INF/mods.toml": toml, "META-INF/MANIFEST.MF": manifest}
    )
    assert read_metadata(jar) == ("jei", "19.0.2")


def test_metadata_plugin(tmp_path):
    yml = "name: EssentialsX\nversion: 2.20.1\nmain: a.B\n"
    jar = make_jar(tmp_path / "p.jar", {"plugin.yml": yml})
    assert read_metadata(jar) == ("EssentialsX", "2.20.1")


def test_metadata_paper_plugin_numeric_version(tmp_path):
    jar = make_jar(tmp_path / "p.jar", {"paper-plugin.yml": "name: Foo\nversion: 1.5\n"})
    assert read_metadata(jar) == ("Foo", "1.5")


def test_metadata_broken_falls_back(tmp_path):
    jar = make_jar(
        tmp_path / "m.jar",
        {"fabric.mod.json": "{not json", "plugin.yml": "name: Fallback\n"},
    )
    assert read_metadata(jar) == ("Fallback", None)
    bad = tmp_path / "bad.jar"
    bad.write_bytes(b"nope")
    assert read_metadata(bad) == (None, None)


def test_list_includes_metadata(paper):
    make_jar(paper.plugins_dir / "e.jar", {"plugin.yml": "name: EssentialsX\nversion: '2.20'\n"})
    (addon,) = paper.list_addons()
    assert (addon.name, addon.version) == ("EssentialsX", "2.20")
