from __future__ import annotations

import json

import pytest

from shamsu.llm.manager import LLMManager
from shamsu.runtime.models import (
    SPECIALIST_MODELS,
    allowed_model_names,
    is_allowed_model,
    model_for_role,
    required_model_names,
)
from shamsu.runtime.ollama import (
    RuntimeStatus,
    ensure_model_available,
    find_ollama_executable,
    list_installed_models,
    parse_ollama_list,
    pull_model,
    pull_model_streaming,
    status_text,
    write_runtime_config,
)

# The DEFAULT tier's thinking anchor, read from the cookbook rather than
# hardcoded: swapping the anchor (qwen3:8b -> qwen3.5:9b-q4_K_M, 2026-08-18)
# broke 17 tests that had the old name baked in. The behaviour under test is
# "the anchor is required/allowed/routed to", never "it is called qwen3:8b".
from shamsu.runtime.models import ModelTier, TIER_MODEL_SPECS

ANCHOR = TIER_MODEL_SPECS[ModelTier.DEFAULT][0].name


def test_llm_manager_accepts_local_urls():
    assert LLMManager("http://localhost:11434").base_url == "http://localhost:11434"
    assert LLMManager("http://127.0.0.1:11434").base_url == "http://127.0.0.1:11434"
    assert LLMManager("http://[::1]:11434").base_url == "http://[::1]:11434"


def test_llm_manager_rejects_remote_urls():
    with pytest.raises(ValueError, match="not explicitly configured"):
        LLMManager("https://api.example.com")


def test_only_one_model_is_required_by_default():
    """The point of the single-model default: one model to pull and keep resident."""
    assert required_model_names() == [ANCHOR]


def test_multi_model_mode_requires_both_anchors(monkeypatch):
    monkeypatch.setenv("SHAMSU_MULTI_MODEL_MODE", "1")
    required = required_model_names()

    assert required == [ANCHOR, "qwen2.5-coder:7b-instruct"]
    # SPECIALIST_MODELS is the back-compat static snapshot of the two-anchor
    # default-tier layout, so it is only meaningful in this mode.
    assert SPECIALIST_MODELS["coder"] in required
    assert SPECIALIST_MODELS["bugfix"] == SPECIALIST_MODELS["coder"]
    assert SPECIALIST_MODELS["reviewer"] == SPECIALIST_MODELS["router"]


def test_single_model_mode_routes_all_roles_to_thinking_anchor(monkeypatch):
    monkeypatch.setenv("SHAMSU_SINGLE_MODEL_MODE", "1")

    # Single-model mode collapses every role onto the tier's thinking anchor,
    # which is Qwen3 8B on the default tier.
    assert required_model_names() == [ANCHOR]
    assert model_for_role("coder") == ANCHOR
    assert model_for_role("bugfix") == ANCHOR


def test_model_cookbook_allows_anchor_models_across_all_tiers():
    # is_allowed_model()/allowed_model_names() cover every tier's models (not
    # just the currently-active one) so a workspace that tried more than one
    # tier never gets an "off-cookbook" false alarm for a model it legitimately
    # pulled under a different tier.
    allowed = allowed_model_names()
    assert "deepseek-r1:7b" in allowed
    assert ANCHOR in allowed
    assert "gemma3:4b" in allowed
    assert "qwen2.5-coder:7b-instruct" in allowed
    assert "qwen2.5:3b-instruct" in allowed
    assert "qwen2.5-coder:3b-instruct" in allowed
    assert "mistral-nemo:12b" in allowed
    assert "qwen2.5-coder:14b" in allowed
    assert is_allowed_model("deepseek-r1:7b") is True
    assert is_allowed_model(ANCHOR) is True
    assert is_allowed_model("mistral:7b-instruct-q4_K_M") is False


def test_find_ollama_executable_uses_known_paths_when_path_lookup_misses(monkeypatch, tmp_path):
    exe = tmp_path / "ollama.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr("shamsu.runtime.ollama.shutil.which", lambda _name: None)

    assert find_ollama_executable(extra_paths=[exe]) == exe.resolve()


def test_parse_ollama_list_extracts_model_names():
    output = """NAME                                      ID              SIZE      MODIFIED
phi3:mini                                abc123          2.2 GB    1 hour ago
qwen2.5-coder:7b-instruct         def456          4.7 GB    2 hours ago
"""

    assert parse_ollama_list(output) == [
        "phi3:mini",
        "qwen2.5-coder:7b-instruct",
    ]


def test_ollama_list_uses_utf8_replacement_decoding(monkeypatch, tmp_path):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return type("Completed", (), {"returncode": 0, "stdout": "NAME ID SIZE\nphi3:mini latest 1 GB\n"})()

    monkeypatch.setattr("shamsu.runtime.ollama.subprocess.run", fake_run)

    assert list_installed_models(tmp_path / "ollama.exe") == ["phi3:mini"]
    kwargs = calls[0][1]
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["env"]["PYTHONUTF8"] == "1"


def test_ollama_pull_uses_utf8_replacement_decoding(monkeypatch, tmp_path):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return type("Completed", (), {"returncode": 0, "stdout": "pulled ✓", "stderr": ""})()

    monkeypatch.setattr("shamsu.runtime.ollama.subprocess.run", fake_run)

    code, stdout, stderr = pull_model(tmp_path / "ollama.exe", ANCHOR)

    assert code == 0
    assert stdout == "pulled ✓"
    assert stderr == ""
    kwargs = calls[0][1]
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["env"]["PYTHONUTF8"] == "1"


def test_ollama_pull_refuses_off_cookbook_model(tmp_path):
    code, _stdout, stderr = pull_model(tmp_path / "ollama.exe", "mistral:7b-instruct-q4_K_M")

    assert code == 2
    assert "cookbook" in stderr


def test_streaming_pull_reports_progress_chunks(monkeypatch, tmp_path):
    class FakeStdout:
        def __init__(self) -> None:
            self.chunks = iter(["a", "b", ""])

        def read(self, _size: int) -> str:
            return next(self.chunks)

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self) -> int:
            return 0

    calls = []

    def fake_popen(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    chunks = []
    monkeypatch.setattr("shamsu.runtime.ollama.subprocess.Popen", fake_popen)

    assert pull_model_streaming(tmp_path / "ollama.exe", ANCHOR, chunks.append) == 0
    assert chunks == ["a", "b"]
    kwargs = calls[0][1]
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["env"]["PYTHONUTF8"] == "1"


def test_streaming_pull_refuses_off_cookbook_model(tmp_path):
    chunks: list[str] = []

    code = pull_model_streaming(tmp_path / "ollama.exe", "mistral:7b-instruct-q4_K_M", chunks.append)

    assert code == 2
    assert "cookbook" in chunks[0]


def test_ensure_model_available_skips_pull_when_already_installed(monkeypatch, tmp_path):
    pull_calls = []
    monkeypatch.setattr(
        "shamsu.runtime.ollama.list_installed_models", lambda _path: [ANCHOR]
    )
    monkeypatch.setattr(
        "shamsu.runtime.ollama.pull_model_streaming",
        lambda *args, **kwargs: pull_calls.append(args) or 0,
    )

    assert ensure_model_available(tmp_path / "ollama.exe", ANCHOR) is True
    assert pull_calls == []


def test_ensure_model_available_pulls_when_missing(monkeypatch, tmp_path):
    pull_calls = []

    def fake_list(_path):
        return [ANCHOR] if pull_calls else []

    def fake_pull(_path, model_name, _progress_callback=None):
        pull_calls.append(model_name)
        return 0

    monkeypatch.setattr("shamsu.runtime.ollama.list_installed_models", fake_list)
    monkeypatch.setattr("shamsu.runtime.ollama.pull_model_streaming", fake_pull)

    assert ensure_model_available(tmp_path / "ollama.exe", ANCHOR) is True
    assert pull_calls == [ANCHOR]


def test_ensure_model_available_returns_false_when_pull_fails(monkeypatch, tmp_path):
    monkeypatch.setattr("shamsu.runtime.ollama.list_installed_models", lambda _path: [])
    monkeypatch.setattr(
        "shamsu.runtime.ollama.pull_model_streaming", lambda *args, **kwargs: 1
    )

    assert ensure_model_available(tmp_path / "ollama.exe", ANCHOR) is False


def test_ensure_model_available_refuses_off_cookbook_model(tmp_path):
    chunks: list[str] = []

    assert ensure_model_available(
        tmp_path / "ollama.exe",
        "deepseek-coder:6.7b-instruct-q4_K_M",
        chunks.append,
    ) is False
    assert "cookbook" in chunks[0]


def test_ensure_model_available_forwards_progress_chunks(monkeypatch, tmp_path):
    chunks = []

    def fake_pull(_path, _model_name, progress_callback=None):
        if progress_callback:
            progress_callback("chunk")
        return 0

    monkeypatch.setattr("shamsu.runtime.ollama.list_installed_models", lambda _path: [])
    monkeypatch.setattr("shamsu.runtime.ollama.pull_model_streaming", fake_pull)

    ensure_model_available(tmp_path / "ollama.exe", ANCHOR, chunks.append)

    assert chunks == ["chunk"]


def test_no_window_flags_is_zero_off_windows(monkeypatch):
    from shamsu.runtime import ollama

    monkeypatch.setattr(ollama.sys, "platform", "linux")
    assert ollama._no_window_flags() == 0


def test_no_window_flags_hides_console_on_windows(monkeypatch):
    from shamsu.runtime import ollama

    monkeypatch.setattr(ollama.sys, "platform", "win32")
    # CREATE_NO_WINDOW is a Windows-only attribute; getattr keeps this portable
    # if the suite is ever run on a non-Windows host.
    expected = getattr(ollama.subprocess, "CREATE_NO_WINDOW", 0)
    if expected:
        assert ollama._no_window_flags() == expected


def test_ollama_list_command_hides_console_window(monkeypatch, tmp_path):
    from shamsu.runtime import ollama

    calls = []

    def fake_run(*args, **kwargs):
        calls.append(kwargs)
        return type("Completed", (), {"returncode": 0, "stdout": "NAME\nphi3:mini x\n"})()

    monkeypatch.setattr("shamsu.runtime.ollama.subprocess.run", fake_run)

    list_installed_models(tmp_path / "ollama.exe")

    assert calls[0]["creationflags"] == ollama._no_window_flags()


def test_streaming_pull_hides_console_window(monkeypatch, tmp_path):
    from shamsu.runtime import ollama

    class FakeStdout:
        def read(self, _size: int) -> str:
            return ""

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self) -> int:
            return 0

    calls = []

    def fake_popen(*args, **kwargs):
        calls.append(kwargs)
        return FakeProcess()

    monkeypatch.setattr("shamsu.runtime.ollama.subprocess.Popen", fake_popen)

    pull_model_streaming(tmp_path / "ollama.exe", ANCHOR)

    assert calls[0]["creationflags"] == ollama._no_window_flags()


def test_status_text_is_friendly_for_missing_runtime():
    status = RuntimeStatus(missing_models=required_model_names())

    assert "Ollama not found" in status_text(status)
    assert "models repair" in status_text(status)


def test_write_runtime_config_stays_inside_repo_shamsu_dir(tmp_path):
    status = RuntimeStatus(
        ollama_path=str(tmp_path / "ollama"),
        server_running=True,
        installed_models=required_model_names(),
        missing_models=[],
    )

    config_path = write_runtime_config(tmp_path, status)
    data = json.loads(config_path.read_text(encoding="utf-8"))

    assert config_path == tmp_path / ".shamsu" / "runtime.json"
    assert data["local_only"] is True
    assert data["base_url"] == "http://localhost:11434"
