"""Split the Main guard tests into parallel parts so that each selected test runs in exactly one part."""
import pytest

# The fast job runs these beside the static checks and the web build.
FAST_FILES = (
    "tests/test_about.py", "tests/test_api_startup.py", "tests/test_domain.py",
    "tests/test_legacy_prefix_guard.py", "tests/test_migration_ids.py", "tests/test_readme_empty.py",
)
# The split jobs share these slower hard-limit files node by node, in collection order.
SPLIT_FILES = (
    "tests/test_data_safety.py", "tests/test_mandatory_safety_rules.py", "tests/test_organisation_isolation.py",
)
PARTS = 2


def pytest_addoption(parser):
    parser.addoption("--main-guard-part", type=int, choices=range(1, PARTS + 1), required=True)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Keep every PARTS-th test after marker selection; xdist workers all compute the same order."""
    offset = config.getoption("main_guard_part") - 1
    others = [item for index, item in enumerate(items) if index % PARTS != offset]
    items[:] = items[offset::PARTS]
    if others:
        config.hook.pytest_deselected(items=others)
