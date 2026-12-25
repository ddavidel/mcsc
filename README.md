# mcsc

Python library to create, run and manage Minecraft servers (Vanilla, Paper, Forge 1.17+, Fabric).
It is the server-management core of [Minecraft Server Creator](https://github.com/ddavidel/minecraft-server-creator)

Requires Python 3.12+. Java is downloaded automatically (Eclipse Temurin from Adoptium) in the
version each Minecraft version needs; an installed Java can be used instead.

## Install

```bash
pip install pymcsc
```

For development:

```bash
pip install -e ".[dev]"
```

## Usage

```python
import asyncio
from mcsc import ServerManager, ServerType

manager = ServerManager("data/servers")   # registry: data/servers/servers.json
manager.load()

server = manager.create(          # instant: nothing is downloaded yet
    "Survival", "1.21.4", ServerType.PAPER,
    accept_eula=True, ram_gb=4,
)

async def main():
    server.add_output_listener(lambda srv, line: print(line))
    server.add_state_listener(lambda srv, old, new: print(f"{old} -> {new}"))

    await server.start()          # first start: downloads Java + server files (INSTALLING),
                                  # then returns once the process is spawned
    await server.send_command("say hello")
    await server.stop()           # "stop", then kill after the timeout

asyncio.run(main())
```

### Main pieces

| Module | What it does |
|---|---|
| `ServerManager` | Registry of servers: `load`, `save`, `create` / `create_async`, `register`, `get`, `find`, `delete`, `stop_all`; backups, restore, export and import (see below); `java` (the `JavaManager`) |
| `MinecraftServer` (`VanillaServer`, `PaperServer`, `ForgeServer`, `FabricServer`) | One server: `start`, `stop`, `kill`, `restart`, `wait`, `send_command`, `state`, `installed`, `output`, `monitor`, `java_runtime`, `exit_diagnosis`, config files, listeners |
| `JavaManager` | Java runtimes downloaded on demand and shared by all servers (see [Java](#java)) |
| `mcsc.events` | `ServerInstalled`, `JavaSwitchedToAuto`, `JavaExitDiagnosis`, `JavaInstallFinished` |
| `ServerConfig` | Persistent settings (dataclass); `to_dict` / `from_dict` (also reads the legacy `servers.json`) |
| `ServerType`, `ServerState` | Enums. `ServerType` values match the legacy `jar_type` |
| `VersionCatalog` | Available versions and download URLs per server type |
| `ProcessMonitor` / `ResourceUsage` | RAM/CPU/disk usage of the server process tree (`server.monitor.usage`) |
| `mcsc.backup` | Backup archive format: `BackupKind`, `Backup`, `BackupManifest`, `create_archive`, `extract_archive`, `read_manifest` |
| `mcsc.folders` | `detect_server_folder`: type/version of an existing server folder |
| `mcsc.files` | Read/write `.properties`, `.yml`, `.json` |
| `mcsc.system` | `total_ram_gb`, `suggested_ram_gb` |
| `mcsc.exceptions` | `MCSCError` and subclasses |

### Server lifecycle

`STOPPED -> STARTING -> RUNNING -> STOPPING -> STOPPED`. `RUNNING` is reached when the
server prints its `Done (...)!` line. `start()` refuses to run until the EULA is accepted
(`EulaNotAcceptedError`).

`create()` only registers the server (`installed=False`, `eula.txt` written if accepted): it
checks that the version exists but downloads nothing. The **first `start()`** installs it in
the `INSTALLING` state (`STOPPED -> INSTALLING -> STARTING`): Java if needed, then the server
jar (Forge: the installer, whose output is shown). Progress goes to the console (output
listeners and `server.output`) as lines starting with `[MCSC]`, at most one every 10% or 2 s:

```
[MCSC] Downloading Java 21 (Temurin 21.0.5+11)… 40% (21/52 MB)
[MCSC] Installing Paper 1.21.4…
[MCSC] Downloading paper-1.21.4.jar… 100% (48/48 MB)
[MCSC] Installation complete
```

- `stop()` while installing cancels the downloads/installer, removes partial files and leaves
  the server not installed; `start()` then raises `InstallCancelledError` (a wanted stop).
- A failed installation (network, checksum, disk full, Forge installer) is written to the
  console, raised by `start()` and the server stays not installed: the next start retries
  (installation files are rewritten, files added by the user are left alone).
- Until installed, `backup`, `export` and `change_version` raise `ServerNotInstalledError`.
- `create(..., install=True)` keeps the old behaviour: blocking download and install.
- `server.add_event_listener(...)` gets a `ServerInstalled(success, duration_s, ...)` event.

Forge servers are launched with Java directly using the installer's argument files
(the same thing `run.bat`/`run.sh` do), so they work on every OS and `ram_gb` is always applied.

Fabric servers use the Fabric server launcher jar: it runs like a Vanilla jar and downloads the
Minecraft server and the Fabric Loader libraries on first start. Mods go in `server.mods_dir`.

`send_command` takes a single command: text with line breaks raises `ValueError`, since each
line would run as a separate command.

Entries of `servers.json` that `load()` can't read (e.g. a server type added by a newer mcsc) are
skipped and logged, but stay in the file when the registry is saved.

### Config files

```python
server.available_config_files()        # e.g. ["server.properties", "bukkit.yml", "spigot.yml"]
props = server.read_properties()
props["motd"] = "Hello"
server.write_properties(props)
data = server.read_config("spigot.yml")
server.write_config("spigot.yml", data)
```

Files are written to `<name>.tmp` and renamed when complete, so a failed write never damages
them. Saving a `.yml` file keeps its comments and changes only the values that differ (comments
next to removed keys may be lost).

`server.properties` is the source of truth for the network settings: `server.port`,
`server.address` (`None`: all interfaces) and `server.socket_address` read `server-port` and
`server-ip` from it, falling back to `server.config` if the file or the key is missing or the
port is invalid. `create(port=25570, address=...)` sets the initial values: they are added to
the file on start if missing there, and existing values are never overwritten. To change the
port later, edit `server-port` in `server.properties`, not `server.config.port`.

### Mods and plugins

Forge and Fabric servers load mods from their `mods` folder (`server/mods` for Forge), Paper
servers load plugins from `plugins`. mcsc calls both *addons*.

```python
from mcsc import AddonExistsError, AddonKind

server.addon_kind                 # AddonKind.MOD, AddonKind.PLUGIN or None (Vanilla)
server.supports_addons            # False for Vanilla
server.addons_dir                 # e.g. <path>/mods (may not exist before the first start)

for addon in server.list_addons():          # [] if the folder doesn't exist yet
    print(addon.filename, addon.size, addon.modified, addon.name, addon.version)

try:
    server.add_addon("Downloads/sodium-fabric-0.6.0.jar")
except AddonExistsError:
    server.add_addon("Downloads/sodium-fabric-0.6.0.jar", overwrite=True)
server.remove_addon("sodium-fabric-0.6.0.jar")
```

- Only the `.jar` files directly inside the folder are addons: subfolders (plugin data,
  configs) and other files (`.jar.disabled`, ...) are never listed nor touched.
  `remove_addon` deletes only the `.jar`, not the plugin's data folder.
- **Stopped servers only**: `add_addon` / `remove_addon` raise `ServerRunningError` unless the
  server is stopped and `ServerBusyError` while an operation runs. Changes take effect on the
  next start.
- **Validation**: files that aren't `.jar` zip archives and names with folders or `..` raise
  `InvalidAddonError`; `AddonNotFoundError` for a missing file; Vanilla servers raise
  `AddonsNotSupportedError`. All are `AddonError`s.
- **Safe writes**: the jar is copied to `<name>.partial` and renamed when complete; the folder is
  created if missing.
- `name` / `version` come from `fabric.mod.json`, `META-INF/mods.toml` or
  `plugin.yml`/`paper-plugin.yml` (`None` if missing or unreadable).

### Backups, export and import

Backups are `.zip` archives stored in `backups_dir/<server id>/` (default: `backups` next to
`servers_dir`, override with `ServerManager(..., backups_dir=...)`), named
`<YYYYmmdd-HHMMSS>_<kind>.zip` (UTC). Each archive holds the server folder under `server/`
(without `logs/`, `crash-reports/`, `cache/` and `*.log`) plus a `mcsc-backup.json` manifest
with the server config (no local paths). Exports use the same format.

```python
from mcsc import BackupKind, detect_server_folder

manager = ServerManager("data/servers", app_version="1.4.0")  # app_version goes in manifests
manager.load()
manager.cleanup_temporary_files()            # leftovers of interrupted operations

backup = manager.backup(server)              # blocking
backup = await manager.backup_async(server, BackupKind.AUTOMATIC)   # in a worker thread
manager.list_backups(server)                 # newest first
manager.prune_backups(server, keep=5)        # only AUTOMATIC backups are pruned
manager.delete_backup(backup)
manager.restore_backup(server, backup)       # returns the "before_restore" backup

await manager.export_async(server, "Survival.zip")
info = manager.inspect_archive("Survival.zip")        # manifest, eula_accepted, suggested_name
new = manager.import_archive("Survival.zip", name=info.suggested_name, accept_eula=True)

found = detect_server_folder("C:/old-server")         # type, version, jar (None if unknown)
manager.import_folder("C:/old-server", found.server_type, found.version, name="Old")
```

- **Stopped servers only**: backup, restore and export raise `ServerRunningError` unless the
  server is stopped, so the world on disk is always consistent.
- **One operation per server**: while a backup, restore, export or delete runs,
  `server.operation` is set and `start()` and other operations raise `ServerBusyError`.
- **Safe writes**: archives are written to `*.partial` and renamed when complete; restore
  extracts next to the server folder (`<folder>.restore`) and swaps it in only when complete;
  free disk space is checked first (`InsufficientDiskSpaceError`).
- **Validation**: archives with entries outside the target folder, absolute paths or symlinks,
  without a manifest or corrupted raise `InvalidArchiveError`; archives from a newer mcsc
  raise `UnsupportedArchiveVersionError`; restoring a backup of another server type raises
  `IncompatibleBackupError`.
- **Import**: new id and folder, never overwrites a server. The EULA is set to `accept_eula`
  regardless of the archive. A `java_path` that doesn't exist on this machine becomes `auto`.
  Imported servers are installed.
- `progress=(done, total)` callbacks are called from the worker thread.

### Changing version

Move a stopped server to another version of the same type, keeping world, config, plugins
and mods (they are not updated):

```python
backup = manager.change_version(server, "1.21.5")              # blocking, returns the backup
await manager.change_version_async(server, "1.21.5", backup=False)
```

- A `before_upgrade` backup is written first (`backup=True`, default); if it fails nothing
  changes. Free disk space for the download is checked first (`InsufficientDiskSpaceError`).
- **Vanilla/Paper/Fabric**: the new jar is downloaded to `server.jar.new` and swapped in only
  when complete. **Forge**: the new installer is run over `server/`; `user_jvm_args.txt` is
  kept and the args file of the new version must exist (`InstallError` otherwise).
- **All or nothing**: `config.version` and the registry change only on success. On failure
  the old jar is put back (Forge: the backup is restored; without a backup only
  `user_jvm_args.txt` is put back).
- **Interruptions**: a `.mcsc-upgrade` marker sits in the server folder while the change
  runs; `cleanup_temporary_files()` rolls back (or completes) an interrupted change.
- Forge: the installer runs with a Java able to run the target version (downloaded before the
  backup if needed). Other types get the right Java on their next start.
- Downgrades are allowed, but Minecraft can't downgrade worlds: always keep the backup.
- Same rules as backups: stopped servers only (`ServerRunningError`), busy lock
  (`server.operation == "change version"`, `ServerBusyError`).

### Java

`ServerConfig.java_path` is `"auto"` (default for new servers), `"java"` (the one on `PATH`) or
the path of a `java` executable.

- **`auto`**: on every start the Java major version required by the Minecraft version is looked
  up (`javaVersion.majorVersion` of the Mojang version manifest, cached in
  `java_dir/requirements.json`; offline or unknown versions use a fallback table:
  `< 1.17 -> 8`, `1.17 -> 16`, `1.18 - 1.20.4 -> 17`, `1.20.5 - 1.21.x -> 21`, `>= 26.1 -> 25`).
  The runtime is taken from `java_dir` (default `servers_dir/../java`, override with
  `ServerManager(..., java_dir=...)`), or downloaded there: the oldest Temurin JRE release
  `>= required` for this OS/architecture (Java 8 exactly), SHA-256 verified, extracted with path
  checks into `temurin-<version>.part` and renamed when complete. Runtimes are shared by every
  server, downloaded once even when two servers need them at the same time, and **never
  removed** automatically (not even when servers are deleted).
- **Other values** are checked on every start (`probe_java`, cached per executable and mtime).
  A Java that works is kept. A missing Java or one older than required moves the server to
  `auto` (config saved, a line in the console, a `JavaSwitchedToAuto` event) before launching.
  A newer Java for a Java 8 server only prints a warning.
- If a server dies at startup with `UnsupportedClassVersionError` the required Java is read
  from the error (`diagnose_java_error`), kept in `server.exit_diagnosis` and sent as a
  `JavaExitDiagnosis` event; a server that wasn't `auto` is moved to `auto` and restarted
  **once**.
- On systems without Temurin builds (`UnsupportedPlatformError`) the configured Java is never
  replaced: `start()` raises `JavaNotFoundError` / `IncompatibleJavaError` (with `required`,
  `found`, `path`). A Java that can't be downloaded raises `JavaNotInstalledError` (`required`).
- `server.java_runtime` is the `JavaRuntime` used by the last start; `server.java_executable`
  its executable.
- `manager.java.add_install_listener(...)` gets a `JavaInstallFinished` event (major, os, arch,
  success, duration) after every download, for telemetry.

```python
manager.java.installed()                     # [JavaRuntime(major=21, ...)]
manager.java.requirement("1.20.6-50.1.39")   # JavaRequirement(minecraft_version="1.20.6", major=21, ...)
probe_java("java")                           # JavaRuntime of the Java on PATH, or None
```

### Logging

The library logs on the `mcsc` logger and installs no handlers. Configure it from the app:

```python
import logging
logging.getLogger("mcsc").setLevel(logging.INFO)
```
