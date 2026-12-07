"""CDEC Map Explorer — standalone pn.serve entry-point with session persistence.

Launch with:
    python cdecui.py [--port 80] [--no-show]

The app itself lives in :mod:`cdec_maps.app`.  The same app is also available as a
plugin of ``dms_datastore_portal`` (see :mod:`cdec_maps.portal`), where it is served
at ``/cdec-map-explorer`` next to other apps with a link back to the landing page.
"""
from __future__ import annotations

import argparse
import logging
from pathlib import Path

from cdec_maps import app as cdec_app

logger = logging.getLogger(__name__)


def _session_manager():
    """The per-process store of each browser's saved UI state (cookie `cdec_user_id`)."""
    return cdec_app.session_manager(
        str(Path(__file__).parent / ".session_cache"), cdec_app.STANDALONE_COOKIE
    )


def make_cdec_app():
    """App factory for the standalone server (see :func:`cdec_maps.app.make_cdec_app`)."""
    cdec_app.make_cdec_app(session=_session_manager())


# ---------------------------------------------------------------------------
# CLI entry-point
# ---------------------------------------------------------------------------

def main():
    import panel as pn
    from dvue.session_persistence import health_patterns, install_session_handler

    parser = argparse.ArgumentParser(
        description="CDEC Map Explorer — Panel server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--port", type=int, default=80,
        help="TCP port to serve on",
    )
    parser.add_argument(
        "--address", default="0.0.0.0",
        help="Network address to bind to (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--no-show", action="store_true",
        help="Do not open a browser window automatically",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)-30s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )
    logger.info("Starting CDEC Map Explorer on %s:%s", args.address, args.port)

    pn.extension(
        "gridstack", "tabulator", "codeeditor",
        notifications=True, design="material",
    )

    # Pre-import heavy UI modules before pn.serve() so their module-level
    # hv/pn extension() calls happen outside any live Bokeh session.
    cdec_app.preload()

    logger.info("Prebuilding shared CDEC station catalog …")
    cdec_app.shared_ui_catalog()

    install_session_handler(cookie_name=cdec_app.STANDALONE_COOKIE)

    pn.serve(
        {"cdec-map-explorer": make_cdec_app},
        # /health is a plain Tornado route (no session); point the Azure health
        # check path at it so pings never build the app.
        extra_patterns=health_patterns("/health"),
        port=args.port,
        address=args.address,
        allow_websocket_origin=["*"],
        show=not args.no_show,
        keep_alive=30000,
        # Bounded (not Bokeh's 15s default, but not unbounded either): every
        # cookie-less GET / that gets past the platform-ping short-circuit
        # creates a (cheap) shell session that never reconnects. A huge value
        # here let orphaned sessions accumulate forever, leaking memory until
        # the container was OOM-restarted -- killing every real user's
        # connection at once.
        unused_session_lifetime_milliseconds=1_800_000,
        # Bokeh's default (300s) expires the reconnect token after a few
        # minutes idle; the browser's automatic reconnect then fails
        # permanently with "Token is expired" until the page is reloaded.
        session_token_expiration=2_592_000,
    )


if __name__ == "__main__":
    main()
