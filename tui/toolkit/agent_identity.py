"""Opt-in, repository-scoped GitHub App identity for agent workspaces.

No global Git changes, background processes, or plaintext tokens in shell output.
The local user remains the trust boundary.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO_RE = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
REMOTE_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?", re.ASCII)
SCRIPT = Path(__file__).resolve()
REFRESH_MARGIN = 300
MAX_KEY_BYTES = 128 * 1024


def root():
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))).expanduser().absolute() / "devbox-bootstrap" / "agent-identity"


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Identity directory must be owned by you and have mode 0700: " + str(path))
    return path


def key_path(value):
    path = Path(value).expanduser().absolute()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Private key must be a regular, user-owned file with mode 0600 (or 0400).")
    return path


def copy_private_key(source, directory):
    """Copy the checked bytes into a private, uniquely named credential file."""
    credentials = private_dir(directory / "credentials")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Private key must be a regular, user-owned file with mode 0600 (or 0400).")
        data = stream.read(MAX_KEY_BYTES + 1)
    if not data or len(data) > MAX_KEY_BYTES:
        raise ValueError("Private key must be nonempty and at most 128 KiB.")
    fd, name = tempfile.mkstemp(prefix="key-", suffix=".pem", dir=credentials)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def managed_key(cfg, directory):
    """Only files explicitly recorded as Devbox-owned may be deleted."""
    if not cfg or cfg.get("managed_key") is not True:
        return None
    path = Path(cfg["key_path"])
    if path.parent != directory / "credentials" or not re.fullmatch(r"key-[a-zA-Z0-9_]+\.pem", path.name):
        raise ValueError("Invalid managed credential path. Review the identity configuration.")
    return path


def delete_managed_key(path):
    if path is not None:
        # Refuse a replaced/symlinked credential directory.
        if path.parent.exists() or path.parent.is_symlink():
            private_dir(path.parent)
            path.unlink(missing_ok=True)


def read_json(path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return default
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe identity configuration/cache permissions.")
        return json.load(stream)


def atomic_write(path, content, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


@contextmanager
def locked():
    directory = private_dir(root())
    fd = os.open(directory / "identity.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe identity lock.")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(fd)


def saved_config():
    directory = root()
    if not directory.exists():
        raise ValueError("Agent Identity is not configured. Run devbox agent identity setup.")
    private_dir(directory)
    value = read_json(directory / "config.json")
    if not value:
        raise ValueError("Agent Identity is not configured. Run devbox agent identity setup.")
    return value


def config():
    value = saved_config()
    owned = managed_key(value, root())
    if owned is None:
        raise ValueError("Legacy external PEM configuration. Run Setup / Reconfigure to import the key into Devbox.")
    private_dir(owned.parent)
    key_path(owned)
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(path, token=None, payload=None):
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "devbox-agent-identity"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None if payload is None else json.dumps(payload).encode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request("https://api.github.com" + path, data=data, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"GitHub API rejected the request (HTTP {exc.code}). Check app installation and permissions.") from None
    except (URLError, TimeoutError):
        raise RuntimeError("GitHub API connection failed.") from None


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def app_jwt(app_id, pem):
    now = int(time.time())
    data = b".".join((b64(b'{"alg":"RS256","typ":"JWT"}'),
                      b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)},
                                     separators=(",", ":")).encode())))
    openssl = shutil.which("openssl")
    if not openssl:
        raise ValueError("OpenSSL is required for GitHub App authentication.")
    signed = subprocess.run([openssl, "dgst", "-sha256", "-sign", str(key_path(pem))],
                            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    if signed.returncode or not signed.stdout:
        raise ValueError("Unable to sign GitHub App JWT. Check the PEM file.")
    return (data + b"." + b64(signed.stdout)).decode("ascii")


def validate_repo(value):
    if not REPO_RE.fullmatch(value or "") or any(part in (".", "..") for part in value.split("/")):
        raise ValueError("Use a GitHub repository in OWNER/REPO form.")
    return value.lower()


def remote_repo(url):
    match = REMOTE_RE.fullmatch(url.strip())
    if not match:
        raise ValueError("Agent Identity requires an HTTPS github.com origin without embedded credentials.")
    return validate_repo(match.group(1))


def current_repo(cwd):
    def remote(*flags):
        result = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", *flags, "origin"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode:
            raise ValueError("A Git worktree with an origin remote is required.")
        return remote_repo(result.stdout)
    repo = remote()
    if remote("--push") != repo:
        raise ValueError("Origin fetch and push must target the same GitHub repository.")
    return repo


def expiry(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def token_for(repo, fresh=False, *, jwt=None, installation=None):
    repo = validate_repo(repo)
    with locked() as directory:
        cfg = config()
        cache_path = directory / "tokens.json"
        cache = read_json(cache_path, {}) or {}
        entry = cache.get(repo, {})
        if not fresh and entry.get("app_id") == cfg["app_id"] and entry.get("token"):
            if expiry(entry["expires_at"]) > time.time() + REFRESH_MARGIN:
                return entry["token"]
        jwt = jwt or app_jwt(cfg["app_id"], cfg["key_path"])
        installation = installation or api("/repos/" + repo + "/installation", jwt)
        # Limit each token to the exact repository, not all repositories in an installation.
        result = api(f"/app/installations/{int(installation['id'])}/access_tokens", jwt,
                     {"repositories": [repo.split("/")[1]]})
        if expiry(result["expires_at"]) <= time.time() + REFRESH_MARGIN or not result.get("token"):
            raise RuntimeError("GitHub returned an unusable installation token.")
        cache = {k: v for k, v in cache.items() if expiry(v["expires_at"]) > time.time()}
        cache[repo] = {"app_id": cfg["app_id"], "token": result["token"], "expires_at": result["expires_at"]}
        atomic_write(cache_path, json.dumps(cache))
        return result["token"]


@dataclass(frozen=True)
class Diagnostic:
    ok: bool
    report: str
    repositories: tuple[str, ...] = ()


def pages(path, token, field=None):
    """Bounded, explicit pagination on GitHub's fixed API host."""
    for page in range(1, 51):
        data = api(f"{path}?per_page=100&page={page}", token)
        items = data[field] if field else data
        if not isinstance(items, list):
            raise ValueError("Unexpected GitHub pagination response.")
        yield from items
        if len(items) < 100:
            return
    raise ValueError("Too many results; use an explicit OWNER/REPO to test.")


def discover_repositories(jwt, installations):
    repos = set()
    for installation in installations:
        if installation.get("suspended_at"):
            continue
        # The discovery token never enters the cache and has metadata-only permissions.
        result = api(f"/app/installations/{int(installation['id'])}/access_tokens", jwt,
                     {"permissions": {"metadata": "read"}})
        token = result["token"]
        if not token or expiry(result["expires_at"]) <= time.time():
            raise ValueError("GitHub returned an unusable discovery token.")
        for repo in pages("/installation/repositories", token, "repositories"):
            repos.add(validate_repo(repo["full_name"]))
    return tuple(sorted(repos))


def preferred_repo(cwd):
    """Optional Git origin hint, never an authentication prerequisite."""
    try:
        result = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode:
            return None
        url = result.stdout.strip()
        match = re.fullmatch(r"(?:git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url, re.ASCII)
        return validate_repo(match.group(1)) if match else remote_repo(url)
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def diagnose(repo=None, *, cwd=None):
    """Read-only App checks; current repository is an optional selection hint only."""
    lines = []
    repositories = ()
    stage = "Local configuration"
    try:
        cfg = config()
        key_path(cfg["key_path"])
        lines.append("PASS  Local configuration")
        stage = "App authentication"
        jwt = app_jwt(cfg["app_id"], cfg["key_path"])
        app = api("/app", jwt)
        if int(app["id"]) != cfg["app_id"] or app["slug"] + "[bot]" != cfg["login"]:
            raise ValueError("Configured GitHub App identity does not match. Run setup again.")
        lines.append("PASS  App authentication — " + cfg["login"])
        stage = "Installation discovery"
        if repo:
            repo = validate_repo(repo)
            installation = api("/repos/" + repo + "/installation", jwt)
            if installation.get("suspended_at"):
                raise ValueError("GitHub App installation is suspended.")
            repositories = (repo,)
        else:
            installations = list(pages("/app/installations", jwt))
            if not installations:
                raise ValueError("GitHub App is not installed. Install it on a repository first.")
            stage = "Repository discovery"
            repositories = discover_repositories(jwt, installations)
            if not repositories:
                raise ValueError("No accessible repository found. Check installation and repository access.")
            lines.append(f"PASS  Installation discovery — {len(installations)} installation(s)")
            lines.append(f"PASS  Repository discovery — {len(repositories)} repository(s)")
            hint = preferred_repo(cwd) if cwd else None
            repo = hint if hint in repositories else repositories[0]
            lines.append("INFO  Test target — " + repo + " (current repository)" if repo == hint else
                         "INFO  Test target — " + repo + " (representative accessible repository)")
            stage = "Installation discovery"
            installation = api("/repos/" + repo + "/installation", jwt)
            if installation.get("suspended_at"):
                raise ValueError("GitHub App installation is suspended.")
        lines.append("PASS  Installation access — " + repo)
        stage = "Installation token"
        token = token_for(repo, fresh=True, jwt=jwt, installation=installation)
        lines.append("PASS  Installation token — fresh repository-scoped token")
        stage = "Repository access"
        response = api("/repos/" + repo, token)
        if validate_repo(response["full_name"]) != repo:
            raise ValueError("GitHub returned a different repository.")
        lines.append("PASS  Repository access — " + repo)
        lines.append("Authenticated as " + cfg["login"] + " for " + repo + " (read-only check).")
        return Diagnostic(True, "\n".join(lines), repositories)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # API errors are already sanitized; don't print exception payloads from malformed responses.
        reason = str(exc) if isinstance(exc, (ValueError, RuntimeError, OSError)) and not isinstance(exc, json.JSONDecodeError) else "Unexpected local or GitHub response."
        lines.append("FAIL  " + stage + " — " + reason)
        return Diagnostic(False, "\n".join(lines), repositories)


def setup(app_id, pem, *, cwd=None):
    source = Path(pem).expanduser()
    if not source.is_absolute() and cwd:
        source = Path(cwd) / source
    source = key_path(source)
    if app_id <= 0:
        raise ValueError("App ID must be positive.")
    gh = shutil.which("gh")
    if not gh or os.environ.get("DEVBOX_IDENTITY_REPO"):
        raise ValueError("Install gh and run setup outside an activated agent workspace.")
    with locked() as directory:
        config_path = directory / "config.json"
        previous = read_json(config_path)
        old_key = managed_key(previous, directory)
        reuse = source == old_key
        if reuse:
            private_dir(source.parent)
        pem = source if reuse else copy_private_key(source, directory)
        committed = False
        try:
            # Authenticate the exact copied bytes before replacing the active configuration.
            app = api("/app", app_jwt(app_id, pem))
            if int(app["id"]) != app_id:
                raise ValueError("App ID does not match the private key.")
            slug = app["slug"]
            if not re.fullmatch(r"[a-zA-Z0-9-]+", slug):
                raise ValueError("Unexpected GitHub App slug.")
            login = slug + "[bot]"
            bot = api("/users/" + quote(login, safe=""))
            if bot["login"].lower() != login.lower() or bot["type"] != "Bot":
                raise ValueError("GitHub bot identity could not be verified.")
            cfg = {"app_id": app_id, "key_path": str(pem), "managed_key": True, "login": login,
                   "email": f"{int(bot['id'])}+{login}@users.noreply.github.com",
                   "gh": str(Path(gh).absolute())}
            bin_dir = private_dir(directory / "bin")
            private_dir(directory / "gh")
            command = " ".join(shlex.quote(str(v)) for v in (sys.executable, SCRIPT, "_gh"))
            atomic_write(bin_dir / "gh", "#!/bin/sh\nexec " + command + ' "$@"\n', 0o700)
            (directory / "tokens.json").unlink(missing_ok=True)
            atomic_write(config_path, json.dumps(cfg))
            committed = True
        finally:
            if not committed and not reuse:
                delete_managed_key(pem)
        if old_key is not None and old_key != pem:
            try:
                delete_managed_key(old_key)
            except (OSError, ValueError):
                return "Configured: " + login + "\nWarning: previous managed PEM could not be removed; review " + str(old_key)
    return "Configured: " + login + "\nManaged PEM: stored in Devbox; external source preserved."


def status():
    if not (root() / "config.json").exists():
        return "Agent Identity: Not configured"
    try:
        cfg = config()
    except ValueError as exc:
        if str(exc).startswith("Legacy external PEM"):
            return "Agent Identity: Import required\nRun Setup / Reconfigure to import the PEM."
        raise
    if not (root() / "bin" / "gh").is_file() or not os.access(cfg["gh"], os.X_OK):
        raise ValueError("Identity launcher or GitHub CLI missing. Run setup again.")
    return ("Agent Identity: Configured\nProvider: GitHub App\nIdentity: " + cfg["login"] +
            "\nApp ID: " + str(cfg["app_id"]) + "\nKey storage: Managed by Devbox")


def remove():
    with locked() as directory:
        # Retain the shim so already-active shells fail closed rather than finding personal gh.
        previous = read_json(directory / "config.json")
        delete_managed_key(managed_key(previous, directory))
        (directory / "tokens.json").unlink(missing_ok=True)
        (directory / "config.json").unlink(missing_ok=True)
    return "Local identity and managed PEM removed. External source PEM and GitHub App installation preserved."


def environment(cwd):
    cfg = config()
    repo = current_repo(cwd)
    directory = root()
    if not (directory / "bin" / "gh").is_file():
        raise ValueError("Identity shim missing. Run setup again.")
    helper = "!" + " ".join(shlex.quote(str(v)) for v in (sys.executable, SCRIPT, "_credential"))
    count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    if not 0 <= count <= 1000:
        raise ValueError("Invalid GIT_CONFIG_COUNT.")
    values = {
        "DEVBOX_IDENTITY_REPO": repo,
        "PATH": str(directory / "bin") + os.pathsep + os.environ["PATH"],
        "GH_HOST": "github.com", "GH_REPO": repo, "GH_CONFIG_DIR": str(directory / "gh"),
        "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        "GIT_SSH_COMMAND": "/bin/false", "GIT_AUTHOR_NAME": cfg["login"],
        "GIT_AUTHOR_EMAIL": cfg["email"], "GIT_COMMITTER_NAME": cfg["login"],
        "GIT_COMMITTER_EMAIL": cfg["email"],
    }
    for key, value in (("credential.helper", ""), ("credential.https://github.com.helper", helper),
                       ("credential.https://github.com.useHttpPath", "true")):
        values[f"GIT_CONFIG_KEY_{count}"] = key
        values[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    values["GIT_CONFIG_COUNT"] = str(count)
    return ("unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN GH_DEBUG\n" +
            "\n".join("export " + key + "=" + shlex.quote(value) for key, value in values.items()))


def gh_exec(args):
    cfg = config()
    repo = validate_repo(os.environ.get("DEVBOX_IDENTITY_REPO"))
    if args and args[0] == "auth":
        raise ValueError("gh auth is disabled in Agent Identity workspaces.")
    if any(arg == "--hostname" or arg.startswith("--hostname=") for arg in args):
        raise ValueError("Agent Identity is restricted to github.com.")
    env = dict(os.environ)
    for key in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_DEBUG"):
        env.pop(key, None)
    env.update(GH_TOKEN=token_for(repo), GH_HOST="github.com", GH_REPO=repo,
               GH_CONFIG_DIR=str(root() / "gh"), GH_PROMPT_DISABLED="1")
    os.execve(cfg["gh"], [cfg["gh"], *args], env)


def credential(action):
    if action != "get":
        return
    # Credential protocol input may include other credentials: never log it.
    fields = {}
    for line in sys.stdin:
        if not line.strip():
            break
        key, sep, value = line.rstrip("\n").partition("=")
        if sep:
            fields[key] = value
    repo = validate_repo(os.environ.get("DEVBOX_IDENTITY_REPO"))
    if fields.get("protocol") != "https" or fields.get("host") != "github.com":
        print("quit=1")
        return
    path = fields.get("path", "").removesuffix(".git").strip("/").lower()
    if path != repo:
        print("quit=1")
        return
    print("username=x-access-token\npassword=" + token_for(repo) + "\n")


def main(argv=None, cwd=None):
    args = list(sys.argv[1:] if argv is None else argv)
    cwd = cwd or os.getcwd()
    if args and args[0] in ("_gh", "_credential"):
        try:
            if args[0] == "_gh":
                gh_exec(args[1:])
            elif len(args) == 2:
                credential(args[1])
            else:
                raise ValueError("Invalid credential operation.")
            return 0
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            # Never reveal tokens, API response bodies or credential protocol fields.
            if args[0] == "_credential":
                print("quit=1")
            print("Agent Identity authentication failed. Run devbox agent identity test.", file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(prog="devbox agent identity")
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("setup")
    p.add_argument("--app-id", type=int)
    p.add_argument("--key")
    p.add_argument("--yes", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("test")
    p.add_argument("repo", nargs="?")
    sub.add_parser("env")
    p = sub.add_parser("remove")
    p.add_argument("--yes", action="store_true")
    opt = parser.parse_args(args)
    try:
        if opt.action == "setup":
            if not opt.yes:
                print("Preview: configure GitHub App identity and copy the PEM into Devbox private storage. Add --yes to apply.")
                return 0
            if (opt.app_id is None or not opt.key) and not sys.stdin.isatty():
                raise ValueError("Supply --app-id and --key in non-interactive mode.")
            app_id = opt.app_id if opt.app_id is not None else int(input("GitHub App ID: "))
            pem = opt.key or input("Private key (.pem) path: ").strip()
            print(setup(app_id, pem, cwd=cwd))
        elif opt.action == "status":
            print(status())
        elif opt.action == "test":
            result = diagnose(opt.repo, cwd=cwd)
            print(result.report)
            return 0 if result.ok else 1
        elif opt.action == "env":
            print(environment(cwd))
        elif opt.action == "remove":
            if not opt.yes:
                print("Preview: remove local identity, managed PEM and cached tokens; preserve external source PEM and App. Add --yes to apply.")
                return 0
            print(remove())
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError, EOFError) as exc:
        print("Agent Identity: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
