"""Errors of the podcast content layer.

Every failure carries a plain message so the CLI and the run report can show
what stopped the run. ``ProviderUnknown`` is special: the remote provider may
or may not have done the work, so the caller must not retry it blindly.
"""

from __future__ import annotations


class ContentError(Exception):
    """Base error of the content layer."""


class InputError(ContentError):
    """The source Markdown is missing, empty, or not decodable."""


class ValidationError(ContentError):
    """A model answer or a workflow artifact failed its contract."""


class ProviderError(ContentError):
    """A provider answered with a known failure."""


class ProviderUnknown(ProviderError):
    """A paid request has an unknown outcome; do not repeat it automatically."""

    retryable = False


class CoverageError(ContentError):
    """Required content stayed uncovered after every allowed revision."""


class AudioError(ContentError):
    """A segment or the final audio failed production or QA."""


class Interrupted(ContentError):
    """The run was stopped before it finished; a resume can continue it."""
