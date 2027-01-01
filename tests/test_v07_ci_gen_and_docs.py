"""Unit tests for agent-mcu-flow v0.7.0: firmware CI generator (init-ci), MCP wiring & zero-CDN docs."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from agent_mcu_flow import __version__
from agent_mcu_flow.ci_gen import (
    SUPPORTED_CI_FORMATS,
    SUPPORTED_CI_TARGETS,
    generate_ci_templates,
    list_ci_targets_summary,
    validate_ci_bundle,
)
from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.mcp_server import handle_jsonrpc_message

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("target", SUPPORTED_CI_TARGETS)
def test_v07_generate_ci_all_four_targets_and_validate(tmp_path: Path, target: str) -> None:
    out = tmp_path / f"proj_{target}"
    rep = generate_ci_templates(target, out_dir=out, project_name=f"demo_{target}")

    assert rep["passed"] is True
    assert rep["target"] == target
    assert rep["validation"]["valid"] is True
    assert rep["files_written"] == [".github/workflows/mcu-ci.yml", "Justfile", "Makefile"]
    assert rep["files_skipped"] == []

    wf_text = (out / ".github/workflows/mcu-ci.yml").read_text(encoding="utf-8")
    mk_text = (out / "Makefile").read_text(encoding="utf-8")
    jf_text = (out / "Justfile").read_text(encoding="utf-8")

    # Every target must wire stack/size gate, pin-audit, arch-check, host-test, and virtual-hil
    for blob in (wf_text, mk_text, jf_text):
        assert "arch-check" in blob
        assert "pin-audit" in blob
        assert "size-gate" in blob
        assert "host-test" in blob
        assert "virtual-hil" in blob

    # Target-specific gates
    if target == "stm32":
        assert "repo-hygiene" in wf_text
        assert "ioc-audit" in wf_text
        assert "rtos-audit" in wf_text
    elif target == "esp32":
        assert "esp-pin-audit" in wf_text
        assert "esp-pin-audit" in mk_text
        assert "rtos-audit" in wf_text
    elif target in ("mspm0", "ch32v"):
        assert "rtos-audit" not in wf_text

    # Strict Makefile tab indentation check
    assert "\t$(AGENT_MCU) size-gate" in mk_text
    assert "\t" not in wf_text


def test_v07_init_ci_dry_run_overwrite_guard_and_custom_flags(tmp_path: Path) -> None:
    # Dry-run returns full rendered content without touching disk
    dry = generate_ci_templates(
        "mspm0",
        out_dir=tmp_path / "never_created",
        project_name="sensor_node",
        mcu="MSPM0G3507",
        include_rtos=True,
        include_virtual_hil=False,
        formats=["makefile", "justfile"],
        max_flash_pct=75.0,
        max_func_stack=512,
        dry_run=True,
    )
    assert dry["passed"] is True
    assert dry["dry_run"] is True
    assert not (tmp_path / "never_created").exists()
    assert set(dry["files_planned"]) == {"Justfile", "Makefile"}
    assert "rtos-audit" in dry["rendered"]["Makefile"]
    assert "virtual-hil" not in dry["rendered"]["Makefile"]
    assert "MAX_FUNC_STACK ?= 512" in dry["rendered"]["Makefile"]

    # Overwrite protection when force=False vs force=True
    dest = tmp_path / "overwrite_test"
    first = generate_ci_templates("ch32v", out_dir=dest, formats=["makefile"])
    assert first["passed"] is True and first["files_written"] == ["Makefile"]

    second = generate_ci_templates("ch32v", out_dir=dest, formats=["makefile"], force=False)
    assert second["passed"] is False
    assert second["files_skipped"] == ["Makefile"]

    third = generate_ci_templates("ch32v", out_dir=dest, formats=["makefile"], force=True)
    assert third["passed"] is True
    assert third["files_written"] == ["Makefile"]


def test_v07_ci_gen_validation_and_error_handling() -> None:
    assert len(list_ci_targets_summary()) == 4
    assert set(SUPPORTED_CI_FORMATS) == {"github-actions", "makefile", "justfile"}

    bad_bundle = validate_ci_bundle({
        ".github/workflows/bad.yml": "name: bad\n\tjobs:\n",
        "Makefile": "verify:\n    echo spaces_not_tab\n",
        "Justfile": "hello:\n    echo hi\n",
    })
    assert bad_bundle["valid"] is False
    assert len(bad_bundle["issues"]) >= 3

    with pytest.raises(ValueError, match="Unsupported target"):
        generate_ci_templates("avr8")
    with pytest.raises(ValueError, match="Unsupported CI format"):
        generate_ci_templates("stm32", formats=["gitlab-ci"])
    with pytest.raises(ValueError, match="max_flash_pct"):
        generate_ci_templates("stm32", max_flash_pct=150.0)


def test_v07_cli_30_subcommands_and_29_mcp_tools(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert __version__ == "0.8.0"

    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) >= 30
    assert "init-ci" in subcommands

    # CLI dry-run
    rc_dry = cli_main(["init-ci", "--target", "esp32", "--dry-run", "--json"])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["passed"] is True
    assert "esp-pin-audit" in dry_out["gates_enabled"]

    # CLI write
    out_dir = tmp_path / "cli_stm32"
    rc_wr = cli_main([
        "init-ci",
        "--target", "stm32",
        "--out", str(out_dir),
        "--name", "lift_ctrl",
        "--mcu", "STM32F407ZET6",
        "--formats", "github-actions,makefile",
        "--json",
    ])
    assert rc_wr == 0
    wr_out = json.loads(capsys.readouterr().out)
    assert wr_out["files_written"] == [".github/workflows/mcu-ci.yml", "Makefile"]
    assert (out_dir / ".github/workflows/mcu-ci.yml").is_file()
    assert (out_dir / "Makefile").is_file()

    # MCP tools/list -> 29 tools + direct mcu_init_ci call
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 700, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) >= 29
    assert "mcu_init_ci" in tool_names

    mcp_out_dir = tmp_path / "mcp_mspm0"
    m_ci = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 701,
        "method": "tools/call",
        "params": {
            "name": "mcu_init_ci",
            "arguments": {
                "target": "mspm0",
                "out_dir": str(mcp_out_dir),
                "project_name": "mspm0_sensor",
                "include_rtos": True,
            },
        },
    })
    assert m_ci is not None and m_ci["result"]["isError"] is False
    payload = json.loads(m_ci["result"]["content"][0]["text"])
    assert payload["passed"] is True
    assert "rtos-audit" in payload["gates_enabled"]
    assert (mcp_out_dir / "Justfile").is_file()


def test_v07_zero_cdn_github_pages_docs() -> None:
    index_html = REPO_ROOT / "docs" / "index.html"
    nojekyll = REPO_ROOT / "docs" / ".nojekyll"
    assert index_html.is_file()
    assert nojekyll.is_file()

    html = index_html.read_text(encoding="utf-8")
    assert "v0.8.0" in html
    assert "BSP-APP-TASK" in html
    assert "init-ci" in html
    for bk in ("probe-rs", "jlink", "openocd", "pyocd", "virtual", "velxio"):
        assert bk in html

    # Zero external CDN scripts, stylesheets, or images
    assert not re.search(r"""<(?:script|link|img)[^>]+(?:src|href)\s*=\s*["']https?://""", html, re.IGNORECASE)
    assert "fonts.googleapis.com" not in html
    assert "cdn.jsdelivr.net" not in html
    assert "unpkg.com" not in html
