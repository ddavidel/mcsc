"""HTTP download helper."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import requests

from mcsc.exceptions import DownloadError, InstallCancelledError

logger = logging.getLogger(__name__)

DownloadProgress = Callable[[int, "int | None"], object]
"""``(downloaded bytes, total bytes or None if unknown)``."""

_CHUNK_SIZE = 64 * 1024


def download_file(
    url: str,
    destination: Path,
    *,
    timeout: float = 30,
    progress: DownloadProgress | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    """Stream ``url`` to ``destination``.

    Writes to a temporary ``<destination>.part`` file first, so a failed or
    cancelled download never leaves a truncated file at ``destination``.
    ``progress`` is called after every chunk (from the calling thread). When
    ``cancel`` is set the download stops between two chunks and raises
    :class:`~mcsc.exceptions.InstallCancelledError`.
    """
    destination = Path(destination)
    tmp = destination.with_name(destination.name + ".part")
    try:
        if cancel is not None and cancel.is_set():
            raise InstallCancelledError(f"Download of {url} cancelled")
        with requests.get(url, stream=True, timeout=timeout) as response:
            response.raise_for_status()
            try:
                total: int | None = int(response.headers["Content-Length"])
            except (KeyError, TypeError, ValueError):
                total = None
            done = 0
            if progress is not None:
                progress(0, total)
            with open(tmp, "wb") as file:
                for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                    if cancel is not None and cancel.is_set():
                        raise InstallCancelledError(f"Download of {url} cancelled")
                    file.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total)
        os.replace(tmp, destination)
    except requests.RequestException as e:
        tmp.unlink(missing_ok=True)
        raise DownloadError(f"Error downloading {url}: {e}") from e
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    logger.info("Downloaded %s to %s", url, destination)
    return destination


def _megabytes(size: int, precise: bool) -> str:
    value = size / (1024 * 1024)
    return f"{value:.1f}" if precise else f"{value:.0f}"


class ProgressLog:
    """A :data:`DownloadProgress` callback that writes human-readable lines to ``log``.

    Writes ``"<label>… 40% (21/52 MB)"`` at most once per ``step`` percent or
    every ``interval`` seconds, whichever comes first (``"<label>… 21 MB"`` when
    the size is unknown), plus a first line when the download starts.
    """

    def __init__(
        self,
        label: str,
        log: Callable[[str], object],
        *,
        step: int = 10,
        interval: float = 2.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.label = label
        self.log = log
        self.step = step
        self.interval = interval
        self._clock = clock or time.monotonic
        self._bucket = -1
        self._last: float | None = None

    def __call__(self, done: int, total: int | None) -> None:
        now = self._clock()
        due = self._last is None or now - self._last >= self.interval
        if total:
            percent = min(100, done * 100 // total)
            bucket = percent // self.step
            if bucket > self._bucket or due:
                self._bucket = max(self._bucket, bucket)
                precise = total < 10 * 1024 * 1024
                self._emit(
                    f"{self.label}… {percent}% "
                    f"({_megabytes(done, precise)}/{_megabytes(total, precise)} MB)",
                    now,
                )
        elif due:
            self._emit(f"{self.label}… {_megabytes(done, done < 10 * 1024 * 1024)} MB", now)

    def _emit(self, line: str, now: float) -> None:
        self._last = now
        self.log(line)
