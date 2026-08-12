# AstrBot 框架 API 事实清单（供实现参考）

来源：对 AstrBot 本体仓库（e:\Projects\Python\AstrBot，master@939bdce）的实读调研。
所有条目均标注源文件，实现遇到疑问以框架源码为准。官方插件开发文档：`docs/zh/dev/star/`。

## 1. 插件骨架

- 插件类继承 `Star`（`astrbot/core/star/base.py:19`）：
  `def __init__(self, context: Context, config: AstrBotConfig | None = None)`；
  `async def initialize()` 插件激活时调用；`async def terminate()` 禁用/重载时调用
  （必须在类 `__dict__` 显式定义才会被调）。
- `self.logger` 为插件独立 logger；`self.name` 由框架注入。
- 配置：`_conf_schema.json` 自动生成 `data/config/<插件目录名>_config.json` 并注入
  `__init__` 的 config 参数。`AstrBotConfig` 继承 dict，支持点号访问；
  `save_config()` 同步保存、`await save_config_async()` 异步保存
  （`astrbot/core/config/astrbot_config.py`）。
- schema 支持 type：`int/float/bool/string/text/list/object/dict/template_list/file`
  （`astrbot/core/config/default.py:4506` DEFAULT_VALUE_MAP）；`object` 配 `items` 嵌套；
  通用字段 `description/hint/obvious_hint/default/invisible/options`。
- 数据目录：`StarTools.get_data_dir()`（`astrbot/core/star/star_tools.py:205`）→
  `<astrbot_data>/plugin_data/<plugin_name>/`。
- KV 存储：`await self.put_kv_data(k, v)` / `await self.get_kv_data(k, default)` /
  `await self.delete_kv_data(k)`（`astrbot/core/utils/plugin_kv_store.py`）。

## 2. 指令与事件过滤器（`from astrbot.api.event import filter, AstrMessageEvent`）

- `@filter.command(name, alias={...}, priority=N)`；`@filter.command_group` 可嵌套。
  **注意**：指令触发前提是 `event.is_at_or_wake_command`（@Bot / 唤醒前缀 / 私聊），
  群里裸发指令文本不触发（`astrbot/core/star/filter/command.py:191`）。
- `@filter.event_message_type(filter.EventMessageType.ALL | GROUP_MESSAGE | PRIVATE_MESSAGE, priority=N)`。
- `@filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)`。
- `@filter.permission_type(filter.PermissionType.ADMIN)`：仅 Bot 全局管理员
  （`admins_id` 配置）可触发；`raise_error=False` 则静默跳过。
- **priority 陷阱**：同一函数叠多个 filter 装饰器时，第二个装饰器的 kwargs 被静默丢弃
  （`astrbot/core/star/register/star_handler.py:50-52`）——**priority 必须写在最内层
  （最贴近函数）的装饰器上**。数值越大越先执行。
- `event.stop_event()` 终止事件传播（截断后续低优先级 handler 与 LLM 流程）。
- handler 里 `yield event.plain_result("...")` 发消息；钩子类 handler 不能 yield，
  用 `await event.send(MessageChain(...))`。

## 3. 生命周期钩子

`@filter.on_astrbot_loaded()`、`@filter.on_llm_request()`（签名 `(self, event, req: ProviderRequest)`，
可 `event.stop_event()` 阻断 LLM 调用）、`@filter.on_llm_response()`、
`@filter.on_decorating_result()`、`@filter.after_message_sent()`
（`astrbot/core/star/register/star_handler.py:337-755`）。

## 4. 管道顺序与已知拦截点

`WakingCheck → WhitelistCheck → SessionStatusCheck → RateLimit → ContentSafety →
PreProcess → Process(插件 handlers) → ResultDecorate → Respond`
（`astrbot/core/pipeline/stage_order.py`）。

- **白名单**（`platform_settings.enable_id_white_list`，非空生效）：按 umo/群号过滤，
  好友申请事件（umo=申请人私聊）与新群事件必被拦（`whitelist_check/stage.py:60`）。
- **`ignore_bot_self_message`**：`get_self_id()==get_sender_id()` 的事件被丢弃
  （`waking_check/stage.py:87`）——notice 事件 sender=user_id，Bot 自身相关 notice
  （kick_me/group_admin/group_ban/自己入群）全部命中。
- **内置空 @ 唤醒**：`astrbot/builtin_stars/astrbot/main.py:53`（priority≈maxsize-1）
  处理裸 @Bot 并直接 request_llm + 60s session_waiter；
  `platform_settings.empty_mention_waiting` 默认 True。插件消息管道优先级拦不住它，
  需 `on_llm_request` 钩子兜底。
- 框架级群消息采集 `persist_group_message`（同文件:150，priority=maxsize-2）不受插件拦截。

## 5. aiocqhttp 原始事件（request/notice）

- 适配器把 request/notice 转成普通消息事件入管道
  （`aiocqhttp_platform_adapter.py:143-196`）：`message_str=""`、`message=[]`、
  **有 group_id → MessageType.GROUP_MESSAGE**（注意：不是 OTHER）、
  `raw_message` = aiocqhttp Event（dict-like）、sender.user_id = 事件 user_id。
- 插件监听：`@filter.event_message_type(EventMessageType.ALL)` + 首行判
  `event.message_obj.raw_message.get("post_type")`；`request` 分 `request_type=friend`
  （字段 user_id/comment/flag）与 `request_type=group`（sub_type=add|invite，
  invite=邀请 Bot 入群）；`notice` 常见 `notice_type`：`group_increase`、
  `group_decrease`(sub_type=kick_me 等)、`group_admin`(set/unset)、`group_ban`
  （duration>0 禁言/=0 解禁）。
- 审批 API：`await event.bot.set_friend_add_request(flag=..., approve=bool)`、
  `set_group_add_request(flag=..., sub_type="invite", approve=bool, reason=...)`。
- `EventMessageType` 没有 request/notice 专用类型，只能 ALL + 自行分流。

## 6. aiocqhttp client 与 OneBot API

- 有 event：`assert isinstance(event, AiocqhttpMessageEvent); client = event.bot`
  （`astrbot/core/platform/sources/aiocqhttp/aiocqhttp_message_event.py`）。
- 无 event：`platform = context.get_platform_inst(platform_id)`（context.py:655）→
  `client = platform.get_client()`。注意 client 为共享 CQHttp 实例，多账号靠
  `call_action(..., self_id=...)` 路由；**框架无公开 API 枚举在线账号**
  （`bot._wsr_api_clients` 是私有实现，禁止依赖）。
- 常用 action（`await client.call_action(name, **params)` 任意透传）：
  `get_group_list`、`get_friend_list`、`get_group_info`、`get_group_member_info`
  （支持 `no_cache=True`）、`get_group_member_list`、`set_group_leave(group_id)`、
  `delete_friend(user_id)`、`set_group_kick`、`send_group_msg`、`send_private_msg`、
  `send_group_forward_msg`、`send_private_forward_msg`、
  `get_group_msg_history`（NapCat/Lagrange 扩展，标准端无）、`get_stranger_info`。
- **所有 call_action 带 `self_id=`**（多协议端路由，与框架内部一致）。

## 7. 主动发消息

- `await context.send_message(session, MessageChain)`；session 字符串格式
  `platform_id:GroupMessage|FriendMessage:群号或QQ`（`astr_message_event.py:106`）。
- `from astrbot.api.event import MessageChain`；链式 `.message(str).at(name, qq)` 等；
  组件 `import astrbot.api.message_components as Comp`：`Plain/At/Image/Reply/Node/Nodes`。
- 合并转发：`Comp.Node(uin=..., name=..., content=[Comp.Plain(...)])` 放入 chain，
  aiocqhttp 端自动走 send_*_forward_msg（`aiocqhttp_message_event.py:125-181`）。
- `event.is_admin()` == `event.role == "admin"`，来源 `admins_id` 全局配置
  （`astr_message_event.py:263`）；**与 QQ 群主/群管理员无关**，群内角色需
  `get_group_member_info` 的 `role` 字段（owner/admin/member）或 `event.get_group()`。

## 8. LLM 工具

- `@filter.llm_tool(name="tool_name")`；docstring 必须含
  `Args:\n    param(string|number|boolean|array|object): 描述`（只解析 docstring，
  不看类型注解；缺类型注释直接 ValueError；`star_handler.py:586-683`）。
- handler 首参为 event：`async def tool(self, event: AstrMessageEvent, arg: str)`。
- 返回 str → 注入下一轮 LLM prompt；yield MessageEventResult → 直接发给用户。
- **框架 per-tool 权限默认 member**（`func_tool_manager.py:453`），插件必须在函数体内
  自行 `event.is_admin()`；llm_tool 无平台过滤器，需函数体内判
  `event.get_platform_name() == "aiocqhttp"`。
- 动态启停：`context.activate_llm_tool(name)` / `deactivate_llm_tool(name)`。

## 9. 会话控制（二次确认）

`from astrbot.core.utils.session_waiter import session_waiter, SessionController`：

```python
@session_waiter(timeout=60, record_history_chains=False)
async def waiter(controller: SessionController, ev: AstrMessageEvent):
    if ev.message_str.strip() == "确认":
        ...; controller.stop()
    elif ev.message_str.strip() == "取消":
        ...; controller.stop()
await waiter(event)   # TimeoutError 需捕获
```

**默认按 `event.unified_msg_origin` 分会话（不含 sender_id！）**——群聊中全群成员共享同一
会话键，两个不同用户的 waiter 会互相顶替、回复串线（`DefaultSessionFilter.filter()` 实读
确认，`session_waiter.py:98-101`）。群聊场景必须自定义 `session_filter=`（实现
`SessionFilter.filter(event)->str`，键中带上 sender_id，如 `f"{sender_id}::{origin}"`）。
同一会话键并发两个 waiter 会互相覆盖（`session_waiter.py:197` 全局注册表），插件层必须
自行互斥。本插件 `core/confirm.py`（Plan 2）已封装此修正，需要确认流程一律复用它。

## 10. WebUI 插件页面

- **零注册**：`pages/<page_name>/index.html` 自动发现
  （`astrbot/dashboard/services/plugin_page_service.py:508`）；SPA 用 hash 路由；
  相对路径资源会被服务端重写并附 60s asset_token。
- 后端：`context.register_web_api(route, handler, methods, desc)`（context.py:599）；
  route 必须带插件名前缀（`/astrbot_plugin_steward/xxx`），实际暴露于
  `/api/v1/plugins/extensions/<route>`；动态段 `<name>`。
- handler 用 `from astrbot.api.web import request, json_response, error_response`：
  `request.query.get(k, default, type=int)`、`await request.json(default={})`、
  `request.username`（Dashboard 用户名，**可能为 None**）、`request.path_params`。
- 前端 Bridge SDK：`window.AstrBotPluginPage`：`ready()/apiGet(ep, params)/
  apiPost(ep, body)/onContext(cb)/t(key)`；endpoint 不带插件前缀。
  返回 `{"status":"ok","data":v}` → resolve v；`{"status":"error"}` → reject。
- 主题：SDK 维护 `<html data-theme="light|dark">`；鉴权由 Dashboard 承担（plugin scope）。

## 11. 后台任务

- 推荐：`initialize()` 里 `asyncio.create_task`，插件持强引用集合，`terminate()` cancel
  （`context.register_task` 已 deprecated）。
- 框架事件派发为每事件独立 task（`astrbot/core/event_bus.py:39`）——handler 之间、
  handler 与后台任务天然并发，跨 await 的读改写需要自己加锁/CAS。

## 12. 其他

- `await self.text_to_image(text)` / `await self.html_render(tmpl, data)` 渲染图片。
- `context.get_config()` 拿全局配置（查 `admins_id`、`platform_settings.*` 用于启动自检）。
- 长文本自动转合并转发阈值 `platform_settings.forward_threshold`（默认 1500）。
