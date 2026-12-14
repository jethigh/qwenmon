"""Append-only JSONL log writer."""

import json
from pathlib import Path
from types import TracebackType
from typing import Any, Self, TextIO


class LogWriter:
    """Appends one JSON line per sample to an append-only JSONL file.

    Design choices:

    - **Eager open**: the parent directory is created and the file opened in
      append mode (``"a"``, UTF-8) in ``__init__``, so a misconfigured path
      fails fast instead of on the first write. ``close()`` on a never-written
      writer is safe.
    - **Flush per line**: every ``write()`` flushes immediately so samples
      survive a crash or hard kill; the cost is negligible at ~1 line per
      second.
    - **Append-only invariant**: mode ``"a"`` never truncates or rewrites
      existing content, per the JSONL output-file invariant.
    - **UTF-8 output**: ``ensure_ascii=False`` keeps non-ASCII values readable
      instead of turning them into ASCII escape sequences.
    - **Strict JSON**: ``allow_nan=False`` raises ``ValueError`` on NaN/Inf
      floats. The sampler sanitizes non-finite values upstream, so this module
      stays deliberately dumb and lets the error surface instead of silently
      filtering.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file: TextIO = path.open("a", encoding="utf-8")

    def write(self, sample: dict[str, Any]) -> None:
        """Append one JSON line for the sample, then flush it to disk.

        Raises ``ValueError`` if the sample contains NaN/Inf floats
        (``allow_nan=False``) or if the writer is already closed.
        """
        line = json.dumps(sample, allow_nan=False, ensure_ascii=False)
        self._file.write(line + "\n")
        self._file.flush()

    def close(self) -> None:
        """Flush and close the underlying file handle; idempotent.

        A second ``close()`` is a no-op, and closing a writer that never
        received a ``write()`` is safe.
        """
        if not self._file.closed:
            self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
