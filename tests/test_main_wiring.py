"""main.py 装配静态校验（DESIGN §4.1 实现纪律 / §6.3 / §14）。

main.py 顶层 import astrbot，测试环境无框架依赖，故用 AST 静态分析校验
"写错了就静默失效"的几处纪律：priority 必须在最内层装饰器、拦截器首行
post_type 守卫、整体 try/except 兜底、initialize 自检与 terminate 清理。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

FUNCS: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
    node.name: node
    for node in ast.walk(TREE)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}


def _deco_name(node: ast.expr) -> str:
    """取装饰器/异常类的末级名字：filter.command(...) → "command"。"""
    target = node.func if isinstance(node, ast.Call) else node
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


def _deco_kwargs(node: ast.expr) -> dict[str, str]:
    if not isinstance(node, ast.Call):
        return {}
    return {kw.arg: ast.unparse(kw.value) for kw in node.keywords if kw.arg}


def _module_constant(name: str) -> object:
    for node in TREE.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"main.py 缺少模块常量 {name}")


def _body_without_docstring(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        return body[1:]
    return body


def _src(name: str) -> str:
    assert name in FUNCS, f"main.py 缺少函数 {name}"
    return ast.unparse(FUNCS[name])


# ---------------- 优先级纪律（DESIGN §4.1 / FRAMEWORK-NOTES §2） ----------------


def test_priority_constants() -> None:
    assert _module_constant("TOS_INTERCEPTOR_PRIORITY") == 10000
    assert _module_constant("RAW_DISPATCHER_PRIORITY") == 20000
    assert _module_constant("SCHEDULER_INTERVAL_SECONDS") == 300


def test_tos_gate_priority_is_on_innermost_decorator() -> None:
    decorators = FUNCS["tos_gate"].decorator_list
    assert len(decorators) >= 2
    innermost = decorators[-1]  # 最贴近函数 = 装饰器列表最后一个
    assert _deco_name(innermost) == "event_message_type"
    assert _deco_kwargs(innermost).get("priority") == "TOS_INTERCEPTOR_PRIORITY"
    # 外层装饰器不得带 kwargs——框架会静默丢弃（FRAMEWORK-NOTES §2 陷阱）
    for deco in decorators[:-1]:
        assert _deco_kwargs(deco) == {}


def test_tos_gate_filters_group_message_on_aiocqhttp() -> None:
    src = _src("tos_gate")
    assert "GROUP_MESSAGE" in src
    assert "AIOCQHTTP" in src


def test_priority_self_check_reads_registry() -> None:
    src = _src("_check_handler_priorities")
    assert "star_handlers_registry" in src
    assert "get_handler_by_full_name" in src
    assert "extras_configs" in src
    assert "TOS_INTERCEPTOR_PRIORITY" in src
    assert "RAW_DISPATCHER_PRIORITY" in src


# ---------------- 拦截器守卫与兜底（DESIGN §6.3 / §14） ----------------


def test_tos_gate_is_fully_wrapped_in_try_except() -> None:
    body = _body_without_docstring(FUNCS["tos_gate"])
    assert len(body) == 1 and isinstance(body[0], ast.Try)
    handlers = body[0].handlers
    assert len(handlers) == 1 and _deco_name(handlers[0].type) == "Exception"
    # 兜底分支只记日志，不 stop_event（异常一律放行）
    assert "stop_event" not in ast.unparse(handlers[0])


def test_gate_first_statement_guards_post_type() -> None:
    body = _body_without_docstring(FUNCS["_tos_gate_inner"])
    first = body[0]
    assert isinstance(first, ast.If)
    src = ast.unparse(first).replace("'", '"')
    assert "extract_post_type" in src and '"message"' in src
    assert isinstance(first.body[0], ast.Return)


def test_gate_dispatches_every_decision_branch() -> None:
    src = _src("_apply_tos_decision")
    for branch in ("PASS", "SWALLOW", "PROMPT", "HANDLE_AGREE", "HANDLE_REJECT"):
        assert branch in src, f"缺少 {branch} 分支"
    assert "stop_event" in src
    assert "on_prompt" in src
    # RESET_LEFT 不在本函数处理（自愈后重判），且不得掉进 reject 分支
    assert "RESET_LEFT" not in src


def test_gate_warns_and_passes_when_cache_not_ready() -> None:
    src = _src("_tos_gate_inner")
    assert "self.tos.ready" in src
    assert "warning" in src  # DESIGN §6.3：放行不计冷却，但必须留痕


def test_gate_handles_reset_left_before_dispatch() -> None:
    src = _src("_tos_gate_inner")
    assert "RESET_LEFT" in src
    assert "on_reset_left" in src
    assert "tick" in src  # 自愈后触发一次对账


# ---------------- LLM 兜底钩子（DESIGN §4.1 第 3 条 / §16.3） ----------------


def test_llm_request_hook_registered_once_and_stops_pending() -> None:
    hooks = [
        fn
        for fn in FUNCS.values()
        if any(_deco_name(d) == "on_llm_request" for d in fn.decorator_list)
    ]
    assert len(hooks) == 1
    src = ast.unparse(hooks[0])
    assert "get_cached" in src
    assert "stop_event" in src
    assert "except Exception" in src  # 钩子异常同样放行


# ---------------- initialize / terminate（DESIGN §4.3） ----------------


def test_initialize_wires_tos_and_starts_scheduler() -> None:
    src = _src("initialize")
    for expected in ("TosService(", "load_cache()", "_notice_handler", "_run_startup_checks()", "_scheduler_loop()"):
        assert expected in src, f"initialize 缺少 {expected}"


def test_startup_checks_cover_config_conflicts_and_templates() -> None:
    src = _src("_run_startup_checks")
    assert "collect_global_config_warnings" in src
    assert "validate_templates" in src
    assert "_check_handler_priorities" in src
    assert "warning" in src


def test_scheduler_loop_drives_services_with_isolation() -> None:
    src = _src("_scheduler_loop")
    assert "SCHEDULER_INTERVAL_SECONDS" in src
    assert "_tick_services" in src
    assert "tick(" in src
    assert "except Exception" in src  # 单域异常不拖垮整轮


def test_terminate_shuts_down_tos_and_cancels_tasks() -> None:
    src = _src("terminate")
    assert "self.tos.shutdown()" in src
    assert ".cancel()" in src
    assert "return_exceptions=True" in src


# ---------------- 指令与占位符 ----------------


def test_tos_status_command_is_admin_only() -> None:
    fn = FUNCS["cmd_tos_status"]
    names = [_deco_name(d) for d in fn.decorator_list]
    assert "command" in names and "permission_type" in names
    assert any("ADMIN" in ast.unparse(d) for d in fn.decorator_list)
    assert any("AIOCQHTTP" in ast.unparse(d) for d in fn.decorator_list)


def test_main_has_no_placeholder_markers() -> None:
    for marker in ("T" + "ODO", "FIX" + "ME", "NotImplementedError", "pass  #"):
        assert marker not in SOURCE, f"main.py 残留占位符：{marker}"
