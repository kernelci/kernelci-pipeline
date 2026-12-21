# SPDX-License-Identifier: LGPL-2.1-or-later

import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

# Parsing build metadata needs neither the KCIDB client nor a log parser.
SRC = str(Path(__file__).resolve().parents[1] / "src")
with patch.dict(
    sys.modules, {"kcidb": Mock(), "kernelci_pipeline.logspec_api": Mock()}
):
    with patch.object(sys, "path", [SRC, *sys.path]):
        from send_kcidb import KCIDBBridge

CONFIG = "https://example.org/config"
DOT_CONFIG = "https://example.org/.config"
BUILD_LOG = "https://example.org/build.log.gz"


@pytest.mark.parametrize(
    "configs, expected_url, extra_outputs",
    [
        ({"config": CONFIG}, CONFIG, []),
        ({"_config": DOT_CONFIG}, DOT_CONFIG, []),
        ({"config": CONFIG, "_config": DOT_CONFIG}, DOT_CONFIG, ["config"]),
        (
            {"fragments/0_config": "https://example.org/0.config"},
            None,
            ["fragments_0_config"],
        ),
    ],
)
def test_build_config_url(configs, expected_url, extra_outputs):
    bridge = object.__new__(KCIDBBridge)
    bridge._api_url = "https://api.example.org"
    bridge._lab_runtimes = set()
    bridge._get_log_excerpt = Mock(return_value="compiler output")
    node = {
        "id": "build",
        "parent": "checkout",
        "created": "2026-12-21T13:21:40+00:00",
        "result": "fail",
        "data": {"kernel_revision": {}},
        "artifacts": {
            "build_log": BUILD_LOG,
            "metadata": "https://example.org/metadata.json",
            **configs,
        },
    }

    (build,) = bridge._parse_build_node("maestro", node)

    assert build["config_url"] == expected_url
    assert build["log_url"] == BUILD_LOG
    assert build["log_excerpt"] == "compiler output"
    assert [item["name"] for item in build["output_files"]] == [
        "metadata",
        *extra_outputs,
    ]
