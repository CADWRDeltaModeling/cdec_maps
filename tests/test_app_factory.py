"""The CDEC app factory serves a shell first and keeps nothing per request."""
import asyncio
import threading
from types import SimpleNamespace

import panel as pn
import pytest

import cdecui


@pytest.fixture
def served(monkeypatch):
    import dvue.dataui

    state = SimpleNamespace(onload=[], manager_threads=[], uis=[])

    class FakeUI:
        _PAGE_OPTIONS = dvue.dataui.DataUI._PAGE_OPTIONS  # read by the loading shell

        def __init__(self, manager, **kwargs):
            self.manager = manager
            self.kwargs = kwargs
            self.thread = threading.get_ident()
            self.populated = []
            state.uis.append(self)

        def populate_page(self, page):
            self.populated.append(page)

    def build_manager():
        state.manager_threads.append(threading.get_ident())
        return object()

    monkeypatch.setattr(pn.state, "onload", state.onload.append)
    monkeypatch.setattr(cdecui, "build_cdec_manager", build_manager)
    monkeypatch.setattr(dvue.dataui, "DataUI", FakeUI)
    state.run_onload = lambda: [asyncio.run(cb()) for cb in state.onload]
    return state


def test_shell_is_served_before_the_manager_is_built(served):
    cdecui.make_cdec_app()

    assert served.manager_threads == [] and served.uis == []
    assert len(served.onload) == 1


def test_explorer_is_built_after_connect_in_the_shell(served):
    cdecui.make_cdec_app()
    loop_thread = threading.get_ident()
    served.run_onload()

    (ui,) = served.uis
    assert served.manager_threads[0] != loop_thread  # data work in a worker
    assert ui.thread == loop_thread  # models on the document thread
    assert len(ui.populated) == 1
    assert ui.kwargs["station_id_column"] == "ID"
    assert ui.kwargs["initial_map_extent"] == (-122.65, 37.55, -121.15, 38.75)


def test_nothing_is_retained_per_request():
    """Cookie-less pings must not store dashboards in an in-memory registry."""
    source = open(cdecui.__file__, encoding="utf-8").read()
    assert "set_entry" not in source  # no in-memory registry; state goes to diskcache
    assert "persist=True" in source
    assert 'extra_patterns=health_patterns("/health")' in source
