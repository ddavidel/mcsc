"""Events reported by servers and by the Java manager (for notifications and telemetry).

None of them carries local paths except :attr:`JavaSwitchedToAuto.previous_java_path`,
which is meant for messages shown to the user, not for telemetry.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from mcsc.config import ServerType


class JavaSwitchReason(StrEnum):
    """Why a server was moved to the automatic Java (``java_path = "auto"``)."""

    MISSING = "missing"
    """The configured Java doesn't exist (or isn't a working Java)."""
    INCOMPATIBLE = "incompatible"
    """The configured Java is older than the Minecraft version requires."""
    CLASS_VERSION = "class_version"
    """The server died at startup with ``UnsupportedClassVersionError``."""


@dataclass(frozen=True)
class ServerInstalled:
    """The first-start installation of a server finished (successfully or not)."""

    success: bool
    duration_s: float
    server_type: ServerType
    version: str
    error: BaseException | None = None
    """``None`` on success; :class:`~mcsc.exceptions.InstallCancelledError` if stopped."""


@dataclass(frozen=True)
class JavaSwitchedToAuto:
    """The server's ``java_path`` was changed to ``"auto"`` because its Java didn't work."""

    reason: JavaSwitchReason
    required: int
    """Java major version required by the server's Minecraft version."""
    found: int | None
    """Major version of the previous Java, ``None`` if missing or unknown."""
    previous_java_path: str
    restarting: bool = False
    """``True`` when the server is being restarted with the new Java (``CLASS_VERSION``)."""


@dataclass(frozen=True)
class JavaExitDiagnosis:
    """The server exited during startup because its Java is too old.

    Also kept in :attr:`mcsc.MinecraftServer.exit_diagnosis` until the next start.
    """

    required: int
    """Java major version the server needs (from the class file version)."""
    restarted: bool
    """The server was moved to the automatic Java and restarted once."""


ServerEvent = ServerInstalled | JavaSwitchedToAuto | JavaExitDiagnosis


@dataclass(frozen=True)
class JavaInstallFinished:
    """A Java runtime download finished (reported by :class:`mcsc.JavaManager`)."""

    major: int
    """Java major version requested."""
    feature: int | None
    """Feature release installed (``>= major``), ``None`` if it failed before choosing one."""
    os: str
    arch: str
    success: bool
    duration_s: float
    error: BaseException | None = None
