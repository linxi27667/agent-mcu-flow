"""Zero-dependency CMSIS-SVD parser, J-Link CLI/GDB reader, STM32 clock verifier, and Cortex-M fault decoder."""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class SvdField:
    name: str
    bit_offset: int
    bit_width: int
    description: str = ""
    access: str = ""
    enums: dict[int, str] = field(default_factory=dict)

    @property
    def msb(self) -> int:
        return self.bit_offset + self.bit_width - 1

    @property
    def lsb(self) -> int:
        return self.bit_offset

    def extract(self, reg_value: int) -> int:
        mask = (1 << self.bit_width) - 1
        return (reg_value >> self.bit_offset) & mask


@dataclass
class SvdRegister:
    name: str
    address_offset: int
    size: int = 32
    reset_value: int | None = None
    access: str = ""
    description: str = ""
    fields: list[SvdField] = field(default_factory=list)


@dataclass
class SvdPeripheral:
    name: str
    base_address: int
    group_name: str = ""
    description: str = ""
    registers: dict[str, SvdRegister] = field(default_factory=dict)


def parse_int(text: str | None) -> int | None:
    if text is None:
        return None
    s = text.strip()
    if not s:
        return None
    if s.startswith("#"):
        bits = s[1:].replace("_", "")
        if set(bits) <= {"0", "1"}:
            return int(bits, 2)
        return None
    try:
        return int(s, 0)
    except ValueError:
        return None


def _clean_ws(text: str | None) -> str:
    return re.sub(r"\s+", " ", text).strip() if text else ""


def _find_first_file(candidates: list[str | Path]) -> str | None:
    for item in candidates:
        if item and Path(item).is_file():
            return str(Path(item).resolve())
    return None


def find_segger_tool(name: str, explicit: str | None = None) -> str | None:
    if explicit:
        return _find_first_file([explicit])
    hit = shutil.which(name)
    if hit:
        return hit
    roots = [
        Path(r"C:\Program Files\SEGGER\JLink"),
        Path(r"C:\Program Files (x86)\SEGGER\JLink"),
        Path("/opt/SEGGER/JLink"),
    ]
    for parent in (Path(r"C:\Program Files\SEGGER"), Path(r"C:\Program Files (x86)\SEGGER")):
        if parent.is_dir():
            roots.extend(sorted(parent.glob("JLink*"), reverse=True))
    return _find_first_file([r / name for r in roots])


def find_arm_tool(name: str, explicit: str | None = None) -> str | None:
    if explicit:
        return _find_first_file([explicit])
    hit = shutil.which(name)
    if hit:
        return hit
    exe = name if name.lower().endswith(".exe") or os.name != "nt" else f"{name}.exe"
    extra = [Path(p) for p in os.environ.get("ARM_TOOLCHAIN_DIR", "").split(os.pathsep) if p]
    for root in (
        *extra,
        Path(r"C:\ST"),
        Path(r"C:\Program Files\STMicroelectronics"),
        Path(r"C:\Program Files (x86)\Arm GNU Toolchain arm-none-eabi"),
        Path(r"C:\Program Files\Arm GNU Toolchain arm-none-eabi"),
    ):
        if root.is_dir():
            for match in root.rglob(exe):
                if match.is_file():
                    return str(match.resolve())
    return None


def discover_svd(device: str | None, explicit_svd: str | None = None) -> str | None:
    if explicit_svd:
        p = Path(explicit_svd)
        if not p.is_file():
            raise FileNotFoundError(f"SVD file not found: {explicit_svd}")
        return str(p.resolve())
    if not device:
        return None
    key = re.sub(r"[^A-Za-z0-9]", "", device).upper()
    prefixes = [key]
    m = re.match(r"^(STM32[A-Z]\d{2,3})", key)
    if m:
        prefixes.append(m.group(1))
        prefixes.append(m.group(1)[:-1] + "X")
    extra_svd = [Path(p) for p in os.environ.get("SVD_SEARCH_DIRS", "").split(os.pathsep) if p]
    search_roots = [
        Path.cwd(),
        *extra_svd,
        Path(r"C:\ST"),
        Path(r"C:\Program Files\STMicroelectronics"),
        Path(r"C:\Keil_v5\ARM\PACK"),
        Path.home() / "AppData/Local/Arm/Packs",
    ]
    candidates: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            for svd in root.rglob("*.svd"):
                stem = re.sub(r"[^A-Za-z0-9]", "", svd.stem).upper()
                if any(stem.startswith(pref) or pref.startswith(stem) for pref in prefixes if len(pref) >= 6):
                    candidates.append(svd)
                    if len(candidates) >= 10:
                        break
        except OSError:
            continue
        if candidates:
            break
    if not candidates:
        return None
    candidates.sort(key=lambda p: (-sum(p.stem.upper().startswith(pr[:7]) for pr in prefixes), len(p.name)))
    return str(candidates[0].resolve())


class SvdDevice:
    """Zero-dependency CMSIS-SVD parser supporting derivedFrom, cluster, dim arrays, and enums."""

    def __init__(self, svd_path: str | Path):
        self.path = Path(svd_path).resolve()
        self.name = self.path.stem
        self.peripherals: dict[str, SvdPeripheral] = {}
        self._parse()

    @staticmethod
    def _tag(elem: ET.Element) -> str:
        return elem.tag.rsplit("}", 1)[-1]

    @classmethod
    def _child_text(cls, elem: ET.Element, name: str) -> str | None:
        for child in elem:
            if cls._tag(child) == name:
                return child.text
        return None

    @classmethod
    def _children(cls, elem: ET.Element, name: str) -> list[ET.Element]:
        return [c for c in elem if cls._tag(c) == name]

    def _parse_enums(self, field_elem: ET.Element) -> dict[int, str]:
        enums: dict[int, str] = {}
        for evs in self._children(field_elem, "enumeratedValues"):
            for ev in self._children(evs, "enumeratedValue"):
                val = parse_int(self._child_text(ev, "value"))
                ename = _clean_ws(self._child_text(ev, "name"))
                edesc = _clean_ws(self._child_text(ev, "description"))
                if val is not None:
                    enums[val] = f"{ename}: {edesc}" if (ename and edesc and edesc != ename) else (ename or edesc)
        return enums

    def _parse_field(self, f_elem: ET.Element) -> SvdField | None:
        fname = _clean_ws(self._child_text(f_elem, "name"))
        if not fname:
            return None
        bit_range = self._child_text(f_elem, "bitRange")
        bit_offset = parse_int(self._child_text(f_elem, "bitOffset"))
        bit_width = parse_int(self._child_text(f_elem, "bitWidth"))
        lsb = parse_int(self._child_text(f_elem, "lsb"))
        msb = parse_int(self._child_text(f_elem, "msb"))

        if bit_range:
            m = re.match(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", bit_range.strip())
            if m:
                hi, lo = int(m.group(1)), int(m.group(2))
                bit_offset = min(hi, lo)
                bit_width = abs(hi - lo) + 1
        elif lsb is not None and msb is not None:
            bit_offset = min(msb, lsb)
            bit_width = abs(msb - lsb) + 1

        if bit_offset is None or bit_width is None:
            return None

        return SvdField(
            name=fname,
            bit_offset=bit_offset,
            bit_width=bit_width,
            description=_clean_ws(self._child_text(f_elem, "description")),
            access=_clean_ws(self._child_text(f_elem, "access")),
            enums=self._parse_enums(f_elem),
        )

    def _parse_register_elem(self, r_elem: ET.Element, prefix: str = "", base_offset: int = 0) -> list[SvdRegister]:
        raw_name = _clean_ws(self._child_text(r_elem, "name"))
        offset = parse_int(self._child_text(r_elem, "addressOffset"))
        if not raw_name or offset is None:
            return []
        size = parse_int(self._child_text(r_elem, "size")) or 32
        reset_value = parse_int(self._child_text(r_elem, "resetValue"))
        access = _clean_ws(self._child_text(r_elem, "access"))
        desc = _clean_ws(self._child_text(r_elem, "description"))

        fields: list[SvdField] = []
        for f_cont in self._children(r_elem, "fields"):
            for f_elem in self._children(f_cont, "field"):
                fld = self._parse_field(f_elem)
                if fld is not None:
                    fields.append(fld)
        fields.sort(key=lambda f: f.bit_offset, reverse=True)

        dim = parse_int(self._child_text(r_elem, "dim"))
        dim_inc = parse_int(self._child_text(r_elem, "dimIncrement"))
        dim_idx_raw = _clean_ws(self._child_text(r_elem, "dimIndex"))
        if dim and dim > 1 and dim_inc is not None and "%s" in raw_name:
            indices: list[str] = []
            if dim_idx_raw:
                if "-" in dim_idx_raw and "," not in dim_idx_raw:
                    lo, hi = dim_idx_raw.split("-", 1)
                    if lo.isdigit() and hi.isdigit():
                        indices = [str(i) for i in range(int(lo), int(hi) + 1)]
                if not indices:
                    indices = [tok.strip() for tok in dim_idx_raw.split(",") if tok.strip()]
            if len(indices) != dim:
                indices = [str(i) for i in range(dim)]
            return [
                SvdRegister(
                    name=prefix + raw_name.replace("%s", token),
                    address_offset=base_offset + offset + idx * dim_inc,
                    size=size,
                    reset_value=reset_value,
                    access=access,
                    description=desc,
                    fields=copy.deepcopy(fields),
                )
                for idx, token in enumerate(indices)
            ]

        return [
            SvdRegister(
                name=prefix + raw_name.replace("%s", "0"),
                address_offset=base_offset + offset,
                size=size,
                reset_value=reset_value,
                access=access,
                description=desc,
                fields=fields,
            )
        ]

    def _parse_registers_container(self, container: ET.Element, prefix: str = "", base_offset: int = 0) -> dict[str, SvdRegister]:
        regs: dict[str, SvdRegister] = {}
        for child in container:
            tag = self._tag(child)
            if tag == "register":
                for reg in self._parse_register_elem(child, prefix=prefix, base_offset=base_offset):
                    regs[reg.name.upper()] = reg
            elif tag == "cluster":
                cname = _clean_ws(self._child_text(child, "name"))
                coff = parse_int(self._child_text(child, "addressOffset")) or 0
                cprefix = f"{prefix}{cname}_" if cname else prefix
                regs.update(self._parse_registers_container(child, prefix=cprefix, base_offset=base_offset + coff))
        return regs

    def _parse(self) -> None:
        root = ET.parse(self.path).getroot()
        dev_name = _clean_ws(self._child_text(root, "name"))
        if dev_name:
            self.name = dev_name

        pending: list[tuple[ET.Element, str | None]] = []
        for p_cont in self._children(root, "peripherals"):
            for p_elem in self._children(p_cont, "peripheral"):
                pending.append((p_elem, p_elem.attrib.get("derivedFrom")))

        for _ in range(4):
            next_pending = []
            for p_elem, derived_from in pending:
                pname = _clean_ws(self._child_text(p_elem, "name"))
                base_addr = parse_int(self._child_text(p_elem, "baseAddress"))
                if not pname or base_addr is None:
                    continue
                if derived_from:
                    parent = self.peripherals.get(derived_from.upper())
                    if parent is None:
                        next_pending.append((p_elem, derived_from))
                        continue
                    regs = copy.deepcopy(parent.registers)
                    group = _clean_ws(self._child_text(p_elem, "groupName")) or parent.group_name
                    desc = _clean_ws(self._child_text(p_elem, "description")) or parent.description
                else:
                    regs = {}
                    group = _clean_ws(self._child_text(p_elem, "groupName"))
                    desc = _clean_ws(self._child_text(p_elem, "description"))

                for reg_cont in self._children(p_elem, "registers"):
                    regs.update(self._parse_registers_container(reg_cont))

                self.peripherals[pname.upper()] = SvdPeripheral(
                    name=pname,
                    base_address=base_addr,
                    group_name=group,
                    description=desc,
                    registers=regs,
                )
            if not next_pending:
                break
            pending = next_pending

    def get_peripheral(self, name: str) -> SvdPeripheral:
        periph = self.peripherals.get(name.upper())
        if periph is None:
            close = [p.name for k, p in self.peripherals.items() if name.upper() in k][:10]
            hint = f"; similar: {', '.join(close)}" if close else ""
            raise KeyError(f"Peripheral '{name}' not found in SVD{hint}")
        return periph

    def get_register(self, peripheral_name: str, register_name: str) -> tuple[SvdPeripheral, SvdRegister, int]:
        periph = self.get_peripheral(peripheral_name)
        reg = periph.registers.get(register_name.upper())
        if reg is None:
            close = [r.name for k, r in periph.registers.items() if register_name.upper() in k][:10]
            hint = f"; similar: {', '.join(close)}" if close else ""
            raise KeyError(f"Register '{register_name}' not found in '{periph.name}'{hint}")
        return periph, reg, periph.base_address + reg.address_offset


class TargetBackend:
    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        raise NotImplementedError

    def read_core_regs(self) -> dict[str, int]:
        raise NotImplementedError


class MockBackend(TargetBackend):
    def __init__(self, json_path: str | Path):
        data = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
        self.memory: dict[int, int] = {}
        for k, v in data.get("memory", {}).items():
            addr, val = parse_int(str(k)), parse_int(str(v))
            if addr is not None and val is not None:
                self.memory[addr] = val & 0xFFFFFFFF
        self.core_regs: dict[str, int] = {}
        for k, v in data.get("core_regs", {}).items():
            val = parse_int(str(v))
            if val is not None:
                self.core_regs[k.upper()] = val & 0xFFFFFFFF

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        out: dict[int, int] = {}
        for addr in addresses:
            if addr not in self.memory:
                raise KeyError(f"Mock snapshot missing address 0x{addr:08X}")
            out[addr] = self.memory[addr]
        return out

    def read_core_regs(self) -> dict[str, int]:
        return dict(self.core_regs)


class JLinkCommanderBackend(TargetBackend):
    def __init__(
        self,
        *,
        device: str,
        interface: str = "SWD",
        speed: int = 4000,
        usb_serial: str | None = None,
        jlink_exe: str | None = None,
    ):
        self.device = device
        self.interface = interface
        self.speed = speed
        self.usb_serial = usb_serial
        self.jlink_exe = find_segger_tool("JLink.exe", jlink_exe) or find_segger_tool("JLinkExe", jlink_exe)
        if not self.jlink_exe:
            raise FileNotFoundError("JLink.exe / JLinkExe not found")

    def _run_commands(self, commands: list[str]) -> str:
        with tempfile.TemporaryDirectory(prefix="amf-jlink-") as tmp:
            cmd_file = Path(tmp) / "script.jlink"
            log_file = Path(tmp) / "jlink.log"
            cmd_file.write_text("\n".join(commands) + "\n", encoding="ascii")
            args = [self.jlink_exe]
            if self.usb_serial:
                args += ["-USB", str(self.usb_serial)]
            args += [
                "-Device", self.device,
                "-If", self.interface,
                "-Speed", str(self.speed),
                "-AutoConnect", "1",
                "-NoGui", "1",
                "-CommandFile", str(cmd_file),
                "-Log", str(log_file),
            ]
            proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
            log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
            combined = log_text + "\n" + proc.stdout + "\n" + proc.stderr
            if re.search(r"(?i)cannot connect|failed to connect|no emulators connected|unknown device", combined):
                raise RuntimeError(f"J-Link connection failed:\n{combined.strip()[-1000:]}")
            return combined

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        unique_addrs = sorted(set(addresses))
        cmds = (["h"] if halt else []) + [f"mem32 0x{a:08X} 1" for a in unique_addrs] + (["g"] if halt else []) + ["q"]
        output = self._run_commands(cmds)
        parsed = {int(m.group(1), 16): int(m.group(2), 16) for m in re.finditer(r"^\s*([0-9A-Fa-f]{8})\s*=\s*([0-9A-Fa-f]{8})\b", output, re.M)}
        missing = [f"0x{a:08X}" for a in unique_addrs if a not in parsed]
        if missing:
            raise RuntimeError(f"J-Link missing readback for: {', '.join(missing)}")
        return {a: parsed[a] for a in unique_addrs}

    def read_core_regs(self) -> dict[str, int]:
        output = self._run_commands(["h", "regs", "q"])
        regs: dict[str, int] = {}
        for m in re.finditer(
            r"\b(R1[0-5]|R[0-9]|SP|MSP|PSP|LR|PC|XPSR|PSR|CONTROL|FAULTMASK|BASEPRI|PRIMASK)\s*=\s*([0-9A-Fa-f]{8})\b",
            output,
            re.I,
        ):
            name = "XPSR" if m.group(1).upper() == "PSR" else m.group(1).upper()
            regs[name] = int(m.group(2), 16)
        if "PC" not in regs:
            raise RuntimeError("Failed to parse core registers from J-Link output")
        return regs


class JLinkGdbBackend(TargetBackend):
    def __init__(
        self,
        *,
        device: str,
        interface: str = "SWD",
        speed: int = 4000,
        usb_serial: str | None = None,
        gdb_server_exe: str | None = None,
        gdb_exe: str | None = None,
        elf_path: str | None = None,
    ):
        self.device = device
        self.interface = interface
        self.speed = speed
        self.usb_serial = usb_serial
        self.elf_path = elf_path
        self.gdb_server_exe = find_segger_tool("JLinkGDBServerCL.exe", gdb_server_exe) or find_segger_tool("JLinkGDBServerCLExe", gdb_server_exe)
        self.gdb_exe = find_arm_tool("arm-none-eabi-gdb", gdb_exe) or find_arm_tool("gdb-multiarch", gdb_exe)
        if not self.gdb_server_exe:
            raise FileNotFoundError("JLinkGDBServerCL not found")
        if not self.gdb_exe:
            raise FileNotFoundError("arm-none-eabi-gdb / gdb-multiarch not found")

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _run_gdb_batch(self, gdb_cmds: list[str]) -> str:
        port, swoport, telport = self._free_port(), self._free_port(), self._free_port()
        srv_args = [
            self.gdb_server_exe, "-device", self.device, "-if", self.interface,
            "-speed", str(self.speed), "-port", str(port), "-swoport", str(swoport),
            "-telnetport", str(telport), "-noir", "-nohalt", "-nogui", "-singlerun", "-silent",
        ]
        if self.usb_serial:
            srv_args += ["-select", f"USB={self.usb_serial}"]

        server = subprocess.Popen(srv_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    out, err = server.communicate(timeout=2)
                    raise RuntimeError(f"JLinkGDBServerCL exited prematurely: {out}\n{err}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.15)
            cmd = [self.gdb_exe, "--batch"]
            if self.elf_path and Path(self.elf_path).is_file():
                cmd.append(str(Path(self.elf_path).resolve()))
            cmd += ["-ex", "set pagination off", "-ex", f"target remote 127.0.0.1:{port}"]
            for line in gdb_cmds:
                cmd += ["-ex", line]
            cmd += ["-ex", "detach", "-ex", "quit"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if proc.returncode != 0:
                raise RuntimeError(f"GDB failed (rc={proc.returncode}): {proc.stderr}")
            return proc.stdout
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        unique_addrs = sorted(set(addresses))
        output = self._run_gdb_batch([f"x/1wx 0x{a:08X}" for a in unique_addrs])
        parsed = {int(m.group(1), 16): int(m.group(2), 16) for m in re.finditer(r"0x([0-9A-Fa-f]+)(?:\s+<[^>]+>)?:\s+0x([0-9A-Fa-f]+)", output)}
        missing = [f"0x{a:08X}" for a in unique_addrs if a not in parsed]
        if missing:
            raise RuntimeError(f"GDB missing readback for: {', '.join(missing)}")
        return {a: parsed[a] for a in unique_addrs}

    def read_core_regs(self) -> dict[str, int]:
        output = self._run_gdb_batch(["monitor halt", "info registers all"])
        return {
            m.group(1).upper(): int(m.group(2), 16)
            for m in re.finditer(r"^\s*(r1[0-5]|r[0-9]|sp|msp|psp|lr|pc|xpsr|control|faultmask|basepri|primask)\s+0x([0-9A-Fa-f]+)", output, re.M | re.I)
        }


def query_svd_payload(svd_path: str | Path, peripheral: str | None = None, register: str | None = None) -> dict[str, Any]:
    dev = SvdDevice(svd_path)
    if not peripheral:
        return {
            "device": dev.name,
            "svd": str(dev.path),
            "peripherals": [
                {"name": p.name, "base_address": f"0x{p.base_address:08X}", "registers": len(p.registers)}
                for p in sorted(dev.peripherals.values(), key=lambda x: x.base_address)
            ],
        }
    periph = dev.get_peripheral(peripheral)
    if not register:
        return {
            "peripheral": periph.name,
            "base_address": f"0x{periph.base_address:08X}",
            "registers": [
                {
                    "name": r.name,
                    "offset": f"0x{r.address_offset:04X}",
                    "address": f"0x{periph.base_address + r.address_offset:08X}",
                    "reset_value": f"0x{r.reset_value:08X}" if r.reset_value is not None else None,
                    "description": r.description,
                }
                for r in sorted(periph.registers.values(), key=lambda x: x.address_offset)
            ],
        }
    _, reg, addr = dev.get_register(peripheral, register)
    return {
        "peripheral": periph.name,
        "register": reg.name,
        "address": f"0x{addr:08X}",
        "offset": f"0x{reg.address_offset:04X}",
        "reset_value": f"0x{reg.reset_value:08X}" if reg.reset_value is not None else None,
        "description": reg.description,
        "fields": [
            {
                "name": f.name,
                "bits": f"[{f.msb}:{f.lsb}]" if f.bit_width > 1 else f"[{f.lsb}]",
                "offset": f.bit_offset,
                "width": f.bit_width,
                "access": f.access,
                "description": f.description,
                "enums": f.enums,
            }
            for f in reg.fields
        ],
    }


def decode_register_value(periph: SvdPeripheral, reg: SvdRegister, value: int) -> dict[str, Any]:
    decoded_fields = []
    for fld in reg.fields:
        fval = fld.extract(value)
        entry: dict[str, Any] = {
            "name": fld.name,
            "bits": f"[{fld.msb}:{fld.lsb}]" if fld.bit_width > 1 else f"[{fld.lsb}]",
            "value": fval,
            "hex": f"0x{fval:X}",
        }
        if fval in fld.enums:
            entry["enum"] = fld.enums[fval]
        if fld.description:
            entry["description"] = fld.description
        decoded_fields.append(entry)
    return {
        "peripheral": periph.name,
        "register": reg.name,
        "address": f"0x{periph.base_address + reg.address_offset:08X}",
        "raw": value,
        "hex": f"0x{value:08X}",
        "fields": decoded_fields,
    }


def evaluate_expectation(expr: str, decoded_map: dict[str, dict[str, Any]]) -> tuple[bool, str]:
    m = re.match(r"^\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)(?:\.([A-Za-z0-9_]+))?\s*(==|=|!=|>=|<=|>|<)\s*(.+?)\s*$", expr)
    if not m:
        return False, f"Invalid assertion syntax: {expr}"
    p_name, r_name, f_name, op, rhs_raw = m.groups()
    expected = parse_int(rhs_raw)
    if expected is None:
        return False, f"Right-hand value must be an integer: {expr}"
    key = f"{p_name.upper()}.{r_name.upper()}"
    if key not in decoded_map:
        return False, f"Register {key} was not read"
    reg_info = decoded_map[key]
    if f_name:
        matched = [f for f in reg_info["fields"] if f["name"].upper() == f_name.upper()]
        if not matched:
            return False, f"Field {f_name} not found in {key}"
        actual = int(matched[0]["value"])
        label = f"{key}.{f_name.upper()}"
    else:
        actual = int(reg_info["raw"])
        label = key
    ops = {"=": actual == expected, "==": actual == expected, "!=": actual != expected, ">=": actual >= expected, "<=": actual <= expected, ">": actual > expected, "<": actual < expected}
    passed = ops[op]
    return passed, f"[{'PASS' if passed else 'FAIL'}] {label}: actual={actual} (0x{actual:X}) {op} expected={expected} (0x{expected:X})"


def read_and_assert_registers(
    svd_path: str | Path,
    backend: TargetBackend,
    registers: list[str],
    *,
    expectations: list[str] | None = None,
    halt: bool = False,
) -> dict[str, Any]:
    dev = SvdDevice(svd_path)
    targets: list[tuple[SvdPeripheral, SvdRegister, int]] = []
    for item in registers:
        if "." in item:
            p_name, r_name = item.split(".", 1)
            targets.append(dev.get_register(p_name, r_name))
        else:
            periph = dev.get_peripheral(item)
            for reg in sorted(periph.registers.values(), key=lambda r: r.address_offset):
                targets.append((periph, reg, periph.base_address + reg.address_offset))
    values = backend.read_words([t[2] for t in targets], halt=halt)
    decoded_list, decoded_map = [], {}
    for periph, reg, addr in targets:
        d = decode_register_value(periph, reg, values[addr])
        decoded_list.append(d)
        decoded_map[f"{periph.name.upper()}.{reg.name.upper()}"] = d
    assertions = []
    all_passed = True
    for expr in expectations or []:
        ok, msg = evaluate_expectation(expr, decoded_map)
        assertions.append({"expr": expr, "passed": ok, "message": msg})
        if not ok:
            all_passed = False
    return {"svd": str(dev.path), "registers": decoded_list, "assertions": assertions, "passed": all_passed}


def _ahb_prescaler(hpre: int) -> int:
    return {0x8: 2, 0x9: 4, 0xA: 8, 0xB: 16, 0xC: 64, 0xD: 128, 0xE: 256, 0xF: 512}.get(hpre, 1)


def _apb_prescaler(ppre: int) -> int:
    return {0x4: 2, 0x5: 4, 0x6: 8, 0x7: 16}.get(ppre, 1)


def detect_stm32_family(name: str) -> str:
    s = name.upper()
    for fam in ("STM32H7", "STM32F4", "STM32F1", "STM32G4", "STM32L4", "STM32F0"):
        if fam in s or fam.replace("STM32", "") == s:
            return fam
    raise ValueError(f"Unsupported STM32 family for clock-check: {name}")


def analyze_stm32_clock(
    family: str,
    backend: TargetBackend,
    *,
    hse_mhz: float = 8.0,
    expect_sysclk_mhz: float | None = None,
    tolerance_mhz: float = 0.5,
) -> dict[str, Any]:
    fam = detect_stm32_family(family)
    warnings: list[str] = []
    if fam == "STM32F4":
        addrs = {"RCC_CR": 0x40023800, "RCC_PLLCFGR": 0x40023804, "RCC_CFGR": 0x40023808, "FLASH_ACR": 0x40023C00}
        mem = backend.read_words(list(addrs.values()), halt=False)
        cr, pll, cfgr, acr = mem[addrs["RCC_CR"]], mem[addrs["RCC_PLLCFGR"]], mem[addrs["RCC_CFGR"]], mem[addrs["FLASH_ACR"]]
        hserdy, pllrdy = (cr >> 17) & 1, (cr >> 25) & 1
        pllm, plln = pll & 0x3F, (pll >> 6) & 0x1FF
        pllp, pllsrc, pllq = (((pll >> 16) & 3) + 1) * 2, (pll >> 22) & 1, (pll >> 24) & 0xF
        sws, hpre, ppre1, ppre2 = (cfgr >> 2) & 3, (cfgr >> 4) & 0xF, (cfgr >> 10) & 7, (cfgr >> 13) & 7
        flash_ws = acr & 0xF
        pll_in = hse_mhz if pllsrc else 16.0
        vco_in = (pll_in / pllm) if pllm else 0.0
        vco_out = vco_in * plln
        pll_clk = (vco_out / pllp) if pllp else 0.0
        sysclk = {0: 16.0, 1: hse_mhz, 2: pll_clk}.get(sws, 0.0)
        hclk = sysclk / _ahb_prescaler(hpre)
        pclk1 = hclk / _apb_prescaler(ppre1)
        pclk2 = hclk / _apb_prescaler(ppre2)
        if sws == 2 and not pllrdy:
            warnings.append("SWS=PLL but RCC_CR.PLLRDY=0")
        if (sws == 1 or (sws == 2 and pllsrc == 1)) and not hserdy:
            warnings.append("HSE selected but RCC_CR.HSERDY=0")
        if sws == 2 and not (1.0 <= vco_in <= 2.0):
            warnings.append(f"VCO input {vco_in:.2f} MHz outside recommended 1..2 MHz")
        if hclk > 150.0 and flash_ws < 5:
            warnings.append(f"HCLK={hclk:.1f} MHz requires FLASH_ACR.LATENCY >= 5 WS (actual={flash_ws})")
        elif hclk > 120.0 and flash_ws < 4:
            warnings.append(f"HCLK={hclk:.1f} MHz requires FLASH_ACR.LATENCY >= 4 WS (actual={flash_ws})")
        if pclk1 > 42.1:
            warnings.append(f"APB1={pclk1:.2f} MHz exceeds 42 MHz limit")
        if pclk2 > 84.1:
            warnings.append(f"APB2={pclk2:.2f} MHz exceeds 84 MHz limit")
        result: dict[str, Any] = {
            "family": fam,
            "registers": {k: f"0x{mem[v]:08X}" for k, v in addrs.items()},
            "oscillators": {"HSE_RDY": hserdy, "PLL_RDY": pllrdy},
            "pll": {"src": "HSE" if pllsrc else "HSI", "M": pllm, "N": plln, "P": pllp, "Q": pllq, "vco_in_mhz": round(vco_in, 3), "vco_out_mhz": round(vco_out, 3)},
            "sysclk_source": {0: "HSI", 1: "HSE", 2: "PLL", 3: "RESERVED"}.get(sws, str(sws)),
            "clocks_mhz": {"SYSCLK": round(sysclk, 3), "HCLK": round(hclk, 3), "PCLK1": round(pclk1, 3), "PCLK2": round(pclk2, 3)},
            "flash_wait_states": flash_ws,
            "warnings": warnings,
        }
    elif fam == "STM32F1":
        addrs = {"RCC_CR": 0x40021000, "RCC_CFGR": 0x40021004, "FLASH_ACR": 0x40022000}
        mem = backend.read_words(list(addrs.values()), halt=False)
        cr, cfgr, acr = mem[addrs["RCC_CR"]], mem[addrs["RCC_CFGR"]], mem[addrs["FLASH_ACR"]]
        sws, hpre, ppre1, ppre2 = (cfgr >> 2) & 3, (cfgr >> 4) & 0xF, (cfgr >> 8) & 7, (cfgr >> 11) & 7
        pllsrc, pllxtpre, pllmul = (cfgr >> 16) & 1, (cfgr >> 17) & 1, min(((cfgr >> 18) & 0xF) + 2, 16)
        flash_ws = acr & 7
        pll_clk = ((hse_mhz / 2.0 if pllxtpre else hse_mhz) if pllsrc else 4.0) * pllmul
        sysclk = {0: 8.0, 1: hse_mhz, 2: pll_clk}.get(sws, 0.0)
        hclk = sysclk / _ahb_prescaler(hpre)
        pclk1 = hclk / _apb_prescaler(ppre1)
        pclk2 = hclk / _apb_prescaler(ppre2)
        if hclk > 48.0 and flash_ws < 2:
            warnings.append(f"HCLK={hclk:.1f} MHz requires FLASH_ACR.LATENCY >= 2 WS (actual={flash_ws})")
        result = {
            "family": fam,
            "registers": {k: f"0x{mem[v]:08X}" for k, v in addrs.items()},
            "oscillators": {"HSE_RDY": (cr >> 17) & 1, "PLL_RDY": (cr >> 25) & 1},
            "sysclk_source": {0: "HSI", 1: "HSE", 2: "PLL"}.get(sws, str(sws)),
            "clocks_mhz": {"SYSCLK": round(sysclk, 3), "HCLK": round(hclk, 3), "PCLK1": round(pclk1, 3), "PCLK2": round(pclk2, 3)},
            "flash_wait_states": flash_ws,
            "warnings": warnings,
        }
    elif fam == "STM32H7":
        addrs = {"RCC_CR": 0x58024400, "RCC_CFGR": 0x58024410, "RCC_PLLCKSELR": 0x58024428, "RCC_PLL1DIVR": 0x58024430, "FLASH_ACR": 0x52002000}
        mem = backend.read_words(list(addrs.values()), halt=False)
        cr, cfgr, cksel, divr, acr = mem[addrs["RCC_CR"]], mem[addrs["RCC_CFGR"]], mem[addrs["RCC_PLLCKSELR"]], mem[addrs["RCC_PLL1DIVR"]], mem[addrs["FLASH_ACR"]]
        sws = (cfgr >> 3) & 7
        pllsrc, divm1 = cksel & 3, (cksel >> 4) & 0x3F
        divn1, divp1 = (divr & 0x1FF) + 1, ((divr >> 9) & 0x7F) + 1
        pll_in = {0: 64.0, 1: 4.0, 2: hse_mhz}.get(pllsrc, 0.0)
        pll1_p = (pll_in / divm1 * divn1 / divp1) if (divm1 and divp1) else 0.0
        sysclk = {0: 64.0, 1: 4.0, 2: hse_mhz, 3: pll1_p}.get(sws, 0.0)
        result = {
            "family": fam,
            "registers": {k: f"0x{mem[v]:08X}" for k, v in addrs.items()},
            "oscillators": {"HSE_RDY": (cr >> 17) & 1, "PLL1_RDY": (cr >> 25) & 1},
            "sysclk_source": {0: "HSI", 1: "CSI", 2: "HSE", 3: "PLL1"}.get(sws, str(sws)),
            "clocks_mhz": {"SYSCLK": round(sysclk, 3)},
            "flash_wait_states": acr & 0xF,
            "warnings": warnings,
        }
    elif fam in ("STM32G4", "STM32L4"):
        addrs = {"RCC_CR": 0x40021000, "RCC_CFGR": 0x40021008, "RCC_PLLCFGR": 0x4002100C, "FLASH_ACR": 0x40022000}
        mem = backend.read_words(list(addrs.values()), halt=False)
        cr, cfgr, pll, acr = mem[addrs["RCC_CR"]], mem[addrs["RCC_CFGR"]], mem[addrs["RCC_PLLCFGR"]], mem[addrs["FLASH_ACR"]]
        sws, hpre, ppre1, ppre2 = (cfgr >> 2) & 3, (cfgr >> 4) & 0xF, (cfgr >> 8) & 7, (cfgr >> 11) & 7
        pllsrc, pllm, plln, pllr = pll & 3, ((pll >> 4) & 0xF) + 1, (pll >> 8) & 0x7F, (((pll >> 25) & 3) + 1) * 2
        pll_in = hse_mhz if pllsrc == 3 else (16.0 if pllsrc == 2 else 0.0)
        pll_clk = (pll_in / pllm * plln / pllr) if (pllm and pllr) else 0.0
        sysclk = {1: 16.0, 2: hse_mhz, 3: pll_clk}.get(sws, 0.0)
        hclk = sysclk / _ahb_prescaler(hpre)
        result = {
            "family": fam,
            "registers": {k: f"0x{mem[v]:08X}" for k, v in addrs.items()},
            "oscillators": {"HSE_RDY": (cr >> 17) & 1, "PLL_RDY": (cr >> 25) & 1},
            "sysclk_source": {1: "HSI16", 2: "HSE", 3: "PLL"}.get(sws, str(sws)),
            "clocks_mhz": {"SYSCLK": round(sysclk, 3), "HCLK": round(hclk, 3), "PCLK1": round(hclk / _apb_prescaler(ppre1), 3), "PCLK2": round(hclk / _apb_prescaler(ppre2), 3)},
            "flash_wait_states": acr & 0xF,
            "warnings": warnings,
        }
    else:
        addrs = {"RCC_CR": 0x40021000, "RCC_CFGR": 0x40021004, "FLASH_ACR": 0x40022000}
        mem = backend.read_words(list(addrs.values()), halt=False)
        cfgr, acr = mem[addrs["RCC_CFGR"]], mem[addrs["FLASH_ACR"]]
        sws, pllsrc, pllmul = (cfgr >> 2) & 3, (cfgr >> 16) & 1, min(((cfgr >> 18) & 0xF) + 2, 16)
        sysclk = {0: 8.0, 1: hse_mhz, 2: (hse_mhz if pllsrc else 4.0) * pllmul}.get(sws, 0.0)
        result = {
            "family": fam,
            "registers": {k: f"0x{mem[v]:08X}" for k, v in addrs.items()},
            "sysclk_source": {0: "HSI", 1: "HSE", 2: "PLL"}.get(sws, str(sws)),
            "clocks_mhz": {"SYSCLK": round(sysclk, 3)},
            "flash_wait_states": acr & 7,
            "warnings": warnings,
        }

    checks = []
    passed = True
    if expect_sysclk_mhz is not None:
        actual = result["clocks_mhz"]["SYSCLK"]
        ok = abs(actual - expect_sysclk_mhz) <= tolerance_mhz
        checks.append({"check": "SYSCLK_MHZ", "expected": expect_sysclk_mhz, "actual": actual, "tolerance": tolerance_mhz, "passed": ok})
        if not ok:
            passed = False
    result["checks"] = checks
    result["passed"] = passed
    return result


CFSR_BITS = [
    (0, "IACCVIOL", "MemManage: instruction access violation"),
    (1, "DACCVIOL", "MemManage: data access violation"),
    (3, "MUNSTKERR", "MemManage: unstacking error on exception return"),
    (4, "MSTKERR", "MemManage: stacking error on exception entry (stack overflow)"),
    (5, "MLSPERR", "MemManage: FP lazy state preservation fault"),
    (7, "MMARVALID", "MemManage: MMFAR holds valid fault address"),
    (8, "IBUSERR", "BusFault: instruction bus error"),
    (9, "PRECISERR", "BusFault: precise data bus error (check BFAR and stacked PC)"),
    (10, "IMPRECISERR", "BusFault: imprecise data bus error (disabled peripheral clock / write buffer)"),
    (11, "UNSTKERR", "BusFault: unstacking bus error"),
    (12, "STKERR", "BusFault: stacking bus error (corrupted SP / stack overflow)"),
    (13, "LSPERR", "BusFault: FP lazy state bus error"),
    (15, "BFARVALID", "BusFault: BFAR holds valid fault address"),
    (16, "UNDEFINSTR", "UsageFault: undefined instruction"),
    (17, "INVSTATE", "UsageFault: invalid EPSR state (e.g. Thumb bit cleared)"),
    (18, "INVPC", "UsageFault: invalid EXC_RETURN loaded to PC"),
    (19, "NOCP", "UsageFault: coprocessor disabled (FPU CPACR not enabled)"),
    (24, "UNALIGNED", "UsageFault: unaligned memory access"),
    (25, "DIVBYZERO", "UsageFault: divide by zero"),
]

HFSR_BITS = [
    (1, "VECTTBL", "HardFault: bus fault on vector table read (check VTOR)"),
    (30, "FORCED", "HardFault: escalated from configurable fault (see CFSR)"),
    (31, "DEBUGEVT", "HardFault: debug event"),
]


def resolve_addr2line(elf_path: str | None, address: int, addr2line_exe: str | None = None) -> str | None:
    if not elf_path or not Path(elf_path).is_file():
        return None
    tool = find_arm_tool("arm-none-eabi-addr2line", addr2line_exe)
    if not tool:
        return None
    try:
        proc = subprocess.run([tool, "-e", str(Path(elf_path).resolve()), "-f", "-C", f"0x{address:08X}"], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            return " @ ".join(lines) if lines else None
    except OSError:
        return None
    return None


CPUID_ADDR = 0xE000ED00
ICSR_ADDR = 0xE000ED04
VTOR_ADDR = 0xE000ED08

CPUID_PARTNO_MAP: dict[int, str] = {
    0xC20: "cortex-m0",
    0xC60: "cortex-m0+",
    0xC23: "cortex-m3",
    0xC24: "cortex-m4",
    0xC27: "cortex-m7",
    0xD20: "cortex-m23",
    0xD21: "cortex-m33",
}

NO_CONFIGURABLE_FAULT_CORES = frozenset({"cortex-m0", "cortex-m0+", "cortex-m23"})


def _normalize_core_arch(core: str) -> str:
    key = re.sub(r"[\s_]+", "-", core.strip().lower())
    aliases = {
        "m0": "cortex-m0",
        "cm0": "cortex-m0",
        "cortex-m0": "cortex-m0",
        "m0+": "cortex-m0+",
        "m0plus": "cortex-m0+",
        "cm0+": "cortex-m0+",
        "cortex-m0+": "cortex-m0+",
        "cortex-m0plus": "cortex-m0+",
        "cortex-m0-plus": "cortex-m0+",
        "m3": "cortex-m3",
        "cm3": "cortex-m3",
        "cortex-m3": "cortex-m3",
        "m4": "cortex-m4",
        "cm4": "cortex-m4",
        "cortex-m4": "cortex-m4",
        "m7": "cortex-m7",
        "cm7": "cortex-m7",
        "cortex-m7": "cortex-m7",
        "m23": "cortex-m23",
        "cm23": "cortex-m23",
        "cortex-m23": "cortex-m23",
        "m33": "cortex-m33",
        "cm33": "cortex-m33",
        "cortex-m33": "cortex-m33",
    }
    return aliases.get(key, key)


def detect_cortex_m_core(backend: TargetBackend, *, core: str | None = None) -> tuple[str, int | None]:
    if core:
        return _normalize_core_arch(core), None
    try:
        cpuid_val = backend.read_words([CPUID_ADDR], halt=True)[CPUID_ADDR]
    except KeyError:
        return "cortex-m4", None
    partno = (cpuid_val >> 4) & 0xFFF
    return CPUID_PARTNO_MAP.get(partno, "cortex-m4"), cpuid_val


def decode_cortex_m_fault(
    backend: TargetBackend,
    *,
    elf_path: str | None = None,
    addr2line_exe: str | None = None,
    core: str | None = None,
) -> dict[str, Any]:
    detected_core, cpuid_val = detect_cortex_m_core(backend, core=core)
    has_cfg_fault_regs = detected_core not in NO_CONFIGURABLE_FAULT_CORES

    scb_out: dict[str, str] = {}
    if cpuid_val is not None:
        scb_out["CPUID"] = f"0x{cpuid_val:08X}"

    if has_cfg_fault_regs:
        scb_addrs = {
            "ICSR": ICSR_ADDR, "VTOR": VTOR_ADDR, "SHCSR": 0xE000ED24,
            "CFSR": 0xE000ED28, "HFSR": 0xE000ED2C, "DFSR": 0xE000ED30,
            "MMFAR": 0xE000ED34, "BFAR": 0xE000ED38, "AFSR": 0xE000ED3C,
        }
        scb = backend.read_words(list(scb_addrs.values()), halt=True)
        for k, v in scb_addrs.items():
            scb_out[k] = f"0x{scb[v]:08X}"
        icsr = scb[ICSR_ADDR]
        vtor_val: int | None = scb[VTOR_ADDR]
        cfsr: int | None = scb[scb_addrs["CFSR"]]
        hfsr: int | None = scb[scb_addrs["HFSR"]]
        mmfar_val: int | None = scb[scb_addrs["MMFAR"]]
        bfar_val: int | None = scb[scb_addrs["BFAR"]]
        findings = [
            {"register": "CFSR", "flag": name, "meaning": desc} for bit, name, desc in CFSR_BITS if (cfsr >> bit) & 1
        ] + [
            {"register": "HFSR", "flag": name, "meaning": desc} for bit, name, desc in HFSR_BITS if (hfsr >> bit) & 1
        ]
    else:
        icsr = backend.read_words([ICSR_ADDR], halt=True)[ICSR_ADDR]
        scb_out["ICSR"] = f"0x{icsr:08X}"
        vtor_val = None
        try:
            vtor_val = backend.read_words([VTOR_ADDR], halt=False)[VTOR_ADDR]
            scb_out["VTOR"] = f"0x{vtor_val:08X}"
        except (KeyError, RuntimeError):
            pass
        cfsr = None
        hfsr = None
        mmfar_val = None
        bfar_val = None
        findings = []

    core_regs = backend.read_core_regs()
    vectactive = icsr & 0x1FF
    if not has_cfg_fault_regs and vectactive == 3:
        findings.append({
            "register": "ICSR",
            "flag": "HARDFAULT_ACTIVE",
            "meaning": "HardFault active on ARMv6-M/Cortex-M0+; inspect stacked PC/LR",
        })

    lr_val = core_regs.get("LR", 0)
    in_exc = (lr_val & 0xF0000000) == 0xF0000000
    use_psp = in_exc and bool((lr_val >> 2) & 1)
    stack_name = "PSP" if use_psp else ("MSP" if "MSP" in core_regs else "SP")
    sp_val = core_regs.get(stack_name, core_regs.get("SP"))

    stacked: dict[str, str] = {}
    fault_pc, fault_lr = core_regs.get("PC"), core_regs.get("LR")
    if sp_val is not None and in_exc and (sp_val & 3) == 0 and sp_val >= 0x20000000:
        frame_addrs = [sp_val + i * 4 for i in range(8)]
        try:
            fmem = backend.read_words(frame_addrs, halt=False)
            for idx, rname in enumerate(["R0", "R1", "R2", "R3", "R12", "LR", "PC", "xPSR"]):
                stacked[rname] = f"0x{fmem[frame_addrs[idx]]:08X}"
            fault_pc, fault_lr = fmem[frame_addrs[6]], fmem[frame_addrs[5]]
        except Exception as exc:
            stacked["error"] = str(exc)

    symbols: dict[str, str] = {}
    if fault_pc is not None:
        sym = resolve_addr2line(elf_path, fault_pc, addr2line_exe)
        if sym:
            symbols["fault_pc"] = sym
    if fault_lr is not None and (fault_lr & 0xF0000000) != 0xF0000000:
        sym = resolve_addr2line(elf_path, fault_lr & ~1, addr2line_exe)
        if sym:
            symbols["fault_lr"] = sym

    return {
        "core_arch": detected_core,
        "has_configurable_fault_regs": has_cfg_fault_regs,
        "scb": scb_out,
        "vectactive": vectactive,
        "vtor": f"0x{vtor_val:08X}" if vtor_val is not None else None,
        "mmfar_valid": bool((cfsr >> 7) & 1) if cfsr is not None else False,
        "mmfar": f"0x{mmfar_val:08X}" if mmfar_val is not None else None,
        "bfar_valid": bool((cfsr >> 15) & 1) if cfsr is not None else False,
        "bfar": f"0x{bfar_val:08X}" if bfar_val is not None else None,
        "core_regs": {k: f"0x{v:08X}" for k, v in core_regs.items()},
        "in_exception": in_exc,
        "stack_used": stack_name,
        "stacked_frame": stacked,
        "fault_pc": f"0x{fault_pc:08X}" if fault_pc is not None else None,
        "symbols": symbols,
        "findings": findings,
        "has_fault": bool(cfsr or hfsr) if has_cfg_fault_regs else (vectactive == 3),
    }
