"""Public source contains no private agent instructions, state or tracked ignore patterns."""
from pathlib import Path
import subprocess
import sys
import yaml
HELPERS=Path(__file__).resolve().parents[1]/'.github/scripts'
if not HELPERS.is_dir():HELPERS=Path(__file__).resolve().parent
sys.path.insert(0,str(HELPERS))
from working_policy import PR_SECTIONS, private_agent_path as private_path, private_ignore_content, require_pr_body

def tracked():
    return subprocess.check_output(['git','ls-tree','-r','--name-only','-z','HEAD']).decode().rstrip('\0').split('\0')

def test_no_private_agent_files_tracked():
    assert not [name for name in tracked() if private_path(name)]

def test_private_agent_names_are_not_in_tracked_gitignore():
    # Covers .gitignore, .dockerignore and every other tracked *ignore at every depth.
    for name in tracked():
        if name.casefold().endswith('ignore'):
            assert not private_ignore_content(name,Path(name).read_bytes()),name


def test_pull_request_template_matches_the_body_check():
    template = (HELPERS.parent / "pull_request_template.md").read_text(encoding="utf-8")
    issue, blank, *fields = template.splitlines()
    assert issue.startswith("Closes #<!--")
    assert blank == ""
    assert [line.split(":", 1)[0] for line in fields] == list(PR_SECTIONS)
    for line in fields:
        assert "<!--" in line and "-->" in line
    filled = [f"{line.split(':', 1)[0]}: example" for line in fields]
    require_pr_body("\n".join(["Closes #1", blank, *filled]))


def test_release_config_categorizes_changes_and_excludes_maintenance():
    config = yaml.safe_load((HELPERS.parent / "release.yml").read_text(encoding="utf-8"))["changelog"]
    assert config["exclude"] == {
        "labels": ["ignore-for-release", "chore", "dependencies"],
        "authors": ["dependabot[bot]", "renovate[bot]"],
    }
    assert [(category["title"], category["labels"][0]) for category in config["categories"]] == [
        ("Security", "security"),
        ("Breaking & Upgrade Notes", "breaking"),
        ("Added", "feat"),
        ("Fixed", "bug"),
        ("Other Changes", "*"),
    ]
