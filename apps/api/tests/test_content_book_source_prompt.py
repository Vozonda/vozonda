"""Offline proof that book writing receives source prose, not inventory ids."""

import json
from dataclasses import replace

import httpx
import pytest

from vozonda_api.podcast_content import ContentStore, load_settings, run_workflow
from vozonda_api.podcast_content.llm import LLMClient
from vozonda_api.podcast_content.models import CoverageItem, EpisodePlan
from vozonda_api.podcast_content.scriptwriter import write_episode


@pytest.mark.asyncio
async def test_book_writer_receives_only_episode_statements(tmp_path):
    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1",
                       llm_model="test-model", llm_key_env="", language="fa", speaker_mode="single")
    statements = ["بهره‌وری تیم ۱۸ درصد رشد کرد.", "دادهٔ کافی برای تیم‌های بزرگ وجود نداشت."]
    items = [CoverageItem(item_id=f"COV-{index}", statement=text, section_id="section",
                          source_id="source", category="claim", importance="high")
             for index, text in enumerate([*statements, "Another episode's private source."])]
    plan = EpisodePlan(episode_id="episode", title="Test", order_index=0,
                       coverage_item_ids=["COV-0", "COV-1"], target_words=40)

    async def handler(request):
        body = json.loads(request.content)
        prompt = body["messages"][1]["content"]
        assert all(text in prompt for text in statements)
        assert "COV-" not in prompt and items[2].statement not in prompt
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "lines": [{"speaker": "solo", "text": text} for text in statements]
        })}}]})

    client = LLMClient(settings, transport=httpx.MockTransport(handler))
    result = await write_episode(mode="book", plan=plan, items=items, settings=settings, llm=client,
                                 must_cover=["COV-0", "COV-2"], no_repeat=["Previously covered topic."])
    assert [segment.text for segment in result] == statements
    assert client.calls == 1 and client.simulated_calls == 0


@pytest.mark.asyncio
async def test_book_workflow_supplies_real_source_to_external_contract(tmp_path):
    text = "بهره‌وری تیم در سال ۱۴۰۳ به اندازهٔ ۱۸ درصد رشد کرد. تیم پشتیبانی زمان پاسخ را از ۱۲ ساعت به ۴ ساعت رساند. این نتیجه فقط برای تیم‌های کوچک مشاهده شد و دادهٔ کافی برای تیم‌های بزرگ وجود نداشت."
    source = tmp_path / "source.md"
    source.write_text("# بهبود پاسخ‌گویی\n\n" + text, encoding="utf-8")
    settings = replace(load_settings(), llm_state="external", llm_base="https://writer.invalid/v1",
                       llm_model="test-model", llm_key_env="", language="fa", speaker_mode="single",
                       dry_run_voice=True, output_dir=tmp_path / "runs", db_path=tmp_path / "jobs.db",
                       default_target_minutes=.3)

    async def handler(request):
        prompt = json.loads(request.content)["messages"][1]["content"]
        assert "بهره‌وری تیم" in prompt and "تیم‌های بزرگ" in prompt
        assert "COV-" not in prompt
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "lines": [{"speaker": "solo", "text": text}]
        })}}]})

    client = LLMClient(settings, transport=httpx.MockTransport(handler))
    store = ContentStore(settings.db_path, settings.output_dir)
    result = await run_workflow(source, mode="book", settings=settings, llm=client, store=store, run_id="book-source")
    assert result["status"] == "script_ready" and not result["simulated_llm"]
    assert all(row["ok"] and row["grounding"]["ok"] for row in result["coverage"])
    assert all(value.startswith("COV-") for value in store.read_json("book-source", "book-charter")["must_cover"])
