import time

import pytest

from vozonda_api.podcast_content.store import ContentStore


@pytest.fixture
def content_env(tmp_path, monkeypatch):
    out = tmp_path / "content-output"
    monkeypatch.setenv("VOZONDA_CONTENT_OUTPUT", str(out))
    monkeypatch.setenv("VOZONDA_DB", str(tmp_path / "db" / "test.db"))
    monkeypatch.setenv("VOZONDA_CONTENT_TTS_STATE", "simulated")
    monkeypatch.setenv("VOZONDA_CONTENT_DRY_RUN_VOICE", "true")
    monkeypatch.setenv("VOZONDA_CONTENT_LANGUAGE", "en")
    monkeypatch.setenv("VOZONDA_CONTENT_INPUT", str(tmp_path / "input"))
    (tmp_path / "input").mkdir()
    return out


SOURCE = """# Sample

## One

Demand grew 18 percent in 2024 and the team cut response time from 12 to 4 hours.

## Two

However, the sample stayed small, so the result only held for small teams.
"""


def _wait_for_status(client, run_id, wanted=("script_ready", "done", "failed"), tries=40):
    for _ in range(tries):
        body = client.get(f"/content/runs/{run_id}").json()
        if body["status"] in wanted:
            return body
        time.sleep(0.05)
    return body


def test_content_run_starts_and_reports_stages(api_client, content_env):
    response = api_client.post("/content/runs", json={"mode": "full", "markdown": SOURCE})
    assert response.status_code == 202
    run_id = response.json()["run_id"]

    body = _wait_for_status(api_client, run_id)
    assert body["status"] == "script_ready"
    assert body["stages"]["script"]["status"] == "done"
    assert body["stages"]["audio"]["status"] == "skipped"
    assert body["manifest"]["simulated_llm"] is True
    assert body["manifest"]["coverage"][0]["missed"] == 0

    listed = api_client.get("/content/runs").json()["runs"]
    assert [run["id"] for run in listed] == [run_id]


def test_content_run_reads_a_file_from_the_input_folder(api_client, content_env, tmp_path):
    source = tmp_path / "input" / "book.md"
    source.write_text(SOURCE, encoding="utf-8")

    ok = api_client.post(
        "/content/runs", json={"mode": "book", "source_path": str(source)}
    )
    assert ok.status_code == 202
    run_id = ok.json()["run_id"]
    body = _wait_for_status(api_client, run_id)
    assert body["status"] == "script_ready"
    assert body["mode"] == "book"
    assert body["stages"]["charter"]["status"] == "done"

    outside = tmp_path / "outside.md"
    outside.write_text(SOURCE, encoding="utf-8")
    refused = api_client.post(
        "/content/runs", json={"mode": "full", "source_path": str(outside)}
    )
    assert refused.status_code == 403


def test_content_run_rejects_two_sources_and_unknown_mode(api_client, content_env):
    both = api_client.post(
        "/content/runs", json={"mode": "full", "markdown": SOURCE, "source_path": "x.md"}
    )
    assert both.status_code == 422
    empty = api_client.post("/content/runs", json={"mode": "full", "markdown": "  "})
    assert empty.status_code == 422
    bad_mode = api_client.post("/content/runs", json={"mode": "sideways", "markdown": SOURCE})
    assert bad_mode.status_code == 422


def test_content_artifacts_and_audio_are_gated(api_client, content_env):
    response = api_client.post("/content/runs", json={"mode": "full", "markdown": SOURCE})
    run_id = response.json()["run_id"]
    _wait_for_status(api_client, run_id)

    report = api_client.get(f"/content/runs/{run_id}/artifacts/report")
    assert report.status_code == 200
    assert "Coverage" in report.text

    script = api_client.get(f"/content/runs/{run_id}/artifacts/script")
    assert script.status_code == 200
    assert isinstance(script.json(), list)

    assert api_client.get(f"/content/runs/{run_id}/artifacts/secrets").status_code == 404
    assert api_client.get(f"/content/runs/{run_id}/audio/EP-1").status_code == 409
    assert api_client.get("/content/runs/missing-run").status_code == 404


def test_content_profiles_and_providers_are_listed(api_client, content_env):
    profiles = api_client.get("/content/profiles")
    assert profiles.status_code == 200
    ids = [item["profile_id"] for item in profiles.json()["profiles"]]
    assert "explainer" in ids and "book_series" in ids

    providers = api_client.get("/content/providers")
    assert providers.status_code == 200
    matrix = {item["provider_id"]: item for item in providers.json()["providers"]}
    assert matrix["piper"]["languages"] == "any"
    assert matrix["piper"]["license"]
    assert "supports_language" in matrix["kokoro"]


def test_speech_plan_is_readable_without_exposing_unrelated_artifacts(api_client, content_env, tmp_path):
    store = ContentStore(tmp_path / "db" / "test.db", content_env)
    store.create_run("speech-inspection", mode="full", source_id="SRC-1", source_hash="h", settings={})
    plan = {"units": [{"text": "spoken", "source_texts": ["original"]}]}
    store.write_json("speech-inspection", "speech-plan-EP-1234abcd", plan)
    store.write_json("speech-inspection", "private-config", {"not": "public"})
    store.write_json("speech-inspection", "audio-manifest", [{"speech_plan": "speech-plan-EP-1234abcd"}])
    response = api_client.get("/content/runs/speech-inspection/artifacts/speech-plan-EP-1234abcd")
    assert response.status_code == 200
    assert response.json() == plan
    assert api_client.get("/content/runs/speech-inspection/artifacts/audio-manifest").status_code == 200
    assert api_client.get("/content/runs/speech-inspection/artifacts/private-config").status_code == 404
    assert api_client.get("/content/runs/speech-inspection/artifacts/speech-plan-private-config").status_code == 404
    assert api_client.get("/content/runs/speech-inspection/artifacts/speech-plan-EP-absent").status_code == 404
    assert api_client.get("/content/runs/no-run/artifacts/speech-plan-EP-1234abcd").status_code == 404


def test_content_run_accepts_a_profile(api_client, content_env):
    response = api_client.post(
        "/content/runs",
        json={"mode": "full", "markdown": SOURCE, "profile": "brief"},
    )
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    body = _wait_for_status(api_client, run_id)
    assert body["manifest"]["profile"]["profile_id"] == "brief"
    artifact = api_client.get(f"/content/runs/{run_id}/artifacts/global-plan")
    assert artifact.status_code == 200
    assert artifact.json()["episode_order"]


def test_resume_requires_a_snapshot(api_client, content_env, tmp_path):
    settings_out = content_env
    store = ContentStore(tmp_path / "db" / "test.db", settings_out)
    store.create_run(
        "full-manual", mode="full", source_id="SRC-1", source_hash="h", settings={}
    )
    store.set_run_status("full-manual", "failed", stage="script")
    response = api_client.post("/content/runs/full-manual/resume")
    assert response.status_code == 409

    (settings_out / "content" / "full-manual").mkdir(parents=True, exist_ok=True)
    (settings_out / "content" / "full-manual" / "source.md").write_text(SOURCE, encoding="utf-8")
    response = api_client.post("/content/runs/full-manual/resume")
    assert response.status_code == 202
    body = _wait_for_status(api_client, "full-manual")
    assert body["status"] == "script_ready"
