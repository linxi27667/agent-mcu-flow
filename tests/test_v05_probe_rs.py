"""Offline mock unit tests for agent-mcu-flow v0.5.0: native probe-rs backend & unified HIL switching."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_mcu_flow import __version__, env_detect, probe_rs, probes
from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.hil_runner import resolve_hw_backend_name, run_hil_flow
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.probe_rs import (
    ProbeRsBackend,
    ProbeRsNotFoundError,
    SafetyLockError,
    _merge_word_ranges,
    capture_probe_rs_rtt,
    convert_probe_rs_rtt_to_jsonl,
    find_probe_rs,
    parse_chip_info_text,
    parse_info_verbose_text,
    parse_probe_rs_list,
    parse_probe_rs_read_b32,
    parse_probe_rs_rtt_lines,
    plan_probe_rs_download,
    plan_probe_rs_reset,
    plan_probe_rs_rtt_command,
    probe_rs_chip_info,
    probe_rs_download,
    probe_rs_info,
    probe_rs_install_hints,
    probe_rs_reset,
    probe_rs_version,
    validate_binary_format,
    validate_chip_name,
    validate_probe_selector,
    validate_protocol,
    validate_scan_region,
    validate_speed_khz,
)
from agent_mcu_flow.svd import analyze_stm32_clock, read_and_assert_registers


def _cp(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def test_find_probe_rs_and_install_hints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cargo = tmp_path / "cargo" / "bin"
    fake_cargo.mkdir(parents=True)
    exe = fake_cargo / ("probe-rs.exe" if probe_rs.os.name == "nt" else "probe-rs")
    exe.write_text("", encoding="utf-8")

    monkeypatch.setattr(probe_rs.shutil, "which", lambda _name: None)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    assert find_probe_rs() == str(exe.resolve())

    # Absent everywhere -> clear ProbeRsNotFoundError with install hints
    monkeypatch.delenv("CARGO_HOME", raising=False)
    monkeypatch.setattr(probe_rs.Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))
    assert find_probe_rs() is None
    with pytest.raises(ProbeRsNotFoundError) as exc:
        probe_rs_version()
    assert "cargo install probe-rs-tools --locked" in str(exc.value)
    assert "probe.rs/docs/getting-started/installation" in str(exc.value)

    hints = probe_rs_install_hints()
    assert hints["tool"] == "probe-rs"
    assert "cargo install probe-rs-tools --locked" == hints["cargo_install"]

    # env_detect and probes surface install hints when missing
    monkeypatch.setattr(env_detect, "find_probe_rs", lambda: None)
    env = env_detect.detect_environment(tmp_path)
    assert env["tools"]["probe_rs"] is None
    assert "probe_rs_install_hints" in env

    monkeypatch.setattr(probes, "list_serial_ports", lambda: [])
    monkeypatch.setattr(probes, "list_jlink_probes", lambda: [])
    monkeypatch.setattr(probes, "_detect_stlink_available", lambda _s: False)
    monkeypatch.setattr(probes, "_list_probe_rs_probes", lambda: [])
    monkeypatch.setattr(probes, "find_probe_rs", lambda: None)
    agg = probes.list_probes()
    assert agg["probe_rs_available"] is False
    assert "probe_rs_install_hints" in agg


def test_parse_probe_rs_list_all_v032_formats() -> None:
    sample = "\n".join([
        "The following debug probes were found:",
        "[0]: STLink V2-1 -- 0483:374b:066EFF323033 (ST-LINK)",
        "[1]: FT2232H Mini -- 0403:6010-1:FTABC123 (FTDI)",
        "[2]: CMSIS-DAP -- c251:f001: (CMSIS-DAP)",
        "[3]: J-Link -- 1366:0101:601012345 (J-Link) (inaccessible)",
        "[4]: Remote -- tcp://127.0.0.1:3000 (Probe-rs)",
        "[5]: LinuxGPIO -- dev://gpiod@gpiochip1,swclk=26,swdio=25 (LinuxGPIOD)",
    ])
    items = parse_probe_rs_list(sample)
    assert len(items) == 6
    assert items[0]["vid"] == "0483" and items[0]["pid"] == "374B"
    assert items[0]["serial"] == "066EFF323033" and items[0]["selector"] == "0483:374b:066EFF323033"
    assert items[0]["accessible"] is True
    assert items[1]["usb_interface"] == 1 and items[1]["selector"] == "0403:6010-1:FTABC123"
    assert items[2]["serial"] == "" and items[2]["selector"] == "c251:f001"
    assert items[3]["accessible"] is False and items[3]["interface"] == "J-Link"
    assert items[4]["transport"] == "tcp://127.0.0.1:3000" and items[4]["selector"] == "tcp://127.0.0.1:3000"
    assert items[5]["transport"] == "dev://gpiod@gpiochip1,swclk=26,swdio=25"


def test_probe_rs_parameter_validation_blocks_injection() -> None:
    assert validate_chip_name("STM32F407ZETx") == "STM32F407ZETx"
    assert validate_probe_selector("0403:6010-1:ABC") == "0403:6010-1:ABC"
    assert validate_probe_selector("dev://gpiod@gpiochip1,swclk=26,swdio=25") is not None
    assert validate_protocol("SWD") == "swd"
    assert validate_speed_khz(4000) == 4000
    assert validate_scan_region("RAM") == "ram"
    assert validate_scan_region("0x20000000..0x20020000") == "0x20000000..0x20020000"
    assert validate_binary_format("ihex") == "hex"

    for bad_chip in ("", "--erase", "STM32;rm -rf /", "STM32 F4"):
        with pytest.raises(ValueError):
            validate_chip_name(bad_chip)
    for bad_sel in ("--chip", "0483:374b;id", "bad selector"):
        with pytest.raises(ValueError):
            validate_probe_selector(bad_sel)
    with pytest.raises(ValueError):
        validate_protocol("i2c")
    with pytest.raises(ValueError):
        validate_speed_khz(0)
    with pytest.raises(ValueError):
        validate_scan_region("0x20002000..0x20001000")
    with pytest.raises(ValueError):
        validate_binary_format("tar")


def test_probe_rs_version_info_and_chip_info_with_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: "/usr/bin/probe-rs")

    # 1. mi meta JSON
    monkeypatch.setattr(
        probe_rs.subprocess,
        "run",
        lambda cmd, **kw: _cp(cmd, stdout='{"version":"0.32.0","commit":"27677f2","arch":"x86_64","os":"windows"}'),
    )
    ver = probe_rs_version()
    assert ver["source"] == "mi_meta" and ver["version"] == "0.32.0"

    # 2. mi info + mi chip-info chained
    def _mock_mi_run(cmd: list[str], **kw):
        if cmd[:3] == ["/usr/bin/probe-rs", "mi", "info"]:
            assert "--chip" not in cmd
            assert "--non-interactive" in cmd
            return _cp(cmd, stdout='{"chip":"STM32F407ZETx"}')
        if cmd[:3] == ["/usr/bin/probe-rs", "mi", "chip-info"]:
            return _cp(cmd, stdout=json.dumps({
                "chip": "STM32F407ZETx",
                "cores": [{"name": "main", "core_type": "armv7em"}],
                "memory_map": [{"kind": "nvm", "name": "FLASH", "start": 0x08000000, "end": 0x08080000}],
            }))
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(probe_rs.subprocess, "run", _mock_mi_run)
    info = probe_rs_info(probe="0483:374b:123", protocol="swd", speed_khz=4000, include_chip_details=True)
    assert info["source"] == "mi_info"
    assert info["chip"] == "STM32F407ZETx"
    assert info["chip_info"]["cores"][0]["core_type"] == "armv7em"

    # 3. Fallback when older probe-rs lacks `mi` subcommand
    info_text = (
        "Detected chip: STM32F407ZETx\n"
        "Cores (1):\n"
        "    - main (Armv7em)\n"
        "RAM: 0x20000000..0x20020000 (128.0 KiB)\n"
        "NVM: 0x08000000..0x08080000 (512.0 KiB)\n"
        "    Flash algorithms:\n"
        "        - stm32f4xx_512 (default)\n"
        "For more detailed information about the target, run with the --verbose flag.\n"
    )

    def _mock_old_run(cmd: list[str], **kw):
        if "mi" in cmd:
            return _cp(cmd, returncode=2, stderr="error: unrecognized subcommand 'mi'")
        if cmd[1] == "info" and "--verbose" in cmd:
            return _cp(
                cmd,
                stdout="ARM Chip:\n  IDCODE: 0x4ba00477\nDebug Port: DPv1, Designer: ARM Ltd\n",
            )
        if cmd[1] == "info":
            return _cp(cmd, stdout=info_text)
        if cmd[1:3] == ["chip", "info"]:
            return _cp(cmd, stdout=info_text)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(probe_rs.subprocess, "run", _mock_old_run)
    fb = probe_rs_info()
    assert fb["source"] == "info_text" and fb["chip"] == "STM32F407ZETx"
    assert fb["memory_map"][1]["flash_algorithms"][0]["default"] is True

    verb = probe_rs_info(verbose=True)
    assert verb["source"] == "info_verbose"
    assert verb["idcodes"] == ["4ba00477"]
    assert verb["debug_ports"] == ["DPv1, Designer: ARM Ltd"]

    chip_fb = probe_rs_chip_info("STM32F407ZETx")
    assert chip_fb["source"] == "chip_info_text" and chip_fb["cores"][0]["name"] == "main"

    parsed = parse_chip_info_text(info_text)
    assert len(parsed["memory_map"]) == 2
    assert parse_info_verbose_text("Family: 0x01 (CH32V103)\n  Chip ID: 0x25000410\n")["wch_chip"]["family_name"] == "CH32V103"


def test_probe_rs_download_safety_lock_validation_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elf = tmp_path / "fw.elf"
    elf.write_bytes(b"\x7fELF")
    raw_bin = tmp_path / "fw.bin"
    raw_bin.write_bytes(b"\x00\x01")

    # Raw .bin without base_address must fail validation
    with pytest.raises(ValueError, match="base_address"):
        plan_probe_rs_download(raw_bin, "STM32F407ZETx")

    cmd = plan_probe_rs_download(
        elf,
        "STM32F407ZETx",
        probe="0483:374b:ABC",
        protocol="swd",
        speed_khz=4000,
        connect_under_reset=True,
        verify=True,
        preverify=True,
        chip_erase=True,
        restore_unwritten=True,
        start=True,
        allow_erase_all=True,
        probe_rs_exe="/usr/bin/probe-rs",
    )
    assert cmd[:2] == ["/usr/bin/probe-rs", "download"]
    for flag in (
        "--chip", "STM32F407ZETx", "--probe", "0483:374b:ABC", "--protocol", "swd",
        "--speed", "4000", "--connect-under-reset", "--non-interactive",
        "--allow-erase-all", "--disable-progressbars", "--preverify",
        "--verify", "--chip-erase", "--restore-unwritten", "--start",
    ):
        assert flag in cmd

    # Safety lock enforced when dry_run=False and confirm_output_safe=False
    with pytest.raises(SafetyLockError):
        probe_rs_download(elf, "STM32F407ZETx", confirm_output_safe=False, dry_run=False)

    # Dry-run succeeds even without probe-rs installed
    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: None)
    dry = probe_rs_download(elf, "STM32F407ZETx", dry_run=True)
    assert dry["passed"] is True and dry["executed"] is False and dry["probe_rs_available"] is False

    # Real mocked execution
    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: "/usr/bin/probe-rs")
    monkeypatch.setattr(probe_rs.subprocess, "run", lambda c, **kw: _cp(c, stdout="Finished in 0.42s"))
    real = probe_rs_download(raw_bin, "STM32F407ZETx", base_address="0x08000000", confirm_output_safe=True, start=True)
    assert real["passed"] is True and real["executed"] is True
    assert "--base-address" in real["command"] and "0x08000000" in real["command"]

    rst_cmd = plan_probe_rs_reset(chip="STM32F407ZETx", method="pin", core=0, probe_rs_exe="/usr/bin/probe-rs")
    assert rst_cmd[:6] == ["/usr/bin/probe-rs", "reset", "--core", "0", "--method", "pin"]
    rst = probe_rs_reset(chip="STM32F407ZETx", method="core")
    assert rst["passed"] is True and rst["executed"] is True


def test_probe_rs_backend_read_words_svd_clock_and_core_regs_honesty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _merge_word_ranges([0x40023800, 0x40023804, 0x40023808, 0x40023C00]) == [
        (0x40023800, 3),
        (0x40023C00, 1),
    ]
    tbl = parse_probe_rs_read_b32("40023800: 03030000 07405408 0000940a\n")
    assert tbl[0x40023800] == 0x03030000
    assert tbl[0x40023804] == 0x07405408
    assert tbl[0x40023808] == 0x0000940A
    simp = parse_probe_rs_read_b32("00000705 12345678\n", base_address=0x40023C00)
    assert simp[0x40023C00] == 0x00000705 and simp[0x40023C04] == 0x12345678

    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: "/usr/bin/probe-rs")
    mem_map = {
        0x40023800: "40023800: 03030000 07405408 0000940a\n",  # HSE=8MHz, M=8, N=336, P=2 -> 168MHz, APB1=/4, APB2=/2
        0x40023C00: "40023c00: 00000705\n",  # 5 wait states
    }
    calls: list[list[str]] = []

    def _fake_read(cmd: list[str], **kw):
        calls.append(cmd)
        addr = int(cmd[cmd.index("b32") + 1], 16)
        return _cp(cmd, stdout=mem_map[addr])

    monkeypatch.setattr(probe_rs.subprocess, "run", _fake_read)
    backend = ProbeRsBackend(device="STM32F407ZETx", probe="0483:374b:123")
    clk = analyze_stm32_clock("STM32F407ZETx", backend, hse_mhz=8.0, expect_sysclk_mhz=168.0)
    assert clk["passed"] is True, clk
    assert clk["clocks_mhz"]["SYSCLK"] == 168.0
    assert clk["flash_wait_states"] == 5
    # Coalesced into 2 `probe-rs read` calls instead of 4
    assert len(calls) == 2

    # Minimal SVD read & assertion end-to-end
    svd_path = tmp_path / "mini_f4.svd"
    svd_path.write_text(
        """<device><name>STM32F407</name><peripherals><peripheral>
        <name>RCC</name><baseAddress>0x40023800</baseAddress><registers>
          <register><name>CR</name><addressOffset>0x00</addressOffset><fields>
            <field><name>HSERDY</name><bitOffset>17</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>PLLRDY</name><bitOffset>25</bitOffset><bitWidth>1</bitWidth></field>
          </fields></register>
          <register><name>CFGR</name><addressOffset>0x08</addressOffset><fields>
            <field><name>SWS</name><bitOffset>2</bitOffset><bitWidth>2</bitWidth></field>
          </fields></register>
        </registers></peripheral></peripherals></device>""",
        encoding="utf-8",
    )
    svd_rep = read_and_assert_registers(
        svd_path,
        backend,
        ["RCC.CR", "RCC.CFGR"],
        expectations=["RCC.CR.HSERDY=1", "RCC.CR.PLLRDY=1", "RCC.CFGR.SWS=2"],
    )
    assert svd_rep["passed"] is True

    # Honest boundary: probe-rs CLI cannot batch-dump core regs
    with pytest.raises(NotImplementedError, match="core register dump"):
        backend.read_core_regs()


def test_probe_rs_rtt_jsonl_bridge_and_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "\n".join([
        "[Terminal 0] 10:00:01.000 [BOOT] STM32F407 BOOT_OK",
        "[defmt  ] 10:00:01.250 INFO main.c:42 sensor ready",
        "[CH1] 10:00:01.500 [W] Voltage low",
        "[CH0] 10:00:02.000 [E] HardFault at 0x08001234",
        "[CH0] 10:00:02.500 [BOOT] STM32F407 BOOT_OK",
    ])
    recs = parse_probe_rs_rtt_lines(raw)
    assert len(recs) == 5
    assert recs[0]["channel"] == 0 and recs[0]["ts_ms"] == 0
    assert recs[1]["channel"] == "defmt" and recs[1]["level"] == "I" and recs[1]["ts_ms"] == 250
    assert recs[2]["channel"] == 1 and recs[2]["level"] == "W"
    assert recs[3]["level"] == "E" and recs[3]["ts_ms"] == 1000

    out_jsonl = tmp_path / "out.jsonl"
    conv = convert_probe_rs_rtt_to_jsonl(raw, out_jsonl_path=out_jsonl, run_audit=True)
    assert out_jsonl.is_file()
    assert conv["record_count"] == 5
    assert conv["audit"]["format"] == "jsonl"
    assert conv["audit"]["passed"] is False
    assert conv["audit"]["boot_loop"] is True
    assert conv["audit"]["panics"][0]["kind"] == "HardFault"

    # Command planning & safety lock for `run` mode
    elf = tmp_path / "fw.elf"
    elf.write_bytes(b"\x7fELF")
    attach_cmd = plan_probe_rs_rtt_command(
        mode="attach", chip="STM32F407ZETx", elf_path=elf, scan_region="ram", rtt_up_channels=[0, 1],
        probe_rs_exe="/usr/bin/probe-rs",
    )
    assert attach_cmd[:2] == ["/usr/bin/probe-rs", "attach"]
    assert "--scan-region" in attach_cmd and "ram" in attach_cmd
    with pytest.raises(SafetyLockError):
        capture_probe_rs_rtt(mode="run", chip="STM32F407ZETx", elf_path=elf, confirm_output_safe=False)

    # Timed capture with mock Popen raising TimeoutExpired (normal bounded RTT stop)
    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: "/usr/bin/probe-rs")
    clean_rtt = "[Terminal 0] 09:00:00.100 [BOOT] BOOT_OK\n[Terminal 0] 09:00:00.200 [I] steady\n"
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate.side_effect = [
        subprocess.TimeoutExpired(cmd="probe-rs", timeout=1.0),
        (clean_rtt, ""),
    ]
    monkeypatch.setattr(probe_rs.subprocess, "Popen", lambda *a, **kw: fake_proc)
    cap = capture_probe_rs_rtt(
        mode="attach",
        chip="STM32F407ZETx",
        duration_s=1.0,
        out_raw_path=tmp_path / "cap.log",
        out_jsonl_path=tmp_path / "cap.jsonl",
    )
    assert cap["passed"] is True and cap["timed_out"] is True
    assert cap["record_count"] == 2
    assert Path(cap["jsonl_path"]).is_file()


def test_hil_runner_unified_backend_switching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "application").mkdir()
    (tmp_path / "application/fsm.c").write_text("int ok(void) { return 1; }\n", encoding="utf-8")
    elf = tmp_path / "build" / "fw.elf"
    elf.parent.mkdir()
    elf.write_bytes(b"\x7fELF")
    cfg = tmp_path / "mcu_flow.json"
    cfg.write_text(
        json.dumps({
            "project": "multi_backend",
            "target": "stm32",
            "device": "STM32F407ZETx",
            "build": {"system": "cmake", "elf": "build/fw.elf"},
            "gates": {"arch_check": True},
            "hardware": {
                "backend": "probe-rs",
                "probe": "0483:374b:123",
                "hse_mhz": 8,
                "expect_sysclk_mhz": 168,
                "register_targets": ["RCC.CR"],
                "register_expect": ["RCC.CR.HSERDY=1"],
                "capture_seconds": 3,
                "required_log_patterns": ["BOOT_OK"],
            },
        }),
        encoding="utf-8",
    )

    assert resolve_hw_backend_name({"flasher": "probe-rs"}) == "probe-rs"
    assert resolve_hw_backend_name({"backend": "openocd", "flasher": "jlink"}) == "openocd"
    with pytest.raises(ValueError, match="Unsupported hardware backend"):
        resolve_hw_backend_name({"backend": "magic-probe"})

    expected_tokens = {
        "probe-rs": "probe-rs",
        "jlink": "JLink",
        "openocd": "openocd",
        "pyocd": "pyocd",
    }
    for bk, tok in expected_tokens.items():
        man = run_hil_flow(cfg, dry_run=True, backend=bk, evidence_dir=tmp_path / f"ev_{bk}")
        assert man["status"] == "dry_run_passed"
        assert man["backend"] == bk
        assert man["hardware_verified"] is False
        st = {s["name"]: s for s in man["stages"]}
        assert tok in " ".join(st["flash"]["planned_commands"][0])
        assert "--backend" in st["clock_check"]["planned_commands"][0]
        assert bk in st["clock_check"]["planned_commands"][0]
        if bk == "probe-rs":
            assert "attach" in st["capture_log"]["planned_commands"][0]
        assert f"| Backend | `{bk}` |" in Path(man["report_path"]).read_text(encoding="utf-8")

    # Real mocked probe-rs flash + mock_log_path RTT JSONL artifact generation
    mock_log = tmp_path / "rtt.log"
    mock_log.write_text("[Terminal 0] 00:00:01.000 [I] [BOOT] BOOT_OK\n", encoding="utf-8")
    mock_json = tmp_path / "regs.json"
    mock_json.write_text(json.dumps({
        "memory": {
            "0x40023800": "0x03030000",
            "0x40023804": "0x07405408",
            "0x40023808": "0x0000940A",
            "0x40023C00": "0x00000705",
        }
    }), encoding="utf-8")
    svd_p = tmp_path / "f4.svd"
    svd_p.write_text(
        '<device><name>F4</name><peripherals><peripheral><name>RCC</name><baseAddress>0x40023800</baseAddress>'
        '<registers><register><name>CR</name><addressOffset>0x0</addressOffset><fields>'
        '<field><name>HSERDY</name><bitOffset>17</bitOffset><bitWidth>1</bitWidth></field>'
        '</fields></register></registers></peripheral></peripherals></device>',
        encoding="utf-8",
    )
    cfg.write_text(
        json.dumps({
            "project": "pr_real_mock",
            "target": "stm32",
            "device": "STM32F407ZETx",
            "build": {"system": "cmake", "elf": "build/fw.elf"},
            "hardware": {
                "backend": "probe-rs",
                "mock_json": "regs.json",
                "mock_log_path": "rtt.log",
                "svd_path": "f4.svd",
                "hse_mhz": 8,
                "expect_sysclk_mhz": 168,
                "register_targets": ["RCC.CR"],
                "register_expect": ["RCC.CR.HSERDY=1"],
                "required_log_patterns": ["BOOT_OK"],
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_mcu_flow.hil_runner.subprocess.run", lambda cmd, **kw: _cp(cmd, stdout="ok"))
    man_real = run_hil_flow(cfg, confirm_output_safe=True, evidence_dir=tmp_path / "ev_real")
    assert man_real["passed"] is True and man_real["hardware_verified"] is True
    assert (tmp_path / "ev_real" / "capture.jsonl").is_file()


def test_v05_cli_27_subcommands_and_26_mcp_tools(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    assert __version__ == "0.5.0"

    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) == 27
    assert {"probe-rs-info", "probe-rs-flash", "probe-rs-rtt", "probe-rs-reset"} <= subcommands

    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELF")
    raw_log = tmp_path / "raw.log"
    raw_log.write_text("[Terminal 0] 01:02:03.400 [I] [BOOT] ok\n", encoding="utf-8")

    assert cli_main(["probe-rs-flash", str(elf), "--chip", "STM32F407ZETx", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    assert cli_main(["probe-rs-reset", "--chip", "STM32F407ZETx", "--method", "pin", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    out_jsonl = tmp_path / "cli.jsonl"
    assert cli_main(["probe-rs-rtt", "--input-log", str(raw_log), "--out-jsonl", str(out_jsonl), "--json"]) == 0
    rtt_cli = json.loads(capsys.readouterr().out)
    assert rtt_cli["record_count"] == 1 and rtt_cli["audit"]["passed"] is True

    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: "/usr/bin/probe-rs")
    monkeypatch.setattr(
        probe_rs.subprocess,
        "run",
        lambda cmd, **kw: _cp(cmd, stdout='{"chip":"STM32F407ZETx","cores":[],"memory_map":[]}'),
    )
    assert cli_main(["probe-rs-info", "--chip", "STM32F407ZETx", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["chip"] == "STM32F407ZETx"

    # MCP tools/list -> 26 tools + direct tool calls
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 200, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) == 26
    assert {"mcu_probe_rs_info", "mcu_probe_rs_flash", "mcu_probe_rs_rtt", "mcu_probe_rs_reset"} <= tool_names

    m_info = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 201, "method": "tools/call",
        "params": {"name": "mcu_probe_rs_info", "arguments": {"chip": "STM32F407ZETx"}},
    })
    assert m_info is not None and m_info["result"]["isError"] is False

    m_flash = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 202, "method": "tools/call",
        "params": {"name": "mcu_probe_rs_flash", "arguments": {"image_path": str(elf), "chip": "STM32F407ZETx", "dry_run": True}},
    })
    assert m_flash is not None and m_flash["result"]["isError"] is False

    m_rtt = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 203, "method": "tools/call",
        "params": {"name": "mcu_probe_rs_rtt", "arguments": {"raw_text": "[CH0] 00:00:01.000 [I] ok\n"}},
    })
    assert m_rtt is not None and m_rtt["result"]["isError"] is False
    assert json.loads(m_rtt["result"]["content"][0]["text"])["audit"]["passed"] is True

    m_rst = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 204, "method": "tools/call",
        "params": {"name": "mcu_probe_rs_reset", "arguments": {"chip": "STM32F407ZETx", "dry_run": True}},
    })
    assert m_rst is not None and m_rst["result"]["isError"] is False
