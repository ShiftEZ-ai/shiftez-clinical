"""Do not hide misspelled delegated journeys behind unavailable environment fixtures.

This imports named helpers only; it does NOT execute or qualify PG/browser tests.
"""
import ast
import importlib
from pathlib import Path
import pytest


@pytest.mark.parametrize('filename', [
    'test_postgres_review.py', 'test_postgres_roles.py', 'test_browser_postgres_review_layouts.py',
    'test_browser_staffing.py', 'test_browser_quotas.py', 'test_browser_operations.py',
])
def test_authored_environment_journeys_reference_existing_local_functions(filename):
    tree=ast.parse((Path(__file__).parent/filename).read_text())
    for node in ast.walk(tree):
        if isinstance(node,ast.ImportFrom) and node.module:
            name='tests.'+node.module if node.level else node.module
            module=importlib.import_module(name)
            for alias in node.names:
                if not hasattr(module,alias.name):  # `from package import submodule` imports it, whatever ran before
                    importlib.import_module(name+'.'+alias.name)
                assert hasattr(module,alias.name),(filename,name,alias.name)
