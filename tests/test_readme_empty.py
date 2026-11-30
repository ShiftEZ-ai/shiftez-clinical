"""The repository tracks no README; runs against the candidate working directory."""
from pathlib import Path
import subprocess


def test_readme_empty():
    names=subprocess.check_output(["git","ls-tree","-r","--name-only","-z","HEAD"]).decode().rstrip("\0").split("\0")
    readmes=[name for name in names if Path(name).name.lower()=="readme" or Path(name).name.lower().startswith("readme.")]
    assert not readmes, "The repository must not track a README: "+", ".join(readmes)


if __name__ == "__main__":
    test_readme_empty()
