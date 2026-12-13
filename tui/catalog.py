"""Component catalog and read-only host inventory."""
from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess

from tui.agent_status import discover_agents, summary as ponytail_summary
from tui.rtk_status import binary_status, inspect_rtk

COMPONENTS = (
    ("zsh", "Zsh + Oh My Zsh"),
    ("powerlevel10k", "Powerlevel10k"),
    ("uv", "uv (Python)"),
    ("keychain", "SSH keychain"),
    ("zoxide", "zoxide"),
    ("fzf", "fzf"),
    ("ripgrep", "ripgrep"),
    ("bat-fd", "bat + fd"),
    ("docker", "Docker Engine"),
    ("nvidia", "NVIDIA Container Toolkit"),
    ("kubectl", "kubectl"),
    ("minikube", "Minikube"),
    ("direnv", "direnv"),
    ("rtk", "RTK (token optimizer)"),
    ("skills-cli", "Skills CLI"),
    ("rulesync", "Rulesync"),
    ("ponytail", "Ponytail (agent plugin)"),
    ("tmux", "tmux"),
    ("btop", "btop"),
    ("gh", "GitHub CLI"),
    ("jq", "jq"),
)
GROUPS = (
    ("SHELL", ("zsh", "powerlevel10k", "keychain")),
    ("DEVELOPER TOOLS", ("uv", "zoxide", "fzf", "ripgrep", "bat-fd", "direnv", "tmux", "btop", "gh", "jq")),
    ("CONTAINERS", ("docker", "nvidia")),
    ("KUBERNETES", ("kubectl", "minikube")),
    ("AI AGENT EXTENSIONS", ("rtk", "skills-cli", "rulesync", "ponytail")),
)
DEPENDENCIES = {"powerlevel10k": ("zsh",), "nvidia": ("docker",)}
BINS = {
    "zsh": ("zsh",), "uv": ("uv",), "keychain": ("keychain",),
    "zoxide": ("zoxide",), "fzf": ("fzf",), "ripgrep": ("rg",),
    "bat-fd": ("bat", "batcat"), "docker": ("docker",),
    "nvidia": ("nvidia-ctk",), "kubectl": ("kubectl",),
    "minikube": ("minikube",), "direnv": ("direnv",),
    "rtk": ("rtk",), "skills-cli": ("skills",), "rulesync": ("rulesync",),
    "tmux": ("tmux",), "btop": ("btop",), "gh": ("gh",), "jq": ("jq",),
}
ORDER = tuple(code for code, _ in COMPONENTS)


def executable(name: str) -> bool:
    home = Path.home()
    if name == "rulesync" and (home / ".rulesync/bin/rulesync").is_file() and os.access(home / ".rulesync/bin/rulesync", os.X_OK):
        return True
    return bool(shutil.which(name) or any(
        (home / sub / name).is_file() and os.access(home / sub / name, os.X_OK)
        for sub in (".local/bin", ".cargo/bin")
    ))


def installed(code: str) -> bool:
    if code == "ponytail":
        # A recorded install is not proof the agent plugin is still enabled.
        return False
    if code == "powerlevel10k":
        return (Path.home() / "powerlevel10k/powerlevel10k.zsh-theme").is_file()
    if code == "rtk":
        return binary_status().state == "Installed"
    if code == "bat-fd":
        return (executable("bat") or executable("batcat")) and (
            executable("fd") or executable("fdfind")
        )
    return any(executable(name) for name in BINS.get(code, ()))


def inventory(ponytail_agents: dict[str, str] | None = None,
              *, quick: bool = False) -> dict[str, str]:
    """Read-only component inventory; quick mode never starts a subprocess."""
    result = {}
    for code in ORDER:
        if quick and code == "rtk":
            # Avoid launching rtk gain on the UI thread; verify asynchronously.
            result[code] = "Unverified" if executable("rtk") else "Missing"
        elif code == "rtk":
            result[code] = inspect_rtk(ponytail_agents).state
        elif code == "bat-fd":
            bat = executable("bat") or executable("batcat")
            fd = executable("fd") or executable("fdfind")
            result[code] = "Installed" if bat and fd else "Partial" if bat or fd else "Missing"
        else:
            result[code] = "Installed" if installed(code) else "Missing"
    states = discover_agents() if ponytail_agents is None else ponytail_agents
    result["ponytail"] = ponytail_summary(states)
    return result


def with_dependencies(selected: list[str], present: dict[str, str]) -> tuple[list[str], list[str]]:
    """Include missing prerequisites, retaining the Bash install order."""
    requested = set(selected)
    if requested - set(ORDER):
        raise ValueError("Unknown component selected.")
    extra: set[str] = set()
    for code in tuple(requested):
        for dependency in DEPENDENCIES.get(code, ()):
            if dependency not in requested and present.get(dependency) != "Installed":
                requested.add(dependency)
                extra.add(dependency)
    return [code for code in ORDER if code in requested], [
        code for code in ORDER if code in extra
    ]
