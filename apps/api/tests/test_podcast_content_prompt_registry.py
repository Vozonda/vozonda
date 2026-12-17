"""Offline regression and validation tests for packaged prompt registries."""

import hashlib
import json
from dataclasses import FrozenInstanceError
from importlib.resources import files
from zipfile import Path as ZipPath
from zipfile import ZipFile

import pytest

from vozonda_api.podcast_content import prompts


@pytest.fixture
def template_dir(tmp_path):
    root = files("vozonda_api.podcast_content").joinpath("prompt_templates")
    for name in ("registry.json", "full-1.0.1.json", "book-1.0.1.json"):
        (tmp_path / name).write_bytes(root.joinpath(name).read_bytes())
    return tmp_path


def _edit(root, name, **changes):
    path = root / name
    document = json.loads(path.read_text(encoding="utf-8"))
    document.update(changes)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def test_packaged_registry_is_loaded_and_immutable():
    registry = prompts.load_registry()
    assert set(registry) == {"full", "book"}
    assert registry["full"].version == registry["book"].version == "1.0.1"
    assert prompts.FULL_CONTENT_SYSTEM == registry["full"].system
    assert prompts.BOOK_EPISODE == registry["book"].episode
    assert prompts.BOOK_CHARTER == registry["book"].charter
    assert "Language: fa." in registry["book"].charter.format(language="fa")
    with pytest.raises(TypeError):
        registry["full"] = registry["book"]
    with pytest.raises(FrozenInstanceError):
        registry["full"].version = "9.0.0"


@pytest.mark.parametrize(
    ("mode", "system", "episode"),
    [
        (
            "full",
            (
                "You are a podcast scriptwriter for the Full Content mode.\n"
                "Cover every required item of the source. Do not drop an important claim, number,\n"
                "example, limitation or conclusion to make the episode shorter. Never invent a\n"
                "fact, number, name or relationship that is not in the source. Answer only with\n"
                "JSON in the requested shape."
            ),
            (
                "Write one Full Content episode as JSON.\n"
                "Target words: 123. Language: fa. Speaker ids: host, guest.\n"
                "Use exactly these speaker ids, in lowercase, and no other value.\n"
                "Episode goal: Explain {source}\n"
                "Required source items (every one must appear):\n"
                "- First claim\n- Second claim\n"
                'Return exactly {"lines": [{"speaker": "...", "text": "..."}]}.'
            ),
        ),
        (
            "book",
            (
                "You are a podcast scriptwriter for the Book Adaptation mode.\n"
                "Follow the book charter: include must_cover ideas, leave out can_skip material,\n"
                "and never introduce a topic that is forbidden_to_introduce. Keep series memory:\n"
                "do not repeat what an earlier episode already covered, and honor open loops.\n"
                "Answer only with JSON in the requested shape."
            ),
            (
                "Write one Book Adaptation episode as JSON.\n"
                "Target words: 123. Language: fa. Speaker ids: host, guest.\n"
                "Use exactly these speaker ids, in lowercase, and no other value.\n"
                "Episode goal: Explain {source}\n"
                "Must cover: Thesis; Conclusion\n"
                "Can skip: Appendix\n"
                "Forbidden to introduce: Speculation\n"
                "Series memory (do not repeat): Introduction\n"
                'Return exactly {"lines": [{"speaker": "...", "text": "..."}]}.'
            ),
        ),
    ],
)
def test_public_interfaces_preserve_legacy_text_and_snapshot(mode, system, episode):
    assert prompts.system_prompt(mode) == system
    assert prompts.episode_prompt(
        mode,
        target_words=123,
        language="fa",
        speakers=["host", "guest"],
        goal="Explain {source}",
        items=["First claim", "Second claim"],
        must_cover=["Thesis", "Conclusion"],
        can_skip=["Appendix"],
        forbidden=["Speculation"],
        no_repeat=["Introduction"],
    ) == episode
    record = prompts.snapshot(mode)
    template = prompts.load_registry()[mode].episode
    expected = {
        "mode": mode,
        "version": "1.0.1",
        "system_hash": hashlib.sha256(" ".join(system.split()).encode()).hexdigest(),
        "template_hash": hashlib.sha256(" ".join(template.split()).encode()).hexdigest(),
    }
    assert record.to_dict() == expected
    assert record.key() == hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()[:16]


@pytest.mark.parametrize("mode", ["full", "book"])
def test_optional_lists_remain_optional(mode):
    result = prompts.episode_prompt(mode, target_words=1, language="en", speakers=["solo"], goal="Goal")
    assert "Speaker ids: solo." in result
    assert 'Return exactly {"lines": [{"speaker": "...", "text": "..."}]}.' in result


def test_public_interfaces_reject_unknown_modes():
    with pytest.raises(ValueError, match="unknown content mode: other"):
        prompts.snapshot("other")
    with pytest.raises(ValueError, match="unknown content mode: other"):
        prompts.system_prompt("other")
    with pytest.raises(ValueError, match="unknown content mode: other"):
        prompts.episode_prompt("other", target_words=1, language="en", speakers=[], goal="")


def test_registry_drives_rendering_and_mode_scoped_snapshots(template_dir, monkeypatch):
    full_before = prompts.snapshot("full")
    book_before = prompts.snapshot("book")
    _edit(template_dir, "full-1.0.1.json", version="1.0.2", system="Changed full content system.")
    document = json.loads((template_dir / "full-1.0.1.json").read_text(encoding="utf-8"))
    document["episode"] += "\nSource-only addition."
    (template_dir / "full-1.0.2.json").write_text(json.dumps(document), encoding="utf-8")
    _edit(template_dir, "registry.json", modes={"full": "full-1.0.2.json", "book": "book-1.0.1.json"})
    monkeypatch.setattr(prompts, "_REGISTRY", prompts.load_registry(template_dir))
    full_after = prompts.snapshot("full")
    assert full_after.version == "1.0.2"
    assert full_after.system_hash != full_before.system_hash
    assert full_after.template_hash != full_before.template_hash
    assert full_after.key() != full_before.key()
    assert prompts.snapshot("book") == book_before
    assert prompts.system_prompt("full") == "Changed full content system."
    assert prompts.episode_prompt(
        "full", target_words=1, language="en", speakers=["solo"], goal="Goal"
    ).endswith("Source-only addition.")


@pytest.mark.parametrize("mode", ["full", "book"])
@pytest.mark.parametrize(("field", "hash_field"), [("system", "system_hash"), ("episode", "template_hash")])
def test_content_edits_only_change_the_corresponding_hash(template_dir, monkeypatch, mode, field, hash_field):
    before = {name: prompts.snapshot(name) for name in ("full", "book")}
    record = prompts.load_registry(template_dir)[mode]
    _edit(template_dir, f"{mode}-1.0.1.json", **{field: getattr(record, field) + "\nChanged instruction."})
    monkeypatch.setattr(prompts, "_REGISTRY", prompts.load_registry(template_dir))
    after = prompts.snapshot(mode)
    assert getattr(after, hash_field) != getattr(before[mode], hash_field)
    other_hash = "template_hash" if hash_field == "system_hash" else "system_hash"
    assert getattr(after, other_hash) == getattr(before[mode], other_hash)
    assert after.version == before[mode].version
    other_mode = "book" if mode == "full" else "full"
    assert prompts.snapshot(other_mode) == before[other_mode]


@pytest.mark.parametrize(
    ("filename", "changes", "message"),
    [
        ("registry.json", {"schema_version": 2}, "schema_version"),
        ("registry.json", {"schema_version": True}, "schema_version"),
        ("registry.json", {"modes": []}, "schema_version and modes"),
        ("registry.json", {"modes": {"full": "full-1.0.1.json"}}, "exactly full and book"),
        ("registry.json", {"extra": "typo"}, "schema_version and modes"),
        ("full-1.0.1.json", {"schema_version": 0}, "schema_version"),
        ("full-1.0.1.json", {"mode": "book"}, "mode mismatch"),
        ("full-1.0.1.json", {"version": "latest"}, "invalid prompt version"),
        ("full-1.0.1.json", {"version": "1.0.2"}, "version mismatch"),
        ("full-1.0.1.json", {"extra": "typo"}, "invalid prompt fields"),
        ("full-1.0.1.json", {"system": " "}, "nonempty string"),
        ("full-1.0.1.json", {"episode": 5}, "nonempty string"),
        ("full-1.0.1.json", {"episode": "{goal}"}, "missing placeholders"),
        ("full-1.0.1.json", {"episode": "{must_cover}"}, "unsupported placeholder"),
        ("full-1.0.1.json", {"episode": "{goal.__class__}"}, "unsupported placeholder"),
        ("full-1.0.1.json", {"episode": "{items[0]}"}, "unsupported placeholder"),
        ("full-1.0.1.json", {"episode": "{goal!r}"}, "unsupported placeholder"),
        ("full-1.0.1.json", {"episode": "{goal:>10}"}, "unsupported placeholder"),
        ("full-1.0.1.json", {"episode": "unclosed {"}, "invalid full.episode"),
        ("full-1.0.1.json", {"system": "{language}"}, "unsupported placeholder"),
        ("book-1.0.1.json", {"charter": "{goal}"}, "unsupported placeholder"),
    ],
)
def test_rejects_invalid_registry_and_template_documents(template_dir, filename, changes, message):
    _edit(template_dir, filename, **changes)
    with pytest.raises(ValueError, match=message):
        prompts.load_registry(template_dir)


@pytest.mark.parametrize("filename", ["../full-1.0.1.json", "/full-1.0.1.json", "full-01.0.1.json", 1])
def test_rejects_unsafe_or_unversioned_resource_names(template_dir, filename):
    _edit(template_dir, "registry.json", modes={"full": filename, "book": "book-1.0.1.json"})
    with pytest.raises(ValueError, match="invalid prompt filename"):
        prompts.load_registry(template_dir)


@pytest.mark.parametrize("filename", ["registry.json", "full-1.0.1.json", "book-1.0.1.json"])
def test_missing_resources_fail_closed(template_dir, filename):
    (template_dir / filename).unlink()
    with pytest.raises(ValueError, match=f"invalid prompt resource {filename}"):
        prompts.load_registry(template_dir)


@pytest.mark.parametrize("payload", [b"{invalid", b"[]", b"\xff", b'{"schema_version":1,"schema_version":1}'])
def test_rejects_malformed_json_and_duplicate_keys(template_dir, payload):
    (template_dir / "registry.json").write_bytes(payload)
    with pytest.raises(ValueError):
        prompts.load_registry(template_dir)


def test_resources_can_load_from_zip_distribution(template_dir, tmp_path):
    archive = tmp_path / "prompts.zip"
    with ZipFile(archive, "w") as handle:
        for resource in template_dir.glob("*.json"):
            handle.write(resource, f"prompt_templates/{resource.name}")
    with ZipFile(archive) as handle:
        registry = prompts.load_registry(ZipPath(handle, "prompt_templates/"))
        assert registry == prompts.load_registry()
