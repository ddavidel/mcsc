import os

import pytest
import yaml

from mcsc import files
from mcsc.files import read_config_file, read_yaml, write_config_file, write_yaml

SPIGOT = """\
# Main header
# second line

settings:
  debug: false # keep off
  # about restarts
  restart-script: ./start.sh
  timeout-time: 60
messages:
  whitelist: 'You are not whitelisted!'
  octal: 010
  flag: on
worlds:
- world # main
- nether

# Last section
config-version: 12
"""


@pytest.fixture
def spigot(tmp_path):
    path = tmp_path / "spigot.yml"
    path.write_text(SPIGOT, encoding="utf-8")
    return path


def test_yaml_changes_only_the_edited_value(spigot):
    data = read_yaml(spigot)
    data["settings"]["timeout-time"] = 90
    write_yaml(spigot, data)
    expected = SPIGOT.replace("timeout-time: 60", "timeout-time: 90")
    assert spigot.read_text(encoding="utf-8") == expected
    assert read_yaml(spigot) == data


def test_yaml_unchanged_data_leaves_the_text_alone(spigot):
    write_yaml(spigot, read_yaml(spigot))
    assert spigot.read_text(encoding="utf-8") == SPIGOT


def test_yaml_list_changes_keep_the_next_section_comment(spigot):
    data = read_yaml(spigot)
    data["worlds"].append("end")
    write_yaml(spigot, data)
    assert spigot.read_text(encoding="utf-8") == SPIGOT.replace("- nether\n", "- nether\n- end\n")

    data["worlds"] = ["world"]
    write_yaml(spigot, data)
    text = spigot.read_text(encoding="utf-8")
    assert "- world # main\n\n# Last section\nconfig-version: 12\n" in text
    assert read_yaml(spigot) == data


def test_yaml_added_and_removed_keys(spigot):
    data = read_yaml(spigot)
    del data["settings"]["restart-script"]
    data["settings"]["new"] = {"a": [1, 2.5, None, True]}
    data["extra"] = "x"
    write_yaml(spigot, data)
    assert read_yaml(spigot) == data
    assert "debug: false # keep off" in spigot.read_text(encoding="utf-8")


def test_yaml_added_key_stays_before_the_next_section_comment(tmp_path):
    path = tmp_path / "a.yml"
    path.write_text("a:\n  x: 1 # one\n\n# about b\nb: 2\n")
    write_yaml(path, {"a": {"x": 1, "y": 2}, "b": 2})
    assert path.read_text() == "a:\n  x: 1 # one\n  y: 2\n\n# about b\nb: 2\n"


@pytest.mark.parametrize(
    "value", ["on", "yes", "1:30", "010", "1", "", "null", "a: b", "# x", "two\nlines", "è §a"]
)
def test_yaml_strings_stay_strings(tmp_path, value):
    path = tmp_path / "a.yml"
    path.write_text("# header\nkey: old\n", encoding="utf-8")
    write_yaml(path, {"key": value, value: [value]})
    assert read_yaml(path) == {"key": value, value: [value]}
    assert path.read_text(encoding="utf-8").startswith("# header\n")


def test_yaml_bool_and_int_are_different(tmp_path):
    path = tmp_path / "a.yml"
    path.write_text("a: 1\n")
    write_yaml(path, {"a": True})
    assert read_yaml(path)["a"] is True


def test_yaml_shared_alias_is_saved_correctly(tmp_path):
    path = tmp_path / "a.yml"
    path.write_text("a: &x\n  v: 1\nb: *x\n")
    write_yaml(path, {"a": {"v": 2}, "b": {"v": 1}})
    assert read_yaml(path) == {"a": {"v": 2}, "b": {"v": 1}}


@pytest.mark.parametrize("content", [None, b"", b"# only comments\n", b"a: [broken", b"a: \xe8\n"])
def test_yaml_written_whatever_the_file_contains(tmp_path, content):
    path = tmp_path / "a.yml"
    if content is not None:
        path.write_bytes(content)
    write_yaml(path, {"a": 1})
    assert read_yaml(path) == {"a": 1}
    if content == b"# only comments\n":
        assert path.read_text().startswith("# only comments\n")


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("server.properties", {"a": "1"}, {"a": "2"}),
        ("spigot.yml", {"a": 1}, {"a": 2}),
        ("ops.json", {"a": 1}, {"a": 2}),
    ],
)
def test_failed_write_keeps_the_old_file(tmp_path, monkeypatch, name, before, after):
    path = tmp_path / name
    write_config_file(path, before)

    def disk_full(fd):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(files.os, "fsync", disk_full)
        with pytest.raises(OSError, match="disk full"):
            write_config_file(path, after)
    assert read_config_file(path) == before
    assert os.listdir(tmp_path) == [name]

    write_config_file(path, after)
    assert read_config_file(path) == after


def test_unserializable_data_keeps_the_old_file(tmp_path):
    for name in ("a.json", "a.yml"):
        path = tmp_path / name
        write_config_file(path, {"a": 1})
        with pytest.raises((TypeError, yaml.YAMLError)):
            write_config_file(path, {"a": object()})
        assert read_config_file(path) == {"a": 1}
