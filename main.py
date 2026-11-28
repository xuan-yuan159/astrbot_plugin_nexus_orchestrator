import asyncio
from base64 import b64encode
import json
from collections.abc import Coroutine
from functools import partial
from typing import Any, TypeVar
from uuid import uuid4
from weakref import WeakMethod

import jwt
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import error_response, json_response, request
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.regex import RegexFilter
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata, star_handlers_registry

from .engine import CommandEngine, ExecutionResult, ResponseMedia, limit_text, validate_api
from .scheduler import TIMEZONE_NAME, CronScheduler, send_result, send_to_sessions
from .state import (
    OUTPUT_LIMIT, Record, StateStore, UserError, as_object, existing_record, read_bool, read_job_name,
    read_param, read_source, read_text, read_trigger, read_umo, read_umos, record_id,
)
from .updates import PLUGIN_NAME, check_update

HANDLER_PRIORITY = -1_000_000  # 常规监听器执行后再考虑接手。
FORM_LIMIT = 256 * 1024  # 限制单个管理表单的大小。
DASHBOARD_COOKIE = "astrbot_dashboard_jwt"  # AstrBot Dashboard 登录 Cookie。
MATCH_KEY = f"{PLUGIN_NAME}:match"  # 缓存本条消息解析出的触发词和参数。
REPLIED_KEY = f"{PLUGIN_NAME}:replied"  # 记录同一会话的主动发送。
T = TypeVar("T")


# 从原始消息链取文本，保留唤醒前缀并兼容 QQ 官方私聊的占位提及。
def split_message(event: AstrMessageEvent) -> tuple[str, str] | None:
    bot_id = str(event.get_self_id() or "")
    if bot_id and str(event.get_sender_id()) == bot_id:
        return None
    parts = []
    for segment in event.get_messages() or ():
        if isinstance(segment, Plain):
            parts.append(segment.text)
            continue
        if isinstance(segment, At) and not parts:
            target_id = str(segment.qq)
            if bot_id and target_id == bot_id:
                continue  # 消息开头提及机器人时，继续读取正文。
            if target_id == "qq_official" and event.get_platform_name() in ("qq_official", "qq_official_webhook"):
                continue  # 两种 QQ 官方适配器共用消息解析器，私聊占位 @ 可能与 self_id 不同。
        return None  # 其他非文本段不参与指令匹配。
    words = "".join(parts).split(maxsplit=1)
    if not words:
        return None
    return words[0], words[1].strip() if len(words) == 2 else ""


# 根据 AstrBot 4.29.4 的实际处理器顺序和发送状态判断是否可接管消息。
def should_yield(event: AstrMessageEvent, handler_name: str) -> bool:
    if event.is_stopped() or getattr(event, "_has_send_oper", False) or event.get_extra(REPLIED_KEY):
        return True
    handlers = event.get_extra("activated_handlers", default=[]) or []
    own_index = None
    for index, handler in enumerate(handlers):
        if handler.handler_module_path == __name__ and handler.handler_name == handler_name:
            own_index = index
        elif any(isinstance(rule, (CommandFilter, CommandGroupFilter, RegexFilter)) for rule in handler.event_filters):
            return True  # 已有指令命中，即使没有发送结果也让路。
    return own_index is None or own_index != len(handlers) - 1  # 有处理器排在本插件之后时也让路。


# 补足 Context.send_message 不设置回复标记的情况，只监听当前会话。
def observe_reply(event: AstrMessageEvent) -> None:
    extras = event.get_extra()
    target = event.unified_msg_origin
    previous = event.trace.record
    try:
        get_recorder = WeakMethod(previous)
    except TypeError:
        # 兼容其他插件已经为本次事件包装跟踪方法的情况。
        def get_recorder():
            return previous

    # 保留原有跟踪行为，同时记下本事件的同会话发送。
    def record(action: str, **fields: Any) -> None:
        if action == "response_sent" and fields.get("target_umo") in (None, target):
            extras[REPLIED_KEY] = True
        if original := get_recorder():
            original(action, **fields)

    event.trace.record = record  # 只包装这条消息的跟踪实例。


class ConfiguredCommandFilter(CommandFilter):
    """让 AstrBot 将处理器识别为指令，匹配时直接使用配置的字面触发词。"""

    # 从原始消息匹配，多个指令复用同一次解析结果。
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        extras = event.get_extra()
        if MATCH_KEY not in extras:
            extras[MATCH_KEY] = split_message(event)
        match = extras[MATCH_KEY]
        if match is None or match[0] != self.command_name:
            return False
        observe_reply(event)
        return True


class NexusOrchestrator(Star):
    """连接 AstrBot 的聊天事件、原生管理页与 Cron 调度。"""

    # 指令和任务独立存储，AstrBot 原生配置用于手动检查更新。
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self.update_slot = asyncio.Lock()  # 管理页和配置弹窗共用检查状态。
        self.store = StateStore(StarTools.get_data_dir(PLUGIN_NAME) / "state.json")
        self.engine = CommandEngine(context)
        self.scheduler = CronScheduler(context, self.store, self.engine)  # 按任务配置的 Cron 调度。
        self.active: set[asyncio.Task] = set()
        self.chat_handlers: dict[tuple[str, str], StarHandlerMetadata] = {}  # 记录本实例注册的业务指令。
        self.ready = False

    # 恢复指令和任务，处理配置弹窗提交的一次性更新检查。
    async def initialize(self) -> None:
        self.store.load()
        try:
            await self.scheduler.start()
            self.context.register_web_api(f"/{PLUGIN_NAME}/state", self.web_state, ["GET"], "读取管理页状态")
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/<resource>/<action>", self.web_action, ["POST"], "修改配置与试运行",
            )
            self.ready = True
            self._sync_chat_commands()
            self._show_update_result()
            if self.config is not None and self.config.get("check_update") is True:
                await self._check_for_update(reset_switch=True)  # AstrBot 保存原生配置时会重载插件。
        except Exception:
            await self.terminate()
            raise

    # 移除本实例的指令和管理路由，再取消在途执行。
    async def terminate(self) -> None:
        self.ready = False
        self._sync_chat_commands()
        routes = self.context.registered_web_apis
        routes[:] = [route for route in routes if getattr(route[1], "__self__", None) is not self]
        active = tuple(self.active)
        for task in active:
            task.cancel()
        await self.scheduler.stop()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    # 增量同步已启用的指令，插件重载和表单保存使用同一条路径。
    def _sync_chat_commands(self) -> None:
        desired: list[tuple[str, str]] = []
        if self.ready:
            snapshot = self.store.snapshot()
            desired = [(key, row["trigger"]) for key, row in snapshot["commands"].items() if row["enabled"]]

        for binding in self.chat_handlers.keys() - set(desired):
            star_handlers_registry.remove(self.chat_handlers.pop(binding))
        for command_id, trigger in desired:
            binding = command_id, trigger
            if binding in self.chat_handlers:
                continue
            handler_name = f"nexus_command_{command_id}"  # 改名时保留处理器标识。
            handler = StarHandlerMetadata(
                event_type=EventType.AdapterMessageEvent,
                handler_full_name=f"{__name__}_{handler_name}",
                handler_name=handler_name,
                handler_module_path=__name__,
                handler=partial(self.on_custom_text, command_id, handler_name),
                event_filters=[],
                desc="执行在自定义指令管理页配置的指令。",
                extras_configs={"priority": HANDLER_PRIORITY},  # 其他指令和普通监听器优先。
            )
            handler.event_filters.append(ConfiguredCommandFilter(trigger, handler_md=handler))
            star_handlers_registry.append(handler)
            self.chat_handlers[binding] = handler

        if metadata := star_map.get(__name__):
            # AstrBot 在 initialize 前收集处理器，动态增删后需刷新插件详情所用的列表。
            metadata.star_handler_full_names = [
                handler.handler_full_name for handler in star_handlers_registry.get_handlers_by_module_name(__name__)
            ]

    # 单独跟踪插件发起的执行，卸载时只取消自身的操作。
    async def _run_active(self, operation: Coroutine[Any, Any, T]) -> T:
        if not self.ready:
            operation.close()
            raise UserError("插件正在停止，请稍后重试。")
        task = asyncio.create_task(operation)
        self.active.add(task)
        try:
            return await task
        finally:
            self.active.discard(task)

    # 按最低优先级处理聊天，通过适配器回复并让 AstrBot 正常结束本次指令跟踪。
    async def on_custom_text(self, command_id: str, handler_name: str, event: AstrMessageEvent) -> None:
        if not self.ready or should_yield(event, handler_name):
            return
        match = event.get_extra(MATCH_KEY)
        if not match:
            return
        trigger, param = match
        command = self.store.get_chat_command(command_id)
        if not command or command["trigger"] != trigger:
            return
        event.should_call_llm(True)  # 已接管这条指令，禁止 AstrBot 再发起默认 Agent 请求。
        event.clear_result()  # 本处理器直接发送，后续回复阶段无需再次发送结果。
        try:
            if command["access"] == "admin" and not event.is_admin():
                raise UserError("此指令仅 AstrBot 聊天管理员可用。")
            result = await self._run_active(self.engine.execute(command, param, event.unified_msg_origin))
            if result.empty:  # 图片或附件输出无需附带文本。
                result = ExecutionResult(parts=("脚本未输出。",))
        except asyncio.CancelledError:
            if self.ready:
                raise
            return
        except UserError as error:
            # 超长调用栈优先保留末尾的异常类型和消息，避免整条回复过长。
            diagnostic = limit_text(str(error), OUTPUT_LIMIT, keep_tail=command["mode"] == "python")
            result = ExecutionResult(parts=(diagnostic,))
            event.trace.record("nexus_command_error", kind="plugin_handler", status="error")  # 回复了错误也属于执行失败。
        except Exception as error:
            logger.warning(f"自定义指令聊天执行失败（{type(error).__name__}）")
            result = ExecutionResult(parts=("指令执行失败，请联系管理员。",))
            event.trace.record("nexus_command_error", kind="plugin_handler", status="error", error_type=type(error).__name__)

        if not self.ready:
            return
        # 已是最后一个处理器，正常返回可让 AstrBot 写入 handler_end。
        source = f"聊天回复[{event.get_platform_name()}]"
        try:
            await self._run_active(send_result(result, event.send, source=source))
        except UserError as error:
            event.trace.record("nexus_send_error", kind="response", status="error", message=str(error))
            if self.ready and any(isinstance(part, ResponseMedia) for part in result.parts):
                try:
                    fallback = ExecutionResult(parts=(str(error),))  # 媒体发不出时尝试在同一会话反馈错误。
                    await self._run_active(send_result(fallback, event.send, source=source))
                except UserError:
                    pass  # 共用发送入口已记录异常，避免反复发送错误提示。

    # 仅接受 Dashboard 管理员的登录凭据，排除 API Key 和页面资源令牌。
    def _web_denial(self) -> tuple[str, int] | None:
        dashboard = self.context.get_config().get("dashboard", {})
        actor = request.username
        forbidden = "需要使用 AstrBot Dashboard 管理员账号。", 403
        secret = dashboard.get("jwt_secret")
        if not actor or actor != dashboard.get("username") or not isinstance(secret, str) or not secret:
            return forbidden
        header = request.headers.get("Authorization", "").strip()
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        token = token or request.cookies.get(DASHBOARD_COOKIE, "")
        if not token:
            return forbidden
        try:
            claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "username"]})
        except jwt.InvalidTokenError:
            return forbidden
        if claims["username"] != actor or claims.get("token_type"):
            return forbidden
        if not self.ready:
            return "插件正在初始化或停止，请刷新页面。", 503
        return None

    # 页面一次读取指令、Cron 任务和模型，列出任务的下次触发时间。
    async def web_state(self):
        if denial := self._web_denial():
            return error_response(denial[0], status_code=denial[1])
        snapshot = self.store.snapshot()
        jobs = []
        for stored in snapshot["jobs"].values():
            job = {key: value for key, value in stored.items() if key not in {"last_slot", "revision"}}
            job["next_run_at"] = self.scheduler.next_run(job["id"])
            jobs.append(job)
        # 先显示即将触发的任务，再显示没有下次运行时间的任务。
        jobs.sort(key=lambda row: (row["next_run_at"] is None, row["next_run_at"] or "", row["cron"]))
        data = {
            "commands": sorted(snapshot["commands"].values(), key=lambda row: row["trigger"]),
            "jobs": jobs,
            "timezone": TIMEZONE_NAME,
            "providers": self.engine.providers(),
        }
        return json_response(data, headers={"Cache-Control": "no-store"})

    # 所有写接口共用身份校验、表单限制和脱敏错误响应。
    async def web_action(self, resource: str, action: str):
        if denial := self._web_denial():
            return error_response(denial[0], status_code=denial[1])
        operations = {
            ("commands", "save"): self._save_command,
            ("commands", "delete"): self._delete_command,
            ("commands", "toggle"): self._toggle_command,
            ("commands", "preview"): self._preview,
            ("jobs", "save"): self._save_job,
            ("jobs", "delete"): self._delete_job,
            ("jobs", "toggle"): self._toggle_job,
            ("sessions", "test"): self._test_sessions,  # 按表单填写的目标列表试推。
            ("updates", "check"): self._check_update_action,  # 管理页按钮需要 Dashboard 管理员身份。
        }
        handler = operations.get((resource, action))
        if handler is None:
            return error_response("操作不存在。", status_code=404)
        if (request.content_type or "").split(";", 1)[0].strip().lower() != "application/json":
            return error_response("需要 JSON 表单。", status_code=415)
        try:
            raw = await request.body()
            if len(raw) > FORM_LIMIT:
                return error_response("表单体积超过 256 KiB。", status_code=413)
            try:
                form = as_object(json.loads(raw))
            except (ValueError, RecursionError):
                raise UserError("无法读取 JSON 表单。") from None
            if denial := self._web_denial():
                return error_response(denial[0], status_code=denial[1])
            return json_response(await handler(form))
        except UserError as error:
            return error_response(str(error))
        except Exception as error:
            logger.warning(f"自定义指令管理操作失败（{type(error).__name__}）")
            return error_response("操作失败，请检查插件状态或数据目录。", status_code=500)

    # 将最近一次检查的结果写入 AstrBot 配置弹窗的说明文字。
    def _show_update_result(self) -> None:
        if self.config is None or not self.config.schema:
            return
        item = self.config.schema.get("check_update")
        last_result = self.config.get("last_update_check")
        if item is not None and isinstance(last_result, str) and last_result:
            hint = item["hint"].rsplit("\n", 1)[-1]  # 保留原始操作提示，把结果放在前面。
            item["hint"] = f"上次检查：{last_result}\n{hint}"

    # 只在管理员发起检查时查询，并保存弹窗可见的结果。
    async def _check_for_update(self, *, reset_switch: bool = False) -> Record:
        if self.update_slot.locked():
            raise UserError("正在检查更新，请稍后重试。")
        async with self.update_slot:
            failed = False
            try:
                metadata = self.context.get_registered_star(PLUGIN_NAME)
                if metadata is None or not isinstance(metadata.version, str):
                    raise UserError("无法读取已安装插件的版本。")
                message = await check_update(metadata.version)
            except UserError as error:
                message, failed = str(error), True
            except Exception as error:
                logger.warning(f"自定义指令检查更新失败（{type(error).__name__}）")
                message, failed = "检查更新失败，请查看插件日志。", True  # 查询异常不影响插件重载。

            if self.config is not None:
                values = {"last_update_check": message}
                if reset_switch:
                    values["check_update"] = False  # 本次保存只触发一次，下次普通加载不查更新。
                try:
                    self.config.save_config(values)  # 一次写入两个设置，避免后台写入跨越插件重载。
                except OSError as error:
                    logger.warning(f"自定义指令更新检查结果保存失败（{type(error).__name__}）")
                self._show_update_result()
            return {"message": message, "failed": failed}

    # 管理页通过现有生命周期跟踪接口发起一次更新检查。
    async def _check_update_action(self, _form: Record) -> Record:
        return await self._run_active(self._check_for_update())

    # 保存指令的通用字段和所选执行模式，避免与本插件登记词重复。
    async def _save_command(self, form: Record) -> Record:
        trigger = read_trigger(form.get("trigger"))
        mode = form.get("mode")
        access = form.get("access", "admin")
        if mode not in ("api", "python") or access not in ("admin", "everyone"):
            raise UserError("请选择有效的指令模式和聊天权限。")
        command = {
            "trigger": trigger, "mode": mode, "access": access,
            "enabled": read_bool(form.get("enabled", True), "指令启用状态"),
            "param_required": read_bool(form.get("param_required", False), "参数必填状态"),
        }
        if mode == "api":
            command["api"] = validate_api(form.get("api"))  # 保存管理员填写的完整接口地址。
        else:
            command["source"] = read_source(form.get("source"))

        # 查重与保存属于同一个原子变更。
        def save(draft: Record) -> str:
            commands = draft["commands"]
            key = record_id(commands, form.get("id"), "指令")
            if any(row["trigger"] == trigger and row["id"] != key for row in commands.values()):
                raise UserError("该触发词已在本插件使用。")
            commands[key] = {**command, "id": key}
            return key

        key = await self.store.change(save)
        self._sync_chat_commands()
        self.scheduler.sync()  # 编辑表单也可能停用关联指令。
        return {"id": key}

    # 有定时任务引用时保留指令，避免留下无法执行的任务。
    async def _delete_command(self, form: Record) -> Record:
        # 删除前检查配置快照中的所有关联任务。
        def delete(draft: Record) -> None:
            command = existing_record(draft["commands"], form.get("id"), "指令")
            if any(job["command_id"] == command["id"] for job in draft["jobs"].values()):
                raise UserError("请先删除引用此指令的定时任务。")
            del draft["commands"][command["id"]]

        await self.store.change(delete)
        self._sync_chat_commands()
        return {"deleted": True}

    # 停用指令后聊天入口立即让路，定时任务到点时会记为跳过。
    async def _toggle_command(self, form: Record) -> Record:
        enabled = read_bool(form.get("enabled"), "指令启用状态")

        # 在原有稳定 ID 上更新开关。
        def toggle(draft: Record) -> None:
            existing_record(draft["commands"], form.get("id"), "指令")["enabled"] = enabled

        await self.store.change(toggle)
        self._sync_chat_commands()
        self.scheduler.sync()  # 取消已经开始等待的关联任务。
        return {"enabled": enabled}

    # 试运行按输出顺序返回文本和媒体字节，失败时保留原始异常。
    async def _preview(self, form: Record) -> Record:
        command = existing_record(self.store.snapshot()["commands"], form.get("id"), "指令")
        umo = read_umo(form.get("umo", ""), optional=True)
        try:
            result = await self._run_active(self.engine.execute(command, form.get("param", ""), umo))
        except UserError as error:
            return {"parts": [{"text": str(error)}], "empty": False, "failed": True}  # 保留诊断文本的缩进和换行。
        parts: list[Record] = []
        for part in result.parts:
            if isinstance(part, str):
                parts.append({"text": part})
            else:
                parts.append({"media": {
                    "filename": part.filename, "mime_type": part.mime_type, "is_image": part.is_image,
                    "data": b64encode(part.data).decode("ascii"),  # 桥接层只传 JSON，不暴露接口地址或本地路径。
                }})
        return {"parts": parts, "empty": result.empty, "failed": False}

    # 保存任务名称、目标会话和 Cron，编辑时保留执行记录。
    async def _save_job(self, form: Record) -> Record:
        name = read_job_name(form.get("name", ""))
        umos = read_umos(form.get("umos", [form.get("umo", "")]))  # 兼容旧版表单的单个目标。
        cron = self.scheduler.read_cron(form.get("cron"))  # 先验证触发周期，再写入配置。
        enabled = read_bool(form.get("enabled", False), "任务启用状态")

        # 在同一快照内校验关联指令与参数约束。
        def save(draft: Record) -> str:
            command = existing_record(draft["commands"], form.get("command_id"), "关联指令")
            jobs = draft["jobs"]
            key = record_id(jobs, form.get("id"), "定时任务")
            previous = jobs.get(key, {})
            job = {
                "id": key, "name": name, "command_id": command["id"],
                "umos": umos, "cron": cron, "enabled": enabled,
                "param": read_param(form.get("param", ""), command),
                "last_slot": previous.get("last_slot"), "last_run": previous.get("last_run"),
            }
            # 改名不影响当前执行，修改目标会话则使旧版本的结果失效。
            changed = any(previous.get(field) != job[field] for field in ("command_id", "umos", "cron", "enabled", "param"))
            job["revision"] = uuid4().hex if changed else previous["revision"]  # 在途任务据此识别编辑。
            jobs[key] = job
            return key

        key = await self.store.change(save)
        self.scheduler.sync()
        return {"id": key}

    # 删除任务后从调度器移除对应 ID。
    async def _delete_job(self, form: Record) -> Record:
        # 校验目标仍然存在后再删除记录。
        def delete(draft: Record) -> None:
            job = existing_record(draft["jobs"], form.get("id"), "定时任务")
            del draft["jobs"][job["id"]]

        await self.store.change(delete)
        self.scheduler.sync()
        return {"deleted": True}

    # 任务开关同时控制未来触发和在途结果是否能发送。
    async def _toggle_job(self, form: Record) -> Record:
        enabled = read_bool(form.get("enabled"), "任务启用状态")

        # 不重复刷新未发生变化的任务版本。
        def toggle(draft: Record) -> None:
            job = existing_record(draft["jobs"], form.get("id"), "定时任务")
            if job["enabled"] != enabled:
                job.update(enabled=enabled, revision=uuid4().hex)

        await self.store.change(toggle)
        self.scheduler.sync()
        return {"enabled": enabled}

    # 试推选中的指令结果，未选择指令时发送固定文本验证会话连通性。
    async def _test_sessions(self, form: Record) -> Record:
        umos = read_umos(form.get("umos", [form.get("umo", "")]))
        command_id = form.get("command_id", "")
        if command_id:
            command = existing_record(self.store.snapshot()["commands"], command_id, "关联指令")
            result = await self._run_active(self.engine.execute(command, form.get("param", ""), umos[0]))  # 模型跟随首个目标会话。
            if result.empty:
                raise UserError("指令没有可发送的输出。")
        else:
            result = ExecutionResult(parts=("AstrBot 自定义指令插件推送测试。",))
        status, message = await self._run_active(send_to_sessions(self.context, umos, result))
        return {"delivery_status": status, "message": message}  # 区分投递结果和 Dashboard 接口状态。
