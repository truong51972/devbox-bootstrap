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
REMOTE_RE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?", re.ASCII)
SCRIPT = Path(__file__).resolve()
REFRESH_MARGIN = 300
MAX_KEY_BYTES = 128 * 1024


def root():
    return Path((os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))).expanduser().absolute() / "devbox-bootstrap" / "agent-identity"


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
        raise ValueError("Agent Identity requires a github.com HTTPS or SSH remote without embedded credentials.")
    return validate_repo(match.group(1))


def current_repo(cwd, *, git=None, prefix=(), env=None):
    return origin_details(cwd, git=git, prefix=prefix, env=env)[0]


def git_output(git, args, cwd, env=None, *, optional=False):
    result = subprocess.run([git, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=10)
    if result.returncode:
        if optional:
            return []
        raise ValueError("Git origin discovery failed. Check the worktree and origin.")
    return result.stdout.splitlines()


def origin_details(cwd, *, git=None, prefix=(), env=None):
    git = git or original_binary("git")
    def urls(*flags):
        values = git_output(git, [*prefix, "remote", "get-url", *flags, "--all", "origin"], cwd, env)
        if not values:
            raise ValueError("A Git worktree with an origin remote is required.")
        return values
    effective = urls() + urls("--push")
    repo = remote_repo(effective[0])
    if any(remote_repo(url) != repo for url in effective):
        raise ValueError("Origin fetch and push must target the same GitHub repository.")
    # Include raw config URLs as well as URLs rewritten by the user's existing config.
    raw = []
    for key in ("remote.origin.url", "remote.origin.pushurl"):
        raw.extend(git_output(git, [*prefix, "config", "--get-all", key], cwd, env, optional=True))
    if any(remote_repo(url) != repo for url in raw):
        raise ValueError("Raw and effective origin URLs must target the same GitHub repository.")
    return repo, tuple(dict.fromkeys(raw + effective))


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
        result = subprocess.run([original_binary("git"), "-C", str(cwd), "remote", "get-url", "origin"],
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
    if agent_mode() or os.environ.get("DEVBOX_IDENTITY_REPO"):
        raise ValueError("Run setup outside an activated agent workspace.")
    binaries = integration_plan()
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
                   **binaries}
            bin_dir = private_dir(directory / "bin")
            private_dir(directory / "gh")
            command = " ".join(shlex.quote(str(v)) for v in (sys.executable, SCRIPT, "_gh"))
            atomic_write(bin_dir / "gh", "#!/bin/sh\nexec " + command + ' "$@"\n', 0o700)
            install_wrappers(binaries)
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
    return ("Agent Identity: Configured\nIdentity: " + cfg["login"] +
            "\nKey storage: Managed by Devbox\n" + "\n".join(integration_status(cfg)) +
            "\nCurrent mode: " + ("Agent" if agent_mode() else "Human"))


def remove():
    if agent_mode() or os.environ.get("DEVBOX_IDENTITY_REPO"):
        raise ValueError("Remove Agent Identity from a normal human shell.")
    with locked() as directory:
        # Retain the legacy private shim for previously activated shells.
        previous = read_json(directory / "config.json")
        remove_wrappers()
        delete_managed_key(managed_key(previous, directory))
        (directory / "tokens.json").unlink(missing_ok=True)
        (directory / "config.json").unlink(missing_ok=True)
    return "Local identity and managed PEM removed. External source PEM and GitHub App installation preserved."


WRAPPER_MARKER = "# devbox: agent identity dispatcher v1"
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_DEBUG")


def agent_mode():
    return os.environ.get("DEVBOX_AGENT") == "1"


def wrapper_dir():
    return Path.home() / ".local" / "bin"


def owned_wrapper(path):
    if path.is_symlink() or not path.is_file():
        return False
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022 or info.st_size > 8192:
        return False
    with path.open("rb") as stream:
        return stream.readline() == b"#!/bin/sh\n" and stream.readline().rstrip() == WRAPPER_MARKER.encode()


def original_binary(name):
    # Ignore only our own dispatchers, not unrelated binaries elsewhere in PATH.
    candidates = []
    for entry in os.get_exec_path():
        directory = Path(entry or ".").absolute()
        path = directory / name
        if directory == wrapper_dir() or directory == root() / "bin" or owned_wrapper(path):
            continue
        candidates.append(str(directory))
    binary = shutil.which(name, path=os.pathsep.join(candidates)) if candidates else None
    if not binary or owned_wrapper(Path(binary)):
        raise ValueError("Install the original " + name + " executable outside the Devbox wrapper directory.")
    return str(Path(binary).absolute())


def integration_plan():
    binaries = {}
    for name in ("git", "gh"):
        path = wrapper_dir() / name
        if (path.exists() or path.is_symlink()) and not owned_wrapper(path):
            raise ValueError("Refusing to overwrite an existing executable: " + str(path))
        binaries[name] = original_binary(name)
    return binaries


def wrapper_text(name, binary):
    command = " ".join(shlex.quote(str(v)) for v in (sys.executable, SCRIPT, "_dispatch", name, binary))
    return ("#!/bin/sh\n" + WRAPPER_MARKER + "\n"
            'if [ "${DEVBOX_AGENT:-0}" != 1 ]; then\n'
            "  exec " + shlex.quote(binary) + ' "$@"\nfi\n'
            "exec " + command + ' "$@"\n')


def install_wrappers(binaries):
    directory = wrapper_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("git", "gh"):
        path = directory / name
        if (path.exists() or path.is_symlink()) and not owned_wrapper(path):
            raise ValueError("Refusing to overwrite an existing executable: " + str(path))
    for name in ("git", "gh"):
        atomic_write(directory / name, wrapper_text(name, binaries[name]), 0o700)


def remove_wrappers():
    for name in ("git", "gh"):
        path = wrapper_dir() / name
        if owned_wrapper(path):
            path.unlink()


def integration_status(cfg):
    rows = []
    valid = True
    for name in ("git", "gh"):
        path = wrapper_dir() / name
        if not owned_wrapper(path):
            state = "Conflict" if path.exists() or path.is_symlink() else "Missing"
        elif not cfg.get(name) or not os.access(cfg[name], os.X_OK) or not os.access(path, os.X_OK) or path.read_text() != wrapper_text(name, cfg[name]):
            state = "Repair required"
        else:
            state = "Installed"
        rows.append(name.upper() + " wrapper: " + state)
        valid = valid and state == "Installed" and shutil.which(name) == str(path)
    rows.append("PATH precedence: " + ("Valid" if valid else "Invalid — repair or put ~/.local/bin first"))
    return rows


def repair():
    if agent_mode() or os.environ.get("DEVBOX_IDENTITY_REPO"):
        raise ValueError("Run repair from a normal human shell.")
    with locked() as directory:
        cfg = config()
        binaries = integration_plan()
        install_wrappers(binaries)
        cfg.update(binaries)
        atomic_write(directory / "config.json", json.dumps(cfg))
    return "\n".join(integration_status(cfg))


def append_config(env, entries):
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    if not 0 <= count <= 1000 or count + len(entries) > 1000:
        raise ValueError("Invalid or excessive GIT_CONFIG_COUNT.")
    for key, value in entries:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)


def base_environment(cfg):
    env = dict(os.environ)
    for key in (*TOKEN_ENV, "GIT_CONFIG_PARAMETERS", "GIT_TRACE", "GIT_TRACE_CURL", "GIT_CURL_VERBOSE", "GIT_TRACE_PACKET", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF"):
        env.pop(key, None)
    env.update(DEVBOX_AGENT="1", GH_HOST="github.com", GH_CONFIG_DIR=str(root() / "gh"),
               GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false",
               SSH_ASKPASS="/bin/false", GIT_SSH_COMMAND="/bin/false", GIT_ALLOW_PROTOCOL="https",
               GIT_AUTHOR_NAME=cfg["login"], GIT_AUTHOR_EMAIL=cfg["email"],
               GIT_COMMITTER_NAME=cfg["login"], GIT_COMMITTER_EMAIL=cfg["email"])
    return env


def git_prefix(args):
    """Preserve Git's leading options, including chained -C, for repository discovery."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            if index + 1 >= len(args):
                raise ValueError("Missing Git global option argument.")
            if arg == "-c":
                key = args[index + 1].partition("=")[0].lower()
                if key.startswith(("credential.", "url.", "http.", "remote.", "protocol.", "include.", "includeif.")) or key == "core.sshcommand":
                    raise ValueError("Authentication-related Git -c overrides are unsupported in agent mode.")
            index += 2
        elif arg.startswith(("--git-dir=", "--work-tree=", "--namespace=")) or arg in (
                "--no-pager", "--paginate", "-p", "-P", "--bare", "--no-optional-locks",
                "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs"):
            index += 1
        elif arg.startswith("-") and arg not in ("--version", "--help", "-v", "-h"):
            raise ValueError("Unsupported Git global option in agent mode.")
        else:
            break
    return args[:index], args[index:]


def git_environment(cfg, binary, args, cwd):
    prefix, rest = git_prefix(args)
    env = base_environment(cfg)
    if not rest or rest[0] in ("--version", "--help", "-v", "-h", "version", "help", "init"):
        return env
    clone = rest[0] == "clone"
    if clone:
        candidates = [value for value in rest[1:] if REMOTE_RE.fullmatch(value)]
        if len(candidates) != 1:
            raise ValueError("Agent clone requires one explicit github.com SSH or HTTPS URL.")
        repo, urls = remote_repo(candidates[0]), tuple(candidates)
    else:
        repo, urls = origin_details(cwd, git=binary, prefix=prefix, env=env)
    env["DEVBOX_IDENTITY_REPO"] = repo
    env["GH_REPO"] = repo
    helper = "!" + " ".join(shlex.quote(str(v)) for v in (sys.executable, SCRIPT, "_credential"))
    # Reset configured helpers and HTTP authorization headers before installing our helper.
    keys = git_output(binary, [*prefix, "config", "--name-only", "--get-regexp",
                               r"^(credential(\..+)?\.(helper|usehttppath)|http(\..+)?\.extraheader)$"], cwd, env, optional=True)
    entries = [(key, "true" if key.lower().endswith(".usehttppath") else "") for key in dict.fromkeys(keys)]
    entries += [("credential.helper", ""), ("credential.https://github.com.helper", ""),
                ("credential.https://github.com.helper", helper),
                ("credential.https://github.com.useHttpPath", "true"),
                ("http.extraHeader", ""), ("http.followRedirects", "false")]
    for url in urls:
        if not url.startswith("https://"):
            # Keep owner/repo case and optional .git from the actual remote.
            canonical = re.sub(r"^(git@github\.com:|ssh://git@github\.com/)", "https://github.com/", url)
            entries += [("url." + canonical + ".insteadOf", url),
                        ("url." + canonical + ".pushInsteadOf", url)]
    append_config(env, entries)
    if clone:
        effective = git_output(binary, [*prefix, "ls-remote", "--get-url", urls[0]], cwd, env)
    else:
        effective = git_output(binary, [*prefix, "remote", "get-url", "--all", "origin"], cwd, env)
        effective += git_output(binary, [*prefix, "remote", "get-url", "--push", "--all", "origin"], cwd, env)
    if not effective or any(not url.startswith("https://github.com/") or remote_repo(url) != repo for url in effective):
        raise ValueError("Conflicting Git URL rewrite: cannot safely route origin through HTTPS.")
    return env


def gh_repo(args, cwd, cfg):
    targets = []
    for index, arg in enumerate(args):
        if arg in ("--hostname", "--host") or arg.startswith(("--hostname=", "--host=")):
            raise ValueError("Agent Identity is restricted to github.com; omit host overrides.")
        if arg in ("-R", "--repo"):
            if index + 1 >= len(args):
                raise ValueError("Missing GitHub repository argument.")
            targets.append(args[index + 1])
        elif arg.startswith("--repo="):
            targets.append(arg.split("=", 1)[1])
        elif arg.startswith("-R") and len(arg) > 2:
            targets.append(arg[2:])
    if args and args[0] == "api":
        for arg in args[1:]:
            match = re.fullmatch(r"/?repos/([\w.-]+/[\w.-]+)(?:[/?].*)?", arg, re.ASCII)
            if match:
                targets.append(match.group(1))
                break
    targets = [validate_repo(value.removeprefix("github.com/")) for value in targets]
    if len(set(targets)) > 1:
        raise ValueError("Conflicting GitHub repository arguments.")
    return targets[0] if targets else current_repo(cwd, git=cfg.get("git"))


def dispatch(name, binary, args, cwd):
    cfg = config()
    if name not in ("git", "gh") or cfg.get(name) != binary or not os.access(binary, os.X_OK):
        raise ValueError("Agent wrapper is outdated. Run devbox agent identity repair --yes.")
    if name == "git":
        env = git_environment(cfg, binary, args, cwd)
    else:
        env = base_environment(cfg)
        if args and args[0] == "auth":
            raise ValueError("gh auth is disabled in agent mode.")
        if args not in (["--version"], ["version"], ["--help"], ["help"]):
            repo = gh_repo(args, cwd, cfg)
            env.update(GH_TOKEN=token_for(repo), GH_REPO=repo, DEVBOX_IDENTITY_REPO=repo)
    os.execve(binary, [binary, *args], env)


def environment(cwd):
    """Deprecated compatibility for existing .envrc files; no static credentials."""
    cfg = config()
    if not all(row.endswith("Installed") for row in integration_status(cfg)[:2]):
        raise ValueError("Run devbox agent identity repair --yes before activation.")
    return "export DEVBOX_AGENT=1\nexport PATH=" + shlex.quote(str(wrapper_dir()) + os.pathsep + os.environ["PATH"])


def integration_test(repo=None, *, cwd=None):
    cfg = config()
    rows = integration_status(cfg)
    if not rows[-1].endswith("Valid"):
        return Diagnostic(False, "\n".join(rows) + "\nFAIL  Wrapper integration — run repair and verify PATH.")
    result = diagnose(repo, cwd=cwd)
    if not result.ok:
        return result
    # Test real dispatch through PATH using a temporary repo with an SSH origin.
    target = repo and validate_repo(repo)
    if not target:
        hint = preferred_repo(cwd) if cwd else None
        target = hint if hint in result.repositories else result.repositories[0]
    env = dict(os.environ, DEVBOX_AGENT="1")
    try:
        with tempfile.TemporaryDirectory(prefix="devbox-identity-test-") as directory:
            subprocess.run([cfg["git"], "init", "-q", directory], check=True, capture_output=True, timeout=10)
            subprocess.run([cfg["git"], "-C", directory, "remote", "add", "origin", "git@github.com:" + target + ".git"], check=True, capture_output=True, timeout=10)
            actual = git_output("git", ["-C", directory, "remote", "get-url", "origin"], directory, env)
            ident = git_output("git", ["-C", directory, "var", "GIT_AUTHOR_IDENT"], directory, env)
            if not actual or not actual[0].startswith("https://github.com/") or not ident or not ident[0].startswith(cfg["login"] + " <"):
                raise ValueError("Git wrapper did not apply HTTPS transport and bot author.")
            response = subprocess.run(["gh", "api", "repos/" + target, "--jq", ".full_name"], cwd=directory,
                                      env=env, capture_output=True, text=True, timeout=45)
            if response.returncode or response.stdout.strip().lower() != target:
                raise ValueError("GH wrapper repository API check failed.")
        return Diagnostic(True, result.report + "\nPASS  Git wrapper — SSH rewrite and author\nPASS  GH wrapper — repository API", result.repositories)
    except (ValueError, OSError, subprocess.SubprocessError):
        return Diagnostic(False, result.report + "\nFAIL  Wrapper runtime — check Git URL conflicts, PATH and permissions.", result.repositories)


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
    if args and args[0] in ("_gh", "_credential", "_dispatch"):
        try:
            if args[0] == "_dispatch" and len(args) >= 3:
                dispatch(args[1], args[2], args[3:], cwd)
            elif args[0] == "_gh":
                gh_exec(args[1:])
            elif len(args) == 2:
                credential(args[1])
            else:
                raise ValueError("Invalid credential operation.")
            return 0
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            # Never reveal tokens, API response bodies or credential protocol fields.
            if args[0] == "_credential":
                print("quit=1")
            reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else "Authentication or execution failed."
            print("Agent Identity: " + reason + " Run devbox agent identity test.", file=sys.stderr)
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
    sub.add_parser("env", help="Deprecated compatibility; use DEVBOX_AGENT=1")
    p = sub.add_parser("repair")
    p.add_argument("--yes", action="store_true")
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
            result = integration_test(opt.repo, cwd=cwd)
            print(result.report)
            return 0 if result.ok else 1
        elif opt.action == "env":
            print(environment(cwd))
        elif opt.action == "repair":
            if not opt.yes:
                print("Preview: reinstall Devbox-owned Git/GH wrappers. Add --yes to apply.")
                return 0
            print(repair())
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
