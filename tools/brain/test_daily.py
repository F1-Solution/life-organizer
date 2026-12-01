# Run with: uv run --with pytest --with requests pytest tools/brain -q
from pathlib import Path

from daily import agent_command, snapshot, unexpected_changes


def test_the_schede_agent_can_only_write_scheda_files_and_runs_no_shell():
    args = agent_command("claude.exe", "prompt")
    # Edit rules cover every file-writing tool; dontAsk denies everything that is not allowed below, instead of waiting for an answer nobody gives.
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    allowed = args[args.index("--allowedTools") + 1 : args.index("--disallowedTools")]
    assert allowed == ["Read(./**)", "Glob(./**)", "Grep(./**)", "Edit(./Risorse/**)"]
    denied = args[args.index("--disallowedTools") + 1 :]
    assert {"Bash", "PowerShell", "WebFetch", "WebSearch"} <= set(denied)
    # No extra folders: the code repository must stay out of reach.
    assert "--add-dir" not in args


def test_changes_outside_the_scheda_folder_are_reported(tmp_path: Path):
    (tmp_path / "Risorse").mkdir()
    (tmp_path / "_estratti").mkdir()
    (tmp_path / "_estratti" / "testo.md").write_text("a", encoding="utf-8")
    before = snapshot(tmp_path, skip={"Risorse"})
    (tmp_path / "Risorse" / "nuova.md").write_text("ok", encoding="utf-8")
    assert unexpected_changes(before, snapshot(tmp_path, skip={"Risorse"})) == []
    (tmp_path / "_estratti" / "testo.md").write_text("cambiato", encoding="utf-8")
    (tmp_path / "Idee.md").write_text("nuovo", encoding="utf-8")
    assert unexpected_changes(before, snapshot(tmp_path, skip={"Risorse"})) == ["Idee.md", "_estratti/testo.md"]
