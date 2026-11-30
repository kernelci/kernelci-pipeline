"""The validator must use the tags created by the selected deployment."""

import pytest

from production_deployment import production_tag

JOBS = [
    {
        "name": "tag-core",
        "conclusion": "success",
        "startedAt": "2026-11-25T23:59:58Z",
        "completedAt": "2026-11-26T00:00:10Z",
    }
]


def test_only_tag_from_deploy_job():
    refs = [
        {"ref": "refs/tags/production-20261125235957"},
        {"ref": "refs/tags/production-20261126000001"},
        {"ref": "refs/tags/production-20261126000002-rc"},
        {"ref": "refs/tags/production-20261126000011"},
    ]
    assert production_tag(JOBS, "core", refs) == "production-20261126000001"


@pytest.mark.parametrize("times", [[], ["20261125235958", "20261126000010"]])
def test_missing_or_ambiguous_tag(times):
    refs = [{"ref": f"refs/tags/production-{timestamp}"} for timestamp in times]
    with pytest.raises(ValueError, match="Expected one production tag"):
        production_tag(JOBS, "core", refs)
