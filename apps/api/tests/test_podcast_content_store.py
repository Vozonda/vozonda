import json

from vozonda_api.podcast_content.store import ContentStore


def _store(tmp_path):
    return ContentStore(tmp_path / "content.db", tmp_path / "output")


def test_artifact_write_is_atomic_and_recorded(tmp_path):
    store = _store(tmp_path)
    store.create_run("run-1", mode="full", source_id="SRC-1", source_hash="h", settings={})
    path = store.write_json("run-1", "inventory", [{"item_id": "COV-1"}])
    assert json.loads(path.read_text(encoding="utf-8"))[0]["item_id"] == "COV-1"
    assert store.read_json("run-1", "inventory")[0]["item_id"] == "COV-1"
    assert not list(path.parent.glob("*.tmp"))


def test_stage_signature_controls_resume(tmp_path):
    store = _store(tmp_path)
    store.create_run("run-1", mode="full", source_id="SRC-1", source_hash="h", settings={})
    store.set_stage("run-1", "script", "done", signature="v1")
    assert store.stage_done("run-1", "script", "v1")
    assert not store.stage_done("run-1", "script", "v2")


def test_segment_cache_is_keyed_by_signature(tmp_path):
    store = _store(tmp_path)
    store.create_run("run-1", mode="full", source_id="SRC-1", source_hash="h", settings={})
    wav = tmp_path / "segment.wav"
    wav.write_bytes(b"RIFFdata")
    store.save_segment("run-1", "SEG-1", "sig-old", wav)
    cached = store.get_segment("run-1", "SEG-1")
    assert cached["signature"] == "sig-old"
    assert cached["hash"]


def test_unknown_provider_outcome_is_recorded(tmp_path):
    store = _store(tmp_path)
    store.create_run("run-1", mode="full", source_id="SRC-1", source_hash="h", settings={})
    store.record_request("REQ-1", "run-1", "episode", "UNKNOWN")
    assert store.request_status("REQ-1") == "UNKNOWN"
