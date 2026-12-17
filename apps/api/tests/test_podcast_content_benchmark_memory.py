"""Optional process-tree memory measurement without installing any tools."""

from types import SimpleNamespace

from vozonda_api.podcast_content import bench


class ProcessError(Exception):
    pass


def test_sampler_counts_renderer_children(monkeypatch):
    child = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=3 * 1048576))
    parent = SimpleNamespace(
        memory_info=lambda: SimpleNamespace(rss=2 * 1048576),
        children=lambda recursive: [child],
    )
    monkeypatch.setattr(bench, "import_module", lambda name: SimpleNamespace(Process=lambda: parent, Error=ProcessError))
    with bench.process_tree_memory() as memory:
        pass
    assert memory["rss_peak_mb"] == 5
    assert "recursive children" in memory["rss_scope"]


def test_sampler_missing_optional_package_is_explicit(monkeypatch):
    def unavailable(name):
        raise ImportError("not installed")

    monkeypatch.setattr(bench, "import_module", unavailable)
    with bench.process_tree_memory() as memory:
        assert memory["rss_peak_mb"] is None
        assert "unavailable" in memory["rss_scope"]


def test_sampler_handles_windows_process_enumeration_failure(monkeypatch):
    def no_children(**kwargs):
        raise OSError("Windows process enumeration refused")

    parent = SimpleNamespace(
        memory_info=lambda: SimpleNamespace(rss=1048576), children=no_children,
    )
    monkeypatch.setattr(bench, "import_module", lambda name: SimpleNamespace(Process=lambda: parent, Error=ProcessError))
    with bench.process_tree_memory() as memory:
        pass
    assert memory["rss_peak_mb"] == 1
    assert memory["sampling_warning"] == "OSError"


def test_sampler_thread_failure_does_not_prevent_rendering(monkeypatch):
    def fail_start():
        raise RuntimeError("cannot start new thread")

    monkeypatch.setattr(bench, "import_module", lambda name: SimpleNamespace(Process=object))
    monkeypatch.setattr(bench, "Thread", lambda **kwargs: SimpleNamespace(start=fail_start))
    with bench.process_tree_memory() as memory:
        assert memory["rss_peak_mb"] is None
        assert "thread could not start" in memory["rss_scope"]
