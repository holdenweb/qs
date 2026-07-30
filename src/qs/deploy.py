"""
deploy.py: Build and deploy a versioned application to Opalstack.
"""
import logging
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from jinja2 import Environment, PackageLoader

from .create_wsgi import create_wsgi
from .models import App, Server, connect_db
from .version import __version__

logging.basicConfig(level=logging.INFO)

# Configuration via environment variables.
# When QS_SSH_USER is unset we name the host alone, so `ssh` resolves the login
# from ~/.ssh/config (falling back to the local username) rather than having us
# force one and silently override an ssh-config `User` directive.
SSH_USER = os.environ.get("QS_SSH_USER")
# An explicit private key file is optional; unset means "let ssh decide", which
# picks up the agent, the macOS keychain, and every IdentityFile in ssh-config.
SSH_KEY = os.environ.get("QS_SSH_KEY")
# Fail rather than hang if the server is unreachable.
SSH_CONNECT_TIMEOUT = os.environ.get("QS_SSH_CONNECT_TIMEOUT", "15")


def _ssh_options() -> list[str]:
    """Common options for both ssh and scp invocations."""
    opts = ["-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}"]
    if SSH_KEY:
        opts += ["-i", os.path.expanduser(SSH_KEY)]
    return opts


def _local(command: str) -> None:
    """Run a shell command locally, aborting if it fails."""
    result = subprocess.run(command, shell=True)
    if result.returncode != 0:
        sys.exit(f"Local command failed ({result.returncode}): {command}")


class _Result:
    """The outcome of a remote command, mirroring the bits of Fabric's
    Result object that this module actually used."""

    def __init__(self, exited: int, stdout: str = "", stderr: str = ""):
        self.exited = exited
        self.stdout = stdout
        self.stderr = stderr

    @property
    def ok(self) -> bool:
        return self.exited == 0


class Remote:
    """Run commands and copy files to a server using the system ssh and scp.

    Delegating to OpenSSH rather than a Python SSH implementation means the
    whole of the user's normal SSH setup applies for free: the agent, the
    macOS keychain, ProxyJump, and trying each IdentityFile in turn instead
    of failing on the first encrypted one.
    """

    def __init__(self, hostname: str, user: str | None = None):
        self.hostname = hostname
        self.user = user
        self._cwd: str | None = None

    @property
    def target(self) -> str:
        """The ssh destination, omitting the user unless one is configured."""
        return f"{self.user}@{self.hostname}" if self.user else self.hostname

    @contextmanager
    def cd(self, path: str):
        """Run commands issued inside this block from ``path``.

        Each ssh invocation is its own shell, so the directory is re-entered
        per command rather than persisting like an interactive `cd`.
        """
        previous = self._cwd
        self._cwd = path
        try:
            yield
        finally:
            self._cwd = previous

    def run(self, command: str, warn: bool = False, hide: bool = False) -> _Result:
        """Run ``command`` on the server.

        With ``hide`` the output is captured and returned; otherwise it is left
        attached to our own streams so the user sees progress as it happens.
        Unless ``warn`` is set, a non-zero exit aborts the deployment.
        """
        if self._cwd is not None:
            command = f"cd {shlex.quote(self._cwd)} && {command}"
        argv = ["ssh", *_ssh_options(), self.target, command]
        if hide:
            proc = subprocess.run(argv, capture_output=True, text=True)
            result = _Result(proc.returncode, proc.stdout, proc.stderr)
        else:
            proc = subprocess.run(argv)
            result = _Result(proc.returncode)
        if not warn and not result.ok:
            sys.exit(f"Remote command failed ({result.exited}) "
                     f"on {self.hostname}: {command}")
        return result

    def put(self, local_path, remote_path: str) -> None:
        """Copy a local file to ``remote_path`` on the server."""
        argv = ["scp", *_ssh_options(), str(local_path),
                f"{self.target}:{remote_path}"]
        proc = subprocess.run(argv)
        if proc.returncode != 0:
            sys.exit(f"Failed to copy {local_path} to "
                     f"{self.hostname}:{remote_path} (scp exit {proc.returncode})")


# Scripts rendered locally from templates and shipped to the server.
RENDERED_TEMPLATES = ("kill", "start", "stop", "uwsgi.ini")
# Everything bundled into the deployment tarball, at its root. The generated
# files come from the build directory; the project files from the cwd.
GENERATED_FILES = ("kill", "stop", "start", "uwsgi.ini", "wsgi.py")
PROJECT_FILES = ("src", "pyproject.toml", "README.md")


def _git_version() -> str:
    """Return the release tag on HEAD with its leading ``v`` stripped.

    Exits if HEAD carries no tag, or if it carries more than one (in which
    case we can't tell which version is meant).
    """
    result = subprocess.run(
        ["git", "tag", "--points-at", "HEAD"],
        capture_output=True, text=True,
    )
    tags = result.stdout.split()
    if not tags:
        sys.exit("Unable to find any tag for current commit")
    if len(tags) > 1:
        sys.exit(f"HEAD has multiple tags ({', '.join(tags)}); "
                 "tag the commit with a single version to deploy it")
    tag = tags[0]
    version = tag.lstrip("abcdefghijklmnopqrstuvwxyz")
    if not version:
        sys.exit("Unable to find any tag for current commit")
    return version


def _get_app(app_name: str) -> App:
    """Fetch the app record, exiting with guidance if it is unusable."""
    try:
        app = App.objects.get(name=app_name)
    except App.DoesNotExist:
        sys.exit(f"Application {app_name!r} not found: do you need to run opalsync?")
    if not app.port:
        sys.exit("App has no port number: do you need to run opalsync?")
    return app


def _get_server(app: App, app_name: str) -> Server:
    """Fetch the server the app is hosted on, or exit."""
    try:
        return Server.objects.get(id=app.server)
    except Server.DoesNotExist:
        sys.exit(f"App {app_name} has no server: cannot proceed.")


def _project_names(version: str) -> tuple[str, str]:
    """Return ``(project_name, module_name)``, checking uv agrees with git.

    The module name is the project name with hyphens turned into
    underscores so that it can be imported.
    """
    proj_name, uv_version = subprocess.run(
        ["uv", "version"], capture_output=True, text=True,
    ).stdout.split()
    if uv_version != version:
        sys.exit(f"`uv version` ({uv_version}) and `git tag` ({version}) "
                 "disagree on version")
    return proj_name, proj_name.replace("-", "_")


def _render_build_files(build_dir: Path, app: App, version: str,
                        mod_name: str, home_dir: str) -> None:
    """Render the start/stop/kill/uwsgi scripts and wsgi.py into build_dir."""
    jenv = Environment(loader=PackageLoader("qs", "templates"), autoescape=False)
    for filename in RENDERED_TEMPLATES:
        content = jenv.get_template(filename).render(
            PROJECT=app.name, PORT_NO=app.port, VERSION=version,
            HOME_DIR=home_dir,
        )
        (build_dir / filename).write_text(content)
    create_wsgi(name=mod_name, port=app.port, path=build_dir / "wsgi.py")


def _build_tarball(build_dir: Path, proj_name: str, version: str) -> Path:
    """Bundle the generated files (from build_dir) and the project files
    (from the current directory) into a single tarball inside build_dir.

    ``gtar -C`` switches directory for the file arguments that follow, so
    the two sets are pulled from different locations yet all land at the
    archive root, exactly as the server expects on extraction.
    """
    tarball = build_dir / f"{proj_name}-{version}.tgz"
    generated = " ".join(GENERATED_FILES)
    project = " ".join(PROJECT_FILES)
    _local(
        f"(gtar cf {tarball} --no-xattrs "
        f"-C {build_dir} {generated} "
        f"-C {os.getcwd()} {project})"
    )
    return tarball


def _install_remote(r: Remote, app: App, server: Server, proj_name: str,
                    version: str, tarball: Path) -> None:
    """Wipe and reinstall the app on the server, then start it."""
    # Confirm the target directory exists before running anything
    # destructive in it: a missing or renamed app dir must abort loudly
    # rather than letting `rm -rf` run in an unexpected working directory.
    app_dir = f"apps/{app.name}"
    if not r.run(f"test -d {shlex.quote(app_dir)}", warn=True, hide=True).ok:
        sys.exit(f"Remote app directory {app_dir!r} not found on {server.hostname}: "
                 "cannot deploy.")

    # Stop and wipe any existing app, then recreate the skeleton.
    # XXX Note that these should really be app-specfic.
    #     Back when the app saved its own versions things
    #     were different! Unlikely to hurt in the meantime.
    with r.cd(app_dir):
        r.run("if [ -e stop ] ; then ./stop || echo 'No stop file' ; fi")
        r.run("rm -rf .venv *")
        r.run("mkdir -p dist tmp")
    r.put(tarball, f"{app_dir}/dist/{proj_name}-{version}.tgz")

    # Now install it server-side!
    with r.cd(app_dir):
        r.run(f"tar xvf dist/{proj_name}-{version}.tgz")
        r.run("chmod +x start stop kill")
        r.run("uv sync")
        r.run(f"if [ -e ~/envs/{proj_name} ] ; then "
              f"(cp ~/envs/{proj_name} .env && "
              f"echo >&2 'Env file for project {proj_name} copied'); "
              f"else echo >&2 'No env file for project {proj_name}' ; fi")
        r.run("./start")


def deploy(app_name: str):
    """
    Identify the tag for the current commit and deploy it to the server.

    This was relatively easy when only using one server, but now we need to
    deal with multiple servers.
    """
    connect_db()

    version = _git_version()
    app = _get_app(app_name)
    server = _get_server(app, app_name)
    proj_name, mod_name = _project_names(version)

    # Commands and file transfers go through the system ssh/scp.
    r = Remote(server.hostname, user=SSH_USER)
    print(f"qs{__version__} delivering {app_name} v{version} to server {server.hostname}")

    # Ask the server for the real home directory rather than assuming
    # /home/<user>; the deployment scripts are rendered with paths under it.
    home_dir = r.run("echo $HOME", hide=True).stdout.strip()
    if not home_dir:
        sys.exit(f"Could not determine the home directory on {server.hostname}: "
                 "cannot deploy.")

    # Render and bundle everything under a throwaway build directory so the
    # project root is never polluted with generated deployment files.
    with tempfile.TemporaryDirectory() as tmp:
        build_dir = Path(tmp)
        _render_build_files(build_dir, app, version, mod_name, home_dir)
        tarball = _build_tarball(build_dir, proj_name, version)
        _install_remote(r, app, server, proj_name, version, tarball)


def deploy_cli():
    args = sys.argv[1:]
    if len(args) != 1:
        sys.exit(f"""\
Usage: {os.path.basename(sys.argv[0])} appname

This delivers the currently checked-out version of the current directory's
application to the named Opalstack app using its version number as
identification.""")
    app_name = args[0]
    deploy(app_name)

if __name__ == '__main__':
    deploy_cli()
