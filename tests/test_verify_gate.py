"""Tests for the verify gate (shamsu/verify/gate.py) and its honesty wiring into
the autonomous chat loop. The gate's contract: never report success unless the
change was verified, or is explicitly unverifiable."""

from __future__ import annotations

import json
from pathlib import Path


from shamsu.verify.gate import (
    VerifyOutcome,
    build_verification_plan,
    verify_and_repair,
)


class _FakeRunner:
    """Records commands and returns scripted (exit, out, err) tuples."""

    def __init__(self, *results: tuple[int, str, str]) -> None:
        self._results = list(results)
        self.calls: list[tuple[str, Path]] = []

    def run(self, command: str, cwd: Path) -> tuple[int, str, str]:
        self.calls.append((command, cwd))
        return self._results.pop(0) if self._results else (0, "", "")


# ---------------------------------------------------------------------------
# command selection
# ---------------------------------------------------------------------------


def test_node_plan_orders_build_test_and_optional_lint(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "build": "vite build",
                    "test": "vitest",
                    "lint": "eslint .",
                }
            }
        ),
        encoding="utf-8",
    )

    plan = build_verification_plan(
        tmp_path,
        ["package.json", "src/App.tsx"],
        lightweight=False,
        acceptance_commands=["node scripts/status.mjs"],
    )

    assert [step.stage for step in plan.steps] == [
        "setup",
        "build",
        "test",
        "lint",
        "acceptance",
    ]
    assert [step.command for step in plan.steps] == [
        "npm install",
        "npm run build",
        "npm test -- --run",
        "npm run lint",
        "node scripts/status.mjs",
    ]
    assert plan.steps[3].required is False
    assert all(step.cwd == tmp_path for step in plan.steps)


def test_node_placeholder_test_script_is_not_a_gate(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "build": "tsc",
                    "test": 'echo "Error: no test specified" && exit 1',
                }
            }
        ),
        encoding="utf-8",
    )

    plan = build_verification_plan(tmp_path, ["package.json"], lightweight=False)

    assert [step.stage for step in plan.steps] == ["setup", "build"]


def test_node_plan_runs_declared_lifecycle_and_browser_checks_in_order(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "typecheck": "tsc --noEmit",
                    "build": "vite build",
                    "db:migrate": "node scripts/migrate.mjs",
                    "seed": "node scripts/seed.mjs",
                    "test": "vitest run",
                    "test:integration": "vitest run integration",
                    "test:e2e": "playwright test",
                }
            }
        ),
        encoding="utf-8",
    )

    plan = build_verification_plan(tmp_path, ["package.json"], lightweight=False)

    assert [step.stage for step in plan.steps] == [
        "setup",
        "compile",
        "build",
        "migration",
        "seed",
        "test",
        "integration",
        "browser",
    ]
    assert [step.command for step in plan.steps] == [
        "npm install",
        "npm run typecheck",
        "npm run build",
        "npm run db:migrate",
        "npm run seed",
        "npm test",
        "npm run test:integration",
        "npm run test:e2e",
    ]


def test_python_plan_discovers_setup_syntax_tests_and_lint(tmp_path: Path):
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("pytest\nruff\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    plan = build_verification_plan(
        tmp_path,
        ["app.py", "requirements.txt"],
        python_bin="python",
        lightweight=False,
    )

    assert [step.stage for step in plan.steps] == ["setup", "syntax", "test", "lint"]
    assert [step.command for step in plan.steps] == [
        "python -m pip install -r requirements.txt pytest",
        "python -m py_compile app.py",
        "python -m pytest",
        "python -m ruff check .",
    ]
    assert plan.steps[-1].required is False


def test_python_plan_provisions_pytest_for_standard_library_project(tmp_path: Path):
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text(
        "# Standard-library-only project.\n", encoding="utf-8"
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    plan = build_verification_plan(
        tmp_path,
        ["app.py", "requirements.txt", "tests/test_app.py"],
        python_bin="python",
        lightweight=False,
    )

    assert [step.stage for step in plan.steps] == ["setup", "syntax", "test"]
    assert plan.steps[0].command == "python -m pip install -r requirements.txt pytest"


def test_django_plan_uses_manage_py_test_from_nested_project(tmp_path: Path):
    project = tmp_path / "backend"
    project.mkdir()
    (project / "manage.py").write_text("print('manage')\n", encoding="utf-8")
    (project / "views.py").write_text("VALUE = 1\n", encoding="utf-8")
    # The suite step is only planned once tests exist - `manage.py test` exits
    # 1 with NO TESTS RAN on a project without any.
    (project / "tests.py").write_text(
        "from django.test import TestCase\n\n\nclass ViewTest(TestCase):\n"
        "    def test_value(self):\n        pass\n",
        encoding="utf-8",
    )

    plan = build_verification_plan(
        tmp_path,
        ["backend/manage.py", "backend/views.py"],
        stack="django",
        python_bin="python",
    )

    assert [step.command for step in plan.steps] == [
        "python -m py_compile manage.py views.py",
        "python manage.py check",
        "python manage.py makemigrations --check --dry-run",
        # Routes/views changed, so the behavioural probe runs before the suite.
        "python -c \"exec(open('.shamsu_probe.py').read())\"",
        "python manage.py test",
    ]
    assert all(step.cwd == project for step in plan.steps)


def test_django_full_plan_applies_migrations_and_declared_seed_command(tmp_path: Path):
    project = tmp_path / "backend"
    command_dir = project / "core" / "management" / "commands"
    command_dir.mkdir(parents=True)
    (project / "manage.py").write_text("print('manage')\n", encoding="utf-8")
    (command_dir / "seed_demo.py").write_text("VALUE = 1\n", encoding="utf-8")

    plan = build_verification_plan(
        tmp_path,
        ["backend/manage.py", "backend/core/management/commands/seed_demo.py"],
        stack="django",
        python_bin="python",
        lightweight=False,
    )

    assert "python manage.py migrate --noinput" in plan.commands
    assert "python manage.py seed_demo" in plan.commands
    assert plan.commands.index("python manage.py migrate --noinput") < plan.commands.index(
        "python manage.py seed_demo"
    )


def test_rust_and_go_manifests_get_stack_owned_verification_plans(tmp_path: Path):
    rust = tmp_path / "rust"
    rust.mkdir()
    (rust / "Cargo.toml").write_text("[package]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8")
    rust_plan = build_verification_plan(
        tmp_path,
        ["rust/Cargo.toml", "rust/src/main.rs"],
        lightweight=False,
    )
    assert rust_plan.commands == (
        "cargo fetch",
        "cargo check",
        "cargo test",
        "cargo clippy --all-targets --all-features -- -D warnings",
    )
    assert rust_plan.steps[-1].required is False

    go = tmp_path / "go"
    go.mkdir()
    (go / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    go_plan = build_verification_plan(
        tmp_path,
        ["go/go.mod", "go/main.go"],
        lightweight=False,
    )
    assert go_plan.commands == ("go mod download", "go test ./...", "go vet ./...")
    assert go_plan.steps[-1].required is False


# ---------------------------------------------------------------------------
# verify_and_repair
# ---------------------------------------------------------------------------


def test_verify_and_repair_verified_never_calls_generate(tmp_path: Path):
    runner = _FakeRunner((0, "", ""))

    def _generate(system: str, user: str, schema: dict) -> str:  # pragma: no cover - must not run
        raise AssertionError("generate must not be called when verification already passes")

    outcome = verify_and_repair(tmp_path, ["a.py"], generate=_generate, command_runner=runner)
    assert outcome.verified is True
    assert outcome.exit_code == 0


def test_verify_and_repair_unverifiable(tmp_path: Path):
    called = {"generate": False}

    def _generate(system: str, user: str, schema: dict) -> str:
        called["generate"] = True
        return "{}"

    outcome = verify_and_repair(tmp_path, ["notes.txt"], generate=_generate)
    assert outcome.unverifiable is True
    assert called["generate"] is False


def test_verify_and_repair_reruns_whole_plan_after_test_recovers(tmp_path: Path):
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    runner = _FakeRunner(
        (0, "", ""),
        (0, "", ""),
        (1, "", "transient test failure"),
        (0, "", ""),
        (0, "", ""),
        (0, "", ""),
        (0, "", ""),
    )

    def _generate(system: str, user: str, schema: dict) -> str:  # pragma: no cover
        raise AssertionError("a recovered verifier must not request a model edit")

    outcome = verify_and_repair(
        tmp_path,
        ["app.py"],
        generate=_generate,
        command_runner=runner,
    )

    assert outcome.verified is True
    assert outcome.repair_result is not None
    assert [command for command, _cwd in runner.calls].count(outcome.steps[-1].step.command) == 3


def test_repair_editable_files_are_relative_to_failed_step_cwd(tmp_path: Path):
    from shamsu.verify.gate import _repair_editable_files

    backend = tmp_path / "backend"
    backend.mkdir()

    assert _repair_editable_files(
        tmp_path,
        backend,
        ["backend/core/tests/test_canvas.py", "frontend/src/App.tsx"],
    ) == ["core/tests/test_canvas.py"]


def test_verify_outcome_status_values():
    assert VerifyOutcome(verified=True).status() == "verified"
    assert VerifyOutcome(verified=False, unverifiable=True).status() == "unverifiable"
    assert VerifyOutcome(verified=False).status() == "failed"
    assert VerifyOutcome(verified=False).failed is True
