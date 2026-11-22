"""Zuban language server plugin for Pyrite IDE.

The plugin registers the language server it provides and starts or stops it on
request. ``lsp.server.status`` is the lifecycle contract: ``running: true``
means the IDE has selected this server, ``false`` means it has been
deselected. Launch configuration is owned by the IDE.

Zuban is distributed inside the plugin: the wheel carries the platform binary,
so installing the plugin is all that is required.
"""

from __future__ import annotations

import os
import shutil
import sys
import sysconfig
from pathlib import Path
from typing import Any, Iterator, Optional

from pyrite_sdk.core.plugin import ServicePlugin

PLUGIN_ID = "zuban-lsp"
SERVER_ID = "zuban"

EXECUTABLE_CONFIG = f"{PLUGIN_ID}.executable"
DIAGNOSTIC_MODE_CONFIG = f"{PLUGIN_ID}.diagnostic-mode"

#: ``zuban server`` starts the language server; ``zubanls`` already is one.
SERVER_ARGS = "server"
SERVER_BINARY_NAMES = ("zuban", "zubanls")

VIRTUAL_ENVIRONMENT_SETTING = "lsp.virtual_environment"

DIAGNOSTIC_MODES = ("workspace", "open-files-only")

#: Values accepted for Zuban's ``typeCheckingMode``. Levels above ``off`` map
#: to ``auto``, leaving the level to the project's own mypy/zuban configuration.
TYPE_CHECKING_MODES = {
    "off": "off",
    "basic": "auto",
    "standard": "auto",
    "strict": "auto",
    "all": "auto",
}


def _value(data: Any) -> str:
    """Read a string out of a bridge response payload."""
    if isinstance(data, dict):
        data = data.get("value")
    return data if isinstance(data, str) else ""


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _configuration_values(data: Any) -> dict[str, Any]:
    """Index a ``sdk.configuration.list`` reply by configuration id."""
    values: dict[str, Any] = {}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                values[item["id"]] = item.get("value")
    return values


def _binary_file_names() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("zuban.exe", "zubanls.exe")
    return SERVER_BINARY_NAMES


def _binary_name(value: str) -> str:
    base = os.path.basename(value.strip()).lower()
    return base[:-4] if base.endswith(".exe") else base


def _is_executable(candidate: Path) -> bool:
    if not candidate.is_file():
        return False
    # Windows has no executable bit: an existing file is treated as startable.
    return sys.platform == "win32" or os.access(candidate, os.X_OK)


def _environment_candidates(venv: str, workspace_root: str) -> Iterator[Path]:
    if venv.strip():
        path = Path(os.path.expanduser(venv.strip()))
        root = path if path.is_absolute() else Path(workspace_root) / path
    elif workspace_root:
        root = Path(workspace_root) / ".venv"
    else:
        return
    for scripts in ("Scripts", "bin"):
        for name in _binary_file_names():
            yield root / scripts / name


def _bundled_candidates() -> Iterator[Path]:
    """The binary shipped inside this plugin's own site-packages."""
    base = os.environ.get("PYRITE_IDE_PLUGIN_DIR")
    if not base:
        return
    site = Path(base) / "site-packages"
    for parent in (site, site / "bin", site / "Scripts"):
        for name in SERVER_BINARY_NAMES:
            yield parent / f"{name}.exe"
            yield parent / name


def _script_candidates() -> Iterator[Path]:
    """Where ``pip install`` (user or current prefix) and ``uv tool`` land."""
    home = Path.home()
    for scheme in ("nt_user", "posix_user", "nt", "posix_prefix"):
        try:
            path = sysconfig.get_path("scripts", scheme)
        except (KeyError, ValueError):
            continue
        if path:
            for name in _binary_file_names():
                yield Path(path) / name
    for name in _binary_file_names():
        yield home / ".local" / "bin" / name
        yield home / ".local" / "share" / "uv" / "tools" / "zuban" / "bin" / name
        app_data = os.environ.get("APPDATA")
        if app_data:
            yield Path(app_data) / "uv" / "tools" / "zuban" / "Scripts" / name
            for scripts in sorted(Path(app_data).glob("Python/Python3*/Scripts")):
                yield scripts / name


def resolve_zuban(
    override: str,
    *,
    virtual_environment: str = "",
    workspace_root: str = "",
) -> Optional[str]:
    """Locate the Zuban executable, or None when it is not available.

    Order: explicit override, the binary bundled in this plugin, the project
    environment, ``PATH``, then the per-user script directories a plain
    ``pip install`` leaves the binary in.
    """
    if override.strip():
        return os.path.expanduser(override.strip())
    for candidate in _bundled_candidates():
        if _is_executable(candidate):
            return str(candidate)
    for candidate in _environment_candidates(virtual_environment, workspace_root):
        if _is_executable(candidate):
            return str(candidate)
    for name in SERVER_BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for candidate in _script_candidates():
        if _is_executable(candidate):
            return str(candidate)
    return None


class ZubanLspPlugin(ServicePlugin):
    """Provide Zuban: register it, then start or stop it on request."""

    def __init__(self) -> None:
        super().__init__()
        self._diagnostic_mode = DIAGNOSTIC_MODES[0]
        self._override = ""
        self._workspace_root = ""
        self._virtual_environment = ""
        self._running = False

    # ── lifecycle ──

    def on_start(self) -> None:
        print("[zuban-lsp] starting")
        self.events.subscribe("lsp.server.status", self._on_status)
        self.configuration.on_changed(self._on_configuration_changed)
        self._contribute()
        self._reload_configuration()

    def on_dispose(self) -> None:
        print("[zuban-lsp] disposed")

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
        self._running = True
        self.file.get_root_dir(callback=self._on_root_for_start)

    def _on_root_for_start(self, data: Any = None, error: Any = None) -> None:
        self._workspace_root = _value(data)
        self.settings.get(
            VIRTUAL_ENVIRONMENT_SETTING,
            callback=self._on_venv_for_start,
        )

    def _on_venv_for_start(self, data: Any = None, error: Any = None) -> None:
        self._virtual_environment = _value(data)
        if not self._running:
            return
        executable = resolve_zuban(
            self._override,
            virtual_environment=self._virtual_environment,
            workspace_root=self._workspace_root,
        )
        if executable is None:
            self._report_missing()
            return
        self._write(executable)

    def _stop(self) -> None:
        # Process teardown and launch restoration are handled by the IDE.
        self._running = False
        print("[zuban-lsp] stopped")

    # ── configuration ──

    def _on_configuration_changed(self, event: dict) -> None:
        print(f"[zuban-lsp] configuration changed: {event.get('id')}")
        self._reload_configuration()

    def _reload_configuration(self) -> None:
        self.configuration.list(callback=self._on_configuration)

    def _on_configuration(self, data: Any = None, error: Any = None) -> None:
        values = _configuration_values(data)
        mode = values.get(DIAGNOSTIC_MODE_CONFIG)
        self._diagnostic_mode = (
            mode if mode in DIAGNOSTIC_MODES else DIAGNOSTIC_MODES[0]
        )
        self._override = _string(values.get(EXECUTABLE_CONFIG))
        self._contribute()
        if self._running:
            self._start()

    def _contribute(self) -> None:
        self.lsp.contribute(
            server_id=SERVER_ID,
            label="Zuban",
            match={
                "executables": list(SERVER_BINARY_NAMES),
                "transports": ["stdio"],
            },
            configuration={
                "mode": "flat",
                "python_executable_key": "pythonExecutable",
                "type_checking_mode_key": "typeCheckingMode",
                "type_checking_mode_values": TYPE_CHECKING_MODES,
                "extra": {"diagnosticMode": self._diagnostic_mode},
            },
            # Zuban resolves stub packages from MYPYPATH rather than a
            # configuration key.
            environment={"MYPYPATH": "{stubsPaths}"},
            callback=lambda **_: None,
        )

    # ── settings ──

    def _write(self, executable: str) -> None:
        """Point the IDE's launch settings at Zuban."""
        args = "" if _binary_name(executable) == "zubanls" else SERVER_ARGS
        self.settings.lsp.set_type("stdio")
        self.settings.lsp.set_stdio_executable(executable)
        self.settings.lsp.set_stdio_args(args)
        print(f"[zuban-lsp] LSP configured for Zuban: {executable} {args}")

    def _report_missing(self) -> None:
        """No Zuban binary was found: clear the launch settings so the editor
        stays offline instead of pointing at a missing binary."""
        self.settings.lsp.set_type("stdio")
        self.settings.lsp.set_stdio_executable("")
        self.settings.lsp.set_stdio_args("")
        self.message.warning(
            "未找到可用的 Zuban：编辑器保持离线。"
            f"可在插件设置 {EXECUTABLE_CONFIG} 中指定路径。"
        )
        print(
            "[zuban-lsp] 插件自带的 Zuban 不可用（平台缺少对应构建或安装不完整）"
            f"；可在插件设置 {EXECUTABLE_CONFIG} 中填写可执行文件路径。"
        )


plugin = ZubanLspPlugin()

if __name__ == "__main__":
    plugin.start()
