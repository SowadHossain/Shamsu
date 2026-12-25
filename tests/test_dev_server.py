from __future__ import annotations


from shamsu.tools.dev_server import is_dev_server_command


def test_npm_run_dev_is_detected_as_long_running():
    assert is_dev_server_command("npm run dev")


def test_workspace_npm_run_dev_is_detected_as_long_running():
    assert is_dev_server_command("npm --workspace client run dev")
