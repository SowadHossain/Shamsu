from __future__ import annotations


from shamsu.tools.workspace import MentionResolver, WorkspaceTool


def test_mention_resolver_reads_file_inside_workspace(tmp_path):
    (tmp_path / "README.md").write_text("# Demo\nThis is the project.", encoding="utf-8")

    context = MentionResolver(tmp_path).resolve("README.md")

    assert context.resolved
    assert context.kind == "file"
    assert "This is the project" in context.content


def test_mention_resolver_reads_quoted_path_with_spaces(tmp_path):
    docs = tmp_path / "agent context"
    docs.mkdir()
    (docs / "PROGRESS.md").write_text("# Progress\n", encoding="utf-8")

    contexts = MentionResolver(tmp_path).resolve_all('summarize @"agent context/PROGRESS.md"')

    assert contexts[0].resolved
    assert contexts[0].path.as_posix() == "agent context/PROGRESS.md"
    assert "# Progress" in contexts[0].content


def test_mention_resolver_extends_unquoted_mention_with_spaces(tmp_path):
    """`@canvas lite.pdf` typed without quotes stops at the space; absorbing
    the next word must find the real file. Observed live 2026-08-01: the PRD
    `canvas lite.pdf` resolved as `canvas` / `lite.pdf` and derailed the build
    into generic file.write."""
    (tmp_path / "canvas lite.md").write_text("# Canvas Lite PRD\n", encoding="utf-8")
    (tmp_path / "canvas.py").write_text("x = 1\n", encoding="utf-8")

    contexts = MentionResolver(tmp_path).resolve_all("build the app from @canvas lite.md")

    assert contexts[0].resolved
    assert contexts[0].path.as_posix() == "canvas lite.md"
    assert "# Canvas Lite PRD" in contexts[0].content


def test_mention_resolver_does_not_extend_a_mention_that_already_resolves(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "app second.py").write_text("y = 2\n", encoding="utf-8")

    contexts = MentionResolver(tmp_path).resolve_all("read @app.py second time please")

    assert contexts[0].resolved
    assert contexts[0].path.as_posix() == "app.py"


def test_mention_resolver_ignores_python_decorators(tmp_path):
    """Live repro (2026-07-23): replayed model-generated code containing
    `@app.route("/tasks/<id>")` got parsed as an `@app.route` file mention and
    derailed the whole turn into a "no workspace file matched" dump instead of
    resuming the actual task. A decorator/call (`@name(` with no space) must
    not be treated as a mention; a real mention immediately followed by a
    parenthetical note must still work."""
    resolver = MentionResolver(tmp_path)

    contexts = resolver.resolve_all(
        '@app.route("/tasks/<id>")\ndef delete_task(id):\n    pass'
    )
    assert contexts == []

    (tmp_path / "app.py").write_text("app = 1\n", encoding="utf-8")
    contexts = resolver.resolve_all("check @app.py (it has a bug)")
    assert len(contexts) == 1
    assert contexts[0].resolved


def test_mention_resolver_rejects_path_escape(tmp_path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")

    context = MentionResolver(tmp_path).resolve(str(outside))

    assert not context.resolved
    assert "outside workspace" in context.error


def test_workspace_tool_suggests_at_mentions(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")

    suggestions = WorkspaceTool(tmp_path).mention_suggestions("src/a")

    assert suggestions == ["@src/app.py"]


def test_workspace_tool_quotes_at_mentions_with_spaces(tmp_path):
    (tmp_path / "Product Requirements Document.pdf").write_bytes(b"%PDF-1.4 stub")

    suggestions = WorkspaceTool(tmp_path).mention_suggestions("Product")

    assert suggestions == ['@"Product Requirements Document.pdf"']


def test_mention_resolver_reads_pdf_via_extractor(monkeypatch, tmp_path):
    (tmp_path / "Product Requirements Document.pdf").write_bytes(b"%PDF-1.4 stub")

    from shamsu.types import ParsedPRD

    def fake_parse(path):
        return ParsedPRD(title="Cube Runner", sections={}, raw_text="Milestone 1: Setup the game")

    # _read_pdf imports parse_prd_file lazily from shamsu.prd.input.
    monkeypatch.setattr("shamsu.prd.input.parse_prd_file", fake_parse)

    contexts = MentionResolver(tmp_path).resolve_all('@"Product Requirements Document.pdf" summarize')

    assert contexts[0].resolved
    assert contexts[0].kind == "file"
    assert "Milestone 1: Setup the game" in contexts[0].content


def test_read_file_extracts_pdf_text(tmp_path):
    """Live 2026-08-02: told to "Read canvas lite.pdf", the agent got "Not a
    supported text file" and stopped to ask the user what the document was -
    while SHAMSU was already extracting that same PDF for @-mentions."""
    from pathlib import Path

    source = Path("F:/Work/PROJECTS/shamsu/test-shamsu/canvas lite.pdf")
    if not source.is_file():
        import pytest

        pytest.skip("canvas lite.pdf fixture not present")
    target = tmp_path / "canvas lite.pdf"
    target.write_bytes(source.read_bytes())

    text = WorkspaceTool(tmp_path).read_file("canvas lite.pdf")

    assert text.strip()
    assert "Canvas" in text


def test_read_file_accepts_react_jsx_source(tmp_path):
    target = tmp_path / "frontend" / "src" / "App.jsx"
    target.parent.mkdir(parents=True)
    target.write_text("export default function App() { return <main /> }\n", encoding="utf-8")

    text = WorkspaceTool(tmp_path).read_file("frontend/src/App.jsx")

    assert "function App" in text
    assert "<main" in text


def test_workspace_reader_accepts_common_project_text_files(tmp_path):
    paths = [
        ".env.example",
        ".npmrc",
        "Dockerfile.dev",
        "backend/schema.prisma",
        "frontend/src/styles.scss",
        "schema.graphql",
    ]
    for rel in paths:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE=true\n", encoding="utf-8")

    tool = WorkspaceTool(tmp_path)

    for rel in paths:
        assert tool.read_file(rel) == "VALUE=true\n"


def test_read_file_still_rejects_a_binary_it_cannot_parse(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02")

    try:
        WorkspaceTool(tmp_path).read_file("blob.bin")
    except ValueError as exc:
        assert "Not a supported text file" in str(exc)
    else:
        raise AssertionError("expected a ValueError for an unsupported binary")
