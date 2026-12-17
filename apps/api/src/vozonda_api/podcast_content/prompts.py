"""Versioned prompt templates for the two content modes.

Full Content and Book Adaptation have separate templates and versions: editing
one mode can never change the other mode's prompt. Every job records the
version and hash of the templates it used (snapshot), so a later edit is
auditable and only invalidates the artifacts that depend on it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from string import Formatter
from types import MappingProxyType

from .ids import sha256_text

_VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
_EPISODE_FIELDS = {
    "full": {"target_words", "language", "speakers", "goal", "items"},
    "book": {"target_words", "language", "speakers", "goal", "must_cover", "can_skip", "forbidden", "no_repeat"},
}


@dataclass(frozen=True)
class PromptTemplate:
    mode: str
    version: str
    system: str
    episode: str
    charter: str = ""


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _read_document(path: Traversable) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"invalid prompt resource {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"prompt resource {path.name} must be a JSON object")  # noqa: TRY004 - invalid JSON data
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError(f"unsupported prompt schema_version in {path.name}")
    return value


def _validate_template(value: object, fields: set[str], label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    found = set()
    try:
        for _literal, field, spec, conversion in Formatter().parse(value):
            if field is None:
                continue
            if field not in fields or spec or conversion:
                raise ValueError(f"unsupported placeholder: {field}")
            found.add(field)
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc
    if found != fields:
        raise ValueError(f"{label} missing placeholders: {', '.join(sorted(fields - found))}")
    return value


def load_registry(template_dir: Traversable | None = None) -> Mapping[str, PromptTemplate]:
    """Load and validate all active templates from package resources, without fallback.

    An explicit directory supports offline validation of a proposed registry. The
    returned mapping and its records are immutable; callers cannot mix versions.
    """
    root = template_dir if template_dir is not None else files(__package__).joinpath("prompt_templates")
    registry = _read_document(root.joinpath("registry.json"))
    modes = registry.get("modes")
    if set(registry) != {"schema_version", "modes"} or not isinstance(modes, dict):
        raise ValueError("prompt registry must contain schema_version and modes")
    if set(modes) != set(_EPISODE_FIELDS):
        raise ValueError("prompt registry must define exactly full and book modes")
    templates = {}
    for mode, filename in modes.items():
        if not isinstance(filename, str) or not re.fullmatch(rf"{mode}-{_VERSION}\.json", filename):
            raise ValueError(f"invalid prompt filename for {mode}: {filename!r}")
        document = _read_document(root.joinpath(filename))
        expected = {"schema_version", "mode", "version", "system", "episode"}
        if mode == "book":
            expected.add("charter")
        if set(document) != expected:
            raise ValueError(f"invalid prompt fields in {filename}: expected {', '.join(sorted(expected))}")
        version = document["version"]
        if document["mode"] != mode:
            raise ValueError(f"prompt mode mismatch in {filename}")
        if not isinstance(version, str) or not re.fullmatch(_VERSION, version):
            raise ValueError(f"invalid prompt version in {filename}")
        if filename != f"{mode}-{version}.json":
            raise ValueError(f"prompt version mismatch in {filename}")
        templates[mode] = PromptTemplate(
            mode=mode,
            version=version,
            system=_validate_template(document["system"], set(), f"{mode}.system"),
            episode=_validate_template(document["episode"], _EPISODE_FIELDS[mode], f"{mode}.episode"),
            charter=_validate_template(document["charter"], {"language"}, "book.charter") if mode == "book" else "",
        )
    return MappingProxyType(templates)


_REGISTRY = load_registry()

# Retain the existing constants for callers, but package JSON is the only source.
FULL_CONTENT_VERSION = _REGISTRY["full"].version
BOOK_ADAPTATION_VERSION = _REGISTRY["book"].version
FULL_CONTENT_SYSTEM = _REGISTRY["full"].system
BOOK_ADAPTATION_SYSTEM = _REGISTRY["book"].system
FULL_CONTENT_EPISODE = _REGISTRY["full"].episode
BOOK_EPISODE = _REGISTRY["book"].episode
BOOK_CHARTER = _REGISTRY["book"].charter


@dataclass(frozen=True)
class PromptSnapshot:
    mode: str
    version: str
    system_hash: str
    template_hash: str

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "version": self.version,
            "system_hash": self.system_hash,
            "template_hash": self.template_hash,
        }

    def key(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _templates(mode: str) -> tuple[str, str, str]:
    try:
        template = _REGISTRY[mode]
    except KeyError:
        raise ValueError(f"unknown content mode: {mode}") from None
    return template.version, template.system, template.episode


def snapshot(mode: str) -> PromptSnapshot:
    version, system, template = _templates(mode)
    return PromptSnapshot(
        mode=mode,
        version=version,
        system_hash=sha256_text(system),
        template_hash=sha256_text(template),
    )


def system_prompt(mode: str) -> str:
    """Return the system prompt of one mode, unchanged by the other mode."""
    _version, system, _template = _templates(mode)
    return system


def episode_prompt(
    mode: str,
    *,
    target_words: int,
    language: str,
    speakers: list[str],
    goal: str,
    items: list[str] | None = None,
    must_cover: list[str] | None = None,
    can_skip: list[str] | None = None,
    forbidden: list[str] | None = None,
    no_repeat: list[str] | None = None,
) -> str:
    """Render the episode prompt of one mode; never mixes the two templates."""
    _, _system, template = _templates(mode)
    if mode == "full":
        body = template.format(
            target_words=target_words,
            language=language,
            speakers=", ".join(speakers),
            goal=goal,
            items="\n".join(f"- {line}" for line in (items or [])),
        )
    else:
        body = template.format(
            target_words=target_words,
            language=language,
            speakers=", ".join(speakers),
            goal=goal,
            must_cover="; ".join(must_cover or []),
            can_skip="; ".join(can_skip or []),
            forbidden="; ".join(forbidden or []),
            no_repeat="; ".join(no_repeat or []),
        )
    return body
