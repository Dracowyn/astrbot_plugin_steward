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
    """Plan 6：钩子改名扩展为 llm_request_gate，仍须是唯一的 on_llm_request 注册点，
    委托给 _autonomy_mute_gate / _tos_llm_gate（get_cached/stop_event 的具体断言
    已下沉到二者各自的测试：test_llm_gate_checks_mute_before_tos /
    test_mute_gate_stops_event_and_informs_once）。"""
    hooks = [
        fn
        for fn in FUNCS.values()
        if any(_deco_name(d) == "on_llm_request" for d in fn.decorator_list)
    ]
    assert len(hooks) == 1
    src = ast.unparse(hooks[0])
    assert "_autonomy_mute_gate" in src
    assert "_tos_llm_gate" in src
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


def test_terminate_guards_each_cleanup_step() -> None:
    """M-terminate：initialize 早期失败时 self.tos/self.risk 可能未装配，
    任一清理项抛异常不得跳过其余项——逐项 getattr 守卫 + try/except。"""
    src = _src("terminate")
    assert "getattr(self, 'tos', None)" in src  # ast.unparse 归一为单引号
    assert src.count("try:") >= 3  # tos / 域服务 close / store.close 各自兜底
    assert "await self.store.close()" in src  # 关库仍在最后独立执行


# ---------------- HIGH-1：分流器 stop 决定权收敛回 _on_notice ----------------


def _find_notice_branch() -> ast.If:
    for node in ast.walk(FUNCS["on_raw_event"]):
        if isinstance(node, ast.If) and "NoticeEvent" in ast.unparse(node.test):
            return node
    raise AssertionError("on_raw_event 缺少 NoticeEvent 分支")


def test_high1_notice_branch_delegates_stop_to_on_notice() -> None:
    branch = _find_notice_branch()
    branch_src = ast.unparse(branch)
    assert "_notice_handler(parsed, event)" in branch_src
    # notice 分支不得无条件 stop_event——否则 should_consume=False 的 notice 也被
    # stop，priority=20000 抢先静默下线其他插件的群成员事件（HIGH-1）。
    assert "stop_event" not in branch_src


def test_high1_on_notice_stops_only_when_consumed() -> None:
    src = _src("_on_notice")
    assert "should_consume" in src  # 消费判定
    assert "stop_event" in src      # 命中才 stop（条件式）


# ---------------- HIGH-3：_send_notice 据实回传投递结果 ----------------


def test_high3_send_notice_honors_send_message_result() -> None:
    src = _src("_send_notice")
    # 捕获 send_message 返回值并据实判定，而非恒 return True（框架找不到平台时
    # 返回 False 不抛异常，恒 True 会让 Notifier 降级链首目标误判送达）。
    assert "ok = await self.context.send_message" in src
    assert "if ok:" in src
    assert "return False" in src


# ---------------- HIGH-4：账号注册表在每条群消息幂等登记 + 启动探测 ----------------


def test_high4_registers_account_in_tos_gate() -> None:
    assert "await self._register_account(event)" in _src("_tos_gate_inner")


def test_high4_register_account_swallows_exceptions() -> None:
    body = _body_without_docstring(FUNCS["_register_account"])
    assert len(body) == 1 and isinstance(body[0], ast.Try)  # 整体 try：异常吞掉不外抛


def test_high4_initialize_probes_online_accounts() -> None:
    assert "await self._probe_online_accounts()" in _src("initialize")
    src = _src("_probe_online_accounts")
    assert "platform_manager" in src
    assert "aiocqhttp" in src
    assert "register" in src


# ---------------- HIGH-6：steward_decide_request 回 LLM 前包裹不可信文本 ----------------


def test_high6_decide_request_wraps_untrusted() -> None:
    src = _src("steward_decide_request")
    assert "wrap_untrusted" in src  # decide() 回执含申请人可控 nickname，须定界包裹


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


# ---------------- Plan 6：自主决策域装配纪律（DESIGN §17） ----------------


def test_autonomy_services_wired_in_initialize() -> None:
    """装配语句本身在 initialize 提取出的 _wire_autonomy() 里（终审裁决 2：
    initialize 超 50 行上限 1 行，零风险机械提取；本测试同步改取源目标，
    语义等价，不属于"绕过"）；initialize 必须实际调用它，否则装配不会发生。"""
    assert "self._wire_autonomy()" in _src("initialize")
    src = _src("_wire_autonomy")
    for expected in (
        "MuteService(", "ProposalService(",
        "self.mutes.proposals = self.proposals",
        "self.proposals.mute = self.mutes",
        "self.approval.proposal_executor = self.proposals",
    ):
        assert expected in src, f"_wire_autonomy 缺少 {expected}"


def test_mute_service_joins_scheduler_tick() -> None:
    assert "'mutes'" in _src("_tick_services") or '"mutes"' in _src("_tick_services")


def test_llm_gate_checks_mute_before_tos() -> None:
    src = _src("llm_request_gate")
    assert src.index("_autonomy_mute_gate") < src.index("_tos_llm_gate")
    assert "_inject_guidelines" in src
    assert "except Exception" in src


def test_mute_gate_stops_event_and_informs_once() -> None:
    src = _src("_autonomy_mute_gate")
    assert "check_blocked" in src
    assert "event.send" in src        # 钩子不能 yield（FRAMEWORK-NOTES §2）
    assert "stop_event" in src
    assert "is_admin" in src          # 管理员不可被屏蔽


def test_guideline_injection_respects_master_switch() -> None:
    src = _src("_inject_guidelines")
    assert "autonomy.enabled" in src
    assert "build_system_injection" in src
    assert "system_prompt" in src


def test_no_pipeline_interceptor_added_for_mutes() -> None:
    """HIGH-1 教训：屏蔽只在 on_llm_request 层执行，不得新增消息管道拦截器。"""
    gate_names = {"tos_gate"}
    for name, fn in FUNCS.items():
        if name in gate_names or name == "on_raw_event":
            continue
        decos = [ast.unparse(d) for d in fn.decorator_list]
        if any("event_message_type" in d for d in decos):
            raise AssertionError(f"意外新增消息管道 handler：{name}")


AUTONOMY_TOOLS = ("steward_terminate_conversation", "steward_propose_leave_group")


def test_autonomy_tools_registered_as_llm_tools() -> None:
    for name in AUTONOMY_TOOLS:
        assert name in FUNCS, f"缺少工具 {name}"
        assert any(_deco_name(d) == "llm_tool" for d in FUNCS[name].decorator_list)


def test_autonomy_tools_skip_is_admin_by_design() -> None:
    """DESIGN §17.1 设计例外：本域两工具不做 is_admin 校验，但必须校验平台。"""
    for name in AUTONOMY_TOOLS:
        src = _src(name)
        assert "is_admin" not in src, f"{name} 不得做 is_admin 校验（DESIGN §17.1）"
        assert "_llm_guard" not in src, f"{name} 不得复用含 is_admin 的 _llm_guard"
        assert "check_platform" in src, f"{name} 缺少平台校验"


def test_autonomy_tools_take_no_target_parameter() -> None:
    """防注入第一护栏：目标恒取 event 上下文，签名里不得出现目标参数。"""
    banned = {"user_id", "target_id", "group_id", "target", "qq"}
    for name in AUTONOMY_TOOLS:
        args = {a.arg for a in FUNCS[name].args.args} - {"self", "event"}
        assert not (args & banned), f"{name} 出现目标参数：{sorted(args & banned)}"
    assert "get_sender_id" in _src("steward_terminate_conversation")
    assert "get_group_id" in _src("steward_propose_leave_group")


def test_mute_commands_are_admin_only() -> None:
    for name in ("cmd_list_mutes", "cmd_unmute"):
        decos = FUNCS[name].decorator_list
        assert "permission_type" in [_deco_name(d) for d in decos]
        assert any("ADMIN" in ast.unparse(d) for d in decos)
        assert any("AIOCQHTTP" in ast.unparse(d) for d in decos)


def test_autonomy_tools_do_not_wrap_trigger_summary() -> None:
    """M-1：Global Constraint 是"入库前 truncate、出库回灌 LLM 前才 wrap"。

    trigger_summary 只落库/落通知，不回灌 LLM，因此工具入口不得再对它调用
    wrap_untrusted——服务层 MuteService/ProposalService 内部的 _clean()
    （truncate_untrusted）才是唯一净化点，避免包裹前缀吃预算、超长时截断出
    无闭合定界块。
    """
    for name in AUTONOMY_TOOLS:
        src = _src(name)
        assert "wrap_untrusted" not in src, f"{name} 不得对 trigger_summary 调用 wrap_untrusted"
        assert "trigger_summary=event.message_str" in src, f"{name} 应直接传原始 message_str"
