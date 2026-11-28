"""Services screen - local build, start, stop Gateway and Stargate.

Remote operations (deploy, restart remotes) live on the Home topology panel.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Button, Footer, Header, Input, Select, Static

from ...controller.busy_work_summary import format_active_work_summary
from ...controller.operation_log import tee_with_summary
from ...controller.restart_drain import run_gated
from ...controller.restart_drain_force_gate import enforce_force_reason_if_needed
from ...controller.restart_intent_store import intent_status_view
from ...controller.restart_window_ctl import (
    clear_service_windows,
    open_fleet_window,
    open_service_window,
)
from ...controller.service_config import (
    is_agent_bus_configured,
    is_cdp_ask_manage_enabled,
    is_cloud_proxy_configured,
    is_cortex_configured,
    is_email_bridge_configured,
    is_mcp_configured,
    is_rag_configured,
)
from ...manage_events import ManageRestartDeferred
from ...model.service_state import ServiceOwnership, ServiceStatus
from ..widgets.log_stream import LogStream

_SCOPE_FLAGS: dict[str, list[str]] = {
    "all": ["--cpu-native", "--gpu-native"],
    "llama": ["--cpu-native", "--gpu-native"],
}

_CACHE_TARGET_LABELS: dict[str, str] = {
    "gateway": "Gateway",
    "mcp": "MCP",
}


class ServicesScreen(Screen):
    """Manage Docker builds and service lifecycle."""

    BINDINGS = [
        Binding("escape", "pop_screen", "Back", priority=True),
    ]

    _poll_timer: Timer | None = None
    _POLL_INTERVAL = 2.0
    _force_armed: bool = False
    _force_reason: str = ""

    def action_pop_screen(self) -> None:
        self.app.pop_screen()

    DEFAULT_CSS = """
    ServicesScreen {
        layout: vertical;
    }
    #svc-status {
        height: auto;
        padding: 1 2;
    }
    #svc-buttons {
        height: auto;
        padding: 1 2;
    }
    #svc-buttons .svc-button-row {
        height: auto;
        margin-bottom: 1;
    }
    #svc-buttons .svc-button-row:last-of-type {
        margin-bottom: 0;
    }
    #svc-buttons Button {
        margin: 0 1;
        opacity: 100%;
    }
    #build-options {
        height: auto;
        padding: 0 2;
    }
    #build-options Select {
        width: 30;
    }
    #build-flags {
        margin: 0 0 0 2;
        color: $text-muted;
    }
    #svc-bottom {
        height: 3;
        padding: 0 2;
        dock: bottom;
    }
    #svc-buttons Button:disabled {
        background: $surface-darken-1;
        color: $text-muted;
        opacity: 60%;
    }
    #force-reason {
        width: 28;
        height: 3;
    }
    """

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="svc-status"):
            yield Static("[b]Docker Image[/b]", markup=True)
            yield Static("  Checking...", id="img-detail")
            yield Static("  Build cache (Gateway): —", id="img-cache")
            yield Static("")
            yield Static("[b]Services[/b]", markup=True)
            yield Static("  Gateway:  checking...", id="svc-gw")
            yield Static("  Stargate: checking...", id="svc-sg")
            yield Static("  RAG:      checking...", id="svc-rag")
            yield Static("  RAG failed chunks: —", id="svc-rag-failed")
            yield Static("  Cloud Px: checking...", id="svc-cp")
            yield Static("  Sidecar:  checking...", id="svc-sidecar")
            yield Static("  MCP:      —", id="svc-mcp")
            yield Static("  Cortex:   —", id="svc-cortex")
            yield Static("  AgentBus: —", id="svc-agentbus")
            yield Static("  Events:   checking...", id="svc-events")
            yield Static("  EmailBridge: —", id="svc-emailbridge")
            yield Static("  GitWorker:   —", id="svc-gitworker")
            yield Static("  CDP Ask:     —", id="svc-cdpask")

        with Vertical(id="build-options"):
            yield Select(
                [("Full build (vLLM + llama)", "all"), ("llama only", "llama")],
                id="build-scope",
                value="all",
            )
            yield Select(
                [
                    ("Gateway cache", "gateway"),
                    ("MCP cache", "mcp"),
                ],
                id="cache-target",
                value="gateway",
            )
            yield Static("", id="build-flags")

        with Vertical(id="svc-buttons"):
            with Horizontal(classes="svc-button-row"):
                yield Button("Build Image", id="btn-build", variant="primary")
                yield Button("Prune Builder Cache", id="btn-prune-cache")
                yield Button("Start Gateway", id="btn-start-gw", variant="success")
                yield Button(
                    "Stop Gateway", id="btn-stop-gw", variant="error", disabled=True
                )
                yield Button("Start Stargate", id="btn-start-sg", variant="success")
                yield Button(
                    "Stop Stargate", id="btn-stop-sg", variant="error", disabled=True
                )
            with Horizontal(classes="svc-button-row"):
                yield Button("Start RAG", id="btn-start-rag", variant="success")
                yield Button(
                    "Stop RAG", id="btn-stop-rag", variant="error", disabled=True
                )
                yield Button("Start Cloud Proxy", id="btn-start-cp", variant="success")
                yield Button(
                    "Stop Cloud Proxy", id="btn-stop-cp", variant="error", disabled=True
                )
                yield Button("Start Sidecar", id="btn-start-sidecar", variant="success")
                yield Button(
                    "Stop Sidecar",
                    id="btn-stop-sidecar",
                    variant="error",
                    disabled=True,
                )
            with Horizontal(classes="svc-button-row"):
                yield Button("Start Events", id="btn-start-events", variant="success")
                yield Button(
                    "Stop Events", id="btn-stop-events", variant="error", disabled=True
                )
                yield Button("Sync + Start MCP", id="btn-start-mcp", variant="success")
                yield Button(
                    "Stop MCP", id="btn-stop-mcp", variant="error", disabled=True
                )
                yield Button(
                    "Rebuild MCP Image",
                    id="btn-rebuild-mcp",
                    variant="warning",
                )
                yield Button(
                    "Restore MCP",
                    id="btn-restore-mcp",
                    variant="warning",
                    disabled=True,
                )
                yield Button(
                    "Promote MCP Accepted",
                    id="btn-promote-mcp",
                    variant="warning",
                    disabled=True,
                )
                yield Button(
                    "Start Cortex",
                    id="btn-start-cortex",
                    variant="success",
                    disabled=True,
                )
                yield Button(
                    "Stop Cortex", id="btn-stop-cortex", variant="error", disabled=True
                )
                yield Button(
                    "Start AgentBus",
                    id="btn-start-agentbus",
                    variant="success",
                    disabled=True,
                )
                yield Button(
                    "Stop AgentBus",
                    id="btn-stop-agentbus",
                    variant="error",
                    disabled=True,
                )
                yield Button(
                    "Sync + Restart Local", id="btn-restart-local", variant="warning"
                )
                yield Button("Force: OFF", id="btn-force-toggle", variant="default")
                yield Input(placeholder="force_reason", id="force-reason")
            with Horizontal(classes="svc-button-row"):
                yield Button(
                    "Start Email Bridge",
                    id="btn-start-emailbridge",
                    variant="success",
                    disabled=True,
                )
                yield Button(
                    "Stop Email Bridge",
                    id="btn-stop-emailbridge",
                    variant="error",
                    disabled=True,
                )
                yield Button(
                    "Start Git Worker",
                    id="btn-start-gitworker",
                    variant="success",
                    disabled=True,
                )
                yield Button(
                    "Stop Git Worker",
                    id="btn-stop-gitworker",
                    variant="error",
                    disabled=True,
                )
                yield Button(
                    "Start CDP Ask",
                    id="btn-start-cdpask",
                    variant="success",
                    disabled=True,
                )
                yield Button(
                    "Stop CDP Ask",
                    id="btn-stop-cdpask",
                    variant="error",
                    disabled=True,
                )

        yield LogStream(id="svc-log")

        with Horizontal(id="svc-bottom"):
            yield Button("Refresh", id="btn-refresh")
            yield Button("Back [esc]", id="btn-back")
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_status()
        self._update_build_flags()
        self._poll_timer = self.set_interval(self._POLL_INTERVAL, self._refresh_status)
        self.run_worker(self._poll_rag_failed(), exclusive=False)

    def on_screen_suspend(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.pause()

    def on_screen_resume(self) -> None:
        self._refresh_status()
        if self._poll_timer is not None:
            self._poll_timer.resume()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "force-reason":
            self._force_reason = event.value

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "build-scope":
            self._update_build_flags()
        elif event.select.id == "cache-target":
            self._refresh_cache_size()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "btn-build":
                svc = self.app.service_controller  # type: ignore[attr-defined]
                if svc.build_running:
                    event.button.disabled = True
                    self.run_worker(self._cancel_build(), exclusive=True)
                else:
                    self._set_build_ui(building=True)
                    self.run_worker(
                        self._build(self._selected_scope()),
                        exclusive=True,
                    )
            case "btn-prune-cache":
                event.button.disabled = True
                self.run_worker(self._prune_cache(), exclusive=True)
            case "btn-start-gw" | "btn-stop-gw":
                self.query_one("#btn-start-gw", Button).disabled = True
                self.query_one("#btn-stop-gw", Button).disabled = True
                if event.button.id == "btn-start-gw":
                    self.run_worker(self._start_gateway(), exclusive=True)
                else:
                    self.run_worker(self._stop_gateway(), exclusive=True)
            case "btn-start-sg" | "btn-stop-sg":
                self.query_one("#btn-start-sg", Button).disabled = True
                self.query_one("#btn-stop-sg", Button).disabled = True
                if event.button.id == "btn-start-sg":
                    self.run_worker(self._start_stargate(), exclusive=True)
                else:
                    self.run_worker(self._stop_stargate(), exclusive=True)
            case "btn-start-rag" | "btn-stop-rag":
                self.query_one("#btn-start-rag", Button).disabled = True
                self.query_one("#btn-stop-rag", Button).disabled = True
                if event.button.id == "btn-start-rag":
                    self.run_worker(self._start_rag(), exclusive=True)
                else:
                    self.run_worker(self._stop_rag(), exclusive=True)
            case "btn-start-cp" | "btn-stop-cp":
                self.query_one("#btn-start-cp", Button).disabled = True
                self.query_one("#btn-stop-cp", Button).disabled = True
                if event.button.id == "btn-start-cp":
                    self.run_worker(self._start_cloud_proxy(), exclusive=True)
                else:
                    self.run_worker(self._stop_cloud_proxy(), exclusive=True)
            case "btn-start-sidecar" | "btn-stop-sidecar":
                self.query_one("#btn-start-sidecar", Button).disabled = True
                self.query_one("#btn-stop-sidecar", Button).disabled = True
                if event.button.id == "btn-start-sidecar":
                    self.run_worker(self._start_sidecar(), exclusive=True)
                else:
                    self.run_worker(self._stop_sidecar(), exclusive=True)
            case "btn-start-events" | "btn-stop-events":
                self.query_one("#btn-start-events", Button).disabled = True
                self.query_one("#btn-stop-events", Button).disabled = True
                if event.button.id == "btn-start-events":
                    self.run_worker(self._start_event_service(), exclusive=True)
                else:
                    self.run_worker(self._stop_event_service(), exclusive=True)
            case (
                "btn-start-mcp"
                | "btn-stop-mcp"
                | "btn-rebuild-mcp"
                | "btn-restore-mcp"
                | "btn-promote-mcp"
            ):
                self.query_one("#btn-start-mcp", Button).disabled = True
                self.query_one("#btn-stop-mcp", Button).disabled = True
                self.query_one("#btn-rebuild-mcp", Button).disabled = True
                self.query_one("#btn-restore-mcp", Button).disabled = True
                self.query_one("#btn-promote-mcp", Button).disabled = True
                if event.button.id == "btn-start-mcp":
                    self.run_worker(self._start_mcp(), exclusive=True)
                elif event.button.id == "btn-rebuild-mcp":
                    self.run_worker(self._rebuild_mcp(), exclusive=True)
                elif event.button.id == "btn-restore-mcp":
                    self.run_worker(self._restore_mcp(), exclusive=True)
                elif event.button.id == "btn-promote-mcp":
                    self.run_worker(self._promote_mcp_accepted(), exclusive=True)
                else:
                    self.run_worker(self._stop_mcp(), exclusive=True)
            case "btn-start-cortex" | "btn-stop-cortex":
                self.query_one("#btn-start-cortex", Button).disabled = True
                self.query_one("#btn-stop-cortex", Button).disabled = True
                if event.button.id == "btn-start-cortex":
                    self.run_worker(self._start_cortex_api(), exclusive=True)
                else:
                    self.run_worker(self._stop_cortex_api(), exclusive=True)
            case "btn-start-agentbus" | "btn-stop-agentbus":
                self.query_one("#btn-start-agentbus", Button).disabled = True
                self.query_one("#btn-stop-agentbus", Button).disabled = True
                if event.button.id == "btn-start-agentbus":
                    self.run_worker(self._start_agent_bus(), exclusive=True)
                else:
                    self.run_worker(self._stop_agent_bus(), exclusive=True)
            case "btn-start-emailbridge" | "btn-stop-emailbridge":
                self.query_one("#btn-start-emailbridge", Button).disabled = True
                self.query_one("#btn-stop-emailbridge", Button).disabled = True
                if event.button.id == "btn-start-emailbridge":
                    self.run_worker(self._start_email_bridge(), exclusive=True)
                else:
                    self.run_worker(self._stop_email_bridge(), exclusive=True)
            case "btn-start-gitworker" | "btn-stop-gitworker":
                self.query_one("#btn-start-gitworker", Button).disabled = True
                self.query_one("#btn-stop-gitworker", Button).disabled = True
                if event.button.id == "btn-start-gitworker":
                    self.run_worker(
                        self._start_git_integration_worker(), exclusive=True
                    )
                else:
                    self.run_worker(self._stop_git_integration_worker(), exclusive=True)
            case "btn-start-cdpask" | "btn-stop-cdpask":
                self.query_one("#btn-start-cdpask", Button).disabled = True
                self.query_one("#btn-stop-cdpask", Button).disabled = True
                if event.button.id == "btn-start-cdpask":
                    self.run_worker(self._start_cdp_ask(), exclusive=True)
                else:
                    self.run_worker(self._stop_cdp_ask(), exclusive=True)
            case "btn-restart-local":
                self.run_worker(self._restart_local(), exclusive=True)
            case "btn-force-toggle":
                self._force_armed = not self._force_armed
                btn = self.query_one("#btn-force-toggle", Button)
                btn.label = f"Force: {'ON' if self._force_armed else 'OFF'}"
                btn.variant = "warning" if self._force_armed else "default"
            case "btn-refresh":
                self._refresh_status()
            case "btn-back":
                self.app.pop_screen()

    async def _poll_rag_failed(self) -> None:
        """Poll the RAG service for failed extraction chunk count and update display."""
        from transport_utils import make_async_client

        from ...controller.service_config import (
            read_rag_socket_path,
            read_rag_tcp_config,
        )

        while self.is_attached:
            try:
                try:
                    tcp_config = read_rag_tcp_config()
                except ValueError:
                    tcp_config = None

                if tcp_config:
                    host, port = tcp_config
                    base_url = f"http://{host}:{port}"
                else:
                    socket_path = read_rag_socket_path()
                    base_url = f"unix://{socket_path}"

                async with make_async_client(base_url, timeout=3.0) as client:
                    resp = await client.get("/extraction/failed")
                    if resp.status_code == 200:
                        total = resp.json().get("total", 0)
                        label = (
                            f"  RAG failed chunks: [bold red]{total}[/bold red]"
                            if total > 0
                            else "  RAG failed chunks: 0"
                        )
                        self.query_one("#svc-rag-failed", Static).update(label)
            except Exception as e:
                self.log(f"Error polling RAG service: {e}")
            await asyncio.sleep(self._POLL_INTERVAL)

    def _refresh_cache_size(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        target = self._selected_cache_target()
        label = _CACHE_TARGET_LABELS.get(target, target)
        cache_size = svc.check_build_cache(target=target)
        if cache_size:
            self.query_one("#img-cache", Static).update(
                f"  Build cache ({label}): {cache_size}"
            )
        else:
            self.query_one("#img-cache", Static).update(f"  Build cache ({label}): —")

    def _refresh_status(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        build = svc.check_image()
        services = svc.service_state.check_all()
        gw, sg, rag, cp = services[0], services[1], services[2], services[3]
        sidecar = svc.service_state.check_sidecar()

        config_text = f"  ({build.config.summary()})" if build.config.cpu else ""
        self.query_one("#img-detail", Static).update(
            f"  Status: {build.status}"
            + (f"  Size: {build.size}" if build.size else "")
            + (f"  ID: {build.image_id}" if build.image_id else "")
            + config_text
        )
        self._refresh_cache_size()
        self.query_one("#svc-gw", Static).update(
            f"  Gateway:  {gw.detail or gw.status}"
        )
        self.query_one("#svc-sg", Static).update(
            f"  Stargate: {sg.detail or sg.status}"
        )
        self.query_one("#svc-sidecar", Static).update(
            f"  Sidecar:  {sidecar.detail or sidecar.status}"
        )

        workspace_root = svc._root  # type: ignore[attr-defined]
        rag_cfg = is_rag_configured()
        cp_cfg = is_cloud_proxy_configured()
        mcp_cfg = is_mcp_configured(workspace_root)
        cortex_cfg = is_cortex_configured()
        bus_cfg = is_agent_bus_configured()
        email_bridge_cfg = is_email_bridge_configured()

        if rag_cfg:
            self.query_one("#svc-rag", Static).update(
                f"  RAG:      {rag.detail or rag.status}"
            )
        else:
            self.query_one("#svc-rag", Static).update("  RAG:      (not configured)")

        if cp_cfg:
            self.query_one("#svc-cp", Static).update(
                f"  Cloud Px: {cp.detail or cp.status}"
            )
        else:
            self.query_one("#svc-cp", Static).update("  Cloud Px: (not configured)")

        mcp = svc.service_state.check_mcp() if mcp_cfg else None
        cortex = svc.service_state.check_cortex_api() if cortex_cfg else None
        agent_bus = svc.service_state.check_agent_bus() if bus_cfg else None
        email_bridge = (
            svc.service_state.check_email_bridge() if email_bridge_cfg else None
        )

        if mcp is not None:
            self.query_one("#svc-mcp", Static).update(
                f"  MCP:      {mcp.detail or mcp.status}"
            )
            mcp_up = mcp.status.value == "running"
            self.query_one("#btn-start-mcp", Button).disabled = mcp_up
            self.query_one("#btn-stop-mcp", Button).disabled = not mcp_up
            self.query_one("#btn-rebuild-mcp", Button).disabled = False
            self.query_one("#btn-restore-mcp", Button).disabled = not mcp_up
            self.query_one("#btn-promote-mcp", Button).disabled = not mcp_up
        else:
            self.query_one("#svc-mcp", Static).update("  MCP:      (not configured)")
            self.query_one("#btn-start-mcp", Button).disabled = True
            self.query_one("#btn-stop-mcp", Button).disabled = True
            self.query_one("#btn-rebuild-mcp", Button).disabled = True
            self.query_one("#btn-restore-mcp", Button).disabled = True
            self.query_one("#btn-promote-mcp", Button).disabled = True

        if cortex is not None:
            self.query_one("#svc-cortex", Static).update(
                f"  Cortex:   {cortex.detail or cortex.status}"
            )
            cortex_managed = cortex.ownership is ServiceOwnership.MANAGED
            self.query_one("#btn-start-cortex", Button).disabled = (
                cortex.status is not ServiceStatus.STOPPED
            )
            self.query_one("#btn-stop-cortex", Button).disabled = not (
                cortex.status is not ServiceStatus.STOPPED and cortex_managed
            )
        else:
            self.query_one("#svc-cortex", Static).update("  Cortex:   (not configured)")
            self.query_one("#btn-start-cortex", Button).disabled = True
            self.query_one("#btn-stop-cortex", Button).disabled = True

        if agent_bus is not None:
            self.query_one("#svc-agentbus", Static).update(
                f"  AgentBus: {agent_bus.detail or agent_bus.status}"
            )
            bus_managed = agent_bus.ownership is ServiceOwnership.MANAGED
            self.query_one("#btn-start-agentbus", Button).disabled = (
                agent_bus.status is not ServiceStatus.STOPPED
            )
            self.query_one("#btn-stop-agentbus", Button).disabled = not (
                agent_bus.status is not ServiceStatus.STOPPED and bus_managed
            )
        else:
            self.query_one("#svc-agentbus", Static).update(
                "  AgentBus: (not configured)"
            )
            self.query_one("#btn-start-agentbus", Button).disabled = True
            self.query_one("#btn-stop-agentbus", Button).disabled = True

        if email_bridge is not None:
            self.query_one("#svc-emailbridge", Static).update(
                f"  EmailBridge: {email_bridge.detail or email_bridge.status}"
            )
            eb_managed = email_bridge.ownership is ServiceOwnership.MANAGED
            self.query_one("#btn-start-emailbridge", Button).disabled = (
                email_bridge.status is not ServiceStatus.STOPPED
            )
            self.query_one("#btn-stop-emailbridge", Button).disabled = not (
                email_bridge.status is not ServiceStatus.STOPPED and eb_managed
            )
        else:
            self.query_one("#svc-emailbridge", Static).update(
                "  EmailBridge: (not configured)"
            )
            self.query_one("#btn-start-emailbridge", Button).disabled = True
            self.query_one("#btn-stop-emailbridge", Button).disabled = True

        giw = svc.service_state.check_git_integration_worker()
        gitworker_line = f"  GitWorker:   {giw.detail or giw.status}"
        intent = svc.restart_intent_store.active_for_service("git_integration_worker")
        if intent is not None:
            view = intent_status_view(intent, now=datetime.now(UTC))
            gitworker_line += (
                f"  [yellow]draining… ({view['status']}, {view['elapsed_s']}s)[/yellow]"
            )
        self.query_one("#svc-gitworker", Static).update(gitworker_line)
        # TCP host service: check() never reports ownership=MANAGED, so gate on
        # status (RUNNING/UNHEALTHY ⇒ Stop), mirroring gateway/rag — NOT ownership.
        giw_up = giw.status is not ServiceStatus.STOPPED
        self.query_one("#btn-start-gitworker", Button).disabled = giw_up
        self.query_one("#btn-stop-gitworker", Button).disabled = not giw_up

        cdp_ask = svc.service_state.check_cdp_ask()
        cdp_ask_line = f"  CDP Ask:     {cdp_ask.detail or cdp_ask.status}"
        self.query_one("#svc-cdpask", Static).update(cdp_ask_line)
        cdp_manageable = is_cdp_ask_manage_enabled()
        cdp_inactive = cdp_ask.status in (
            ServiceStatus.NOT_ENABLED,
            ServiceStatus.DISABLED,
        )
        cdp_up = cdp_manageable and cdp_ask.status is not ServiceStatus.STOPPED
        self.query_one("#btn-start-cdpask", Button).disabled = (
            not cdp_manageable or cdp_up or cdp_inactive
        )
        self.query_one("#btn-stop-cdpask", Button).disabled = (
            not cdp_manageable or not cdp_up or cdp_inactive
        )

        events = svc.service_state.check_event_service()
        self.query_one("#svc-events", Static).update(
            f"  Events:   {events.detail or events.status}"
        )

        gw_exists = gw.status.value != "stopped"
        sg_up = sg.status.value == "running"
        # If service is unhealthy but not stopped (e.g., stale PID/socket), show Stop.
        rag_up = rag_cfg and rag.status.value != "stopped"
        cp_up = cp_cfg and cp.status.value != "stopped"
        sidecar_up = sidecar.status.value == "running"
        events_managed = events.ownership is ServiceOwnership.MANAGED
        self.query_one("#btn-start-gw", Button).disabled = gw_exists
        self.query_one("#btn-stop-gw", Button).disabled = not gw_exists
        self.query_one("#btn-start-sg", Button).disabled = sg_up
        self.query_one("#btn-stop-sg", Button).disabled = not sg_up
        self.query_one("#btn-start-rag", Button).disabled = rag_up
        self.query_one("#btn-stop-rag", Button).disabled = not rag_up
        self.query_one("#btn-start-cp", Button).disabled = cp_up
        self.query_one("#btn-stop-cp", Button).disabled = not cp_up
        self.query_one("#btn-start-sidecar", Button).disabled = sidecar_up
        self.query_one("#btn-stop-sidecar", Button).disabled = not sidecar_up
        self.query_one("#btn-start-events", Button).disabled = (
            events.status is not ServiceStatus.STOPPED
        )
        self.query_one("#btn-stop-events", Button).disabled = not (
            events.status is not ServiceStatus.STOPPED and events_managed
        )

    def _update_build_flags(self) -> None:
        scope_sel = self.query_one("#build-scope", Select)
        scope = str(scope_sel.value) if scope_sel.value != Select.BLANK else "all"
        flags = _SCOPE_FLAGS.get(scope, _SCOPE_FLAGS["all"])
        self.query_one("#build-flags", Static).update(f"  flags: {' '.join(flags)}")

    def _set_build_ui(self, *, building: bool) -> None:
        btn = self.query_one("#btn-build", Button)
        if building:
            btn.label = "Cancel Build"
            btn.variant = "error"
        else:
            btn.label = "Build Image"
            btn.variant = "primary"
        btn.disabled = False

    def _selected_scope(self) -> str:
        val = self.query_one("#build-scope", Select).value
        return str(val) if val != Select.BLANK else "all"

    def _selected_cache_target(self) -> str:
        val = self.query_one("#cache-target", Select).value
        return str(val) if val != Select.BLANK else "gateway"

    async def _render_deferral(self, action: str, service: str, result: dict) -> None:
        """Log a drain-gate deferral and emit manage.restart.deferred (TUI path)."""
        log = self.query_one("#svc-log", LogStream)
        summary = format_active_work_summary(result.get("active_work"))
        holder = f" — {summary}" if summary else ""
        log.write_line(
            f"[{service}] {action} deferred ({result.get('state')}): "
            f"{result.get('reason')}{holder} — enable Force to override."
        )
        bus = self.app.event_bus  # type: ignore[attr-defined]
        if bus is not None:
            await bus.publish(
                ManageRestartDeferred(
                    method=action,
                    service=service,
                    state=str(result.get("state", "")),
                    reason=str(result.get("reason", "")),
                    retry_after_s=int(result.get("retry_after_s", 30)),
                    active_work_summary=summary,
                )
            )

    def _consume_force(self) -> None:
        """One-shot: disarm Force after a forced action actually ran."""
        if not self._force_armed:
            return
        self._force_armed = False
        tbtn = self.query_one("#btn-force-toggle", Button)
        tbtn.label = "Force: OFF"
        tbtn.variant = "default"

    async def _run_gated_action(
        self,
        action: str,
        service: str,
        lifecycle: Callable[[], Awaitable[str]],
        before_release: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        """Run a single-service gated TUI lifecycle action through the shared gate.

        Renders the lifecycle message (proceed) or the deferral reason; emits
        manage.restart.deferred on a deferral; consumes the one-shot Force arming.
        Returns True iff it proceeded.
        """
        svc = self.app.service_controller  # type: ignore[attr-defined]
        force = self._force_armed
        result = await run_gated(
            svc.restart_gate,
            action,
            service,
            force=force,
            lifecycle=lambda: self._tui_lifecycle_with_window(
                svc, service, action, lifecycle
            ),
            before_release=before_release,
            caller_requested=force,
            force_reason=self._force_reason,
        )
        if result.get("status") == "deferred":
            await self._render_deferral(action, service, result)
            return False
        if result.get("status") == "refused":
            self.query_one("#svc-log", LogStream).write_line(
                f"[{service}] {action} refused "
                f"status={result.get('status')} "
                f"status_code={result.get('status_code')} "
                f"reason={result.get('reason')}"
            )
            return False
        self.query_one("#svc-log", LogStream).write_line(str(result.get("message", "")))
        self._consume_force()
        return True

    async def _tui_lifecycle_with_window(
        self,
        svc: Any,
        service: str,
        action: str,
        lifecycle: Callable[[], Awaitable[str]],
    ) -> str:
        await open_service_window(
            svc.restart_intent_store,
            service,
            reason=f"TUI {action}",
        )
        try:
            return await lifecycle()
        finally:
            await clear_service_windows(
                svc.restart_intent_store,
                service,
                reason="TUI lifecycle completed",
            )

    async def _restart_local(self) -> None:
        """Stop and restart local gateway + stargate only (drain-gated)."""
        log = self.query_one("#svc-log", LogStream)
        log.clear()
        svc = self.app.service_controller  # type: ignore[attr-defined]
        gate = svc.restart_gate
        force = self._force_armed
        if force:
            for name in ("stargate", "gateway"):
                refused = await enforce_force_reason_if_needed(
                    gate,
                    "restart",
                    name,
                    force=True,
                    force_reason=self._force_reason,
                    caller_requested=True,
                )
                if refused is not None:
                    log.write_line(
                        f"[{name}] restart refused "
                        f"status={refused.get('status')} "
                        f"status_code={refused.get('status_code')} "
                        f"reason={refused.get('reason')}"
                    )
                    return

        sg = await gate.evaluate("stargate", force=force)
        if sg is not None:
            await self._render_deferral("restart", "stargate", sg.to_result())
            return
        gw = await gate.evaluate("gateway", force=force)
        if gw is not None:
            await gate.release("stargate")
            await self._render_deferral("restart", "gateway", gw.to_result())
            return
        try:
            await open_fleet_window(
                svc.restart_intent_store,
                reason="TUI sync+restart local",
                service_set=["gateway", "stargate"],
            )
            log.write_line("[localhost] Stopping services...")
            log.write_line(await svc.stop_stargate())
            log.write_line(await svc.stop_gateway())
            await asyncio.sleep(1)
            log.write_line("[localhost] Starting gateway...")
            log.write_line(await svc.start_gateway())
            await asyncio.sleep(2)
            log.write_line("[localhost] Starting stargate...")
            log.write_line(await svc.start_stargate())
        finally:
            await gate.release("gateway")
            await gate.release("stargate")
            await clear_service_windows(
                svc.restart_intent_store,
                "gateway",
                reason="TUI sync+restart local completed",
            )
            await clear_service_windows(
                svc.restart_intent_store,
                "stargate",
                reason="TUI sync+restart local completed",
            )
        self._consume_force()
        self._refresh_status()

    async def _build(self, scope: str) -> None:
        log = self.query_one("#svc-log", LogStream)
        log.clear()
        svc = self.app.service_controller  # type: ignore[attr-defined]
        summary = tee_with_summary(
            svc.build_image(scope=scope, no_cache=True),
            operation="build",
            host="localhost",
        )
        await log.stream_from(summary)
        self._set_build_ui(building=False)
        self._refresh_status()

    async def _cancel_build(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.cancel_build()
        self.query_one("#svc-log", LogStream).write_line(result)
        self._set_build_ui(building=False)

    async def _start_gateway(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_gateway()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_gateway(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action("stop", "gateway", lambda: svc.stop_gateway())
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_stargate(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_stargate()
        self.query_one("#svc-log", LogStream).write_line(result)
        sidecar_result = await svc.sidecar.start()
        self.query_one("#svc-log", LogStream).write_line(sidecar_result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_stargate(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]

        async def _lifecycle() -> str:
            sidecar_result = await svc.sidecar.stop()
            stop_result = await svc.stop_stargate()
            return f"{sidecar_result}\n{stop_result}"

        await self._run_gated_action("stop", "stargate", _lifecycle)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_rag(self) -> None:
        from ...api_dispatch import rag_start_settle_hook

        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "start",
            "rag",
            lambda: svc.start_rag(),
            before_release=rag_start_settle_hook("rag"),
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_rag(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action("stop", "rag", lambda: svc.stop_rag())
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_cloud_proxy(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_cloud_proxy()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_cloud_proxy(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "stop", "cloud_proxy", lambda: svc.stop_cloud_proxy()
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_sidecar(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.sidecar.start()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(1)
        self._refresh_status()

    async def _stop_sidecar(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.sidecar.stop()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(1)
        self._refresh_status()

    async def _start_event_service(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_event_service()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_event_service(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "stop", "event_service", lambda: svc.stop_event_service()
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_mcp(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_mcp()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_mcp(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action("stop", "mcp", lambda: svc.stop_mcp())
        await asyncio.sleep(2)
        self._refresh_status()

    async def _rebuild_mcp(self) -> None:
        """Full MCP image rebuild. Screen mount does not call this."""
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "rebuild", "mcp", lambda: svc.rebuild_mcp(no_cache=True)
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _restore_mcp(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "restore",
            "mcp",
            lambda: svc.restore_mcp_from_last_healthy(),
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _promote_mcp_accepted(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.promote_mcp_accepted_pair()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_cortex_api(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_cortex_api()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_cortex_api(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "stop", "cortex_api", lambda: svc.stop_cortex_api()
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_agent_bus(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_agent_bus()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_agent_bus(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action("stop", "agent_bus", lambda: svc.stop_agent_bus())
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_email_bridge(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_email_bridge()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_email_bridge(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "stop", "email_bridge", lambda: svc.stop_email_bridge()
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_git_integration_worker(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_git_integration_worker()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_git_integration_worker(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action(
            "stop",
            "git_integration_worker",
            lambda: svc.stop_git_integration_worker(),
        )
        await asyncio.sleep(2)
        self._refresh_status()

    async def _start_cdp_ask(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.start_cdp_ask()
        self.query_one("#svc-log", LogStream).write_line(result)
        await asyncio.sleep(2)
        self._refresh_status()

    async def _stop_cdp_ask(self) -> None:
        svc = self.app.service_controller  # type: ignore[attr-defined]
        await self._run_gated_action("stop", "cdp_ask", lambda: svc.stop_cdp_ask())
        await asyncio.sleep(2)
        self._refresh_status()

    async def _prune_cache(self) -> None:
        log = self.query_one("#svc-log", LogStream)
        log.clear()
        target = self._selected_cache_target()
        label = _CACHE_TARGET_LABELS.get(target, target)
        log.write_line(f"Pruning builder-scoped cache for {label}...")
        svc = self.app.service_controller  # type: ignore[attr-defined]
        result = await svc.prune_build_cache(target=target)
        log.write_line(result)
        self.query_one("#btn-prune-cache", Button).disabled = False
        self._refresh_cache_size()
