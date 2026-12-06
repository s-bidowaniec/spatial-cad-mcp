# SPDX-License-Identifier: GPL-3.0-or-later
"""Platform CLI errors used by photogrammetry."""

from typing import Any


class CliError(Exception):
    """Report a catalogued CLI failure and its optional context."""

    def __init__(self, code: str, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.context = context
