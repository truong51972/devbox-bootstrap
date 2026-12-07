"""Devbox: keyboard-first setup and maintenance console.

Pure presentation lives in tui.ui. The existing Bash commands, event protocol,
permission model and on-disk logs remain unchanged.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import time

from prompt_toolkit import Application
from prompt_toolkit.application import in_terminal
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import DynamicContainer, Layout
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from tui.backend import (
    ROOT, STATE_ROOT, FINAL_STATES, build_command, log_tail, log_preview,
    read_events, read_run_events,
)
from tui.catalog import COMPONENTS, GROUPS, ORDER, DEPENDENCIES, installed, inventory, with_dependencies
from tui.agent_status import AGENTS, LABELS, discover_agents, probe_agent_detail as probe_agent, PluginStatus, summary as ponytail_summary
from tui.rtk_status import RtkInventory, inspect_rtk, executable_path as rtk_executable_path
from tui.ui import Entry, KeyboardList, THEMES, STATUS_STYLES
from tui.semantic import SemanticLexer, FragmentLexer, log_fragments, count_fragments
from tui.update_check import REPOSITORY_URL, UpdateCheck, check_update
from tui.views import DevboxViews, WIDE_LAYOUT_MIN, SPLIT_SPACING, detail_panel_width
from tui.tasks import BackgroundTasks
from tui.toolkit.screens import ToolkitScreens
from tui.toolkit import settings as preferences
import platform
from tui.reporting import RunReport, read_report, write_report, summarize_status, status_lines
from tui.execution import prepare_run, run_env, launch, wait_for_run
from tui.inventory_detail import inspect_components
from tui.cleaner import (BY_KEY as CLEANER_ITEMS, SAFE_KEYS, PROBE_GROUPS,
                         PROBE_CONCURRENCY, Scan, probe_group)

FINISHED_STATES = FINAL_STATES
# Stable width across Home, Components and History; remaining columns go to the list.
MENU = (
    ("devbox_info", "Info"),
    ("environment", "Development Tools"),
    ("agents", "AI Agents"),
    ("agent_identity", "Agent Identity"),
    ("network", "Networking"),
    ("system", "System Utilities"),
    ("containers", "Containers"),
    ("storage", "Storage & Cleaner"),
    ("project", "Project & Workflows"),
    ("utilities", "Data & Text Utilities"),
    ("health", "System Health"),
    ("logs", "Activity"),
    ("settings", "Settings"),
)
MENU_GROUPS = {
    "devbox_info": "OVERVIEW",
    "quick": "QUICK ACCESS", "favorites": "QUICK ACCESS",
    "environment": "MANAGE", "agents": "MANAGE", "agent_identity": "MANAGE",
    "network": "INSPECT & OPERATE", "system": "INSPECT & OPERATE",
    "containers": "INSPECT & OPERATE", "storage": "INSPECT & OPERATE",
    "project": "INSPECT & OPERATE", "utilities": "INSPECT & OPERATE",
    "health": "DEVBOX", "logs": "DEVBOX", "update": "DEVBOX", "settings": "DEVBOX", "exit": "DEVBOX",
}
MENU_DETAILS = {
    "devbox_info": "Devbox version, update status and workstation overview.",
    "install": "Choose development tools and install only what you need.",
    "upgrade": "Update selected tools without changing Devbox source.",
    "doctor": "Check binaries, services, permissions and configuration.",
    "preflight": "Inspect the system before attempting installation.",
    "clean": "Scan developer caches. All selects safe items only; manual items require consent.",
    "update": "Fast-forward Devbox source, then exit on success.",
    "logs": "Review past operations and their complete terminal output.",
    "quick": "Search all local developer actions.",
    "favorites": "Open your saved read-only actions.",
    "environment": "Inspect tools, ownership and desired-state profiles.",
    "agents": "Install agent CLIs, configure integrations and manage reusable skills.",
    "agent_identity": "Configure and test a GitHub App identity for agent workspaces.",
    "network": "Ports, IP, DNS, connectivity and TLS.",
    "system": "Processes, GPU, services, PATH and SSH.",
    "containers": "Inspect and operate local Docker containers.",
    "storage": "Inspect filesystem usage and developer caches.",
    "project": "Discover the invocation directory and Git context.",
    "utilities": "Local text, encoding, IDs and checksums.",
    "workflows": "Preview and launch explicitly approved commands.",
    "health": "Structured diagnostics, Doctor and host preflight.",
    "settings": "Theme and preferences.",
    "exit": "Leave Devbox without modifying the system.",
}
DESCRIPTIONS = {
    "zsh": "Interactive shell with Oh My Zsh configuration.",
    "powerlevel10k": "Fast customizable Zsh prompt. Depends on Zsh.",
    "uv": "Python interpreter, virtual environment and package manager.",
    "keychain": "SSH key agent and shell integration.",
    "zoxide": "Smarter directory jumping for your terminal.",
    "fzf": "Fuzzy finder for files, history and commands.",
    "ripgrep": "Fast recursive text search (rg).",
    "bat-fd": "Syntax-highlighted cat and quick filesystem discovery.",
    "docker": "Docker Engine and command-line tooling.",
    "nvidia": "Enable NVIDIA GPU support for Docker containers.",
    "kubectl": "Kubernetes command-line client.",
    "minikube": "Local Kubernetes environment.",
    "direnv": "Directory-specific environment variables.",
    "rtk": "Compresses command output to save tokens.",
    "skills-cli": "Vercel Skills CLI; requires Node.js >= 22.20 and npm.",
    "ponytail": "Coding-agent plugin for concise workflows.",
    "tmux": "Persistent terminal sessions.",
    "btop": "Interactive resource monitor.",
    "gh": "GitHub command-line interface.",
    "jq": "Command-line JSON processing.",
}
WARNINGS = {
    "docker": "Docker group access grants root-equivalent privileges.",
    "nvidia": "NVIDIA integration may restart the Docker service.",
    "keychain": "Optional key generation produces a key without a passphrase.",
    "zsh": "Changing the login shell affects future terminal sessions.",
    "rtk": "Selected agent hooks modify user-level agent configuration.",
    "ponytail": "Upstream plugin installs may add executable lifecycle hooks; review before enabling.",
}
AGENT_EXECUTABLES = (
    ("claude", "Claude Code", "claude"),
    ("codex", "Codex", "codex"),
    ("copilot", "Copilot CLI", "copilot"),
    ("opencode", "OpenCode", "opencode"),
    ("gemini", "Gemini CLI", "gemini"),
    ("agy", "Antigravity CLI", "agy"),
)
@lru_cache(maxsize=64)
def _cached_log_tail(path: str, size: int, modified_ns: int) -> str:
    """Cache history previews until log size or mtime changes."""
    return log_tail(Path(path), count=5)


HELP = """NAVIGATION
  Up/Down or j/k     Move highlight
  Enter              Open selection or continue
  Esc                Back / close search / return
  ?                  Keyboard help
  Ctrl+K             Search developer actions
  Ctrl+S             Submit toolkit input

COMPONENT SELECTION
  Space              Toggle highlighted component
  a / n              Select visible / clear all (Cleaner: all safe, even when filtered)
  /                  Filter by tool or group
  i                  Show full component details
  r                  Refresh agent plugin inventory
  Esc (in filter)    Clear filter and return to list

CONFIRMATION
  Space              Toggle an optional change
  d                  Toggle dry-run (default: apply changes)
  Tab                Switch between plan and options, when present
  Enter              Start the selected action

EXECUTION / RESULTS
  l                  View saved log (after completion)
  o                  Open external pager from log viewer
  PageUp/PageDown    Scroll text and logs
  t                  Toggle minimalist / monochrome theme (home)
  q                  Exit on home screen only

Changes that require explicit consent are OFF by default.
Full logs are under ~/.local/state/devbox-bootstrap/logs.
"""


class DevboxTUI(ToolkitScreens, DevboxViews):
    def __init__(self) -> None:
        self.tasks = BackgroundTasks()
        self.run_report: RunReport | None = None
        self.run_started = None
        self.outcome_details: dict[str, str] = {}
        self.component_metadata = {}
        self.screen = "home"
        self.previous_screen = "home"
        self.help_return_screen = "home"
        self.preview_return_screen = "home"
        self.palette_origin = None
        self.preferences = preferences.load()
        self.action = ""
        self.current_action = ""
        self.selected: list[str] = []
        self.auto_added: list[str] = []
        # Discovery is PATH-only. No external CLI runs during TUI construction.
        self.ponytail_agents = discover_agents()
        self.ponytail_details: dict[str, PluginStatus] = {}
        self.rtk_inventory: RtkInventory | None = None
        self.available = inventory(self.ponytail_agents, quick=True)
        self._agent_scan_task: asyncio.Task[None] | None = None
        self._agent_scan_completed_at = 0.0
        self._agent_scan_generation = 0
        self.status: dict[str, str] = {code: "--" for code in ORDER}
        self.busy = False
        self.dry_run = False
        self.message = "Ready. Choose an action."
        self.message_style = "class:statusbar"
        self.update_check_task: asyncio.Task[None] | None = None
        self.pending_update: UpdateCheck | None = None
        self.last_update_check: UpdateCheck | None = None
        self.last_update_checked_at: datetime | None = None
        self.source_update_status = "Not checked"
        self.update_prompt_return = "home"
        self.source_review_return = "home"
        self.update_revision = ""
        self.resource_run_origin = None
        self.run_labels = {}
        self.exit_message = ""
        self.process: asyncio.subprocess.Process | None = None
        self.log_path: Path | None = None
        self.event_path: Path | None = None
        self.event_offset = 0
        self.last_code: int | None = None
        self.last_result = ""
        self.run_task: asyncio.Task[None] | None = None
        self.filter_active = False
        self._layout_cache: dict[str, object] = {}
        self.theme = preferences.theme(self.preferences)
        self.expanded_log = False

        self.menu = self._make_menu()
        self.update_choices = KeyboardList(
            [Entry("no", "No — continue without updating"),
             Entry("yes", "Yes — update Devbox and exit")],
            on_enter=self._answer_update, on_back=self._decline_update,
            on_help=self._show_help, on_change=self._invalidate,
            get_columns=self.columns,
        )
        self.devbox_info_actions = KeyboardList(
            [Entry("check", "Check for updates"), Entry("update", "Review source update"), Entry("back", "Back to Home")],
            on_enter=self._devbox_info_action, on_back=self.back,
            on_help=self._show_help, on_change=self._invalidate,
            on_refresh=self._refresh_home_update, on_update=self._review_info_update,
            get_columns=self.columns,
        )
        self.selector = self._make_selector()
        self.cleaner_rows: dict[str, Scan] = {}
        self.cleaner_scan_task: asyncio.Task[None] | None = None
        self.cleaner_scan_generation = 0
        self.cleaner_all_requested = False
        self.cleaner_list = self._make_cleaner_list()
        self.options = self._make_options([])
        self.confirm_plan = TextArea(lexer=SemanticLexer("plan"), text="", read_only=True, focusable=True,
                                     scrollbar=True, wrap_lines=True)
        self.history_reports = {}
        self.log_files = self._make_log_list([])
        self.status_view = TextArea(
            lexer=SemanticLexer("report"), text="", read_only=True, focusable=True, scrollbar=True,
            wrap_lines=False,
        )
        self.log_view = TextArea(
            lexer=SemanticLexer("log"), text="", read_only=True, focusable=False, scrollbar=True,
            wrap_lines=False,
        )
        self.status_view.window.height = Dimension(weight=3, min=6)
        self.log_view.window.height = Dimension(weight=2, min=5)
        self.results_view = TextArea(
            lexer=SemanticLexer("result"), text="", read_only=True, focusable=True, scrollbar=True,
            wrap_lines=True,
        )
        self.history_view = TextArea(
            lexer=SemanticLexer("log"), text="", read_only=True, focusable=True, scrollbar=True,
            wrap_lines=False,
        )
        self.help_lexer = FragmentLexer()
        self.help_view = TextArea(
            lexer=self.help_lexer, text=HELP, read_only=True, focusable=True, scrollbar=True,
            wrap_lines=True,
        )
        self.info_lexer = FragmentLexer()
        self.info_view = TextArea(
            lexer=self.info_lexer, text="", read_only=True, focusable=True, scrollbar=True,
            wrap_lines=True,
        )
        self.devbox_info_lexer = FragmentLexer()
        self.devbox_info_view = TextArea(lexer=self.devbox_info_lexer, text="", read_only=True,
                                         focusable=True, scrollbar=True, wrap_lines=True)
        self.filter_input = TextArea(
            text="", multiline=False, prompt=" / Filter: ",
            accept_handler=lambda _buffer: self._finish_filter(),
        )
        self.filter_input.buffer.on_text_changed += self._filter_changed

        self._bind_text(self.status_view)
        self._bind_text(self.results_view, result=True)
        self._bind_text(self.history_view, log_viewer=True)
        self._bind_text(self.help_view)
        self._bind_text(self.info_view)
        self._bind_text(self.devbox_info_view)
        self._bind_text(self.confirm_plan)
        self._bind_filter()

        self.init_toolkit()
        self.views: dict[str, object] = {}
        self._build_views()
        self.build_toolkit_views()

        self.app = Application(
            layout=Layout(
                DynamicContainer(lambda: self.views[self.screen]),
                focused_element=self.menu.window,
            ),
            key_bindings=self._key_bindings(),
            full_screen=True,
            mouse_support=False,
            style=Style.from_dict(THEMES[self.theme]),
        )
        self.app.ttimeoutlen = 0.08
        self.app.timeoutlen = 0.10

    def columns(self) -> int:
        try:
            return self.app.output.get_size().columns
        except (AttributeError, ValueError):
            return 80

    def rows(self) -> int:
        try:
            return self.app.output.get_size().rows
        except (AttributeError, ValueError):
            return 24

    def _start_update_check(self, *, manual=False) -> None:
        if not manual and not preferences.startup_updates(self.preferences):
            return
        if self.busy or self.toolkit_running():
            return
        if self.update_check_task is not None and not self.update_check_task.done():
            self._notice("Devbox update check already running.", style="class:running")
            return
        self.pending_update = None
        self._set_source_update_status("Checking")
        self._notice("Checking for Devbox updates...", style="class:running")
        self.update_check_task = self.tasks.start("update", self._check_startup_update())

    def _refresh_home_update(self) -> None:
        self._start_update_check(manual=True)

    def _cancel_update_check(self) -> None:
        if self.update_check_task is not None and not self.update_check_task.done():
            self.tasks.cancel("update")
        self.pending_update = None

    def _set_source_update_status(self, status):
        self.source_update_status = status
        self._refresh_devbox_info()
        self._invalidate()

    async def _check_startup_update(self) -> None:
        result = await check_update(ROOT)
        self.last_update_check = result
        self.last_update_checked_at = datetime.now(timezone.utc)
        self.pending_update = None
        self._set_source_update_status({"available": "Update available", "current": "Up to date",
                                        "dirty": "Update blocked", "unsupported": "Update blocked",
                                        "not-fast-forward": "Update blocked"}.get(result.state, "Check failed"))
        if result.state == "available":
            self.pending_update = result
            if self.screen in ("home", "devbox_info") and not self.busy:
                self._show_update_prompt()
        elif self.screen in ("home", "devbox_info") and not self.busy:
            message = {
                "current": "Devbox is up to date. Choose an action.",
                "dirty": "Update check skipped: local tracked changes. Choose an action.",
                "unsupported": "Update check skipped for this checkout. Choose an action.",
                "not-fast-forward": "Update check: local history is ahead or diverged.",
            }.get(result.state, "Update check unavailable. Choose an action.")
            self._notice(message)

    def _show_update_prompt(self) -> None:
        if self.pending_update is None or self.busy or self.screen not in ("home", "devbox_info"):
            return
        self.update_prompt_return = self.screen
        self.update_choices.index = 0
        self._notice("Update available. Choose Yes or No.", style="class:warning")
        self.navigate("update_prompt", self.update_choices.window)

    def _update_details(self):
        result = self.pending_update
        if result is None:
            return [("class:muted", "  No update pending.")]
        return [
            ("class:warning", "  A new Devbox revision is available.\n\n"),
            ("class:body", "  Installed: "), ("class:installed", f"{result.current[:12]}\n"),
            ("class:body", "  Latest:    "), ("class:running", f"{result.latest[:12]}\n"),
            ("class:warning", f"  New commits: {result.commits}\n\n"),
            ("class:muted", "  Yes updates source and runtime, then exits.\n"
                            "  Run devbox again to load the new version.\n"
                            "  No continues with the installed version.\n"),
        ]

    def _decline_update(self) -> None:
        self.pending_update = None
        self._notice("Update skipped for this session.")
        target = self.update_prompt_return
        self.update_prompt_return = "home"
        self.navigate(target, self._focus_for(target))

    def _answer_update(self, yes: bool | None = None) -> None:
        if self.screen != "update_prompt" or self.pending_update is None or self.busy:
            return
        if yes is None:
            yes = self.update_choices.current_value == "yes"
        if not yes:
            self._decline_update()
            return
        self.update_revision = self.pending_update.latest
        self.pending_update = None
        self.action = "update"
        self.dry_run = False
        self.selected = []
        self.auto_added = []
        self.start("update", [])

    def _make_menu(self) -> KeyboardList:
        return KeyboardList(
            [
                Entry(key, label, MENU_GROUPS[key], description=MENU_DETAILS[key])
                for key, label in MENU
            ],
            on_enter=self.open_menu,
            on_back=self.back,
            on_help=self._show_help,
            on_change=self._invalidate,
            on_quit=self.quit,
            on_theme=self.toggle_theme,
            on_details=lambda: self._show_preview(self._home_details),
            on_refresh=self._refresh_home_update,
            on_update=self._review_info_update,
            get_columns=self._component_list_width,
        )

    def _component_list_width(self) -> int:
        """Match the list renderer to the actual responsive split width."""
        columns = self.columns()
        if columns >= WIDE_LAYOUT_MIN:
            return max(1, columns - detail_panel_width(columns) - SPLIT_SPACING)
        return columns

    AGENT_SCAN_TTL = 60.0

    def _set_component_status(self, code: str, value: str) -> None:
        # Even an unchanged aggregate may hide newly completed per-agent rows;
        # the right pane must repaint when each probe finishes.
        self.available[code] = value
        for index, entry in enumerate(self.selector.entries):
            if entry.key == code and entry.status != value:
                self.selector.entries[index] = replace(entry, status=value)
                break
        self._invalidate()

    def _refresh_agent_status(self) -> None:
        self.available.update(inventory(self.ponytail_agents, quick=True))
        if self.rtk_inventory is not None:
            self.available['rtk'] = self.rtk_inventory.state
        for code, value in self.available.items():
            self._set_component_status(code, value)
        self._schedule_agent_scan(force=True)

    def _invalidate_agent_scan(self) -> None:
        """Discard in-flight state after an installer may change plugins."""
        self._agent_scan_generation += 1
        self._agent_scan_completed_at = 0.0
        self.ponytail_details.clear()
        self.rtk_inventory = None
        self.component_metadata = {}
        if self._agent_scan_task is not None and not self._agent_scan_task.done():
            self.tasks.cancel("agents")
        self._agent_scan_task = None

    def _schedule_agent_scan(self, *, force: bool = False) -> None:
        """Start lazy read-only checks; never block the event loop or redraw."""
        if self._agent_scan_task is not None and not self._agent_scan_task.done():
            if force:
                self._notice("Agent status check already running.")
            return
        if (not force and self._agent_scan_completed_at
                and time.monotonic() - self._agent_scan_completed_at < (
                    10.0 if ("Unverified" in self.ponytail_agents.values()
                             or (self.rtk_inventory is not None and
                                 (self.rtk_inventory.binary.state == "Unverified" or
                                  any(item.state == "Unverified" for item in self.rtk_inventory.agents.values()))))
                    else self.AGENT_SCAN_TTL)):
            return

        self.ponytail_agents = discover_agents()
        self.ponytail_details.clear()
        self.rtk_inventory = None
        self._set_component_status("ponytail", ponytail_summary(self.ponytail_agents))
        self._set_component_status(
            "rtk", "Checking" if rtk_executable_path() else "Missing",
        )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Headless/unit tests may manipulate the TUI outside an event loop.
            return
        self._agent_scan_generation += 1
        self._agent_scan_task = self.tasks.start("agents",
            self._scan_agent_status(self._agent_scan_generation)
        )

    async def _scan_agent_status(self, generation: int) -> None:
        """Run bounded blocking checks concurrently in worker threads."""
        async def check_agent(agent: str) -> None:
            try:
                result = await asyncio.to_thread(probe_agent, agent)
            except Exception as exc:
                result = PluginStatus(agent, "Unverified", "inventory", type(exc).__name__)
            if generation != self._agent_scan_generation:
                return
            self.ponytail_details[agent] = result
            self.ponytail_agents[agent] = result.state
            self._set_component_status("ponytail", ponytail_summary(self.ponytail_agents))
            if result.state == "Unavailable" and self.rtk_inventory is not None:
                self.rtk_inventory.agents[agent] = PluginStatus(agent, "Unavailable", "PATH", "CLI not installed")
                self._set_component_status("rtk", self.rtk_inventory.state)

        async def check_rtk() -> None:
            try:
                result = await asyncio.to_thread(inspect_rtk, self.ponytail_agents.copy())
            except Exception as exc:
                result = RtkInventory(
                    PluginStatus("rtk", "Unverified", "inventory", type(exc).__name__), {})
            if generation != self._agent_scan_generation:
                return
            for agent, state in self.ponytail_agents.items():
                if state == "Unavailable":
                    result.agents[agent] = PluginStatus(agent, "Unavailable", "PATH", "CLI not installed")
            self.rtk_inventory = result
            self._set_component_status("rtk", result.state)

        tasks = [
            check_agent(agent) for agent in AGENTS
            if self.ponytail_agents.get(agent) == "Checking"
        ]
        tasks.append(check_rtk())

        async def check_metadata():
            try:
                metadata = await asyncio.to_thread(inspect_components)
            except Exception:
                return
            if generation == self._agent_scan_generation:
                self.component_metadata = metadata
                self._invalidate()

        tasks.append(check_metadata())
        try:
            await asyncio.gather(*tasks)
        finally:
            if generation == self._agent_scan_generation:
                self._agent_scan_completed_at = time.monotonic()

    def _make_selector(self) -> KeyboardList:
        # Display components by category without changing dependency/install order.
        names = dict(COMPONENTS)
        entries = [
            Entry(code, names[code], group, self.available[code],
                  DESCRIPTIONS.get(code, "Developer tool"))
            for group, codes in GROUPS for code in codes
        ]
        categorized = {entry.key for entry in entries}
        entries.extend(
            Entry(code, label, "OTHER", self.available[code],
                  DESCRIPTIONS.get(code, "Developer tool"))
            for code, label in COMPONENTS if code not in categorized
        )
        return KeyboardList(
            entries,
            multiple=True,
            on_enter=self.confirm_selection,
            on_back=self.back,
            on_help=self._show_help,
            on_change=self._invalidate,
            on_filter=self._begin_filter,
            on_details=self._show_component_info,
            on_refresh=self._refresh_agent_status,
            get_columns=self._component_list_width,
        )

    def _make_cleaner_list(self) -> KeyboardList:
        return KeyboardList(
            [], multiple=True, bulk_allowed=lambda entry: entry.key in SAFE_KEYS,
            on_all=self._select_all_cleaners, on_manual_selection=self._clear_cleaner_all_intent,
            on_enter=self.confirm_cleaners, on_back=self.back, on_help=self._show_help,
            on_change=self._invalidate, on_refresh=self.open_cleaner,
            on_details=self._show_cleaner_info, on_filter=self._begin_filter,
            get_columns=self._component_list_width,
        )

    def _clear_cleaner_all_intent(self) -> None:
        self.cleaner_all_requested = False

    def _select_all_cleaners(self) -> None:
        # All is a global safe preset, not a snapshot of the visible or already
        # measured rows. Manual changes cancel this intent.
        self.cleaner_all_requested = True
        self.cleaner_list.selected = {
            entry.key for entry in self.cleaner_list.entries
            if entry.selectable and entry.key in SAFE_KEYS
        }
        self._notice("All safe selected. Waiting for remaining safe checks..."
                     if self._cleaner_all_pending() else
                     "All available safe cleaners selected. Manual items excluded.")

    def _cleaner_all_pending(self) -> bool:
        return (self.cleaner_all_requested
                and self.cleaner_scan_task is not None
                and not self.cleaner_scan_task.done()
                and bool(SAFE_KEYS - self.cleaner_rows.keys()))

    def _cleaner_entries(self) -> None:
        # Stable order and cursor: never rebuild the widget as results arrive.
        entries = []
        for key, item in CLEANER_ITEMS.items():
            row = self.cleaner_rows.get(key)
            risk = "SAFE" if key in SAFE_KEYS else "MANUAL"
            status = "Checking..." if row is None else row.estimate if row.available else "Unavailable"
            entries.append(Entry(
                key, item.label, item.group, f"{risk} | {status}",
                item.description, selectable=row is not None and row.available,
            ))
        self.cleaner_list.entries = entries
        self.cleaner_list.selected.intersection_update(
            entry.key for entry in entries if entry.selectable
        )
        if self.cleaner_all_requested:
            self.cleaner_list.selected = {entry.key for entry in entries
                                          if entry.selectable and entry.key in SAFE_KEYS}
        self._invalidate()

    def _cancel_cleaner_scan(self) -> None:
        self.cleaner_scan_generation += 1
        if self.cleaner_scan_task is not None and not self.cleaner_scan_task.done():
            self.tasks.cancel("cleaner")
        self.cleaner_scan_task = None

    def open_cleaner(self) -> None:
        if self.busy:
            return
        if self.cleaner_scan_task is not None and not self.cleaner_scan_task.done():
            self._notice("Scan already running. Ready items can be selected; Esc returns home.")
            return
        self.action = "clean"
        self.dry_run = False
        self.cleaner_rows.clear()
        self.cleaner_all_requested = False
        self.cleaner_list.selected.clear()
        self.filter_active = False
        self.cleaner_list.set_query("")
        self._cleaner_entries()
        self._notice("Read-only scan started. Select ready items or press Esc.")
        self.navigate("cleaner", self.cleaner_list.window)
        self.cleaner_scan_generation += 1
        self.cleaner_scan_task = self.tasks.start("cleaner",
            self._scan_cleaners(self.cleaner_scan_generation)
        )

    async def _scan_cleaners(self, generation: int) -> None:
        limit = asyncio.Semaphore(PROBE_CONCURRENCY)

        async def check(group: str) -> None:
            try:
                async with limit:
                    rows = await probe_group(group)
            except Exception as exc:
                reason = "Scan timed out" if isinstance(exc, asyncio.TimeoutError) else str(exc)
                rows = [Scan(key, False, "-", reason) for key in PROBE_GROUPS[group]]
            if generation != self.cleaner_scan_generation:
                return
            self.cleaner_rows.update((row.key, row) for row in rows)
            self._cleaner_entries()
            if self.screen == "cleaner" and not self.filter_active:
                done = len(self.cleaner_rows)
                total = len(CLEANER_ITEMS)
                ready = sum(row.available for row in self.cleaner_rows.values())
                self._notice(f"{done}/{total} checked | {ready} ready | "
                             + ("All safe: waiting for checks" if self._cleaner_all_pending() else
                                "All safe selected" if self.cleaner_all_requested else
                                "a = All safe; r = rescan" if done == total else "Scanning remaining items..."))

        await asyncio.gather(*(check(group) for group in PROBE_GROUPS))

    def _cleaner_summary(self):
        done = len(self.cleaner_rows)
        total = len(CLEANER_ITEMS)
        ready = sum(row.available for row in self.cleaner_rows.values())
        safe_ready = sum(row.available and key in SAFE_KEYS for key, row in self.cleaner_rows.items())
        selected = self.cleaner_list.current_values
        manual = sum(key not in SAFE_KEYS for key in selected)
        pending = len(SAFE_KEYS - self.cleaner_rows.keys()) if self._cleaner_all_pending() else 0
        width = 12
        filled = width * done // total
        return [
            ("class:running" if done < total else "class:checked",
             f"  {'Scanning' if done < total else 'Scan complete'} "
             f"[{'#' * filled}{'.' * (width - filled)}] {done}/{total}\n"),
            ("class:installed", f"  Ready {ready} ({safe_ready} safe)"),
            ("class:body", f" | Selected {len(selected)} ("),
            ("class:warning" if manual else "class:muted", f"{manual} manual"),
            ("class:body", ")" + (f" | All safe: {pending} pending" if pending else
                " | All safe selected" if self.cleaner_all_requested else " | a = All safe") + "\n"),
        ]

    def _cleaner_details(self):
        item = self.cleaner_list.current
        if item is None:
            return [("class:muted", "No cleanup item.")]
        row = self.cleaner_rows.get(item.key)
        risk = "SAFE / regenerable" if item.key in SAFE_KEYS else "MANUAL / explicit consent"
        return [
            ("class:title", item.label + "\n"),
            ("class:checked" if item.key in SAFE_KEYS else "class:warning", risk + "\n\n"),
            ("class:body", item.description + "\n\n"),
            ("class:running" if row is None else "class:installed" if row.available else "class:muted",
             "Checking availability and size..." if row is None else
             (f"{'Engine category estimate' if item.key.startswith('docker-') else 'Cache estimate'}: {row.estimate}\n" if row.available else "Unavailable\n") + row.note),
        ]

    def _show_cleaner_info(self) -> None:
        self.info_view.text = self.info_lexer.set_fragments(self._cleaner_details())
        self.navigate("cleaner_info", self.info_view)

    def confirm_cleaners(self) -> None:
        if self.busy:
            return
        if self._cleaner_all_pending():
            self._notice("All safe: waiting for remaining safe checks before confirmation. Esc returns home.")
            return
        self.selected = self.cleaner_list.current_values
        if not self.selected:
            self._notice("Select a ready cleaner using Space or a (All safe).")
            return
        self.auto_added = []
        self._make_confirmation()

    def _make_options(self, entries: list[Entry]) -> KeyboardList:
        return KeyboardList(
            entries,
            multiple=True,
            bulk_select=False,  # Never bulk-consent to root group/key changes.
            empty_text="No optional changes required.",
            on_enter=self.execute_selection,
            on_back=self.back,
            on_help=self._show_help,
            on_change=self._refresh_confirm_plan,
            on_dry=self.toggle_dry_run,
            get_columns=self.columns,
        )

    def _make_log_list(self, paths: list[Path]) -> KeyboardList:
        entries = []
        for path in paths:
            parts = path.stem.split("-", 3)
            if len(parts) >= 3 and len(parts[0]) == 8 and len(parts[1]) == 6:
                date = parts[0]
                hour = parts[1]
                title = (f"{parts[2].title():<12} "
                         f"{date[:4]}-{date[4:6]}-{date[6:]} "
                         f"{hour[:2]}:{hour[2:4]} UTC")
            else:
                title = path.name
            report = self.history_reports.get(path)
            entries.append(Entry(str(path), title, status=report.heading if report else "",
                                 description=str(path)))
        return KeyboardList(
            entries,
            empty_text="No saved logs found.",
            on_enter=self.open_history,
            on_back=self.back,
            on_help=self._show_help,
            on_change=self._invalidate,
            on_filter=self._begin_filter,
            on_details=lambda: self._show_preview(self._history_details),
            get_columns=self._component_list_width,
        )

    def _invalidate(self) -> None:
        if hasattr(self, "app"):
            self.app.invalidate()

    def _source_update_details(self):
        result = self.last_update_check
        checked = self.last_update_checked_at
        state = result.state if result else ""
        status = self.source_update_status
        reason = {
            "current": "Installed revision matches upstream.",
            "available": "A fast-forward update is available.",
            "dirty": "Local tracked changes; source update blocked.",
            "unsupported": "Unsupported checkout or remote.",
            "not-fast-forward": "Local history is ahead or diverged.",
            "unavailable": "Git check failed or timed out. Press R to retry.",
        }.get(state, "Press R to check upstream.")
        if status == "Checking":
            reason = "Checking upstream; displayed revisions are from the last completed check."
        return [
            ("class:section", "  DEVBOX SOURCE\n"),
            ("class:body", "  Repository: "),
            ("class:running", REPOSITORY_URL + "\n"),
            ("class:body", "  Status: "), (STATUS_STYLES.get(status, "class:muted"), status + "\n"),
            ("class:body", "  Installed revision: " + (result.current[:12] if result and result.current else "Unknown") + "\n"),
            ("class:body", "  Upstream revision:  " + (result.latest[:12] if result and result.latest else "Unknown") + "\n"),
            ("class:body", "  New commits: " + (str(result.commits) if state in ("current", "available") else "Unknown") + "\n"),
            ("class:muted", "  Last checked: " + (checked.strftime("%Y-%m-%d %H:%M:%S UTC") if checked else "Never") + "\n\n"),
            ("class:body", "  " + reason + "\n"),
            ("class:muted", "\n  R Check again · U Review update\n  Successful updates exit Devbox.\n"),
        ]

    def _devbox_info_details(self):
        out = self._source_update_details()
        out.extend([("class:section", "\n  ENVIRONMENT\n"),
                    ("class:body", f"  {platform.system()} · {platform.machine()}\n"),
                    ("class:body", f"  Python {platform.python_version()} · Theme: {self.theme}\n"),
                    ("class:body", f"  {sum(v == 'Installed' for v in self.available.values())} tools detected\n"),
                    ("class:body", f"  {sum(v != 'Unavailable' for v in self.ponytail_agents.values())} agent CLIs detected\n")])
        for scope, label in (("development", "Development Tools"), ("ai", "AI Agents")):
            cached = self.resource_cache.get(scope)
            if cached:
                rows = cached[1]
                out.extend([("class:body", f"  {label}: "),
                            ("class:warning", f"{sum(r.verified_update for r in rows)} verified updates"),
                            ("class:missing", f" · {sum(r.installation == 'Missing' for r in rows)} missing\n"),
                            ("class:muted", f"  {sum(r.retry_update for r in rows)} retryable · checked {int(time.monotonic() - cached[0])}s ago\n")])
            else:
                out.append(("class:muted", f"  {label}: inventory not checked\n"))
        out.extend([("class:section", "\n  LOCAL STATE\n"),
                    ("class:body", f"  {len(self.toolkit_favorites)} favorites · {len(self.toolkit_recent)} recent actions\n"),
                    ("class:muted", f"  Checkout: {ROOT}\n  State: {STATE_ROOT}\n")])
        return out

    def _refresh_devbox_info(self):
        if hasattr(self, "devbox_info_view") and self.screen == "devbox_info":
            self.devbox_info_view.text = self.devbox_info_lexer.set_fragments(self._devbox_info_details())

    def _open_devbox_info(self):
        if self.busy:
            return
        self.devbox_info_actions.index = 0
        self.navigate("devbox_info", self.devbox_info_actions.window)
        self._refresh_devbox_info()

    def _review_info_update(self):
        if self.busy or (self.screen == "home" and self.menu.current_value != "devbox_info"):
            return
        self.open_menu("update")

    def _devbox_info_action(self):
        choice = self.devbox_info_actions.current_value
        if choice == "check":
            self._refresh_home_update()
        elif choice == "update":
            self._review_info_update()
        else:
            self.back()

    def _home_details(self):
        item = self.menu.current
        if item is None:
            return [("class:muted", "  No action selected")]
        if item.key == "devbox_info":
            return self._devbox_info_details()
        return [
            ("class:section", "  SELECTED ACTION\n\n"),
            ("class:title", "  " + item.label + "\n\n"),
            ("class:body", "  " + item.description + "\n\n"),
            ("class:section", "  ENVIRONMENT\n"),
            ("class:body", f"  {platform.system()} · {platform.machine()}\n"),
            ("class:body", f"  {sum(v == 'Installed' for v in self.available.values())} tools detected\n"),
            ("class:body", f"  {sum(v != 'Unavailable' for v in self.ponytail_agents.values())} agent CLIs detected\n"),
            ("class:body", f"  {len(self.toolkit_favorites)} favorites · {len(self.toolkit_recent)} recent actions\n"),
            ("class:muted", "  Ctrl+K Search all actions · ? Help · Enter Open"),
        ]

    def _component_details(self, *, full: bool = False):
        item = self.selector.current
        if item is None:
            return [("class:muted", "  No matching component")]

        deps = ", ".join(DEPENDENCIES.get(item.key, ())) or "None"
        selected = item.key in self.selector.selected
        status_style = STATUS_STYLES.get(item.status, "class:body")
        if self.columns() < 94 and not full:
            # The medium stacked preview has just six lines of vertical space.
            out = [
                ("class:title", f"  {item.label}\n"),
                ("class:body", f"  {item.description}\n"),
                ("class:muted", "  State: "),
                (status_style, item.status + "\n"),
                ("class:muted", "  Requires: "),
                ("class:body", deps + "\n"),
                ("class:muted", "  Selected: "),
                ("class:body", ("Yes" if selected else "No") + "\n"),
            ]
            if item.key in ("ponytail", "rtk"):
                out.append(("class:muted", "  i: agent integrations\n"))
            elif item.key in WARNINGS:
                out.append(("class:warning", "  NOTE: " + WARNINGS[item.key]))
            return out

        installed_count = sum(v == "Installed" for v in self.available.values())
        missing_count = sum(v == "Missing" for v in self.available.values())
        unverified_count = sum(v == "Unverified" for v in self.available.values())
        other_count = len(self.available) - installed_count - missing_count - unverified_count
        selected_count = len(self.selector.selected)
        out = [
            ("class:section", "  COMPONENT DETAILS\n\n"),
            ("class:title", "  " + item.label + "\n"),
            ("class:muted", "  " + (item.group or "OTHER") + "\n\n"),
        ]
        if item.key in ("rtk", "ponytail"):
            if item.key == "rtk":
                result = self.rtk_inventory
                binary = result.binary.state if result else ("Checking" if rtk_executable_path() else "Missing")
                out.extend([("class:muted", "  Binary: "),
                            (STATUS_STYLES.get(binary, "class:body"), binary + "\n")])
                if result and (full or binary == "Unverified"):
                    out.append(("class:muted", "    " + result.binary.reason + "\n"))
                states = {agent: status.state for agent, status in result.agents.items()} if result else {
                    agent: "Unavailable" if state == "Unavailable" else "Checking"
                    for agent, state in self.ponytail_agents.items()}
                details = result.agents if result else {}
            else:
                states, details = self.ponytail_agents, self.ponytail_details
            out.append(("class:section", "  AGENT INTEGRATIONS\n"))
            for agent in AGENTS:
                state = states.get(agent, "Unavailable")
                detail = details.get(agent)
                suffix = " (rules)" if detail and detail.source == "instructions" else ""
                out.extend([
                    ("class:body", f"  {LABELS[agent]:<15} "),
                    (STATUS_STYLES.get(state, "class:body"), state + suffix + "\n"),
                ])
                if detail and (full or state == "Unverified"):
                    reason = detail.reason if full else self._truncate(detail.reason, max(10, detail_panel_width(self.columns()) - 6))
                    out.append(("class:muted", f"    {reason}\n"))
            out.append(("class:muted", "  User config only · runtime not checked\n\n"))
        if not full:
            out.extend([
                ("class:muted", "  State: "), (status_style, item.status + "\n"),
                ("class:muted", "  Selected: "), ("class:body", ("Yes" if selected else "No") + "\n"),
            ])
            if deps != "None":
                out.append(("class:muted", f"  Requires: {deps}\n"))
            out.append(("class:body", "\n  " + item.description + "\n"))
            if item.key in WARNINGS:
                out.append(("class:warning", "\n  " + WARNINGS[item.key] + "\n"))
            out.append(("class:muted", "\n  i Details · r Refresh\n"))
            return out
        out.extend([
            ("class:section", "  OVERVIEW\n"),
            ("class:muted", "  State: "),
            (status_style, item.status + "\n"),
            ("class:muted", "  Selected: "),
            ("class:body", ("Yes" if selected else "No") + "\n"),
            ("class:muted", "  Requires: "),
            ("class:body", deps + "\n\n"),
            ("class:section", "  DESCRIPTION\n"),
            ("class:body", "  " + item.description + "\n\n"),
            ("class:section", "  INVENTORY\n"),
            ("class:installed", f"  {installed_count} installed"),
            ("class:muted", "  ·  "),
            ("class:missing" if missing_count else "class:muted", f"{missing_count} missing\n"),
        ])
        if unverified_count or other_count:
            out.append(("class:warning", f"  {unverified_count} unverified  ·  {other_count} other\n"))
        out.append(("class:muted", f"  {selected_count} / {len(self.selector.entries)} selected\n"))
        metadata = self.component_metadata.get(item.key)
        if metadata:
            out.extend([("class:section", "\n  INSTALLATION\n"),
                        ("class:body", "  " + metadata + "\n")])
        if item.key in WARNINGS:
            out.extend([
                ("class:section", "\n  NOTE\n"),
                ("class:warning", "  " + WARNINGS[item.key] + "\n"),
            ])
        out.extend([
            ("class:section", "\n  QUICK ACTIONS\n"),
            ("class:muted", "  Space  Select / deselect\n"),
            ("class:muted", "  /      Filter components\n"),
            ("class:muted", "  r      Refresh inventory\n"),
            ("class:muted", "  Enter  Continue\n"),
        ])
        return out

    def _progress_tokens(self):
        active = [code for code, state in self.status.items() if state != "--"]
        complete = [
            code for code in active if self.status[code] in FINAL_STATES
        ]
        running = [
            code for code in active if self.status[code] == "RUNNING"
        ]
        current = running[0] if running else self.current_action
        elapsed = f" · {time.monotonic() - self.run_started:.1f}s" if self.run_started is not None else ""
        if not active:
            return [
                ("class:running", "  " + self.current_action.upper() + "\n"),
                ("class:muted", "  Running system command..." + elapsed),
            ]
        return [
            ("class:running", f"  {self.current_action.upper()} "),
            ("class:muted", f" {len(complete)} / {len(active)} complete\n"),
            ("class:body", "  Current: " + current + elapsed),
        ]

    def _history_details(self):
        item = self.log_files.current
        if item is None:
            return [("class:muted", "  No logs found.")]
        path = Path(item.key)
        try:
            stat = path.stat()
            size, mtime_ns = stat.st_size, stat.st_mtime_ns
        except OSError:
            size, mtime_ns = 0, 0
        report = self.history_reports.get(path)
        summary = ([("class:body", "  "),
                    (STATUS_STYLES.get(report.heading, "class:body"), report.heading),
                    ("class:muted", f" | {report.duration:.1f}s\n"),
                    *count_fragments("  " + summarize_status(report.status))]
                   if report else [("class:muted", "  Legacy log (no structured report)")])
        preview = _cached_log_tail(str(path), size, mtime_ns)
        output = [fragment for line in preview.split("\n")
                  for fragment in log_fragments("  " + line) + [("class:body", "\n")]]
        return [
            ("class:section", "  SELECTED RUN\n\n"),
            *summary, ("class:body", "\n"),
            ("class:title", "  " + item.label + "\n\n"),
            ("class:muted", f"  Size: {size:,} bytes\n"),
            ("class:muted", "  " + str(path) + "\n\n"),
            ("class:section", "  LAST OUTPUT\n"),
            *output,
        ]

    def _show_preview(self, render) -> None:
        self.preview_return_screen = self.screen
        self.info_view.text = self.info_lexer.set_fragments(render())
        self.navigate("preview_detail", self.info_view)

    def _show_component_info(self) -> None:
        self.info_view.text = self.info_lexer.set_fragments(self._component_details(full=True))
        self.navigate("info", self.info_view)

    def _begin_filter(self) -> None:
        self.filter_active = True
        self.filter_input.text = self._active_list().query
        self.app.layout.focus(self.filter_input)
        self._notice("Filter by name or description. Enter to return to the list.")
        self._invalidate()

    def _active_list(self) -> KeyboardList:
        if self.screen == "resources":
            return self.resource_list
        if self.screen == "toolkit_ai_setup":
            return self.ai_setup_list
        if self.screen == "toolkit_table":
            return self.ux_table
        if self.screen in ("toolkit_tools", "toolkit_matrix"):
            return self.inventory_list
        if self.screen == "toolkit":
            return self.toolkit_list
        if self.screen == "logs":
            return self.log_files
        if self.screen == "cleaner":
            return self.cleaner_list
        return self.selector

    def _filter_changed(self, _buffer) -> None:
        self._active_list().set_query(self.filter_input.text)

    def _finish_filter(self) -> bool:
        self.filter_active = False
        active = self._active_list()
        self.app.layout.focus(active.window)
        if active.query:
            self._notice(
                f"Filter: {active.query!r} ({len(active.visible)} results). "
                "Esc clears filter; / edits."
            )
        else:
            self._notice("Filter cleared. Esc returns to the main menu.")
        return True

    def _cancel_filter(self) -> None:
        self.filter_input.text = ""
        self._active_list().set_query("")
        self._finish_filter()

    def _bind_filter(self) -> None:
        kb = KeyBindings()

        @kb.add("escape")
        def _escape(_event) -> None:
            self._cancel_filter()

        @kb.add("c-q")
        def _quit(_event) -> None:
            self.quit()

        self.filter_input.control.key_bindings = kb

    def _bind_text(self, widget, *, result=False, log_viewer=False) -> None:
        kb = KeyBindings()

        @kb.add("c-k", filter=Condition(lambda: not self.busy and self.screen in ("home", "toolkit", "resources", "devbox_info", "logs") and not self.filter_active), eager=True)
        def _quick(_event):
            self.open_palette()

        @kb.add("escape")
        def _back(_event):
            self.back()

        @kb.add("c-q")
        def _quit(_event):
            self.quit()

        @kb.add("?")
        def _help(_event):
            if self.screen != "help":
                self._show_help()

        if widget is self.confirm_plan:
            @kb.add("enter")
            def _confirm(_event):
                self.execute_selection()

            @kb.add("d")
            def _dry(_event):
                self.toggle_dry_run()

        if widget is self.status_view:
            @kb.add("l")
            def _expand(_event):
                self.expanded_log = not self.expanded_log
                self.status_view.window.height = (
                    Dimension(min=3, max=4) if self.expanded_log
                    else Dimension(weight=3, min=6)
                )
                self.log_view.window.height = (
                    Dimension(weight=1, min=6) if self.expanded_log
                    else Dimension(weight=2, min=5)
                )
                self.log_view.text = log_tail(
                    self.log_path, count=25 if self.expanded_log else 10
                )
                self._invalidate()

        if result:
            @kb.add("enter")
            def _home(_event):
                self._leave_result()

            @kb.add("l")
            def _log(_event):
                self.show_full_log()

        if log_viewer:
            @kb.add("o")
            def _pager(_event):
                asyncio.create_task(self._external_pager())

        widget.control.key_bindings = kb

    def open_palette(self):
        if self.screen == "resources":
            self.palette_origin = ("resources", self.resource_scope, self.resource_list.query, self.resource_list.index, self.resource_filter, list(self.resource_list.current_values))
        elif self.screen == "toolkit" and self.toolkit_category is not None:
            self.palette_origin = ("toolkit", self.toolkit_category, self.toolkit_list.query, self.toolkit_list.index)
        elif self.screen in ("home", "devbox_info", "logs", "cleaner"):
            self.palette_origin = (self.screen,)
        self.open_toolkit()
        self._begin_filter()

    def restore_palette_origin(self):
        origin = self.palette_origin
        self.palette_origin = None
        if not origin:
            return False
        screen = origin[0]
        if screen == "resources":
            _, scope, query, index, status_filter, selected = origin
            if self.resource_scope != scope:
                self.resource_open(scope)
            self.resource_filter = status_filter
            self.resource_apply_filter()
            self.resource_list.set_query(query)
            self.resource_list.current_values = selected
            self.resource_list.index = min(index, max(0, len(self.resource_list.visible) - 1))
        elif screen == "toolkit":
            _, category, query, index = origin
            self.open_toolkit(category)
            self.toolkit_list.set_query(query)
            self.toolkit_list.index = min(index, max(0, len(self.toolkit_list.visible) - 1))
        self.navigate(screen, self._focus_for(screen))
        return True

    def _key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("escape")
        def _back(_event):
            self.back()

        @kb.add("c-q")
        def _quit(_event):
            self.quit()

        @kb.add("c-k", filter=Condition(lambda: not self.busy and not self.toolkit_running() and self.screen in ("home", "toolkit", "resources", "devbox_info", "logs") and not self.filter_active), eager=True)
        def _palette(_event):
            self.open_palette()

        @kb.add("f1", filter=Condition(lambda: self.screen != "help"), eager=True)
        def _application_help(_event):
            self._show_help(application=False)

        @kb.add("y", filter=Condition(lambda: self.screen == "update_prompt"), eager=True)
        @kb.add("Y", filter=Condition(lambda: self.screen == "update_prompt"), eager=True)
        def _yes_update(_event):
            self._answer_update(True)

        @kb.add("n", filter=Condition(lambda: self.screen == "update_prompt"), eager=True)
        @kb.add("N", filter=Condition(lambda: self.screen == "update_prompt"), eager=True)
        def _no_update(_event):
            self._answer_update(False)

        @kb.add("tab", filter=Condition(lambda: self.screen == "confirm" and bool(self.options.entries)), eager=True)
        def _switch_confirm_focus(_event):
            if self.app.layout.has_focus(self.options.window):
                self.app.layout.focus(self.confirm_plan)
            else:
                self.app.layout.focus(self.options.window)

        @kb.add("tab", filter=Condition(lambda: self.screen in ("identity", "identity_setup")), eager=True)
        def _switch_identity_focus(_event):
            self.identity_focus(1)

        @kb.add("s-tab", filter=Condition(lambda: self.screen in ("identity", "identity_setup")), eager=True)
        def _reverse_identity_focus(_event):
            self.identity_focus(-1)

        @kb.add("c-s", filter=Condition(lambda: self.screen == "identity_setup" and not self.busy), eager=True)
        def _save_identity(_event):
            self.identity_setup_submit(force=True)

        @kb.add("c-space", filter=Condition(lambda: self.screen == "identity_setup" and self.app.layout.has_focus(self.identity_key)), eager=True)
        def _complete_identity_path(_event):
            self.identity_key.buffer.start_completion(select_first=False)

        @kb.add("tab", filter=Condition(lambda: self.screen == "devbox_info"), eager=True)
        def _switch_devbox_info_focus(_event):
            target = self.devbox_info_view if self.app.layout.has_focus(self.devbox_info_actions.window) else self.devbox_info_actions.window
            self.app.layout.focus(target)

        @kb.add("r", filter=Condition(lambda: self.screen == "devbox_info"), eager=True)
        @kb.add("R", filter=Condition(lambda: self.screen == "devbox_info"), eager=True)
        def _refresh_devbox_info_key(_event):
            self._refresh_home_update()

        @kb.add("u", filter=Condition(lambda: self.screen == "devbox_info"), eager=True)
        @kb.add("U", filter=Condition(lambda: self.screen == "devbox_info"), eager=True)
        def _review_devbox_info_key(_event):
            self._review_info_update()

        @kb.add("tab", filter=Condition(lambda: self.screen == "toolkit_confirm"), eager=True)
        def _switch_toolkit_confirm_focus(_event):
            target = self.toolkit_plan_view if self.app.layout.has_focus(self.toolkit_confirm.window) else self.toolkit_confirm.window
            self.app.layout.focus(target)

        @kb.add("tab", filter=Condition(lambda: self.screen == "resource_confirm"), eager=True)
        def _switch_resource_confirm_focus(_event):
            targets = [self.resource_confirm.window, self.resource_plan_text]
            if self.resource_options.entries:
                targets.append(self.resource_options.window)
            index = next((i for i, target in enumerate(targets) if self.app.layout.has_focus(target)), 0)
            self.app.layout.focus(targets[(index + 1) % len(targets)])

        @kb.add("?", filter=Condition(lambda: self.screen not in ("help", "toolkit_input") and not self.filter_active))
        def _help(_event):
            self._show_help()

        return kb

    def _show_help(self, application=False) -> None:
        if self.busy or self.toolkit_running():
            self._notice("Help is available when the task has finished.")
            return
        self.help_return_screen = self.screen
        self.ux_help_focus = self.app.layout.current_window
        self.help_view.text = self.help_lexer.set_fragments(self.ux_help(self.screen, application))
        self.navigate("help", self.help_view)

    def navigate(self, screen: str, focus=None) -> None:
        if (screen == "home" and getattr(self, "ux_legacy_parent", None)
                and self.screen in ("select", "confirm", "result", "logs", "cleaner", "info", "cleaner_info")):
            screen = self.ux_legacy_parent
            self.ux_legacy_parent = None
            focus = self._focus_for(screen)
            self.filter_active = False
        self.screen = screen
        if screen == "toolkit_confirm":
            self.toolkit_plan_view.text = self.toolkit_plan_lexer.set_fragments(self.toolkit_confirmation())
        if focus is not None:
            self.app.layout.focus(focus)
        self._invalidate()
        if screen == "home":
            self.palette_origin = None
        if screen == "home" and self.pending_update is not None and not self.busy:
            self._show_update_prompt()

    def _notice(self, message: str, *, style: str = "class:statusbar") -> None:
        self.message = message
        self.message_style = style
        self._invalidate()

    def toggle_theme(self) -> None:
        self.theme = "mono" if self.theme == "minimal" else "minimal"
        self.app.style = Style.from_dict(THEMES[self.theme])
        self._notice(f"Theme: {self.theme}. Set DEVBOX_THEME={self.theme} to keep it on launch.")

    def open_menu(self, action=None, *, scope=None) -> None:
        action = action or self.menu.current_value
        if action == "exit":
            self.quit()
        elif action == "devbox_info":
            self._open_devbox_info()
        elif action == "agent_identity":
            self.identity_open()
        elif action in ("environment", "agents"):
            self.resource_open("ai" if action == "agents" else "development")
        elif action in ("quick", "favorites", "network", "system", "containers", "storage", "project", "utilities", "workflows", "health", "settings"):
            categories = {"quick": None, "favorites": "Favorites", "environment": "Environment",
                          "agents": "Coding Agents", "network": "Networking", "system": "System",
                          "containers": "Containers", "storage": "Storage", "project": "Project",
                          "utilities": "Utilities", "workflows": "Workflows", "health": "Health", "settings": "Settings"}
            self.open_toolkit(categories[action])
        elif action in ("install", "upgrade"):
            self.action = action
            self.available = inventory(self.ponytail_agents, quick=True)
            if self.rtk_inventory is not None:
                self.available['rtk'] = self.rtk_inventory.state
            self.dry_run = False
            # Preserve last inventory while navigating; refresh lazily after TTL.
            self.selector = self._make_selector()
            if scope in ("ai", "development"):
                from .toolkit.agent_setup import EXTENSIONS
                self.selector.entries = [e for e in self.selector.entries if (e.key in EXTENSIONS) == (scope == "ai")]
            self._layout_cache.pop("select-wide", None)
            self._layout_cache.pop("select-medium", None)
            self.filter_active = False
            self.filter_input.text = ""
            self._notice(f"Select tools to {action}. Space toggles the highlighted row.")
            self.navigate("select", self.selector.window)
            self._schedule_agent_scan()
        elif action == "clean":
            self.open_cleaner()
        elif action == "logs":
            self.list_history()
        elif action == "update":
            self.source_review_return = "devbox_info" if self.screen == "devbox_info" else "home"
            self.update_revision = ""
            self.action = action
            self.dry_run = False
            self.selected = []
            self.auto_added = []
            self._make_confirmation()
        elif action is not None:
            self.dry_run = False
            self.start(action)

    def confirm_selection(self) -> None:
        selected = self.selector.current_values
        if not selected:
            self._notice("Select at least one component using Space.")
            return
        if self.action == "install":
            selected, extra = with_dependencies(selected, self.available)
        else:
            extra = []
        self.selected, self.auto_added = selected, extra
        self._make_confirmation()

    def _make_confirmation(self) -> None:
        options: list[Entry] = []
        if self.action == "clean" and any(k not in SAFE_KEYS for k in self.selected):
            options.append(Entry("risk", "I accept permanent loss of manually selected resources", "CONSENT"))
            for key in self.selected:
                row = self.cleaner_rows.get(key)
                if key not in {"docker-unused-images", "docker-volumes"} or row is None:
                    continue
                for resource in row.resources:
                    options.append(Entry(resource["token"], resource["label"],
                                         CLEANER_ITEMS[key].label, resource["size"]))
        if self.action == "install":
            if "zsh" in self.selected:
                options.append(Entry("change_shell", "Set Zsh as login shell"))
            if "docker" in self.selected:
                options.append(Entry("docker_group", "Join docker group (root-equivalent)"))
            if "keychain" in self.selected:
                options.append(Entry("ssh_key", "Generate unencrypted Ed25519 key if needed"))
            if {"rtk", "ponytail"} & set(self.selected):
                for agent, label, binary in AGENT_EXECUTABLES:
                    if (shutil.which(binary) and
                            self.ponytail_agents.get(agent) != "Unavailable"):
                        options.append(Entry("agent_" + agent, "Integrate with " + label))
        self.options = self._make_options(options)
        self._layout_cache.pop("confirm", None)
        self._refresh_confirm_plan()
        if self.action == "update":
            self._notice("Review the plan. Enter updates Devbox.")
        elif self.dry_run:
            self._notice("Dry-run ON. Enter previews only; d enables changes.")
        elif self.action == "clean" and self.options.entries:
            self._notice("Manual items require consent. Space acknowledges; Enter confirms.")
        else:
            self._notice("Review the plan. Enter applies changes; d previews only.")
        self.navigate("confirm", self._confirm_focus())

    def _chosen_agents(self) -> list[str]:
        if not hasattr(self, "options") or self.action != "install":
            return []
        selected = set(self.options.current_values)
        return [agent for agent, _, _ in AGENT_EXECUTABLES if "agent_" + agent in selected]

    def _selection_summary(self) -> str:
        if self.action == "update":
            return "Update Devbox source\n\nFast-forward only.\nDevbox exits after success; run devbox again to load the new version."
        mode = "DRY RUN (no changes)" if self.dry_run else "Apply selected changes"
        if self.action == "clean":
            lines = [f"Clean: {len(self.selected)} item(s)", mode, ""]
            for key in self.selected:
                item = CLEANER_ITEMS[key]
                row = self.cleaner_rows.get(key)
                estimate = row.estimate if row and row.available else "unknown"
                risk = "SAFE" if key in SAFE_KEYS else "MANUAL"
                lines.append(f"  {risk:6}  {item.label} — {estimate}")
                if not item.safe:
                    lines.append("          " + item.description)
            if self.cleaner_all_requested:
                excluded = [row for key, row in self.cleaner_rows.items()
                            if key in SAFE_KEYS and not row.available]
                if excluded:
                    lines += ["", "Unavailable safe cleaners (not selected):"]
                    lines += [f"  {CLEANER_ITEMS[row.key].label}: {row.note}" for row in excluded]
            lines += ["", "Estimates may overlap; eligibility is rechecked at execution."]
            if any(CLEANER_ITEMS[k].sudo for k in self.selected):
                lines.append("Sudo authentication required for selected APT cleanup.")
            if any(k not in SAFE_KEYS for k in self.selected):
                lines.append("Manual items require explicit consent before deletion.")
            if any(k in {"docker-unused-images", "docker-volumes"} for k in self.selected):
                lines.append("Select exact image IDs/volume names in Options; no bulk prune.")
                chosen_resources = [key for key in self.options.current_values if key.startswith(("image:", "volume:"))]
                lines.append(f"Individual resources selected: {len(chosen_resources)}")
                lines.extend("  " + entry.label for entry in self.options.entries
                             if entry.key in chosen_resources)
            return "\n".join(lines)
        labels = dict(COMPONENTS)
        lines = [f"{self.action.title()}: {len(self.selected)} component(s)", mode, ""]
        for code in self.selected:
            lines.append("  " + labels.get(code, code) +
                         (" (dependency)" if code in self.auto_added else ""))
        if "nvidia" in self.selected:
            lines += ["", "Warning: NVIDIA setup may restart Docker."]
        if "docker" in self.selected and self.action == "upgrade":
            lines += ["", "Warning: Docker upgrade may restart containers."]
        agents = self._chosen_agents()
        if agents:
            lines += ["", "Agent targets: " + ", ".join(agents)]
        elif "ponytail" in self.selected and self.action == "install":
            lines += ["", "Select an agent target for Ponytail (required)."]
        return "\n".join(lines)

    def toggle_dry_run(self) -> None:
        if self.action == "update":
            self._notice("Devbox source update cannot be dry-run in the TUI.")
            return
        if self.busy:
            self._notice("Cannot change preview while a task is active.")
            return
        self.dry_run = not self.dry_run
        self._refresh_confirm_plan()
        self._notice("Dry-run ON: no changes will be made." if self.dry_run
                     else "Dry-run OFF: changes will be applied.")

    def execute_selection(self) -> None:
        self.start(self.action, self.selected if self.action != "update" else [])

    def start(self, action: str, selected: list[str] | None = None) -> None:
        if self.busy:
            self._notice("An operation is already active.")
            return
        chosen = list(self.selector.current_values) if selected is None and action in ("install", "upgrade") else list(selected or [])
        try:
            endpoints = {self.cleaner_rows[key].endpoint for key in chosen
                         if action == "clean" and key in self.cleaner_rows and self.cleaner_rows[key].endpoint}
            if len(endpoints) > 1:
                raise ValueError("Docker context changed during scan; rescan required.")
            command = build_command(action, chosen, dry_run=self.dry_run,
                                    agents=self._chosen_agents() if action == "install" else [],
                                    allow_risky=action == "clean" and "risk" in self.options.current_values,
                                    resources=[key for key in self.options.current_values if key.startswith(("image:", "volume:"))] if action == "clean" else [],
                                    docker_endpoint=next(iter(endpoints), ""),
                                    update_revision=self.update_revision if action == "update" else "")
        except ValueError as exc:
            self._notice(str(exc), style="class:error")
            return

        self.resource_run_origin = None
        self.run_labels = {}
        self._start_command(action, command, chosen)

    def _start_command(self, action, command, chosen, *, resource_scope=None, labels=None, consent=None, needs_sudo=None):
        """Reserve and execute all component mutations via the same run pipeline."""
        self.resource_run_origin = resource_scope
        self.run_labels = labels or {}
        # Stop read-only workers before executing any mutating job.
        self._cancel_cleaner_scan()
        self._invalidate_agent_scan()
        if action == "update":
            self._cancel_update_check()
        # Reserve the slot before creating a task: rapid Enter cannot overlap APT.
        self.busy = True
        self.current_action = action.title() + (" (dry-run)" if self.dry_run and action in ("install", "upgrade", "clean") else "")
        self.run_report = None
        self.outcome_details = {}
        self.status = {code: ("QUEUED" if code in chosen else "--")
                       for code in (chosen if resource_scope else CLEANER_ITEMS if action == "clean" else ORDER)}
        self.log_path = None
        self.event_path = None
        self.event_offset = 0
        self.last_code = None
        self.last_result = "Preparing..."
        self.expanded_log = False
        self.status_view.window.height = Dimension(weight=3, min=6)
        self.log_view.window.height = Dimension(weight=2, min=5)
        self.status_view.text = self._render_status()
        self.log_view.text = "Preparing job..."
        self._notice(f"Starting {action}...", style="class:running")
        self.navigate("run", self.status_view)
        if resource_scope:
            self.run_task = asyncio.create_task(self._run(action, command, chosen, consent=consent, sudo_required=needs_sudo))
        else:
            self.run_task = asyncio.create_task(self._run(action, command, chosen))

    async def _authorize_sudo(self) -> bool:
        if not shutil.which("sudo"):
            self._notice("sudo is unavailable. Selected operation requires sudo.", style="class:error")
            return False
        self._notice("Authenticating sudo in the terminal...")
        async with in_terminal():
            proc = await asyncio.create_subprocess_exec("sudo", "-v")
            code = await proc.wait()
        if code != 0:
            self._notice("sudo authentication failed or was cancelled.", style="class:error")
        return code == 0

    async def _sudo_keepalive(self) -> None:
        while self.busy:
            await asyncio.sleep(45)
            if not self.busy:
                return
            proc = await asyncio.create_subprocess_exec(
                "sudo", "-n", "-v", stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            )
            if await proc.wait() != 0:
                self._notice("sudo session expired; privileged steps may fail.")
                return

    async def _run(self, action: str, command: list[str], selected: list[str], *, consent=None, sudo_required=None) -> None:
        keepalive: asyncio.Task[None] | None = None
        code: int | None = None
        started = time.monotonic()
        self.run_started = started
        timestamp = datetime.now(timezone.utc).isoformat()
        try:
            # User-scoped AI extensions never need the preflight sudo prompt.
            needs_sudo = any(code not in {"rtk", "skills-cli", "ponytail"} for code in selected)
            if action == "clean":
                needs_sudo = any(CLEANER_ITEMS[key].sudo for key in selected)
            if sudo_required is not None:
                needs_sudo = sudo_required
            if action in ("install", "upgrade", "clean", "resources") and needs_sudo and not self.dry_run:
                if not await self._authorize_sudo():
                    code = 1
                    self.last_result = "Cannot start: sudo authentication not completed."
                    return
                keepalive = asyncio.create_task(self._sudo_keepalive())

            files = prepare_run(STATE_ROOT, action)
            self.log_path, self.event_path = files.log, files.events
            enabled = set(consent) if consent is not None else set(self.options.current_values) if action == "install" else set()
            with os.fdopen(files.fd, "wb", buffering=0) as output:
                self.process = await launch(command, root=ROOT, env=run_env(files.events, enabled), output=output)
                self._notice(f"{action.title()} running. Log: {self.log_path}", style="class:running")
                code = await wait_for_run(self.process, self._refresh)
            self._refresh()
            self.last_result = (("Preview complete — no changes made." if self.dry_run and action in ("install", "upgrade", "clean")
                                 else "Completed successfully.") if code == 0
                                else f"Failed with exit code {code}.")
            if action == "update" and code == 0:
                self.last_result = "Devbox updated successfully. Run devbox again to load the new version."
        except Exception as exc:
            code = 1
            self.last_result = f"Cannot execute {action}: {exc}"
        finally:
            if keepalive is not None:
                keepalive.cancel()
                try:
                    await keepalive
                except asyncio.CancelledError:
                    pass
            self.process = None
            self.busy = False
            self.last_code = code
            for component in selected:
                if self.status.get(component) in ("RUNNING", "QUEUED"):
                    self.status[component] = ("FAILED" if code != 0 and self.status[component] == "RUNNING" else "NOT_RUN")
            self.run_report = RunReport(action, timestamp, round(time.monotonic() - started, 2),
                                        code, self.dry_run, {k: v for k, v in self.status.items() if v != "--"},
                                        dict(self.outcome_details), self.last_result)
            if self.log_path is not None:
                try:
                    write_report(self.log_path, self.run_report)
                except OSError as exc:
                    self.last_result += f" (report not saved: {exc})"
            # Changes to agent plugins can occur during install; invalidate the
            # cached report for the next Components screen, without blocking Result.
            self._invalidate_agent_scan()
            if action == "resources" and self.resource_run_origin:
                self.resource_cache.pop(self.resource_run_origin, None)
                self.resource_list.current_values = []
            self._render_result()
            self._notice(self.last_result, style=STATUS_STYLES[self.run_report.heading])
            if action == "update" and code == 0 and self.app.is_running:
                self.exit_message = self.last_result
                if self.log_path is not None:
                    self.exit_message += f"\nUpdate log: {self.log_path}"
                self.app.exit()
            else:
                self.navigate("result", self.results_view)

    def _render_status(self) -> str:
        labels = dict(COMPONENTS) | {key: item.label for key, item in CLEANER_ITEMS.items()}
        return status_lines(self.current_action, self.status, labels | self.run_labels, self.outcome_details)

    def _refresh(self) -> None:
        events, details, self.event_offset = read_run_events(self.event_path, self.event_offset)
        for name, state in events:
            if name in self.status and (state in FINAL_STATES or state == "RUNNING"):
                self.status[name] = state
        self.outcome_details.update((name, detail) for name, detail in details if name in self.status)
        status_text = self._render_status()
        log_text = log_tail(
            self.log_path, count=25 if self.expanded_log else 10
        )
        # Rewriting a TextArea buffer on every 300ms poll resets selection
        # and scroll position, even when there is no new event or log text.
        changed = False
        if self.status_view.text != status_text:
            self.status_view.text = status_text
            changed = True
        if self.log_view.text != log_text:
            self.log_view.text = log_text
            changed = True
        if changed:
            self._invalidate()

    def _render_result(self) -> None:
        report = self.run_report
        heading = report.heading if report else ("SUCCESS" if self.last_code == 0 else "FAILED")
        lines = [f"  {heading} — {self.current_action}: {self.last_result}", ""]
        if report:
            lines.extend([f"  Duration: {report.duration:.1f}s | {summarize_status(report.status)}", ""])
        lines.extend([self._render_status(), "", f"  Full log: {self.log_path or '(not created)'}",
                      "", "  LAST OUTPUT", log_tail(self.log_path, count=22)])
        self.results_view.text = "\n".join(lines)

    def list_history(self) -> None:
        log_dir = STATE_ROOT / "logs"
        paths = sorted(log_dir.glob("*.log"), reverse=True)[:100] if log_dir.exists() else []
        self.history_reports = {path: read_report(path) for path in paths}
        self.log_files = self._make_log_list(paths)
        self._layout_cache.pop("logs-wide", None)
        self.filter_active = False
        self.filter_input.text = ""
        self._notice(f"{len(paths)} recent run log(s).")
        self.navigate("logs", self.log_files.window)

    def open_history(self) -> None:
        value = self.log_files.current_value
        if not value:
            self._notice("No log is available.")
            return
        self._show_log(Path(value), "logs")

    def _show_log(self, path: Path, previous: str) -> None:
        self.log_path = path
        self.previous_screen = previous
        self.history_view.text = log_preview(path)
        self._notice(f"Log: {path}")
        self.navigate("view_log", self.history_view)

    def show_full_log(self) -> None:
        if self.log_path is None:
            self._notice("No log has been created yet.")
            return
        if self.busy:
            self._notice("Full logs are available once the operation ends.")
            return
        self._show_log(self.log_path, self.screen)

    async def _external_pager(self) -> None:
        if self.log_path is None:
            return
        pager = shutil.which("less") or shutil.which("more")
        if pager is None:
            self._notice("No external pager found. Use the built-in log viewer.")
            return
        async with in_terminal():
            argv = ([pager, "-R", str(self.log_path)]
                    if Path(pager).name == "less" else [pager, str(self.log_path)])
            proc = await asyncio.create_subprocess_exec(*argv)
            await proc.wait()

    def _leave_result(self):
        if self.resource_run_origin:
            scope = self.resource_run_origin
            self.resource_run_origin = None
            self.resource_scope = scope
            self.navigate("resources", self.resource_list.window)
            self.resource_refresh(force=True)
        elif self.current_action == "clean" and not self.ux_legacy_parent:
            self.open_cleaner()
        else:
            self.navigate("home", self.menu.window)

    def back(self) -> None:
        if self.busy:
            self._notice("A task is running; leaving would orphan the installer.")
            return
        if self.screen.startswith("identity"):
            self.identity_back()
            return
        if self.screen.startswith("resource"):
            self.resource_back()
            return
        if self.screen.startswith("toolkit"):
            self.toolkit_back()
            return
        if self.screen == "preview_detail":
            self.navigate(self.preview_return_screen, self._focus_for(self.preview_return_screen))
        elif self.screen == "help":
            target = self.help_return_screen
            self.navigate(target, self.ux_help_focus or self._focus_for(target))
        elif self.screen == "view_log":
            target = self.previous_screen
            self.navigate(target, self._focus_for(target))
        elif self.screen == "update_prompt":
            self._decline_update()
        elif self.screen == "confirm":
            if self.action == "clean":
                self.navigate("cleaner", self.cleaner_list.window)
            elif self.action == "update":
                target = self.source_review_return
                self.source_review_return = "home"
                self.navigate(target, self._focus_for(target))
            else:
                self.navigate("select", self.selector.window)
        elif self.screen == "devbox_info":
            self.navigate("home", self.menu.window)
        elif self.screen == "cleaner_info":
            self.navigate("cleaner", self.cleaner_list.window)
        elif self.screen == "info":
            self.navigate("select", self.selector.window)
        elif self.screen in ("select", "logs", "cleaner") and self.filter_active:
            self._cancel_filter()
        elif self.screen in ("select", "logs", "cleaner") and self._active_list().query:
            self.filter_input.text = ""
            self._active_list().set_query("")
            self._notice("Filter cleared. Press Esc again to return.")
        elif self.screen == "result":
            self._leave_result()
        elif self.screen in ("select", "logs", "cleaner"):
            if self.screen == "cleaner":
                self._cancel_cleaner_scan()
                self._notice("Returned home. Open Cleaner to scan again.")
            self.navigate("home", self.menu.window)

    def _focus_for(self, screen: str):
        return {
            "home": self.menu.window, "select": self.selector.window,
            "devbox_info": self.devbox_info_actions.window,
            "identity": self.identity_actions.window, "identity_setup": self.identity_app_id,
            "identity_remove": self.identity_remove_choices.window,
            "resources": self.resource_list.window, "resource_detail": self.resource_detail,
            "resource_confirm": self.resource_confirm.window, "resource_result": self.resource_result,
            "toolkit_ai_setup": self.ai_setup_list.window,
            "toolkit": self.toolkit_list.window, "toolkit_input": self.toolkit_input if self.ux_editor else self.ux_line,
            "toolkit_table": self.ux_table.window, "toolkit_row_detail": self.ux_detail,
            "toolkit_raw": self.ux_raw, "toolkit_related": self.ux_related.window,
            "toolkit_result": self.toolkit_result, "toolkit_confirm": self.toolkit_confirm.window,
            "toolkit_tools": self.inventory_list.window, "toolkit_matrix": self.inventory_list.window,
            "toolkit_inventory_detail": self.inventory_detail,
            "update_prompt": self.update_choices.window,
            "cleaner": self.cleaner_list.window,
            "confirm": self._confirm_focus(), "result": self.results_view,
            "logs": self.log_files.window, "view_log": self.history_view,
            "run": self.status_view, "info": self.info_view, "cleaner_info": self.info_view, "preview_detail": self.info_view,
        }.get(screen, self.help_view)

    def quit(self) -> None:
        if self.busy or self.toolkit_running():
            self._notice("Finish the running task before exiting.")
            return
        self._cancel_cleaner_scan()
        self._cancel_update_check()
        self._invalidate_agent_scan()
        self.tasks.cancel_all()
        self.app.exit()

    def run(self) -> None:
        async def session():
            try:
                await self.app.run_async(pre_run=self._start_update_check)
            finally:
                await self.tasks.close()
        asyncio.run(session())
        if self.exit_message:
            print(self.exit_message)


def main() -> None:
    DevboxTUI().run()


if __name__ == "__main__":
    main()
