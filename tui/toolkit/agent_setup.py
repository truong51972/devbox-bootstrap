"""Codex-first, explicitly confirmed AI setup catalog shared by CLI and TUI."""
from dataclasses import dataclass
from pathlib import Path
import shutil

from .workflows import Workflow

ROOT = Path(__file__).resolve().parents[2]
EXTENSIONS = frozenset(("rtk", "ponytail", "skills-cli", "graphify"))
@dataclass(frozen=True)
class SetupItem:
    key: str
    title: str
    group: str
    description: str
    default: bool = False
    executable: str = ""

ITEMS = (
    SetupItem("codex", "Codex", "AGENT CLIS", "Official Codex CLI; user-local npm install.", True, "codex"),
    SetupItem("claude", "Claude Code", "AGENT CLIS", "Optional Claude Code CLI.", False, "claude"),
    SetupItem("copilot", "GitHub Copilot CLI", "AGENT CLIS", "Optional GitHub Copilot CLI.", False, "copilot"),
    SetupItem("opencode", "OpenCode", "AGENT CLIS", "Optional OpenCode 2 CLI (@opencode/cli).", False, "opencode"),
    SetupItem("gemini", "Gemini CLI", "AGENT CLIS", "Optional Gemini CLI.", False, "gemini"),
    SetupItem("agy", "Antigravity CLI", "AGENT CLIS", "Official Antigravity CLI; user-local installer.", False, "agy"),
    SetupItem("graphify", "Graphify", "AGENT TOOLS", "Codebase graph CLI; isolated uv tool.", False, "graphify"),
    SetupItem("rtk", "RTK", "AGENT TOOLS", "Configure token optimization for Codex only.", True, "rtk"),
    SetupItem("skills-cli", "Skills CLI", "AGENT TOOLS", "User-local Vercel Skills CLI.", True, "skills"),
    SetupItem("ponytail", "Ponytail", "AGENT TOOLS", "Install Codex plugin with lifecycle hooks.", True),
)
BY_KEY = {item.key: item for item in ITEMS}
DEFAULT = tuple(item.key for item in ITEMS if item.default)


def selection(keys):
    if not keys or len(set(keys)) != len(keys) or set(keys) - set(BY_KEY):
        raise ValueError("Choose valid, unique AI setup items.")
    selected = set(keys)
    if selected & {"rtk", "ponytail"}:
        selected.add("codex")
    return tuple(item.key for item in ITEMS if item.key in selected)


def plan(keys):
    chosen = selection(keys)
    labels = ", ".join(BY_KEY[key].title for key in chosen)
    return Workflow("ai-setup", ("bash", str(ROOT / "utils/ai-setup.sh"), "--yes", *chosen),
                    "Install/verify: " + labels +
                    ". Integrations target Codex, global scope. Existing CLIs are preserved. "
                    "Upstream plugins may install executable hooks; review before enabling.")


def state(item):
    if not item.executable:
        return "Not checked"
    return "Installed" if shutil.which(item.executable) else "Missing"
