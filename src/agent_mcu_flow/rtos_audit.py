"""FreeRTOS static configuration, dynamic heap budget, NVIC FromISR priority, and safety hook auditor (stdlib only)."""
from __future__ import annotations

import ast
import operator
import re
from collections import deque
from pathlib import Path
from typing import Any

from agent_mcu_flow.arch_check import EXTS, KEYWORDS, SKIP_DIRS, sanitize

TARGET_CONFIG_MACROS = (
    "configTOTAL_HEAP_SIZE",
    "configMINIMAL_STACK_SIZE",
    "configMAX_PRIORITIES",
    "configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY",
    "configKERNEL_INTERRUPT_PRIORITY",
    "configCHECK_FOR_STACK_OVERFLOW",
    "configUSE_MALLOC_FAILED_HOOK",
)

_BUILTIN_MACROS: dict[str, int] = {
    "pdTRUE": 1,
    "pdFALSE": 0,
    "pdPASS": 1,
    "pdFAIL": 0,
    "true": 1,
    "false": 0,
}

_CAST_TYPE_RE = re.compile(
    r"\(\s*(?:(?:const|volatile|signed|unsigned)\s+)*"
    r"(?:void|char|short|int|long|float|double|bool|size_t|ssize_t|ptrdiff_t|"
    r"intptr_t|uintptr_t|u?int(?:8|16|32|64)_t|"
    r"UBaseType_t|BaseType_t|TickType_t|StackType_t|portSTACK_TYPE|configSTACK_DEPTH_TYPE|"
    r"[A-Za-z_]\w*_t)\s*\*?\s*\)"
    r"(?=\s*[\w(~+-])"
)
_INT_LITERAL_RE = re.compile(r"\b(0[xX][0-9a-fA-F]+|0[bB][01]+|0[0-7]+|\d+)[uUlL]*\b")
_DEFINE_OBJ_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)(?!\()\s+(.+)$")

_FROM_ISR_CALL_RE = re.compile(r"\b((?:x|v|ux|pd)?[A-Za-z0-9_]*FromISR)\s*\(")
_CALL_IDENT_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_NON_CALL_PREFIX_RE = re.compile(
    r"(?:^|[;\n{}])\s*(?:extern|static|inline|__inline|__STATIC_INLINE|const|volatile|"
    r"void|int|char|short|long|unsigned|signed|bool|BaseType_t|UBaseType_t|TaskHandle_t|"
    r"HAL_StatusTypeDef|__attribute__\s*\(\([^)]*\)\)\s*)[\s\w*]*$"
)

_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.floordiv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.LShift: operator.lshift,
    ast.RShift: operator.rshift,
    ast.BitOr: operator.or_,
    ast.BitXor: operator.xor,
    ast.BitAnd: operator.and_,
}
_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Invert: operator.invert,
}


def _logical_preprocessor_lines(clean_text: str) -> list[tuple[int, str]]:
    raw_lines = clean_text.splitlines()
    out: list[tuple[int, str]] = []
    idx = 0
    while idx < len(raw_lines):
        start_no = idx + 1
        buf = raw_lines[idx]
        while buf.rstrip().endswith("\\") and idx + 1 < len(raw_lines):
            buf = buf.rstrip()[:-1] + " " + raw_lines[idx + 1].lstrip()
            idx += 1
        out.append((start_no, buf))
        idx += 1
    return out


def _extract_object_macros(clean_text: str) -> tuple[dict[str, list[str]], dict[str, int]]:
    macros: dict[str, list[str]] = {}
    macro_lines: dict[str, int] = {}
    for line_no, line in _logical_preprocessor_lines(clean_text):
        m = _DEFINE_OBJ_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        val = m.group(2).strip()
        macros.setdefault(name, []).append(val)
        macro_lines.setdefault(name, line_no)
    return macros, macro_lines


def _normalize_c_int_expr(expr: str) -> str:
    s = expr.strip()
    while True:
        new_s = _CAST_TYPE_RE.sub("", s)
        if new_s == s:
            break
        s = new_s

    def _repl_num(match: re.Match[str]) -> str:
        tok = match.group(1)
        if tok.startswith("0") and len(tok) > 1 and tok[1] in "01234567":
            return "0o" + tok[1:]
        return tok

    return _INT_LITERAL_RE.sub(_repl_num, s)


def _eval_ast_node(node: ast.AST, macros: dict[str, list[str]], visited: frozenset[str]) -> int | None:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, macros, visited)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return int(node.value)
        if isinstance(node.value, int):
            return node.value
        return None
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        if op_fn is None:
            return None
        val = _eval_ast_node(node.operand, macros, visited)
        return op_fn(val) if val is not None else None
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        if op_fn is None:
            return None
        left = _eval_ast_node(node.left, macros, visited)
        right = _eval_ast_node(node.right, macros, visited)
        if left is None or right is None:
            return None
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            return None
        return int(op_fn(left, right))
    if isinstance(node, ast.Name):
        sym = node.id
        if sym in visited:
            return None
        cands = macros.get(sym)
        if cands:
            next_vis = visited | {sym}
            for cand in cands:
                val = eval_c_int_expr(cand, macros, _visited=next_vis)
                if val is not None:
                    return val
            return None
        return _BUILTIN_MACROS.get(sym)
    return None


def eval_c_int_expr(
    expr: str,
    macros: dict[str, list[str]],
    *,
    _visited: frozenset[str] = frozenset(),
) -> int | None:
    """Safely evaluate a C integer constant expression (supporting casts, U/UL suffixes, and macros)."""
    cleaned = _normalize_c_int_expr(expr)
    if not cleaned:
        return None
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None
    return _eval_ast_node(tree, macros, _visited)


def parse_freertos_config(config_path: str | Path) -> dict[str, Any]:
    """Parse FreeRTOSConfig.h and extract key memory, priority, and safety-hook macros."""
    cfg_p = Path(config_path).resolve()
    if not cfg_p.is_file():
        raise FileNotFoundError(f"FreeRTOSConfig.h not found: {config_path}")

    raw = cfg_p.read_text(encoding="utf-8-sig", errors="replace")
    clean = sanitize(raw, strings=False)
    macros, macro_lines = _extract_object_macros(clean)

    values: dict[str, int | None] = {}
    raw_values: dict[str, str | None] = {}
    for name in TARGET_CONFIG_MACROS:
        cands = macros.get(name, [])
        raw_values[name] = cands[0] if cands else None
        resolved: int | None = None
        for cand in cands:
            resolved = eval_c_int_expr(cand, macros, _visited=frozenset({name}))
            if resolved is not None:
                break
        values[name] = resolved

    if values["configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY"] is None:
        max_sys_raw = None
        for cand in macros.get("configMAX_SYSCALL_INTERRUPT_PRIORITY", []):
            max_sys_raw = eval_c_int_expr(cand, macros, _visited=frozenset({"configMAX_SYSCALL_INTERRUPT_PRIORITY"}))
            if max_sys_raw is not None:
                break
        if max_sys_raw is not None:
            prio_bits = None
            for cand in macros.get("configPRIO_BITS", []):
                prio_bits = eval_c_int_expr(cand, macros, _visited=frozenset({"configPRIO_BITS"}))
                if prio_bits is not None:
                    break
            if prio_bits is None or not (1 <= prio_bits <= 8):
                prio_bits = 4
            values["configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY"] = max_sys_raw >> (8 - prio_bits)

    support_dynamic: int | None = None
    for cand in macros.get("configSUPPORT_DYNAMIC_ALLOCATION", []):
        support_dynamic = eval_c_int_expr(cand, macros, _visited=frozenset({"configSUPPORT_DYNAMIC_ALLOCATION"}))
        if support_dynamic is not None:
            break

    return {
        "path": str(cfg_p),
        "values": values,
        "raw_values": raw_values,
        "macro_lines": macro_lines,
        "macros": macros,
        "support_dynamic_allocation": support_dynamic,
    }


def _split_call_args(clean_text: str, open_paren_idx: int) -> tuple[list[str], int] | None:
    depth = 0
    in_str: str | None = None
    escaped = False
    args: list[str] = []
    arg_start = open_paren_idx + 1
    n = len(clean_text)

    for idx in range(open_paren_idx, n):
        ch = clean_text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue

        if ch in ('"', "'"):
            in_str = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                tail = clean_text[arg_start:idx].strip()
                if tail or args:
                    args.append(tail)
                return args, idx
        elif ch == "," and depth == 1:
            args.append(clean_text[arg_start:idx].strip())
            arg_start = idx + 1
    return None


def _is_declaration_before(clean_text: str, start_idx: int) -> bool:
    if start_idx > 0 and clean_text[start_idx - 1] in ".>":
        return True
    line_start = clean_text.rfind("\n", 0, start_idx) + 1
    stmt_start = max(
        line_start,
        clean_text.rfind(";", 0, start_idx) + 1,
        clean_text.rfind("{", 0, start_idx) + 1,
        clean_text.rfind("}", 0, start_idx) + 1,
    )
    prefix = clean_text[stmt_start:start_idx]
    if "=" in prefix or "return" in prefix:
        return False
    return bool(_NON_CALL_PREFIX_RE.search(prefix))


def _find_call_sites(clean_text: str, func_names: set[str]) -> list[dict[str, Any]]:
    pat = re.compile(r"\b(" + "|".join(re.escape(fn) for fn in sorted(func_names)) + r")\s*\(")
    calls: list[dict[str, Any]] = []
    for match in pat.finditer(clean_text):
        if _is_declaration_before(clean_text, match.start()):
            continue
        parsed = _split_call_args(clean_text, match.end() - 1)
        if parsed is None:
            continue
        args, close_idx = parsed
        calls.append({
            "name": match.group(1),
            "line": clean_text.count("\n", 0, match.start()) + 1,
            "args": args,
            "start": match.start(),
            "end": close_idx,
        })
    return calls


def _extract_functions(code_no_strings: str) -> list[tuple[str, int, int, int, int]]:
    depth = 0
    current: list[Any] | None = None
    funcs: list[tuple[str, int, int, int, int]] = []
    for offset, ch in enumerate(code_no_strings):
        if ch == "{":
            if depth == 0:
                m = re.search(r"([A-Za-z_]\w*)\s*\([^;{}]*\)\s*$", code_no_strings[:offset])
                if m and m.group(1) not in KEYWORDS:
                    start_line = code_no_strings.count("\n", 0, offset) + 1
                    current = [m.group(1), start_line, offset + 1]
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
            if depth == 0 and current is not None:
                end_line = code_no_strings.count("\n", 0, offset) + 1
                funcs.append((current[0], current[1], end_line, current[2], offset))
                current = None
    return funcs


def _normalize_irq_key(name: str) -> str | None:
    s = name.strip()
    m = re.match(r"^([A-Za-z0-9_]+?)_IRQ(?:n|Handler)$", s, re.IGNORECASE)
    if m:
        return m.group(1).casefold()
    return None


def _extract_preempt_expr(call_name: str, args: list[str]) -> str | None:
    if call_name == "HAL_NVIC_SetPriority":
        return args[1] if len(args) >= 2 else None
    if call_name == "NVIC_SetPriority":
        if len(args) < 2:
            return None
        prio_arg = args[1].strip()
        enc_m = re.match(r"^NVIC_EncodePriority\s*\(", prio_arg)
        if enc_m:
            parsed = _split_call_args(prio_arg, enc_m.end() - 1)
            if parsed is not None:
                enc_args, _ = parsed
                if len(enc_args) >= 2:
                    return enc_args[1]
        return prio_arg
    return None


def _discover_freertos_config(root_p: Path) -> Path | None:
    candidates = [
        p for p in sorted(root_p.rglob("FreeRTOSConfig.h"))
        if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root_p).parts)
    ]
    if candidates:
        return candidates[0]
    return None


def audit_rtos(
    project_root: str | Path = ".",
    *,
    config_path: str | Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Audit FreeRTOSConfig.h, xTaskCreate* heap budget, NVIC FromISR priorities, and safety hooks."""
    target = Path(project_root).resolve()
    if not target.exists():
        raise FileNotFoundError(f"Project path not found: {project_root}")

    if target.is_file():
        cfg_p: Path | None = target
        root_p = target.parent
    else:
        root_p = target
        if config_path is not None:
            cfg_p = Path(config_path).resolve()
            if not cfg_p.is_file():
                raise FileNotFoundError(f"FreeRTOSConfig.h not found: {config_path}")
        else:
            cfg_p = _discover_freertos_config(root_p)

    issues: list[dict[str, Any]] = []
    cfg_data: dict[str, Any] | None = parse_freertos_config(cfg_p) if cfg_p is not None else None
    cfg_rel = cfg_p.relative_to(root_p).as_posix() if (cfg_p is not None and cfg_p.is_relative_to(root_p)) else (cfg_p.name if cfg_p else "FreeRTOSConfig.h")

    if cfg_data is None:
        issues.append({
            "path": ".",
            "line": 1,
            "level": "E" if strict else "W",
            "code": "RTOS_CONFIG_MISSING",
            "message": "FreeRTOSConfig.h not found under project root",
        })

    sources = sorted(
        p for p in root_p.rglob("*")
        if p.is_file() and p.suffix.lower() in EXTS and not any(part in SKIP_DIRS for part in p.relative_to(root_p).parts)
    )

    merged_macros: dict[str, list[str]] = {}
    parsed_files: list[tuple[Path, str, str, str]] = []
    for src in sources:
        try:
            raw = src.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            rel = src.relative_to(root_p).as_posix()
            issues.append({"path": rel, "line": 1, "level": "E", "code": "INPUT003", "message": f"Failed to read source: {exc}"})
            continue
        clean = sanitize(raw, strings=False)
        no_str = sanitize(raw, strings=True)
        rel = src.relative_to(root_p).as_posix()
        parsed_files.append((src, rel, clean, no_str))
        file_macros, _ = _extract_object_macros(clean)
        for k, vals in file_macros.items():
            merged_macros.setdefault(k, []).extend(vals)

    if cfg_data is not None:
        for k, vals in cfg_data["macros"].items():
            merged_macros[k] = list(vals)

    cfg_values = dict(cfg_data["values"]) if cfg_data is not None else {k: None for k in TARGET_CONFIG_MACROS}
    cfg_raw = dict(cfg_data["raw_values"]) if cfg_data is not None else {k: None for k in TARGET_CONFIG_MACROS}

    # 1. Check safety hooks in FreeRTOSConfig.h
    if cfg_data is not None:
        hook_level = "E" if strict else "W"
        macro_lines = cfg_data["macro_lines"]
        stk_chk = cfg_values.get("configCHECK_FOR_STACK_OVERFLOW")
        if stk_chk is None or stk_chk == 0:
            issues.append({
                "path": cfg_rel,
                "line": macro_lines.get("configCHECK_FOR_STACK_OVERFLOW", 1),
                "level": hook_level,
                "code": "RTOS_STACK_OVERFLOW_HOOK",
                "message": "configCHECK_FOR_STACK_OVERFLOW is 0/disabled; set to 1 or 2 for stack overflow detection",
            })
        malloc_chk = cfg_values.get("configUSE_MALLOC_FAILED_HOOK")
        if cfg_data.get("support_dynamic_allocation") != 0 and (malloc_chk is None or malloc_chk == 0):
            issues.append({
                "path": cfg_rel,
                "line": macro_lines.get("configUSE_MALLOC_FAILED_HOOK", 1),
                "level": hook_level,
                "code": "RTOS_MALLOC_FAILED_HOOK",
                "message": "configUSE_MALLOC_FAILED_HOOK is 0/disabled; set to 1 for dynamic allocation failure trapping",
            })

    # 2. Scan xTaskCreate / xTaskCreateStatic + NVIC priority calls + function definitions
    tasks: list[dict[str, Any]] = []
    nvic_configs: list[dict[str, Any]] = []
    func_defs: dict[str, list[dict[str, Any]]] = {}

    for _src, rel, clean, no_str in parsed_files:
        for call in _find_call_sites(clean, {"xTaskCreate", "xTaskCreateStatic"}):
            args = call["args"]
            if len(args) < 3:
                continue
            entry_fn = args[0]
            task_name = args[1].strip('"')
            stack_expr = args[2]
            words = eval_c_int_expr(stack_expr, merged_macros)
            stack_bytes = (words * 4) if words is not None else None
            alloc = "static" if call["name"] == "xTaskCreateStatic" else "dynamic"
            tasks.append({
                "api": call["name"],
                "allocation": alloc,
                "entry": entry_fn,
                "name": task_name,
                "stack_expr": stack_expr,
                "stack_words": words,
                "stack_bytes": stack_bytes,
                "path": rel,
                "line": call["line"],
            })

        for call in _find_call_sites(clean, {"HAL_NVIC_SetPriority", "NVIC_SetPriority"}):
            args = call["args"]
            if not args:
                continue
            irq_raw = args[0].strip()
            irq_key = _normalize_irq_key(irq_raw)
            preempt_expr = _extract_preempt_expr(call["name"], args)
            preempt_val = eval_c_int_expr(preempt_expr, merged_macros) if preempt_expr is not None else None
            nvic_configs.append({
                "api": call["name"],
                "irq": irq_raw,
                "irq_key": irq_key,
                "preempt_expr": preempt_expr,
                "preempt_priority": preempt_val,
                "path": rel,
                "line": call["line"],
            })

        for fn_name, start_line, end_line, body_start, body_end in _extract_functions(no_str):
            body_clean = clean[body_start:body_end]
            from_isr_hits: list[dict[str, Any]] = []
            for m_isr in _FROM_ISR_CALL_RE.finditer(body_clean):
                hit_line = clean.count("\n", 0, body_start + m_isr.start()) + 1
                from_isr_hits.append({"api": m_isr.group(1), "line": hit_line, "path": rel})
            callees = {
                m_c.group(1)
                for m_c in _CALL_IDENT_RE.finditer(body_clean)
                if m_c.group(1) not in KEYWORDS and m_c.group(1) != fn_name
            }
            func_defs.setdefault(fn_name, []).append({
                "name": fn_name,
                "path": rel,
                "start_line": start_line,
                "end_line": end_line,
                "direct_from_isr": from_isr_hits,
                "callees": callees,
            })

    # 3. Resolve IRQHandler -> FromISR call reachability & verify NVIC priorities
    from_isr_handlers: dict[str, dict[str, Any]] = {}
    for fn_name, metas in sorted(func_defs.items()):
        irq_key = _normalize_irq_key(fn_name)
        if not fn_name.lower().endswith("_irqhandler") or irq_key is None:
            continue
        for root_meta in metas:
            queue: deque[tuple[str, str]] = deque([(fn_name, root_meta["path"])])
            visited_fns: set[tuple[str, str]] = {(fn_name, root_meta["path"])}
            hits: list[dict[str, Any]] = []
            while queue:
                cur_name, cur_path = queue.popleft()
                cands = func_defs.get(cur_name, [])
                same_file = [m for m in cands if m["path"] == cur_path]
                for cur_meta in (same_file or cands):
                    for hit in cur_meta["direct_from_isr"]:
                        hits.append({**hit, "via": cur_name})
                    for callee in sorted(cur_meta["callees"]):
                        c_cands = func_defs.get(callee, [])
                        c_same = [m for m in c_cands if m["path"] == cur_meta["path"]]
                        for c_meta in (c_same or c_cands):
                            key = (callee, c_meta["path"])
                            if key not in visited_fns:
                                visited_fns.add(key)
                                queue.append(key)
            if hits:
                from_isr_handlers[irq_key] = {
                    "handler": fn_name,
                    "path": root_meta["path"],
                    "line": root_meta["start_line"],
                    "from_isr_calls": hits,
                }

    max_syscall = cfg_values.get("configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY")
    if max_syscall is not None:
        for cfg_item in nvic_configs:
            irq_key = cfg_item.get("irq_key")
            preempt = cfg_item.get("preempt_priority")
            if irq_key is None or preempt is None:
                continue
            handler_info = from_isr_handlers.get(irq_key)
            if handler_info is None:
                continue
            if preempt < max_syscall:
                apis = ", ".join(sorted({h["api"] for h in handler_info["from_isr_calls"]}))
                issues.append({
                    "path": cfg_item["path"],
                    "line": cfg_item["line"],
                    "level": "E",
                    "code": "RTOS_NVIC_PRIORITY_VIOLATION",
                    "message": (
                        f"IRQ '{cfg_item['irq']}' preemption priority {preempt} < "
                        f"configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY ({max_syscall}) while "
                        f"{handler_info['handler']}() invokes {apis}"
                    ),
                })

    # 4. Compare dynamic stack budget against configTOTAL_HEAP_SIZE
    dynamic_tasks = [t for t in tasks if t["allocation"] == "dynamic"]
    static_tasks = [t for t in tasks if t["allocation"] == "static"]
    dynamic_stack_bytes = sum(t["stack_bytes"] for t in dynamic_tasks if t["stack_bytes"] is not None)
    static_stack_bytes = sum(t["stack_bytes"] for t in static_tasks if t["stack_bytes"] is not None)
    total_heap = cfg_values.get("configTOTAL_HEAP_SIZE")
    heap_used_pct: float | None = None

    if total_heap is not None and total_heap > 0:
        heap_used_pct = round((dynamic_stack_bytes / total_heap) * 100.0, 2)
        if dynamic_stack_bytes > total_heap:
            issues.append({
                "path": cfg_rel,
                "line": cfg_data["macro_lines"].get("configTOTAL_HEAP_SIZE", 1) if cfg_data else 1,
                "level": "E",
                "code": "RTOS_HEAP_OVERCOMMIT",
                "message": (
                    f"Dynamic task stack allocation {dynamic_stack_bytes} B exceeds "
                    f"configTOTAL_HEAP_SIZE ({total_heap} B, {heap_used_pct:.1f}%)"
                ),
            })
        elif dynamic_stack_bytes * 100 > total_heap * 85:
            issues.append({
                "path": cfg_rel,
                "line": cfg_data["macro_lines"].get("configTOTAL_HEAP_SIZE", 1) if cfg_data else 1,
                "level": "W",
                "code": "RTOS_HEAP_HIGH",
                "message": (
                    f"Dynamic task stack allocation {dynamic_stack_bytes} B uses "
                    f"{heap_used_pct:.1f}% of configTOTAL_HEAP_SIZE ({total_heap} B > 85%)"
                ),
            })
    elif total_heap == 0 and dynamic_stack_bytes > 0:
        issues.append({
            "path": cfg_rel,
            "line": cfg_data["macro_lines"].get("configTOTAL_HEAP_SIZE", 1) if cfg_data else 1,
            "level": "E",
            "code": "RTOS_HEAP_OVERCOMMIT",
            "message": f"Dynamic task stack allocation {dynamic_stack_bytes} B exceeds configTOTAL_HEAP_SIZE (0 B)",
        })

    errors = sum(1 for it in issues if it["level"] == "E")
    warnings = sum(1 for it in issues if it["level"] == "W")
    return {
        "passed": errors == 0,
        "errors": errors,
        "warnings": warnings,
        "strict": strict,
        "project_root": str(root_p),
        "config_file": str(cfg_p) if cfg_p is not None else None,
        "config": cfg_values,
        "raw_config": cfg_raw,
        "heap": {
            "total_heap_bytes": total_heap,
            "dynamic_stack_bytes": dynamic_stack_bytes,
            "static_stack_bytes": static_stack_bytes,
            "heap_used_pct": heap_used_pct,
            "dynamic_task_count": len(dynamic_tasks),
            "static_task_count": len(static_tasks),
        },
        "tasks": tasks,
        "nvic_configs": nvic_configs,
        "from_isr_handlers": list(from_isr_handlers.values()),
        "issues": issues,
    }
