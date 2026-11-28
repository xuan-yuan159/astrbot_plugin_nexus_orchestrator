import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone, tzinfo
from functools import partial
from pathlib import Path
import re
from traceback import extract_tb
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.star import Context

from .engine import CommandEngine, ExecutionResult, OutputPart, ResponseMedia, message_chain
from .state import Record, StateStore, UserError, read_text

TIMEZONE_NAME = "Asia/Shanghai"  # 定时任务统一按上海时区计算。
MISFIRE_GRACE = 30  # 仅容忍在线事件循环短暂延迟。
SEND_TIMEOUT = 15  # 单条文本的发送等待时限。
CRON_LIMIT = 256  # 与任务表单的 Cron 输入长度一致。
MONTH_NAMES = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")  # 月份缩写对应 1–12。
WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")  # 按常见 crontab 的星期顺序排列。
CRON_NAME = re.compile(r"(?<![a-z0-9])[a-z]{3}(?![a-z0-9])")  # 只替换完整的英文月份或星期缩写。
CRON_PART = re.compile(r"(?:(\*)|([0-9]+)(?:-([0-9]+))?)(?:/([0-9]+))?")  # 每个逗号分隔项可用通配符、数值、范围和步长。


# 优先使用 IANA 时区，在未提供系统时区数据的环境使用当前上海偏移量。
def shanghai_timezone() -> ZoneInfo | timezone:
    try:
        return ZoneInfo(TIMEZONE_NAME)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8), TIMEZONE_NAME)


# 将月份和星期缩写转成数字，以便支持名称范围和步长。
def cron_names_to_numbers(field: str, names: tuple[str, ...], first: int) -> str:
    values = {name: str(number) for number, name in enumerate(names, first)}
    return CRON_NAME.sub(lambda match: values.get(match[0], match[0]), field)


# 将 Cron 的星期列表转换成 APScheduler 的星期名称，0 和 7 都表示周日。
def cron_weekdays(field: str) -> str:
    if field == "*":
        return field
    values: set[int] = set()
    for part in cron_names_to_numbers(field, WEEKDAY_NAMES, 0).split(","):
        match = CRON_PART.fullmatch(part)
        if not match:
            raise ValueError("星期字段须使用 0–7 或英文星期缩写。")
        wildcard, lower, upper, increment = match.groups()
        step = int(increment or "1")
        if wildcard:
            start, end = 0, 6  # 星期通配符覆盖完整的七天。
        else:
            start = int(lower)
            end = 7 if increment else start
            if upper is not None:
                end = int(upper)
        if not 0 <= start <= end <= 7 or step < 1:
            raise ValueError("星期范围须在 0–7 之间，且步长须大于 0。")
        values.update(day % 7 for day in range(start, end + 1, step))  # 周日归并成同一个值。
    return ",".join(WEEKDAY_NAMES[day] for day in sorted(values))


# 使用现有 CronTrigger 解析日历字段，并保持标准 Cron 的日期与星期匹配规则。
def build_cron_trigger(expression: str, zone: tzinfo) -> BaseTrigger:
    minute, hour, month_day, month, week_day = expression.split()
    weekdays = cron_weekdays(week_day)
    month = cron_names_to_numbers(month, MONTH_NAMES, 1)
    # 完整匹配每一项，避免 CronTrigger 忽略个别字段后附带的无效字符。
    for label, field in (("分钟", minute), ("小时", hour), ("日期", month_day), ("月份", month)):
        if any(not CRON_PART.fullmatch(part) for part in field.split(",")):
            raise ValueError(f"{label}字段格式无效。")
    timing = {"minute": minute, "hour": hour, "month": month, "second": 0, "timezone": zone}
    if not month_day.startswith("*") and not week_day.startswith("*"):
        # 日期和星期都受限时任一匹配即可，同一时刻只触发一次。
        return OrTrigger([CronTrigger(day=month_day, **timing), CronTrigger(day_of_week=weekdays, **timing)])
    return CronTrigger(day=month_day, day_of_week=weekdays, **timing)


# 发送单条消息，由适配器控制媒体的上传与发送时限。
async def _send_part(
    part: OutputPart, send: Callable[[MessageChain], Awaitable[bool | None]], *, source: str,
) -> None:
    media = part if isinstance(part, ResponseMedia) else None
    is_image = media is not None and media.is_image
    deadline = asyncio.timeout(SEND_TIMEOUT if media is None else None)  # 媒体上传及后续请求使用适配器的超时与重试。
    try:
        with message_chain(part) as chain:
            async with deadline:
                found = await send(chain)  # 适配器返回后才清理临时文件，停用任务仍可取消发送。
    except Exception as error:
        detail = type(error).__name__
        for field in ("status", "status_code", "retcode", "errno"):
            code = getattr(error, field, None)
            if type(code) is int:
                detail += f"，{field}={code}"  # 只记录结构化错误码，避免输出凭据或图片数据。
        if deadline.expired():
            detail += f"，发送上限 {SEND_TIMEOUT} 秒"  # 只在插件自身的总时限触发时标注。
        kind = "图片" if is_image else "附件" if media is not None else "文本"
        message = f"{kind}发送失败（{detail}）"
        cause = error.__cause__ or error  # 超时关联的取消异常可定位发送阶段。
        frames = extract_tb(cause.__traceback__)
        locations = [f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in frames]
        if len(locations) > 8:
            locations = [*locations[:4], "…", *locations[-4:]]  # 保留适配器入口及底层报错位置。
        location = " -> ".join(locations)
        size = f"，{len(media.data)} 字节" if media is not None else ""
        logger.warning(f"自定义指令{source}{size}：{message}。{location}")
        raise UserError(message) from None
    if found is False:  # Context.send_message 返回 False 表示没有找到目标适配器。
        raise UserError("未找到对应的平台实例，请检查完整会话标识。")


# 按输出顺序拆开发送，兼容每条消息只能处理一个媒体组件的适配器。
async def send_result(
    result: ExecutionResult, send: Callable[[MessageChain], Awaitable[bool | None]], *,
    source: str, can_send: Callable[[], bool] | None = None,
) -> bool:
    for part in result.parts:
        if can_send is not None and not can_send():
            return False  # 每条消息开始前检查配置变更，包括同一目标的后续消息。
        await _send_part(part, send, source=source)
    return True


# 逐个提交同一份结果，汇总成功、失败和因任务变更而跳过的目标。
async def send_to_sessions(
    context: Context, umos: list[str], result: ExecutionResult, *, can_send: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    submitted = failed = 0
    first_error = ""
    for index, umo in enumerate(umos, 1):
        try:
            platform_id = umo.partition(":")[0]
            complete = await send_result(
                result, partial(context.send_message, umo),
                source=f"主动推送[{platform_id}]", can_send=can_send,
            )
            if not complete:
                break  # 配置已变更，停止向当前目标及后续目标发送剩余结果。
        except UserError as error:
            failed += 1
            if not first_error:
                first_error = f"第 {index} 个目标发送失败。{error}"
        else:
            submitted += 1

    total = len(umos)
    skipped = total - submitted - failed
    if submitted == total:
        return "submitted", f"已提交 {submitted}/{total} 个目标，送达以目标会话为准。"
    if skipped == total:
        return "skipped", "任务或关联指令已变更。"

    status = "partial" if submitted else "error"  # 部分提交单独标记，方便检查目标。
    message = f"已提交 {submitted}/{total} 个目标，失败 {failed} 个。"
    if skipped:
        message += f"任务或关联指令已变更，跳过 {skipped} 个。"
    if first_error:
        message += f"\n{first_error}"
    return status, message


class CronScheduler:
    """管理本实例的 Cron 任务、持久化执行记录和主动推送。"""

    # 在插件生命周期内创建独立的内存调度器。
    def __init__(self, context: Context, store: StateStore, engine: CommandEngine) -> None:
        self.context = context
        self.store = store
        self.engine = engine
        self.timezone = shanghai_timezone()
        self.scheduler = AsyncIOScheduler(timezone=self.timezone)
        self.plans: dict[str, str] = {}
        self.active: dict[str, asyncio.Task] = {}
        self.closed = False

    # 保存前用实际调度所用的规则校验五段式 Cron。
    def read_cron(self, value: Any) -> str:
        fields = read_text(value, "触发周期", CRON_LIMIT).lower().split()
        if len(fields) != 5:
            raise UserError("请输入五段式 Cron 表达式，例如 0 10 * * *。")
        expression = " ".join(fields)  # 规范空白和大小写，避免等效编辑重置任务。
        try:
            build_cron_trigger(expression, self.timezone)
        except ValueError as error:
            raise UserError(f"触发周期不是有效的 Cron 表达式。{error}") from None
        return expression

    # 重启后恢复 Cron 任务，并保留已领取的计划时间点。
    async def start(self) -> None:
        # 上次在执行中的任务已结束，本次启动不补发。
        def mark_interrupted(draft: Record) -> None:
            for job in draft["jobs"].values():
                last_run = job.get("last_run")
                if last_run and last_run["status"] == "running":
                    last_run.update(status="skipped", message="上次执行中断，已跳过。")

        await self.store.change(mark_interrupted)
        self.scheduler.start(paused=True)
        self.sync()
        self.scheduler.resume()

    # 仅在任务启停、增删或 Cron 变更时更新调度计划。
    def sync(self) -> None:
        if self.closed:
            return
        snapshot = self.store.snapshot()
        jobs = snapshot["jobs"]
        desired = {job_id: job["cron"] for job_id, job in jobs.items() if job["enabled"]}
        for job_id, task in self.active.items():
            job = jobs.get(job_id, {})
            command = snapshot["commands"].get(job.get("command_id"))
            if not task.cancelling() and (
                job_id not in desired or desired[job_id] != self.plans.get(job_id)
                or not command or not command["enabled"]
            ):
                task.cancel()  # 停用或改期后，取消本轮仍在执行的工作。
        for job_id in self.plans.keys() - desired.keys():
            if self.scheduler.get_job(job_id) is not None:
                self.scheduler.remove_job(job_id)
        for job_id, expression in desired.items():
            if self.plans.get(job_id) == expression:
                continue
            trigger = build_cron_trigger(expression, self.timezone)
            self.scheduler.add_job(
                self._run,
                trigger,
                id=job_id,
                args=(job_id, expression, trigger),  # 执行时用同一个触发器定位本轮时间点。
                replace_existing=True,
                max_instances=1,  # 同一任务的执行不会重叠。
                coalesce=True,
                misfire_grace_time=MISFIRE_GRACE,
            )
        self.plans = desired

    # 把下一次调度时间作为页面的派生字段，配置文件只保存任务定义。
    def next_run(self, job_id: str) -> str | None:
        job = self.scheduler.get_job(job_id)
        when = job.next_run_time if job else None
        return when.isoformat() if when else None

    # 停止接受触发并等待在途执行清理，避免插件重载后旧实例继续发送。
    async def stop(self) -> None:
        self.closed = True
        if not self.scheduler.running:
            return
        self.scheduler.pause()
        active = tuple(self.active.values())
        for task in active:
            if not task.cancelling():
                task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self.scheduler.shutdown(wait=False)
        await asyncio.sleep(0)  # 等待 APScheduler 在事件循环里处理关闭回调。

    # 用 Cron 触发器找出容许延迟内的计划时间，供持久化去重使用。
    def _planned_time(self, trigger: BaseTrigger) -> str | None:
        now = datetime.now(self.timezone)
        # 五段式 Cron 按分钟触发，30 秒窗口内最多有一个有效计划时间。
        planned = trigger.get_next_fire_time(None, now - timedelta(seconds=MISFIRE_GRACE))
        if planned is None or planned > now:
            return None
        return planned.isoformat()

    # 先持久化任务的计划时间，然后才允许执行可能有副作用的指令。
    async def _claim(self, job_id: str, expression: str, slot: str) -> tuple[Record, Record | None] | None:
        # 读取任务和指令时使用同一份状态快照。
        def claim(draft: Record) -> tuple[Record, Record | None] | None:
            job = draft["jobs"].get(job_id)
            if not job or not job["enabled"] or job["cron"] != expression:  # 跳过旧表达式已排队的回调。
                return None
            previous = job.get("last_slot")
            if previous and previous >= slot:
                return None
            job["last_slot"] = slot  # 同一任务及时间点最多领取一次。
            job["last_run"] = {"at": slot, "status": "running", "message": "正在执行。"}
            return job, draft["commands"].get(job["command_id"])

        return await self.store.change(claim)

    # 记录脱敏后的状态，忽略任务删除或被更新的执行记录。
    async def _finish(self, job_id: str, slot: str, status: str, message: str) -> None:
        # 只更新本次领取的时间点，避免覆盖另一轮的状态。
        def finish(draft: Record) -> None:
            job = draft["jobs"].get(job_id)
            if job and job.get("last_slot") == slot:
                job["last_run"] = {"at": slot, "status": status, "message": message}

        await self.store.change(finish)

    # 发送前再次检查是否仍是同一任务，阻止向已更改的会话推送旧结果。
    def _can_send(self, job: Record) -> bool:
        snapshot = self.store.snapshot()
        current = snapshot["jobs"].get(job["id"])
        command = snapshot["commands"].get(job["command_id"])
        return bool(
            not self.closed and current and current["enabled"]
            and current["revision"] == job["revision"] and command and command["enabled"]
        )

    # 每次触发执行一次指令，将非空结果提交给任务的所有目标。
    async def _run(self, job_id: str, expression: str, trigger: BaseTrigger) -> None:
        slot = self._planned_time(trigger)
        task = asyncio.current_task()
        if self.closed or slot is None or task is None or job_id in self.active:
            return
        self.active[job_id] = task
        claimed = False
        status, message = "error", "定时任务执行失败。"
        try:
            records = await self._claim(job_id, expression, slot)
            if records is None:
                return
            claimed = True
            job, command = records
            if not command or not command["enabled"]:
                status, message = "skipped", "关联指令已停用。"
                return
            umos = job["umos"]
            result = await self.engine.execute(command, job["param"], umos[0])  # 跟随会话时用首个目标的模型。
            if result.empty:  # 单独的图片或附件同样可以被推送。
                status, message = "skipped", "指令没有输出。"
                return
            status, message = await send_to_sessions(
                self.context, umos, result, can_send=lambda: self._can_send(job),
            )
        except asyncio.CancelledError:
            status = "skipped"
            message = "插件停止，本轮执行已中断。" if self.closed else "任务或关联指令已停用或改期。"
            raise
        except UserError as error:
            message = str(error)
        except Exception as error:
            logger.warning(f"自定义指令定时任务异常（{type(error).__name__}）")
        finally:
            try:
                if claimed:
                    await self._finish(job_id, slot, status, message)
            except OSError as error:
                logger.warning(f"无法保存定时任务状态（{type(error).__name__}）")
            finally:
                self.active.pop(job_id, None)
