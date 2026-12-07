"""Dedicated Agent Identity management and diagnostic UI."""
from __future__ import annotations

import asyncio
import subprocess

from prompt_toolkit.completion import PathCompleter
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.widgets import TextArea

from tui.ui import Entry, KeyboardList
from . import agent_identity as identity
from .native import safe_text


class IdentityScreens:
    def init_identity(self):
        self.identity_state = "Not checked"
        self.identity_local = ""
        self.identity_actions = KeyboardList([], on_enter=self.identity_action, on_back=self.back,
            on_help=self._show_help, on_change=self._invalidate, on_refresh=self.identity_refresh,
            get_columns=self.columns)
        self.identity_report = TextArea(read_only=True, focusable=True, scrollbar=True, wrap_lines=True)
        self._bind_text(self.identity_report)
        self.identity_app_id = TextArea(multiline=False, height=1)
        self.identity_key = TextArea(multiline=False, height=1, completer=PathCompleter(expanduser=True), complete_while_typing=False)
        for field in (self.identity_app_id, self.identity_key):
            bindings = KeyBindings()
            @bindings.add("enter", eager=True)
            def _next(_event):
                self.identity_focus(1)
            @bindings.add("escape", eager=True)
            def _back(_event):
                self.back()
            field.control.key_bindings = bindings
        self.identity_setup_choices = KeyboardList([
            Entry("cancel", "Cancel — no changes"), Entry("apply", "Save GitHub App configuration"),
        ], on_enter=self.identity_setup_submit, on_back=self.back, on_help=self._show_help,
            on_change=self._invalidate, get_columns=self.columns)
        self.identity_remove_choices = KeyboardList([
            Entry("cancel", "Cancel — no changes"), Entry("remove", "Remove local config, managed PEM, cache and wrappers"),
        ], on_enter=self.identity_remove_submit, on_back=self.back, on_help=self._show_help,
            on_change=self._invalidate, get_columns=self.columns)

    def build_identity_views(self):
        self.views["identity"] = self._page("Agent Identity", HSplit([
            self._text(self.identity_summary, height=9), self._divider(),
            self.identity_actions.window, self._divider(), self.identity_report,
        ]), "↑↓ Choose  Enter Open  R Refresh  Tab Report  Esc Back")
        self.identity_actions.window.height = Dimension(min=3, preferred=7)
        self.views["identity_setup"] = self._page("Agent Identity / Setup", HSplit([
            self._text(lambda: self.identity_field_label("GitHub App ID (numeric)", self.identity_app_id), height=1), self.identity_app_id,
            self._text(lambda: self.identity_field_label("Private key (.pem) path — mode 0600", self.identity_key), height=1), self.identity_key,
            self._text(lambda: "  Devbox copies the PEM into private storage (0600). External source stays in place.", height=2),
            self.identity_setup_choices.window,
        ]), "Tab/Shift+Tab Focus  Enter Next/Confirm  Ctrl+Space Complete PEM  Ctrl+S Save  Esc Back")
        self.views["identity_remove"] = self._page("Agent Identity / Remove", HSplit([
            self._text(lambda: "  Remove local configuration, managed PEM, cache and wrappers. Preserve the external source PEM and GitHub App installation.", height=3),
            self.identity_remove_choices.window,
        ]), "↑↓ Choose  Enter Confirm  Esc Back")

    def identity_field_label(self, label, widget):
        focused = self.app.layout.has_focus(widget)
        return [("class:focus" if focused else "class:body", ("› " if focused else "  ") + label)]

    def identity_focus(self, direction):
        targets = ([self.identity_actions.window, self.identity_report] if self.screen == "identity"
                   else [self.identity_app_id, self.identity_key, self.identity_setup_choices.window])
        index = next((i for i, target in enumerate(targets) if self.app.layout.has_focus(target)), 0)
        self.app.layout.focus(targets[(index + direction) % len(targets)])
        self._invalidate()

    def identity_summary(self):
        out = []
        lines = safe_text(self.identity_local).splitlines()
        lines.append("Authentication: " + self.identity_state)
        for line in lines:
            label, sep, value = line.partition(": ")
            style = "class:muted"
            if value in ("Configured", "Managed by Devbox", "Installed", "Valid", "Passed", "Agent"):
                style = "class:installed"
            elif value.startswith(("Invalid", "Configuration invalid", "Failed", "Conflict", "Missing")):
                style = "class:error"
            elif value in ("Not configured", "Import required", "Repair required", "Not checked"):
                style = "class:warning"
            elif value in ("Checking…", "Applying…"):
                style = "class:running"
            out.extend([("class:body", "  " + label + sep), (style, value + "\n")])
        return out

    def identity_refresh(self):
        if self.busy:
            return
        try:
            self.identity_local = identity.status()
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
            self.identity_local = "Agent Identity: Configuration invalid — " + str(exc)
        current = self.identity_actions.current_value
        self.identity_actions.entries = [
            Entry("test", "Test integration", description="Verify authentication, Git/GH dispatch and SSH rewrite."),
            Entry("setup", "Setup / Reconfigure"),
            Entry("repair", "Repair integration", description="Install or refresh Devbox-owned Git/GH wrappers."),
            Entry("remove", "Remove identity"),
        ]
        self.identity_actions.index = next((i for i, row in enumerate(self.identity_actions.entries)
                                            if row.key == current), 0)
        self._invalidate()

    def identity_open(self):
        if self.busy or self.toolkit_running():
            return
        self.identity_refresh()
        self.navigate("identity", self.identity_actions.window)

    def identity_back(self):
        if self.screen == "identity":
            self.navigate("home", self.menu.window)
        else:
            self.identity_open()

    def identity_action(self):
        if self.busy:
            return
        key = self.identity_actions.current_value
        if key == "test":
            self.identity_start("test", None)
        elif key == "setup":
            self.identity_app_id.text = ""
            self.identity_key.text = ""
            try:
                cfg = identity.saved_config()
                self.identity_app_id.text = str(cfg["app_id"])
                self.identity_key.text = str(cfg["key_path"])
            except (ValueError, OSError, RuntimeError, KeyError, TypeError):
                pass
            self.identity_setup_choices.index = 0
            self.navigate("identity_setup", self.identity_app_id)
        elif key == "repair":
            self.identity_start("repair")
        elif key == "remove":
            self.identity_remove_choices.index = 0
            self.navigate("identity_remove", self.identity_remove_choices.window)

    def identity_setup_submit(self, force=False):
        if not force and self.identity_setup_choices.current_value != "apply":
            self.identity_back()
            return
        try:
            app_id = int(self.identity_app_id.text.strip())
            pem = self.identity_key.text.strip()
            if app_id <= 0 or not pem:
                raise ValueError
        except ValueError:
            self._notice("Enter a positive App ID and a PEM path.", style="class:warning")
            return
        self.identity_start("setup", app_id, pem)

    def identity_remove_submit(self):
        if self.identity_remove_choices.current_value == "remove":
            self.identity_start("remove")
        else:
            self.identity_back()

    def identity_start(self, action, *args):
        if self.busy:
            return
        self.identity_open()
        self.busy = True
        self.identity_state = "Checking…" if action == "test" else "Applying…"
        self.identity_report.text = "Running " + action + "…"
        self._notice("Agent Identity: " + action, style="class:running")
        self.toolkit_task = asyncio.create_task(self.identity_execute(action, *args))

    async def identity_execute(self, action, *args):
        try:
            if action == "test":
                result = await asyncio.to_thread(identity.integration_test, *args, cwd=self.toolkit_cwd)
                self.identity_state = "Passed" if result.ok else "Failed"
                self.identity_report.text = safe_text(result.report)
                self._notice(self.identity_state, style="class:installed" if result.ok else "class:error")
            else:
                fn = {"setup": identity.setup, "repair": identity.repair, "remove": identity.remove}[action]
                result = await asyncio.to_thread(fn, *args, **({"cwd": self.toolkit_cwd} if action == "setup" else {}))
                self.identity_state = "Not checked"
                self.identity_report.text = safe_text(result)
                self._notice("Completed.", style="class:installed")
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            self.identity_state = "Failed"
            self.identity_report.text = safe_text("Action failed: " + str(exc))
            self._notice("Action failed; see report.", style="class:error")
        finally:
            self.busy = False
            self.identity_refresh()
            self._invalidate()
