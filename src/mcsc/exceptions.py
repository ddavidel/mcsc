"""Exceptions raised by mcsc.

Messages are plain English; applications that need localized messages
should catch these types and translate them.
"""


class MCSCError(Exception):
    """Base class for every error raised by mcsc."""


class ServerNotFoundError(MCSCError, KeyError):
    """No server with the requested id is registered."""


class ServerStateError(MCSCError):
    """The operation is not allowed in the server's current state."""


class ServerRunningError(ServerStateError):
    """The operation requires the server to be stopped."""


class ServerNotRunningError(ServerStateError):
    """The operation requires the server to be running."""


class EulaNotAcceptedError(ServerStateError):
    """The server cannot start until the Minecraft EULA is accepted."""


class JavaNotFoundError(MCSCError, FileNotFoundError):
    """The configured Java executable could not be found."""


class JavaNotInstalledError(JavaNotFoundError):
    """The Java runtime a server needs is not installed and can't be installed automatically.

    ``required`` is the Java major version needed.
    """

    def __init__(self, message: str, *, required: int | None = None) -> None:
        super().__init__(message)
        self.required = required


class IncompatibleJavaError(MCSCError):
    """The Java runtime is too old for the server's Minecraft version.

    ``required`` and ``found`` are Java major versions; ``path`` the executable.
    """

    def __init__(
        self,
        message: str,
        *,
        required: int | None = None,
        found: int | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.required = required
        self.found = found
        self.path = path


class UnsupportedPlatformError(MCSCError):
    """No automatic Java download exists for this OS/architecture: set a custom Java path."""

    def __init__(self, message: str, *, os: str | None = None, arch: str | None = None) -> None:
        super().__init__(message)
        self.os = os
        self.arch = arch


class InstallCancelledError(MCSCError):
    """A download or installation was cancelled (e.g. the server was stopped while installing)."""


class VersionNotFoundError(MCSCError, LookupError):
    """The requested Minecraft version is not available for the server type."""


class UnsupportedVersionError(MCSCError):
    """The version is known, but mcsc cannot install or run it."""


class DownloadError(MCSCError):
    """A file could not be downloaded."""


class InstallError(MCSCError):
    """Server installation failed."""


class ServerNotInstalledError(ServerStateError):
    """The server files haven't been downloaded yet: start the server once to install it."""


class ServerBusyError(ServerStateError):
    """Another operation (backup, restore, export, delete) is running on the server."""


class BackupError(MCSCError):
    """A backup, restore, export or import failed."""


class InsufficientDiskSpaceError(BackupError, OSError):
    """There is not enough free disk space for the operation."""


class InvalidArchiveError(BackupError):
    """The archive is not a valid mcsc backup/export (corrupted, no manifest, unsafe entries)."""


class UnsupportedArchiveVersionError(InvalidArchiveError):
    """The archive was created by a newer version of mcsc."""


class IncompatibleBackupError(BackupError):
    """The backup belongs to a different server type than the server it is restored into."""


class InvalidServerFolderError(MCSCError):
    """The folder doesn't look like a Minecraft server that can be imported."""


class AddonError(MCSCError):
    """A mod/plugin operation failed. ``filename`` is the ``.jar`` involved, if any."""

    def __init__(self, message: str, *, filename: str | None = None) -> None:
        super().__init__(message)
        self.filename = filename


class InvalidAddonError(AddonError):
    """Not a valid mod/plugin: not a ``.jar``, not a zip archive, or a file name with folders/``..``."""


class AddonExistsError(AddonError, FileExistsError):
    """A mod/plugin with the same file name is already installed (pass ``overwrite=True`` to replace it)."""


class AddonNotFoundError(AddonError, FileNotFoundError):
    """No mod/plugin with this file name is installed."""


class AddonsNotSupportedError(AddonError):
    """The server type doesn't load mods or plugins (e.g. Vanilla)."""
