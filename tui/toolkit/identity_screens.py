"""Dedicated Agent Identity management and diagnostic UI."""
from __future__ import annotations

import asyncio
import subprocess

from prompt_toolkit.layout import HSplit
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.widgets import TextArea

from tui.ui import Entry, KeyboardList
from . import agent_identity as identity
from .native import safe_text


class IdentityScreens:
    def init_identity(self):
        self.identity_state = "Not checked"
        self.identity_repositories = ()
        self.identity_local = ""
        self.identity_actions = KeyboardList([], on_enter=self.identity_action, on_back=self.back,
            on_help=self._show_help, on_change=self._invalidate, on_refresh=self.identity_refresh,
            get_columns=self.columns)
        self.identity_report = TextArea(read_only=True, focusable=True, scrollbar=True, wrap_lines=True)
        self._bind_text(self.identity_report)
        self.identity_app_id = TextArea(multiline=False, height=1)
        self.identity_key = TextArea(multiline=False, height=1)
        self.identity_setup_choices = KeyboardList([
            Entry("cancel", "Cancel — no changes"), Entry("apply", "Save GitHub App configuration"),
        ], on_enter=self.identity_setup_submit, on_back=self.back, on_help=self._show_help,
            on_change=self._invalidate, get_columns=self.columns)
        self.identity_remove_choices = KeyboardList([
            Entry("cancel", "Cancel — no changes"), Entry("remove", "Remove local configuration and token cache"),
        ], on_enter=self.identity_remove_submit, on_back=self.back, on_help=self._show_help,
            on_change=self._invalidate, get_columns=self.columns)

    def build_identity_views(self):
        self.views["identity"] = self._page("Agent Identity", HSplit([
            self._text(self.identity_summary, height=5), self._divider(),
            self.identity_actions.window, self._divider(), self.identity_report,
        ]), "↑↓ Choose  Enter Open  R Refresh  Tab Report  Esc Back")
        self.identity_actions.window.height = Dimension(min=3, preferred=7)
        self.views["identity_setup"] = self._page("Agent Identity / Setup", HSplit([
            self._text(lambda: "  GitHub App ID (numeric)", height=1), self.identity_app_id,
            self._text(lambda: "  Private key (.pem) path — mode 0600", height=1), self.identity_key,
            self._text(lambda: "  Original PEM stays in place. No secrets copied to the repository.", height=2),
            self.identity_setup_choices.window,
        ]), "Tab Next field  Enter Confirm on choice  Esc Back")
        self.views["identity_remove"] = self._page("Agent Identity / Remove", HSplit([
            self._text(lambda: "  Remove local configuration and cache. Preserve the PEM and GitHub App installation.", height=3),
            self.identity_remove_choices.window,
        ]), "↑↓ Choose  Enter Confirm  Esc Back")

    def identity_summary(self):
        return [("class:body", "  " + safe_text(self.identity_local).replace("\n", "\n  ") + "\n"),
                ("class:muted", "  Authentication: " + self.identity_state)]

    def identity_refresh(self):
        if self.busy:
            return
        try:
            self.identity_local = identity.status()
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
            self.identity_local = "Agent Identity: Configuration invalid — " + str(exc)
        current = self.identity_actions.current_value
        self.identity_actions.entries = [
            Entry("test", "Test connection", description="Discover installed repositories and verify App access."),
            Entry("setup", "Setup / Reconfigure"),
            Entry("remove", "Remove identity"),
        ] + [Entry("repo:" + repo, repo, "SELECT REPOSITORY") for repo in self.identity_repositories]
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
        elif key and key.startswith("repo:"):
            self.identity_start("test", key[5:])
        elif key == "setup":
            self.identity_app_id.text = ""
            self.identity_key.text = ""
            try:
                cfg = identity.config()
                self.identity_app_id.text = str(cfg["app_id"])
                self.identity_key.text = str(cfg["key_path"])
            except (ValueError, OSError, RuntimeError, KeyError, TypeError):
                pass
            self.identity_setup_choices.index = 0
            self.navigate("identity_setup", self.identity_app_id)
        elif key == "remove":
            self.identity_remove_choices.index = 0
            self.navigate("identity_remove", self.identity_remove_choices.window)

    def identity_setup_submit(self):
        if self.identity_setup_choices.current_value != "apply":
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
                result = await asyncio.to_thread(identity.diagnose, *args)
                self.identity_state = "Passed" if result.ok is True else "Failed" if result.ok is False else "Select repository"
                if args[0] is None or not self.identity_repositories:
                    self.identity_repositories = result.repositories
                self.identity_report.text = safe_text(result.report)
                self._notice(self.identity_state, style="class:error" if result.ok is False else "class:installed" if result.ok else "class:body")
            else:
                fn = identity.setup if action == "setup" else identity.remove
                result = await asyncio.to_thread(fn, *args)
                self.identity_state = "Not checked"
                self.identity_repositories = ()
                self.identity_report.text = safe_text(result)
                self._notice("Completed.", style="class:installed")
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            self.identity_state = "Failed"
            self.identity_report.text = safe_text("Action failed: " + str(exc))
            self._notice("Action failed; see report.", style="class:error")
        finally:
            self.busy = False
            self.identity_refresh()
            if self.identity_state == "Select repository" and self.identity_repositories:
                self.identity_actions.index = 3
            self._invalidate()
