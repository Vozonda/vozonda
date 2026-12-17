"""Cold discovery must not load voice runtimes or block unrelated API work."""

import asyncio
import builtins
import sys
import threading
from types import ModuleType

import httpx
import pytest

from vozonda_api import main, providers


def test_discovery_accepts_loaded_modules_without_import_metadata(monkeypatch):
    monkeypatch.setitem(sys.modules, 'kokoro_onnx', ModuleType('kokoro_onnx'))
    assert providers._package_present('kokoro_onnx')
    monkeypatch.setitem(sys.modules, 'kokoro_onnx', None)
    assert not providers._package_present('kokoro_onnx')


def test_discovery_never_imports_heavy_render_dependencies(monkeypatch):
    real_import = builtins.__import__

    def guarded(name, *args, **kwargs):
        assert name.split('.')[0] not in {'torch', 'qwen_tts', 'piper', 'kokoro_onnx'}
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', guarded)
    listing = providers._probe_installed_engines()
    assert {'qwen_tts', 'piper', 'kokoro'} <= {item['id'] for item in listing}


@pytest.mark.asyncio
async def test_slow_plugin_discovery_leaves_the_event_loop_available(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_probe():
        entered.set()
        assert release.wait(timeout=5), 'API event loop could not release discovery worker'
        return []

    class OfflineClient:
        def __init__(self, **kwargs):
            assert threading.current_thread() is not threading.main_thread()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            raise OSError('offline probe')

    monkeypatch.setattr(providers, '_probe_installed_engines', slow_probe)
    monkeypatch.setattr(main.httpx, 'AsyncClient', OfflineClient)
    task = asyncio.create_task(main.providers())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert not task.done()
    finally:
        release.set()
    assert (await task)['providers'][-1]['installed'] is False


@pytest.mark.asyncio
async def test_slow_metadata_database_lookup_does_not_block_profiles(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_styles():
        entered.set()
        assert release.wait(timeout=5)
        return []

    monkeypatch.setattr(main, 'all_style_ids', slow_styles)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://testserver') as client:
        pending = asyncio.create_task(client.get('/meta'))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            response = await asyncio.wait_for(client.get('/content/profiles'), 2)
            assert response.status_code == 200
            assert response.json()['profiles']
        finally:
            release.set()
            await pending
