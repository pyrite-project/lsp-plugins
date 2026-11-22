"""pylsp (python-lsp-server) plugin for Pyrite IDE.

The plugin registers the language server it provides and starts or stops it on
request. pylsp runs in this plugin's own Python process and serves the LSP
protocol over a local WebSocket, so no subprocess or virtual environment is
involved.

``lsp.server.status`` is the lifecycle contract: ``running: true`` means the
IDE has selected this server, ``false`` means it has been deselected. Launch
configuration is owned by the IDE.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, Optional

from pyrite_sdk.core.plugin import ServicePlugin

PLUGIN_ID = "pylsp"
SERVER_ID = "pylsp"

SERVER_HOST = "127.0.0.1"
SERVER_START_TIMEOUT = 30.0

#: Value exposed as ``sys.executable`` in the embedded runtime.
EMBEDDED_EXECUTABLE_PLACEHOLDER = "pyrite-embedded"


def _value(data: Any) -> str:
    """Read a string out of a bridge response payload."""
    if isinstance(data, dict):
        data = data.get("value")
    return data if isinstance(data, str) else ""


def _managed_path(port: Optional[int]) -> str:
    """The WebSocket address the plugin serves pylsp on."""
    return f"{SERVER_HOST}:{port}" if port else ""


def _prepare_runtime() -> None:
    """Adapt pylsp and jedi to the plugin's embedded interpreter.

    The interpreter has no standalone ``sys.executable``, so a placeholder
    that is neither empty nor python-like is exposed in its place. jedi is
    pinned to ``InterpreterEnvironment`` so inference runs in this process
    against this ``sys.path``, and parso's on-disk cache is disabled because
    the runtime cannot pickle parse trees. The in-memory caches used during
    inference are unaffected.
    """
    sys.executable = EMBEDDED_EXECUTABLE_PLACEHOLDER  # type: ignore[assignment]

    from jedi.api import environment as jedi_environment

    # ``get_cached_default_environment`` resolves ``get_default_environment``
    # through this module, which is the single entry point used by both pylsp
    # and jedi's own Project.
    jedi_environment.get_default_environment = (
        jedi_environment.InterpreterEnvironment
    )

    from pylsp import _utils as pylsp_utils

    # CLI formatters probe their tool by running ``sys.executable -m <tool>
    # --help``. This runtime cannot spawn interpreters, so they are reported
    # as unavailable.
    pylsp_utils.Formatter._is_available_via_cli = lambda self: False

    from parso import cache as parso_cache

    # parso persists parse trees by pickling them into the user cache
    # directory, which this runtime cannot do. Only the disk cache is
    # disabled; jedi still uses parso's in-memory cache.
    parso_cache._save_to_file_system = lambda *args, **kwargs: None
    parso_cache._load_from_file_system = lambda *args, **kwargs: None


def _run_pylsp_websocket_server(holder: dict[str, Any]) -> None:
    """Serve pylsp over WebSocket inside this process.

    Follows ``pylsp.python_lsp.start_ws_lang_server``, with two differences:
    the server binds to an ephemeral port reported through ``holder``, and it
    runs in this plugin's thread rather than owning the process. Each
    WebSocket client gets its own :class:`PythonLSPServer`; responses are
    queued back to the server loop.
    """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from functools import partial

    import websockets

    from pylsp.python_lsp import PythonLSPServer

    try:
        import ujson as json
    except Exception:
        import json

    # A single worker: pylsp, jedi and parso use module-level caches that are
    # not thread-safe, and requests are processed in order.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pylsp-req")
    send_queue: "asyncio.Queue[tuple[str, Any]]" = asyncio.Queue()
    loop: Any = None

    async def handle(websocket) -> None:
        response_handler = partial(_send_message, websocket=websocket)
        server = PythonLSPServer(rx=None, tx=None, consumer=response_handler)
        async for message in websocket:
            try:
                request = json.loads(message)
                running = asyncio.get_running_loop()
                await running.run_in_executor(executor, server.consume, request)
            except Exception as error:  # noqa: BLE001
                print(f"[pylsp] failed to process request: {error}")

    def _send_message(message, websocket) -> None:
        try:
            payload = json.dumps(message, ensure_ascii=False)
            loop.call_soon_threadsafe(send_queue.put_nowait, (payload, websocket))
        except Exception as error:  # noqa: BLE001
            print(f"[pylsp] failed to queue response: {error}")

    async def run_server() -> None:
        nonlocal loop
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        holder["loop"] = loop
        holder["stop"] = stop
        async with websockets.serve(handle, host=SERVER_HOST, port=0) as server:
            for socket in server.sockets:
                holder["port"] = socket.getsockname()[1]
            holder["ready"].set()
            while not stop.is_set():
                try:
                    payload, websocket = await asyncio.wait_for(
                        send_queue.get(), timeout=0.2
                    )
                except asyncio.TimeoutError:
                    continue
                try:
                    await websocket.send(payload)
                except Exception as error:  # noqa: BLE001
                    # A closed connection must not stop the server loop.
                    print(
                        "[pylsp] dropped response to a closed connection: "
                        f"{error}"
                    )

    asyncio.run(run_server())


class PylspPlugin(ServicePlugin):
    """Provide pylsp: register it, then serve or stop on request."""

    def __init__(self) -> None:
        super().__init__()
        self._server_thread: Optional[threading.Thread] = None
        self._server_loop: Any = None
        self._server_stop: Any = None
        self._server_port: Optional[int] = None

    # ── lifecycle ──

    def on_start(self) -> None:
        print("[pylsp] starting")
        _prepare_runtime()
        self.events.subscribe("lsp.server.status", self._on_status)
        self._contribute()

    def on_dispose(self) -> None:
        self._stop()
        print("[pylsp] disposed")

    # ── selection ──

    def _on_status(self, event: dict) -> None:
        """The IDE says whether this server should be running."""
        if str(event.get("serverId") or "") != SERVER_ID:
            return
        if event.get("running") is True:
            self._start()
        else:
            self._stop()

    def _start(self) -> None:
        port = self._ensure_server_running()
        if port is None:
            print("[pylsp] pylsp WebSocket server failed to start")
            return
        self._write(port)

    def _stop(self) -> None:
        """Stop the in-process server.

        The server loop is signalled rather than torn down, so the
        ``websockets.serve`` context closes the listening socket itself.
        """
        loop = self._server_loop
        stop = self._server_stop
        self._server_loop = None
        self._server_stop = None
        self._server_thread = None
        self._server_port = None
        if loop is not None and stop is not None:
            loop.call_soon_threadsafe(stop.set)
            print("[pylsp] stopped")

    def _ensure_server_running(self) -> Optional[int]:
        if self._server_thread is not None and self._server_thread.is_alive():
            return self._server_port
        holder: dict[str, Any] = {"port": None, "ready": threading.Event()}
        thread = threading.Thread(
            target=_run_pylsp_websocket_server,
            args=(holder,),
            name="pylsp-ws-server",
            daemon=True,
        )
        thread.start()
        if not holder["ready"].wait(SERVER_START_TIMEOUT):
            return None
        self._server_thread = thread
        self._server_loop = holder.get("loop")
        self._server_stop = holder.get("stop")
        self._server_port = int(holder["port"] or 0)
        print(
            f"[pylsp] pylsp WebSocket server listening on "
            f"{SERVER_HOST}:{self._server_port}"
        )
        return self._server_port

    def _contribute(self) -> None:
        self.lsp.contribute(
            server_id=SERVER_ID,
            label="pylsp",
            match={
                "executables": ["pylsp"],
                "transports": ["stdio"],
            },
            configuration={
                "mode": "sectioned",
                "section": "pylsp",
                "stubs_paths_key": "plugins.jedi.extra_paths",
                "python_executable_key": "plugins.jedi.environment",
                "extra": {"plugins.jedi.prioritize_extra_paths": True},
            },
            callback=lambda **_: None,
        )

    def _write(self, port: int) -> None:
        """Point the IDE's launch settings at the in-process server."""
        self.settings.lsp.set_type("web_socket")
        self.settings.lsp.set_websocket_path(_managed_path(port))
        self.settings.lsp.set_stdio_executable("")
        self.settings.lsp.set_stdio_args("")
        print(
            f"[pylsp] IDE pointed at in-process pylsp: ws://{_managed_path(port)}"
        )


plugin = PylspPlugin()

if __name__ == "__main__":
    plugin.start()
