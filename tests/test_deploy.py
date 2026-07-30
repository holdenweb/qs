"""Tests for qs deploy logic.

The deploy() function orchestrates git, subprocess, ssh/scp, Jinja2
templating, and MongoDB lookups.  We mock all external boundaries and
verify the orchestration logic.
"""
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

from qs.deploy import (
    Remote,
    _build_tarball,
    _git_version,
    _project_names,
    _render_build_files,
    _ssh_options,
    deploy,
    deploy_cli,
)
from qs.models import App, Server


# ------------------------------------------------------------------
# deploy_cli() — argument handling
# ------------------------------------------------------------------
class TestDeployCli:

    def test_exits_with_usage_on_no_args(self):
        with patch.object(sys, "argv", ["deploy"]):
            with pytest.raises(SystemExit):
                deploy_cli()

    def test_exits_with_usage_on_too_many_args(self):
        with patch.object(sys, "argv", ["deploy", "app1", "app2"]):
            with pytest.raises(SystemExit):
                deploy_cli()

    def test_passes_single_arg_to_deploy(self):
        with patch.object(sys, "argv", ["deploy", "myapp"]):
            with patch("qs.deploy.deploy") as mock_deploy:
                deploy_cli()
                mock_deploy.assert_called_once_with("myapp")


# ------------------------------------------------------------------
# deploy() — version extraction from git tags
# ------------------------------------------------------------------
class TestDeployVersionExtraction:

    def test_exits_when_no_git_tag(self):
        """If HEAD has no tag, deploy must exit with a clear message."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="\n")
            with pytest.raises(SystemExit, match="Unable to find any tag"):
                deploy("myapp")

    def test_exits_when_tag_is_just_v(self):
        """A tag of exactly 'v' with nothing after it is also empty."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v\n")
            with pytest.raises(SystemExit, match="Unable to find any tag"):
                deploy("myapp")


# ------------------------------------------------------------------
# deploy() — database lookups
# ------------------------------------------------------------------
class TestDeployAppLookup:

    def test_exits_when_app_not_found(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v1.0.0\n")
            with pytest.raises(SystemExit, match="not found"):
                deploy("nonexistent-app")

    def test_exits_when_app_has_no_port(self):
        App(id=uuid.uuid4(), name="no-port-app", port=None).save()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v1.0.0\n")
            with pytest.raises(SystemExit, match="no port"):
                deploy("no-port-app")

    def test_exits_when_server_not_found(self):
        App(
            id=uuid.uuid4(), name="orphan-app",
            port=8080, server=uuid.uuid4(),
        ).save()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v1.0.0\n")
            with pytest.raises(SystemExit, match="no server"):
                deploy("orphan-app")


# ------------------------------------------------------------------
# deploy() — version agreement between git and uv
# ------------------------------------------------------------------
class TestDeployVersionAgreement:

    def test_exits_when_uv_and_git_disagree(self):
        server_id = uuid.uuid4()
        App(id=uuid.uuid4(), name="myapp", port=8080, server=server_id).save()
        Server(id=server_id, hostname="test.example.com").save()

        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote"):
            mock_run.side_effect = [
                MagicMock(stdout="v1.0.0\n"),         # git tag
                MagicMock(stdout="myapp 2.0.0\n"),    # uv version (mismatch!)
            ]
            with pytest.raises(SystemExit, match="disagree on version"):
                deploy("myapp")


# ------------------------------------------------------------------
# deploy() — guards the destructive remote wipe
# ------------------------------------------------------------------
class TestDeployRemoteDirGuard:

    @pytest.fixture(autouse=True)
    def _workdir(self, tmp_path, monkeypatch):
        """Run in a temp dir so the local template files deploy() writes
        before the guard check don't land in the project root."""
        monkeypatch.chdir(tmp_path)

    def test_exits_when_remote_app_dir_missing(self):
        """If the target apps/<name> dir is absent, deploy must abort
        before running the destructive `rm -rf` block."""
        server_id = uuid.uuid4()
        App(id=uuid.uuid4(), name="myapp", port=8080, server=server_id).save()
        Server(id=server_id, hostname="deploy.example.com").save()

        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote") as MockRemote, \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi"):
            mock_run.side_effect = [
                MagicMock(stdout="v1.0.0\n"),
                MagicMock(stdout="myapp 1.0.0\n"),
            ]
            mock_remote = MagicMock()
            MockRemote.return_value = mock_remote
            # `test -d apps/myapp` reports failure (dir does not exist).
            mock_remote.run.return_value.ok = False

            with pytest.raises(SystemExit, match="not found"):
                deploy("myapp")

            # The destructive wipe must never have been attempted.
            remote_cmds = [str(c) for c in mock_remote.run.call_args_list]
            assert not any("rm -rf" in c for c in remote_cmds)


# ------------------------------------------------------------------
# deploy() — happy-path integration (everything mocked)
#
# We use tmp_path + monkeypatch.chdir so that the template files
# deploy() writes land in a temp directory rather than cwd, and we
# do NOT mock builtins.open (which would break Jinja2 template loading).
# ------------------------------------------------------------------
class TestDeployHappyPath:

    @pytest.fixture(autouse=True)
    def _workdir(self, tmp_path, monkeypatch):
        """Run each test in a temporary directory."""
        monkeypatch.chdir(tmp_path)
        self.tmp = tmp_path

    def _setup_db(self):
        server_id = uuid.uuid4()
        App(id=uuid.uuid4(), name="myapp", port=8080, server=server_id).save()
        Server(id=server_id, hostname="deploy.example.com").save()

    def _make_subprocess_side_effects(self):
        return [
            MagicMock(stdout="v1.0.0\n"),         # git tag
            MagicMock(stdout="myapp 1.0.0\n"),    # uv version
        ]

    def test_connects_to_correct_server(self):
        self._setup_db()
        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote") as MockRemote, \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi"):
            mock_run.side_effect = self._make_subprocess_side_effects()
            MockRemote.return_value = MagicMock()

            deploy("myapp")

            MockRemote.assert_called_once()
            hostname = MockRemote.call_args.args[0]
            assert hostname == "deploy.example.com"
            # SSH user comes from QS_SSH_USER; unset means "let ssh decide".
            from qs.deploy import SSH_USER
            assert MockRemote.call_args.kwargs["user"] == SSH_USER

    def test_creates_wsgi_with_module_name(self):
        self._setup_db()
        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote"), \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi") as mock_wsgi:
            mock_run.side_effect = self._make_subprocess_side_effects()

            deploy("myapp")

            mock_wsgi.assert_called_once()
            kwargs = mock_wsgi.call_args.kwargs
            assert kwargs["name"] == "myapp"
            assert kwargs["port"] == 8080

    def test_hyphenated_project_converts_to_underscore_for_module(self):
        """Project 'my-app' should produce module name 'my_app'."""
        server_id = uuid.uuid4()
        App(id=uuid.uuid4(), name="my-app", port=9090, server=server_id).save()
        Server(id=server_id, hostname="deploy.example.com").save()

        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote"), \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi") as mock_wsgi:
            mock_run.side_effect = [
                MagicMock(stdout="v1.0.0\n"),
                MagicMock(stdout="my-app 1.0.0\n"),
            ]

            deploy("my-app")

            mock_wsgi.assert_called_once()
            kwargs = mock_wsgi.call_args.kwargs
            assert kwargs["name"] == "my_app"
            assert kwargs["port"] == 9090

    def test_uploads_tarball(self):
        self._setup_db()
        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote") as MockRemote, \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi"):
            mock_run.side_effect = self._make_subprocess_side_effects()
            mock_remote = MagicMock()
            MockRemote.return_value = mock_remote

            deploy("myapp")

            mock_remote.put.assert_called_once()
            local_path, remote_path = mock_remote.put.call_args.args
            # The tarball is built in a temp dir; only its name is fixed.
            assert str(local_path).endswith("myapp-1.0.0.tgz")
            assert remote_path == "apps/myapp/dist/myapp-1.0.0.tgz"

    def test_runs_remote_deployment_commands(self):
        self._setup_db()
        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote") as MockRemote, \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi"):
            mock_run.side_effect = self._make_subprocess_side_effects()
            mock_remote = MagicMock()
            MockRemote.return_value = mock_remote

            deploy("myapp")

            remote_cmds = [str(c) for c in mock_remote.run.call_args_list]
            # Key deployment steps must be present
            assert any("stop" in c for c in remote_cmds)
            assert any("uv sync" in c for c in remote_cmds)
            assert any("start" in c for c in remote_cmds)

    def test_does_not_pollute_working_directory(self):
        """Generated files must land in a temp build dir, never the cwd."""
        self._setup_db()
        with patch("subprocess.run") as mock_run, \
             patch("qs.deploy.Remote"), \
             patch("qs.deploy._local"), \
             patch("qs.deploy.create_wsgi"):
            mock_run.side_effect = self._make_subprocess_side_effects()

            deploy("myapp")

        leftovers = {f.name for f in self.tmp.iterdir()}
        assert not ({"kill", "start", "stop", "uwsgi.ini", "wsgi.py",
                     "version.txt"} & leftovers)


# ------------------------------------------------------------------
# Extracted helpers — unit tested directly
# ------------------------------------------------------------------
class TestGitVersion:

    def test_strips_leading_v(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v1.2.3\n")
            assert _git_version() == "1.2.3"

    def test_exits_when_no_tag(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="\n")
            with pytest.raises(SystemExit, match="Unable to find any tag"):
                _git_version()

    def test_exits_when_bare_v_tag(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v\n")
            with pytest.raises(SystemExit, match="Unable to find any tag"):
                _git_version()

    def test_exits_when_multiple_tags(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="v1.0.0\nv2.0.0\n")
            with pytest.raises(SystemExit, match="multiple tags"):
                _git_version()

    def test_accepts_tag_without_v_prefix(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="1.2.3\n")
            assert _git_version() == "1.2.3"


class TestProjectNames:

    def test_returns_project_and_module_names(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="my-app 1.0.0\n")
            assert _project_names("1.0.0") == ("my-app", "my_app")

    def test_exits_on_version_mismatch(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="my-app 2.0.0\n")
            with pytest.raises(SystemExit, match="disagree on version"):
                _project_names("1.0.0")


class TestRenderBuildFiles:

    def test_renders_scripts_and_wsgi_into_build_dir(self, tmp_path):
        app = App(id=uuid.uuid4(), name="myapp", port=8080, server=uuid.uuid4())
        _render_build_files(tmp_path, app, "1.0.0", "myapp", "/home/deployer")

        for name in ("kill", "start", "stop", "uwsgi.ini", "wsgi.py"):
            assert (tmp_path / name).exists()
        uwsgi = (tmp_path / "uwsgi.ini").read_text()
        # The uwsgi config must carry the app's port and the given home dir.
        assert "8080" in uwsgi
        assert "/home/deployer" in uwsgi
        # wsgi.py imports from the module name.
        assert "from myapp import" in (tmp_path / "wsgi.py").read_text()


class TestSshOptions:

    def test_no_key_pinned_by_default(self):
        """Without QS_SSH_KEY we pass no -i, so ssh picks the identity itself
        (agent, keychain, and every ssh-config IdentityFile in turn)."""
        with patch("qs.deploy.SSH_KEY", None):
            assert "-i" not in _ssh_options()

    def test_always_sets_connect_timeout(self):
        with patch("qs.deploy.SSH_KEY", None):
            opts = _ssh_options()
        assert "-o" in opts
        assert any(o.startswith("ConnectTimeout=") for o in opts)

    def test_pins_key_when_configured(self):
        with patch("qs.deploy.SSH_KEY", "~/.ssh/deploy_key"):
            opts = _ssh_options()
        assert "-i" in opts
        # The path is expanded so ssh doesn't receive a literal '~'.
        key = opts[opts.index("-i") + 1]
        assert key.endswith("/.ssh/deploy_key")
        assert "~" not in key


class TestRemote:
    """The ssh/scp wrapper builds the argv we expect."""

    def test_target_omits_user_when_unset(self):
        assert Remote("host.example.com").target == "host.example.com"

    def test_target_includes_user_when_set(self):
        assert Remote("host.example.com", user="bob").target == "bob@host.example.com"

    def test_run_invokes_ssh_with_command(self):
        r = Remote("host.example.com", user="bob")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            r.run("echo hi", hide=True)
        argv = mock_run.call_args.args[0]
        assert argv[0] == "ssh"
        assert argv[-2:] == ["bob@host.example.com", "echo hi"]

    def test_cd_prefixes_command_and_restores(self):
        r = Remote("host.example.com")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            with r.cd("apps/my app"):
                r.run("ls", hide=True)
            inside = mock_run.call_args.args[0][-1]
            r.run("ls", hide=True)
            outside = mock_run.call_args.args[0][-1]
        # The directory is quoted, and the prefix does not leak past the block.
        assert inside == "cd 'apps/my app' && ls"
        assert outside == "ls"

    def test_run_exits_on_failure_unless_warned(self):
        r = Remote("host.example.com")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="")
            with pytest.raises(SystemExit, match="Remote command failed"):
                r.run("false", hide=True)

    def test_run_returns_result_when_warned(self):
        r = Remote("host.example.com")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="")
            result = r.run("false", warn=True, hide=True)
        assert not result.ok
        assert result.exited == 1

    def test_put_invokes_scp_to_remote_path(self):
        r = Remote("host.example.com", user="bob")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            r.put("/tmp/app.tgz", "apps/x/dist/app.tgz")
        argv = mock_run.call_args.args[0]
        assert argv[0] == "scp"
        assert argv[-2:] == ["/tmp/app.tgz", "bob@host.example.com:apps/x/dist/app.tgz"]

    def test_put_exits_on_failure(self):
        r = Remote("host.example.com")
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1)
            with pytest.raises(SystemExit, match="Failed to copy"):
                r.put("/tmp/app.tgz", "dest.tgz")


class TestBuildTarball:

    def test_bundles_generated_and_project_files(self, tmp_path):
        with patch("qs.deploy._local") as mock_local:
            tarball = _build_tarball(tmp_path, "myapp", "1.0.0")

        assert str(tarball).endswith("myapp-1.0.0.tgz")
        cmd = mock_local.call_args.args[0]
        # Generated files are pulled from the build dir, project files from cwd.
        assert f"-C {tmp_path}" in cmd
        assert "wsgi.py" in cmd and "uwsgi.ini" in cmd
        assert "src" in cmd and "pyproject.toml" in cmd
