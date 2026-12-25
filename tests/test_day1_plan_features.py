from __future__ import annotations


from shamsu.indexer.walker import FileWalker
from shamsu.prd.parser import MarkdownPRDParser
from shamsu.safety.approval import ask_approval
from shamsu.types import ApprovalRequest


def test_file_walker_discover_ignores_heavy_dirs(tmp_path):
    (tmp_path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.js").write_text("x", encoding="utf-8")

    discovered = FileWalker(tmp_path).discover()

    assert [path.relative_to(tmp_path).as_posix() for path in discovered] == ["app.py"]


def test_markdown_prd_parser_extracts_title_and_sections(tmp_path):
    prd = tmp_path / "TODO_PRD.md"
    prd.write_text(
        "# Todo App\n\n"
        "## Entities\n"
        "- **Task**: title (text), done (boolean)\n\n"
        "### Pages\n"
        "- Dashboard: task stats\n",
        encoding="utf-8",
    )

    parsed = MarkdownPRDParser().parse(prd)

    assert parsed.title == "Todo App"
    assert parsed.sections["Entities"] == ["**Task**: title (text), done (boolean)"]
    assert parsed.sections["Pages"] == ["Dashboard: task stats"]


def test_approval_accepts_yes(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "y")
    request = ApprovalRequest(
        action_type="file_write",
        description="Create a generated file",
        risk_level="medium",
        preview="new file",
    )

    assert ask_approval(request) is True
