"""Compatibility imports for the standalone transcript parser shipped with hooks."""

from .hook_scripts.lib import transcript as _parser
from .hook_scripts.lib.transcript import *  # noqa: F403

__all__ = _parser.__all__


def __getattr__(name: str):
    # Older archive consumers also import helper functions outside __all__.
    return getattr(_parser, name)
