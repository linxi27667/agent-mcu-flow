"""Offline mock & loopback unit tests for agent-mcu-flow v0.6.0: virtual / velxio HIL backends."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import socket
import struct
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_mcu_flow import __version__, env_detect, probe_rs
from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.hil_runner import resolve_hw_backend_name, run_hil_flow
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.svd import analyze_stm32_clock, decode_cortex_m_fault, read_and_assert_registers
from agent_mcu_flow.virtual_hil import (
    VirtualScenarioBackend,
    check_virtual_flash_image,
    probe_velxio,
    run_velxio_hil_session,
    run_virtual_hil_scenario,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_VHIL = REPO_ROOT / "examples" / "virtual-hil"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _make_elf32(machine: int, entry: int = 0x08000101) -> bytes:
    buf = bytearray(52)
    buf[0:4] = b"\x7fELF"
    buf[4] = 1  # ELFCLASS32
    buf[5] = 1  # ELFDATA2LSB
    buf[6] = 1  # EV_CURRENT
    struct.pack_into("<H", buf, 16, 2)  # ET_EXEC
    struct.pack_into("<H", buf, 18, machine)
    struct.pack_into("<I", buf, 20, 1)
    struct.pack_into("<I", buf, 24, entry)
    return bytes(buf)


class _MiniVelxioServer:
    """Minimal stdlib HTTP + RFC 6455 WebSocket mock mimicking Velxio OSS endpoints."""

    def __init__(self, *, overlay: str = "oss", ws_events: list[dict[str, Any]] | None = None):
        self.overlay = overlay
        self.ws_events = ws_events or []
        self.received_ws_msgs: list[dict[str, Any]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _send_http_json(self, conn: socket.socket, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        resp = (
            f"HTTP/1.1 {status} OK\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + raw
        conn.sendall(resp)

    def _ws_send_json(self, conn: socket.socket, obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode("utf-8")
        hdr = bytearray([0x81])
        if len(data) < 126:
            hdr.append(len(data))
        elif len(data) < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", len(data)))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", len(data)))
        conn.sendall(bytes(hdr) + data)

    def _ws_recv_exact(self, conn: socket.socket, buf: bytearray, n: int) -> bytes:
        while len(buf) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        try:
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            sep = buf.index(b"\r\n\r\n")
            head = bytes(buf[:sep]).decode("iso-8859-1")
            del buf[: sep + 4]
            lines = head.split("\r\n")
            parts = lines[0].split(" ")
            path = parts[1] if len(parts) >= 2 else "/"
            hdrs: dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()

            if path == "/health":
                self._send_http_json(conn, 200, {"status": "healthy"})
                return
            if path == "/":
                self._send_http_json(conn, 200, {"message": "Arduino Emulator API", "version": "1.0.0"})
                return
            if path == "/health/libcache":
                self._send_http_json(conn, 200, {"status": "healthy", "overlay": self.overlay})
                return
            if path.startswith("/api/simulation/ws/") and hdrs.get("upgrade", "").lower() == "websocket":
                key = hdrs["sec-websocket-key"]
                accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                # Read incoming client start/stimuli frames, then emit configured events
                try:
                    for _ in range(4):
                        b0, b1 = self._ws_recv_exact(conn, buf, 2)
                        opcode = b0 & 0x0F
                        if opcode == 0x8:
                            return
                        masked = bool(b1 & 0x80)
                        length = b1 & 0x7F
                        if length == 126:
                            length = struct.unpack("!H", self._ws_recv_exact(conn, buf, 2))[0]
                        mask = self._ws_recv_exact(conn, buf, 4) if masked else b""
                        payload = self._ws_recv_exact(conn, buf, length)
                        if masked:
                            payload = bytes(x ^ mask[i & 3] for i, x in enumerate(payload))
                        msg = json.loads(payload.decode("utf-8"))
                        self.received_ws_msgs.append(msg)
                        if msg.get("type") in {"start_esp32", "start_stm32"} and not self.received_ws_msgs[-1].get("type"):
                            break
                        if len(self.received_ws_msgs) >= 2:
                            break
                except (EOFError, TimeoutError, OSError):
                    pass
                for ev in self.ws_events:
                    self._ws_send_json(conn, ev)
                conn.sendall(bytes([0x88, 0x00]))
                return

            self._send_http_json(conn, 404, {"detail": "not found"})
        except OSError:
            pass
        finally:
            conn.close()


def test_virtual_flash_image_checks(tmp_path: Path) -> None:
    arm_elf = tmp_path / "stm32.elf"
    arm_elf.write_bytes(_make_elf32(40))
    ok_arm = check_virtual_flash_image(arm_elf, target="stm32")
    assert ok_arm["passed"] is True and ok_arm["arch"] == "arm" and ok_arm["virtual_flash_only"] is True
    assert len(ok_arm["sha256"]) == 64

    bad_arch = check_virtual_flash_image(arm_elf, target="esp32")
    assert bad_arch["passed"] is False and "does not match" in bad_arch["errors"][0]

    xtensa_elf = tmp_path / "esp32s3.elf"
    xtensa_elf.write_bytes(_make_elf32(94, entry=0x40378000))
    assert check_virtual_flash_image(xtensa_elf, target="esp32")["passed"] is True

    rv_elf = tmp_path / "esp32c3.elf"
    rv_elf.write_bytes(_make_elf32(243))
    assert check_virtual_flash_image(rv_elf, target="esp32")["passed"] is True

    hex_ok = tmp_path / "fw.hex"
    hex_ok.write_text(":020000040800F2\n:00000001FF\n", encoding="utf-8")
    assert check_virtual_flash_image(hex_ok, target="stm32")["passed"] is True

    hex_no_eof = tmp_path / "noeof.hex"
    hex_no_eof.write_text(":020000040800F2\n", encoding="utf-8")
    res_hex = check_virtual_flash_image(hex_no_eof, target="stm32")
    assert res_hex["passed"] is True and res_hex["warnings"]

    raw_bin = tmp_path / "fw.bin"
    raw_bin.write_bytes(b"\x01\x02\x03\x04")
    assert check_virtual_flash_image(raw_bin, target="stm32")["passed"] is False
    assert check_virtual_flash_image(raw_bin, target="stm32", base_address="0x08000000")["passed"] is True

    uf2 = tmp_path / "fw.uf2"
    uf2.write_bytes(b"UF2\n\x57\x51\x5d\x9e" + b"\x00" * 504)
    assert check_virtual_flash_image(uf2, target="rp2040")["passed"] is True

    assert check_virtual_flash_image(tmp_path / "missing.elf", allow_missing_image=False)["passed"] is False
    assert check_virtual_flash_image(tmp_path / "missing.elf", allow_missing_image=True)["passed"] is True


def test_virtual_playbook_examples_and_svd_clock_reuse(tmp_path: Path) -> None:
    stm_scenario = EXAMPLES_VHIL / "stm32f407_safety_scenario.json"
    out_dir = tmp_path / "vhil_out"
    rep = run_virtual_hil_scenario(stm_scenario, out_dir=out_dir)
    assert rep["passed"] is True, rep["errors"]
    assert rep["hardware_verified"] is False
    assert rep["virtual_verified"] is True
    assert rep["simulation_backend"] == "virtual"
    assert rep["engine"] == "playbook"
    assert rep["final_state"] == "SAFETY_FAULT"
    assert rep["final_pins"]["PG13"] == 1
    assert rep["rtt_audit"]["passed"] is True
    assert Path(rep["artifacts"]["report_path"]).is_file()
    assert Path(rep["artifacts"]["rtt_jsonl_path"]).is_file()

    esp_rep = run_virtual_hil_scenario(EXAMPLES_VHIL / "esp32s3_velxio_scenario.json")
    assert esp_rep["passed"] is True and esp_rep["hardware_verified"] is False and esp_rep["virtual_verified"] is True

    # Reuse zero-dep clock, SVD, and fault-decode engines directly on VirtualScenarioBackend
    vb = VirtualScenarioBackend(stm_scenario)
    clk = analyze_stm32_clock("STM32F407ZETx", vb, hse_mhz=8.0, expect_sysclk_mhz=168.0)
    assert clk["passed"] is True and clk["clocks_mhz"]["SYSCLK"] == 168.0

    svd_p = tmp_path / "mini.svd"
    svd_p.write_text(
        '<device><name>F4</name><peripherals><peripheral><name>RCC</name><baseAddress>0x40023800</baseAddress>'
        '<registers><register><name>CR</name><addressOffset>0</addressOffset><fields>'
        '<field><name>HSERDY</name><bitOffset>17</bitOffset><bitWidth>1</bitWidth></field>'
        '</fields></register></registers></peripheral></peripherals></device>',
        encoding="utf-8",
    )
    assert read_and_assert_registers(svd_p, vb, ["RCC.CR"], expectations=["RCC.CR.HSERDY=1"])["passed"] is True
    assert decode_cortex_m_fault(vb, core="cortex-m4")["core_arch"] == "cortex-m4"

    # Negative assertion verification (panic + missing pattern + wrong GPIO)
    bad = run_virtual_hil_scenario({
        "project": "bad_sim",
        "target": "stm32",
        "allow_missing_image": True,
        "initial_state": "IDLE",
        "events": [{"type": "rtt_tx", "channel": 0, "level": "E", "virtual_ms": 5, "message": "HardFault at 0x08001000"}],
        "assertions": {
            "required_log_patterns": ["BOOT_OK"],
            "forbidden_log_patterns": ["HardFault"],
            "expect_gpio": [{"pin": "PG13", "state": 1}],
            "expect_states": ["IDLE", "RUN"],
            "expect_memory": {"0x40023C00": "0x00000705"},
        },
    })
    assert bad["passed"] is False and bad["virtual_verified"] is False and bad["hardware_verified"] is False
    assert len(bad["errors"]) >= 5


def test_virtual_jsonl_worker_example_subprocess(tmp_path: Path) -> None:
    worker_py = EXAMPLES_VHIL / "sample_jsonl_worker.py"
    rep = run_virtual_hil_scenario(
        {
            "project": "worker_demo",
            "target": "stm32",
            "device": "STM32F407ZETx",
            "allow_missing_image": True,
            "worker_cmd": [sys.executable, str(worker_py)],
            "virtual_ms": 500,
            "stimuli": [
                {"at_ms": 50, "cmd": "step_ms", "duration_ms": 20},
                {"at_ms": 100, "cmd": "set_pin", "pin": "PA0", "value": 1},
                {"at_ms": 120, "cmd": "read_mem", "address": 0x40023C00, "words": 1},
            ],
            "assertions": {
                "required_log_patterns": ["BOOT_OK", "SAFETY_PRECHECK -> SAFETY_FAULT"],
                "forbidden_log_patterns": ["HardFault"],
                "expect_gpio": [{"pin": "PG13", "state": 1}],
                "expect_states": ["SAFETY_PRECHECK", "SAFETY_FAULT"],
                "expect_final_state": "SAFETY_FAULT",
                "expect_memory": {"0x40023C00": "0x00000705"},
            },
        },
        out_dir=tmp_path / "worker_out",
    )
    assert rep["passed"] is True, rep["errors"]
    assert rep["engine"] == "worker"
    assert rep["hardware_verified"] is False
    assert rep["virtual_verified"] is True
    assert "[sample-worker] booted" in rep["stderr"]
    assert rep["memory_hex"]["0x40023C00"] == "0x00000705"


def test_velxio_offline_mcp_only_oss_and_ws_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VELXIO_URL", raising=False)
    monkeypatch.delenv("VELXIO_CLI", raising=False)
    monkeypatch.delenv("VELXIO_MCP_SCRIPT", raising=False)

    # 1. Offline never fakes availability or pass
    off_probe = probe_velxio(probe_default_local=False)
    assert off_probe["available"] is False and off_probe["mode"] == "offline"
    assert "docker_run" in off_probe["setup_hints"]

    off_rep = run_velxio_hil_session(
        EXAMPLES_VHIL / "esp32s3_velxio_scenario.json",
        probe_default_local=False,
        out_dir=tmp_path / "vel_off",
    )
    assert off_rep["passed"] is False and off_rep["connected"] is False
    assert off_rep["virtual_verified"] is False and off_rep["hardware_verified"] is False
    assert off_rep["status"] == "unavailable"
    assert Path(off_rep["artifacts"]["report_path"]).is_file()

    # 2. MCP script only -> honest mcp_only status
    fake_mcp = tmp_path / "mcp_server.py"
    fake_mcp.write_text("# stub\n", encoding="utf-8")
    mcp_probe = probe_velxio(mcp_script=str(fake_mcp), probe_default_local=False)
    assert mcp_probe["available"] is False and mcp_probe["mode"] == "mcp_only"

    # 3. Mock Velxio OSS HTTP + WebSocket server
    srv = _MiniVelxioServer(
        overlay="oss",
        ws_events=[
            {"type": "system", "data": {"event": "booted", "virtual_ms": 5}},
            {"type": "serial_output", "data": {"uart": 0, "data": "[BOOT] ESP32-S3 BOOT_OK\n[FSM] SAFETY INIT -> READY\n", "virtual_ms": 20}},
            {"type": "gpio_change", "data": {"pin": "GPIO2", "state": 1, "virtual_ms": 40}},
            {"type": "system", "data": {"event": "stopped", "virtual_ms": 60}},
        ],
    )
    srv.start()
    try:
        live_probe = probe_velxio(url=srv.url, probe_default_local=False)
        assert live_probe["available"] is True and live_probe["mode"] == "http" and live_probe["edition"] == "oss"

        # STM32 on OSS is honestly marked unsupported_board
        stm_oss = run_velxio_hil_session(
            EXAMPLES_VHIL / "stm32f407_safety_scenario.json",
            url=srv.url,
            probe_default_local=False,
        )
        assert stm_oss["passed"] is False and stm_oss["status"] == "unsupported_board"
        assert stm_oss["virtual_verified"] is False and stm_oss["hardware_verified"] is False

        # ESP32-S3 over real RFC 6455 WebSocket passes end-to-end
        esp_live = run_velxio_hil_session(
            {
                "project": "esp_ws_test",
                "target": "esp32",
                "device": "esp32s3",
                "allow_missing_image": True,
                "stimuli": [{"at_ms": 10, "cmd": "set_pin", "pin": "GPIO0", "value": 0}],
                "assertions": {
                    "required_log_patterns": ["BOOT_OK", "\\[FSM\\] SAFETY"],
                    "forbidden_log_patterns": ["Guru Meditation"],
                    "expect_gpio": [{"pin": "GPIO2", "state": 1}],
                },
            },
            url=srv.url,
            probe_default_local=False,
            timeout_s=3.0,
            out_dir=tmp_path / "vel_ws",
        )
        assert esp_live["passed"] is True, esp_live["errors"]
        assert esp_live["connected"] is True and esp_live["engine"] == "velxio_http_ws"
        assert esp_live["hardware_verified"] is False and esp_live["virtual_verified"] is True
        assert any(m.get("type") == "start_esp32" for m in srv.received_ws_msgs)
        assert any(m.get("type") == "esp32_gpio_in" for m in srv.received_ws_msgs)
    finally:
        srv.stop()


def test_velxio_cli_bridge_mode(tmp_path: Path) -> None:
    # Wrap sample_jsonl_worker.py via explicit cli_path
    worker_py = EXAMPLES_VHIL / "sample_jsonl_worker.py"
    rep = run_velxio_hil_session(
        {
            "project": "vel_cli",
            "target": "esp32",
            "device": "esp32s3",
            "allow_missing_image": True,
            "velxio": {"cli_args": [str(worker_py)]},
            "stimuli": [{"at_ms": 10, "cmd": "set_pin", "pin": "PA0", "value": 1}],
            "assertions": {"required_log_patterns": ["BOOT_OK"]},
        },
        cli_path=sys.executable,
        probe_default_local=False,
    )
    assert rep["passed"] is True and rep["engine"] == "velxio_cli"
    assert rep["hardware_verified"] is False and rep["virtual_verified"] is True


def test_hil_runner_six_backends_and_virtual_example_flow(tmp_path: Path) -> None:
    # 1. Run real example mcu_flow.virtual.json (no confirm_output_safe required!)
    man_v = run_hil_flow(
        EXAMPLES_VHIL / "mcu_flow.virtual.json",
        backend="virtual",
        evidence_dir=tmp_path / "ev_v",
    )
    assert man_v["passed"] is True, man_v
    assert man_v["status"] == "virtual_passed"
    assert man_v["backend"] == "virtual"
    assert man_v["simulation_backend"] == "virtual"
    assert man_v["hardware_verified"] is False
    assert man_v["virtual_verified"] is True
    stage_names = {s["name"] for s in man_v["stages"]}
    assert {"arch_check", "virtual_flash_check", "virtual_sim", "clock_check"} <= stage_names
    report_md = Path(man_v["report_path"]).read_text(encoding="utf-8")
    assert "NOT VERIFIED (virtual simulation only)" in report_md
    assert "| Virtual Verification | **VERIFIED** |" in report_md

    # 2. Dry-run keeps virtual_verified=False and hardware_verified=False
    man_dry = run_hil_flow(
        EXAMPLES_VHIL / "mcu_flow.virtual.json",
        backend="virtual",
        dry_run=True,
        evidence_dir=tmp_path / "ev_vdry",
    )
    assert man_dry["status"] == "dry_run_passed"
    assert man_dry["virtual_verified"] is False and man_dry["hardware_verified"] is False

    # 3. Unified backend resolver accepts all 6 backends
    for bk in ("probe-rs", "jlink", "openocd", "pyocd", "virtual", "velxio"):
        assert resolve_hw_backend_name({}, override=bk) == bk
    assert resolve_hw_backend_name({}, virtual_hw={"enabled": True}) == "virtual"

    # 4. Offline velxio inside hil-run fails honestly
    offline_cfg = tmp_path / "vel_flow.json"
    offline_cfg.write_text(
        json.dumps({
            "project": "vel_offline_flow",
            "target": "esp32",
            "device": "esp32s3",
            "hardware": {"backend": "velxio"},
            "virtual_hardware": {
                "enabled": True,
                "backend": "velxio",
                "allow_missing_image": True,
                "velxio": {"url": "http://127.0.0.1:1"},
            },
        }),
        encoding="utf-8",
    )
    man_vel = run_hil_flow(offline_cfg, evidence_dir=tmp_path / "ev_vel_off")
    assert man_vel["passed"] is False
    assert man_vel["virtual_verified"] is False
    assert man_vel["hardware_verified"] is False


def test_v06_cli_29_subcommands_28_mcp_tools_and_diagnostics(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert __version__ == "0.8.0"

    # Polished probe-rs diagnostics + env_detect virtual_hil status
    monkeypatch.setattr(probe_rs, "find_probe_rs", lambda explicit=None: None)
    hints = probe_rs.probe_rs_install_hints()
    assert hints["recommended_cmd"]
    assert hints["verify_cmd"] == "probe-rs --version && probe-rs list"
    assert "--backend virtual" in hints["boardless_fallback"]
    err = probe_rs.ProbeRsNotFoundError()
    assert hints["verify_cmd"] in str(err) and "--backend virtual" in str(err)

    monkeypatch.setattr(env_detect, "find_probe_rs", lambda: None)
    env = env_detect.detect_environment(tmp_path)
    assert env["virtual_hil"]["virtual_backend_ready"] is True

    # CLI: 29 subcommands
    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) >= 29
    assert {"virtual-hil", "velxio-probe"} <= subcommands

    rc = cli_main([
        "virtual-hil",
        str(EXAMPLES_VHIL / "stm32f407_safety_scenario.json"),
        "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["virtual_verified"] is True and cli_out["hardware_verified"] is False

    rc_clk = cli_main([
        "clock-check",
        "--backend", "virtual",
        "--scenario", str(EXAMPLES_VHIL / "stm32f407_safety_scenario.json"),
        "--family", "STM32F407ZE",
        "--hse-mhz", "8",
        "--expect-sysclk-mhz", "168",
        "--json",
    ])
    assert rc_clk == 0
    assert json.loads(capsys.readouterr().out)["clocks_mhz"]["SYSCLK"] == 168.0

    rc_vp = cli_main(["velxio-probe", "--no-default-local", "--json"])
    assert rc_vp == 2
    assert json.loads(capsys.readouterr().out)["available"] is False

    # MCP: 28 tools + direct calls
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 300, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) >= 28
    assert {"mcu_virtual_hil_run", "mcu_velxio_probe"} <= tool_names

    m_vhil = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 301, "method": "tools/call",
        "params": {
            "name": "mcu_virtual_hil_run",
            "arguments": {"scenario_path": str(EXAMPLES_VHIL / "stm32f407_safety_scenario.json")},
        },
    })
    assert m_vhil is not None and m_vhil["result"]["isError"] is False
    assert json.loads(m_vhil["result"]["content"][0]["text"])["virtual_verified"] is True

    m_vp = handle_jsonrpc_message({
        "jsonrpc": "2.0", "id": 302, "method": "tools/call",
        "params": {"name": "mcu_velxio_probe", "arguments": {"probe_default_local": False}},
    })
    assert m_vp is not None and m_vp["result"]["isError"] is False
    assert json.loads(m_vp["result"]["content"][0]["text"])["available"] is False
