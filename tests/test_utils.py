"""Tests for airoh.utils: the pip tasks use the running interpreter."""
import shlex
import sys
from unittest.mock import MagicMock

from airoh.utils import install_local, setup_env_python


def test_setup_env_python_uses_running_interpreter(tmp_path):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("")
    c = MagicMock()
    setup_env_python.body(c, reqs=str(reqs))
    c.run.assert_called_once_with(
        f"{shlex.quote(sys.executable)} -m pip install -r {reqs}"
    )


def test_install_local_uses_running_interpreter(tmp_path):
    c = MagicMock()
    install_local.body(c, path=str(tmp_path))
    c.run.assert_called_once_with(
        f"{shlex.quote(sys.executable)} -m pip install -e {tmp_path}"
    )
