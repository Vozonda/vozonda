"""Real API/store lifecycle regressions, without a remote writer or voice model."""

import asyncio
from dataclasses import replace

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException

from vozonda_api.podcast_content import workflows
from vozonda_api.podcast_content.config import load_settings
from vozonda_api.podcast_content.errors import ProviderUnknown
from vozonda_api.podcast_content.llm import LLMClient
from vozonda_api.routers import content

SOURCE = "# Sample\n\n## Research\n\nThe research group measured delivery for small teams and recorded the findings.\n"


@pytest.fixture
def environment(tmp_path, monkeypatch):
    for key, value in {
        "VOZONDA_DB": str(tmp_path / "jobs.db"),
        "VOZONDA_CONTENT_OUTPUT": str(tmp_path / "output"),
        "VOZONDA_CONTENT_INPUT": str(tmp_path / "input"),
        "VOZONDA_CONTENT_LLM_STATE": "simulated",
        "VOZONDA_CONTENT_TTS_STATE": "simulated",
        "VOZONDA_CONTENT_DRY_RUN_VOICE": "true",
        "VOZONDA_CONTENT_LANGUAGE": "en",
    }.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "input").mkdir()
    return content._store()


@pytest.mark.asyncio
async def test_accepted_run_is_durable_before_the_background_task(environment):
    background = BackgroundTasks()
    result = await content.create_content_run(
        content.ContentRunIn(markdown=SOURCE, profile="brief"), background,
    )
    run = environment.get_run(result["run_id"])
    assert run["status"] == "queued"
    assert run["settings"]["profile_id"] == "brief"
    assert environment.run_dir(run["id"]).joinpath("source.md").read_bytes() == SOURCE.encode()
    with pytest.raises(HTTPException) as error:
        await content.create_content_run(content.ContentRunIn(markdown=SOURCE), BackgroundTasks())
    assert error.value.status_code == 409
    assert len(background.tasks) == 1
    await background()
    assert environment.get_run(run["id"])["status"] == "script_ready"


@pytest.mark.asyncio
async def test_resume_preserves_profile_and_clears_old_failure(environment):
    background = BackgroundTasks()
    result = await content.create_content_run(
        content.ContentRunIn(markdown=SOURCE, profile="brief"), background,
    )
    await background()
    run_id = result["run_id"]
    environment.set_run_status(run_id, "failed", stage="audio")
    environment.update_manifest(run_id, error="old audio failure", failed_stage="audio")
    resume = BackgroundTasks()
    await content.resume_content_run(run_id, resume)
    assert environment.get_run(run_id)["status"] == "queued"
    await resume()
    run = environment.get_run(run_id)
    assert run["manifest"]["profile"]["profile_id"] == "brief"
    assert not run["manifest"].get("error")
    assert not run["manifest"].get("failed_stage")


@pytest.mark.asyncio
async def test_invalid_profile_is_rejected_before_queueing(environment):
    with pytest.raises(HTTPException) as error:
        await content.create_content_run(
            content.ContentRunIn(markdown=SOURCE, profile="not-a-profile"), BackgroundTasks(),
        )
    assert error.value.status_code == 422
    assert environment.list_runs() == []


@pytest.mark.asyncio
async def test_resume_cannot_change_source_or_mode(environment):
    background = BackgroundTasks()
    result = await content.create_content_run(content.ContentRunIn(markdown=SOURCE), background)
    await background()
    for values in ({"markdown": SOURCE + "\nA different source."}, {"mode": "book"}):
        with pytest.raises(HTTPException) as error:
            await content.create_content_run(content.ContentRunIn(
                run_id=result["run_id"], resume=True,
                **({"markdown": SOURCE} | values),
            ), BackgroundTasks())
        assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_background_setup_failure_is_visible(environment, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("renderer configuration failure")

    monkeypatch.setattr(content, "run_workflow", broken)
    background = BackgroundTasks()
    result = await content.create_content_run(content.ContentRunIn(markdown=SOURCE), background)
    await background()
    run = environment.get_run(result["run_id"])
    assert run["status"] == "failed"
    assert "renderer configuration failure" in run["manifest"]["error"]


def test_run_ids_cannot_escape_the_output_folder(environment, tmp_path):
    with pytest.raises(ValueError):
        environment.run_dir("../../escape")
    assert not (tmp_path / "escape").exists()


def test_startup_recovery_preserves_unknown_and_valid_stages(environment):
    store = environment
    store.create_run("interrupted", mode="book", source_id="SRC-1", source_hash="hash", settings={})
    store.set_stage("interrupted", "plan", "done", signature="plan-hash")
    store.set_stage("interrupted", "script", "running")
    store.record_request("in-flight", "interrupted", "book_episode", "pending")
    store.record_request("previous-unknown", "interrupted", "book_episode", "UNKNOWN")
    assert store.fail_interrupted() == 1
    assert store.get_run("interrupted")["status"] == "failed"
    assert store.stages("interrupted")["plan"]["status"] == "done"
    assert store.stages("interrupted")["script"]["status"] == "failed"
    assert store.request_status("in-flight") == "UNKNOWN"
    assert store.request_status("previous-unknown") == "UNKNOWN"
    assert store.fail_interrupted() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ReadError, httpx.WriteTimeout, httpx.RemoteProtocolError, asyncio.CancelledError])
async def test_ambiguous_transport_or_cancellation_is_not_replayed(environment, failure):
    store = environment
    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model", llm_retries=3)
    calls = []

    async def handler(request):
        calls.append(request)
        raise failure("interrupted transport")

    client = LLMClient(settings, transport=httpx.MockTransport(handler), store=store, run_id="transport")
    expected = asyncio.CancelledError if failure is asyncio.CancelledError else ProviderUnknown
    with pytest.raises(expected):
        await client.call_json(task="full_episode", prompt="source", system="json", validate=lambda value: value)
    with pytest.raises(ProviderUnknown):
        await client.call_json(task="full_episode", prompt="source", system="json", validate=lambda value: value)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_interrupted_pending_request_is_not_sent_again(environment):
    from vozonda_api.podcast_content.ids import stable_id

    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model")
    request_id = stable_id("REQ", "full_episode", settings.llm_base, settings.llm_model, "source", "json", width=16)
    environment.record_request(request_id, "interrupted", "full_episode", "pending")

    def forbidden(request):
        pytest.fail("a pending request may already have been billed")

    client = LLMClient(settings, transport=httpx.MockTransport(forbidden), store=environment, run_id="resumed")
    with pytest.raises(ProviderUnknown):
        await client.call_json(task="full_episode", prompt="source", system="json", validate=lambda value: value)


@pytest.mark.asyncio
async def test_legacy_done_request_without_saved_answer_is_not_billed_again(environment):
    from vozonda_api.podcast_content.ids import stable_id

    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model")
    request_id = stable_id("REQ", "full_episode", settings.llm_base, settings.llm_model, "source", "json", width=16)
    environment.record_request(request_id, "before-upgrade", "full_episode", "done")

    def forbidden(request):
        pytest.fail("the previous successful request may already have been billed")

    client = LLMClient(settings, transport=httpx.MockTransport(forbidden), store=environment, run_id="after-upgrade")
    with pytest.raises(ProviderUnknown, match="done without a saved answer"):
        await client.call_json(task="full_episode", prompt="source", system="json", validate=lambda value: value)


@pytest.mark.asyncio
async def test_cli_style_resume_restores_profile(environment, tmp_path):
    source = tmp_path / "source.md"
    source.write_text(SOURCE, encoding="utf-8")
    first = await workflows.run_workflow(source, settings=load_settings(), profile="brief")
    second = await workflows.run_workflow(source, settings=load_settings(), run_id=first["run_id"], resume=True)
    assert second["profile"]["profile_id"] == "brief"


@pytest.mark.asyncio
async def test_cli_run_can_resume_through_api_after_original_file_is_removed(environment, tmp_path):
    source = tmp_path / "cli-source.md"
    source.write_text(SOURCE, encoding="utf-8")
    first = await workflows.run_workflow(source, settings=load_settings(), profile="brief")
    source.unlink()
    queued = BackgroundTasks()
    await content.resume_content_run(first["run_id"], queued)
    await queued()
    run = environment.get_run(first["run_id"])
    assert run["status"] == "script_ready"
    assert run["manifest"]["profile"]["profile_id"] == "brief"
    assert run["source_id"] == first["source_id"]


@pytest.mark.asyncio
async def test_two_clients_cannot_send_the_same_pending_request(environment):
    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model")
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    first = LLMClient(settings, transport=httpx.MockTransport(handler), store=environment, run_id="first")
    second = LLMClient(settings, transport=httpx.MockTransport(handler), store=environment, run_id="second")
    arguments = {"task": "full_episode", "prompt": "source", "system": "json", "validate": lambda value: value}
    task = asyncio.create_task(first.call_json(**arguments))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ProviderUnknown):
            await second.call_json(**arguments)
    finally:
        release.set()
        await task
    assert (await second.call_json(**arguments)) == {"ok": True}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_paid_response_survives_client_restart_without_another_request(environment):
    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"lines": [{"speaker": "solo", "text": "A grounded answer."}]}'}}]})

    for run_id in ("before-crash", "after-crash"):
        client = LLMClient(settings, transport=httpx.MockTransport(handler), store=environment, run_id=run_id)
        value = await client.call_json(task="full_episode", prompt="source", system="json", validate=lambda value: value)
        assert value["lines"][0]["text"] == "A grounded answer."
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, "", "  ", {"text": "not a chat text value"}])
async def test_missing_provider_text_is_not_cached_as_a_success(environment, answer):
    from vozonda_api.podcast_content.errors import ProviderError

    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1", llm_model="test-model")

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    client = LLMClient(settings, transport=httpx.MockTransport(handler), store=environment, run_id="empty-answer")
    with pytest.raises(ProviderError, match="empty text content"):
        await client.call_json(task="book_episode", prompt="source", system="json", validate=lambda value: value)
    with environment._conn() as connection:
        assert connection.execute("SELECT count(*) FROM content_provider_responses").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_failed_run_cannot_export_stale_or_unchecked_audio(environment, tmp_path):
    from fastapi import HTTPException

    environment.create_run("audio-gate", mode="full", source_id="SRC", source_hash="hash", settings={})
    audio = tmp_path / "bad.wav"
    audio.write_bytes(b"not audio")
    environment.update_manifest("audio-gate", audio=[{"episode_id": "EP-1", "path": str(audio), "qa": {"ok": True}}])
    environment.set_run_status("audio-gate", "failed")
    with pytest.raises(HTTPException) as error:
        await content.get_content_audio("audio-gate", "EP-1")
    assert error.value.status_code == 409
    environment.set_run_status("audio-gate", "done")
    environment.update_manifest("audio-gate", audio=[{"episode_id": "EP-1", "path": str(audio), "qa": {"ok": False}}])
    with pytest.raises(HTTPException) as error:
        await content.get_content_audio("audio-gate", "EP-1")
    assert error.value.status_code == 409
