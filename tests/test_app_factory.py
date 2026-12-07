"""The CDEC app factory serves a shell first and keeps nothing per request."""
import asyncio
import threading
from types import SimpleNamespace

import panel as pn
import pytest

import cdecui
from cdec_maps import app as cdec_app


@pytest.fixture
def served(monkeypatch):
    import dvue.dataui

    state = SimpleNamespace(onload=[], manager_threads=[], uis=[], sessions=[])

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
    monkeypatch.setattr(cdec_app, "build_cdec_manager", build_manager)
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
    app_source = open(cdec_app.__file__, encoding="utf-8").read()
    assert "set_entry" not in app_source  # no in-memory registry; state goes to diskcache
    assert "persist=True" in app_source
    standalone = open(cdecui.__file__, encoding="utf-8").read()
    assert 'extra_patterns=health_patterns("/health")' in standalone


# ---- hosted by dms_datastore_portal ----------------------------------------------


def test_hosted_app_uses_the_portal_cookie_and_its_own_state_dir(served, tmp_path, monkeypatch):
    seen = {}

    def fake_session_manager(cache_dir, cookie_name=cdec_app.STANDALONE_COOKIE):
        seen.update(cache_dir=cache_dir, cookie_name=cookie_name)
        return None

    monkeypatch.setattr(cdec_app, "session_manager", fake_session_manager)
    ctx = SimpleNamespace(state_dir=tmp_path, cookie_name="portal_cookie")
    cdec_app.make_cdec_app(ctx)

    assert seen == {"cache_dir": str(tmp_path / "session"), "cookie_name": "portal_cookie"}
    served.run_onload()
    assert len(served.uis) == 1


def test_portal_spec_points_at_importable_hooks():
    pytest.importorskip("dms_datastore_portal")
    from dms_datastore_portal.spec import resolve_callable
    from cdec_maps.portal import CDEC_APP

    assert CDEC_APP.path == "cdec-map-explorer" and CDEC_APP.hosted
    for hook in (CDEC_APP.factory, CDEC_APP.preload, CDEC_APP.on_startup, CDEC_APP.ready):
        assert callable(resolve_callable(hook))


def test_data_dir_defaults_to_cwd_and_is_set_from_portal_config(monkeypatch, tmp_path):
    from cdec_maps import cdec

    monkeypatch.setenv(cdec.DBASE_DIR_ENV, "x")  # registers the variable so teardown restores it
    monkeypatch.delenv(cdec.DBASE_DIR_ENV)
    assert cdec.default_dbase_dir() == "cdec_db"  # unchanged standalone behaviour

    data = tmp_path / "saved"
    cdec_app.preload(SimpleNamespace(config={"dbase_dir": str(data)}))
    assert cdec.default_dbase_dir() == str(data.resolve())


def test_ready_hook_waits_for_warm_up_and_survives_a_failed_one(monkeypatch):
    monkeypatch.setattr(cdec_app, "_WARM", {"done": False, "error": None})
    assert cdec_app.is_ready()[0] is False

    def boom():
        raise RuntimeError("no network")

    monkeypatch.setattr(cdec_app, "shared_ui_catalog", boom)
    cdec_app.warm_up()
    ready, detail = cdec_app.is_ready()
    assert ready is True and "no network" in detail  # never a restart loop on a failed warm-up
