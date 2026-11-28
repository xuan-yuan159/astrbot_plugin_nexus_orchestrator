import asyncio
from collections.abc import Callable
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any, TypeVar
from uuid import uuid4

from astrbot.core.platform.message_session import MessageSession

PARAM_LIMIT = 512  # 聊天、页面试运行与定时任务共用的参数上限。
OUTPUT_LIMIT = 1500  # 回复和主动推送的文本上限。
SOURCE_LIMIT = 32_768  # 管理员可保存的单段 Python 源码上限。
JOB_NAME_LIMIT = 64  # 任务名称与管理页使用同一长度上限。
DEFAULT_JOB_NAME = "自定义任务"  # 未命名任务及升级后的旧任务共用此名称。
STATE_VERSION = 3  # 定时任务增加名称，并将目标会话保存为列表。
Record = dict[str, Any]
T = TypeVar("T")


class UserError(Exception):
    """可直接反馈给管理员或消息发送者的业务错误。"""


# 只接受对象作为管理表单或嵌套配置。
def as_object(value: Any) -> Record:
    if not isinstance(value, dict):
        raise UserError("配置必须是 JSON 对象。")
    return value


# 检查表单文本，仅对需要单独限制的字段检查长度。
def read_text(value: Any, label: str, limit: int | None, *, trim: bool = True) -> str:
    if not isinstance(value, str):
        raise UserError(f"{label}必须为文本。")
    value = value.strip() if trim else value
    if limit is not None and len(value) > limit:
        raise UserError(f"{label}不能超过 {limit} 个字符。")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise UserError(f"{label}包含无效字符。")
    return value


# 对启停及开关字段保留布尔类型，避免把字符串误当成启用。
def read_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise UserError(f"{label}必须为布尔值。")
    return value


# 聊天触发词必须是一个完整的非空词。
def read_trigger(value: Any) -> str:
    trigger = read_text(value, "触发词", 32)
    if not trigger or any(char.isspace() or not char.isprintable() for char in trigger):
        raise UserError("触发词须为 1–32 个字符，且不能包含空白或控制字符。")
    return trigger


# 只允许 AstrBot 能解析的完整消息会话标识。
def read_umo(value: Any, *, optional: bool = False) -> str:
    umo = read_text(value, "会话标识", 512)
    if optional and not umo:
        return ""
    try:
        session = MessageSession.from_str(umo)
    except ValueError:
        raise UserError("请填写完整会话标识，如 test-qq:GroupMessage:123456789。") from None
    if not session.platform_id.strip() or not session.session_id.strip() or not umo.isprintable():
        raise UserError("会话标识包含空字段或控制字符。")
    return umo


# 校验每个目标会话，按填写顺序去重，跳过空行。
def read_umos(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise UserError("目标会话须为会话标识列表。")
    targets: dict[str, None] = {}
    for index, item in enumerate(value, 1):
        try:
            umo = read_umo(item, optional=True)
        except UserError as error:
            raise UserError(f"第 {index} 个目标会话无效。{error}") from None
        if umo:
            targets.setdefault(umo, None)  # 保留首次填写的位置，避免重复推送。
    if not targets:
        raise UserError("请至少填写一个目标会话。")
    return list(targets)


# 任务名可重复，留空时使用统一的默认名称。
def read_job_name(value: Any) -> str:
    return read_text(value, "任务名称", JOB_NAME_LIMIT) or DEFAULT_JOB_NAME


# 校验聊天、预览、推送共用的参数规则。
def read_param(value: Any, command: Record) -> str:
    param = read_text(value, "参数", PARAM_LIMIT)
    if command["param_required"] and not param:
        raise UserError(f"请在 {command['trigger']} 后填写参数。")
    return param


# 将已保存的旧版每日时间转换为等效的五段式 Cron。
def daily_time_to_cron(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("旧版任务的每日时间无效，无法转换为 Cron。")
    hour, minute = map(int, value.split(":"))
    return f"{minute} {hour} * * *"


# 校验编辑框提交的源码文本，不读取外部脚本文件。
def read_source(value: Any) -> str:
    source = read_text(value, "Python 源码", SOURCE_LIMIT, trim=False)
    if not source.strip() or "\0" in source:
        raise UserError("请输入有效的 Python 源码。")
    return source


# 修改已有记录时要求稳定 ID，不存在时不自动新建。
def existing_record(records: dict[str, Record], key: Any, label: str) -> Record:
    if not isinstance(key, str) or key not in records:
        raise UserError(f"{label}不存在，请刷新页面。")
    return records[key]


# 新建记录时生成 ID，编辑时保留引用。
def record_id(records: dict[str, Record], key: Any, label: str) -> str:
    if key is None or key == "":
        return uuid4().hex
    return existing_record(records, key, label)["id"]


class StateStore:
    """管理单实例下的配置快照与定时执行记录。"""

    # 工作区更新与文件提交共用一把锁。
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.data: Record = {
            "version": STATE_VERSION,  # 新安装直接使用多目标 Cron 任务结构。
            "commands": {},
            "jobs": {},
        }

    # 启动时迁移旧版时间和单个目标会话，保留任务 ID 与执行记录。
    def load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as handle:
            saved = json.load(handle)
        if not isinstance(saved, dict) or saved.get("version") not in (1, 2, STATE_VERSION):
            raise ValueError("无法识别自定义指令的数据版本。")
        if any(not isinstance(saved.get(key), dict) for key in ("commands", "jobs")):
            raise ValueError("自定义指令数据文件中的配置结构不完整。")
        version = saved["version"]
        if version < STATE_VERSION:
            for job in saved["jobs"].values():
                if not isinstance(job, dict):
                    raise ValueError("旧版定时任务配置不完整。")
                if version == 1:
                    job["cron"] = daily_time_to_cron(job.pop("time", None))
                job["umos"] = read_umos([job.pop("umo", "")])  # 旧任务以原目标作为列表首项。
                job["name"] = DEFAULT_JOB_NAME
            if version == 1:
                saved.pop("sessions", None)  # 清除旧版会话登记数据。
                saved.pop("settings", None)
            saved["version"] = STATE_VERSION
            self._write(saved)  # 全部任务转换成功后原子替换旧配置。
        self.data = saved

    # 获取可安全跨 await 使用的配置快照。
    def snapshot(self) -> Record:
        return deepcopy(self.data)

    # 处理聊天时按稳定 ID 读取指令，权限检查由实际接手消息的处理器完成。
    def get_chat_command(self, command_id: str) -> Record | None:
        command = self.data["commands"].get(command_id)
        return deepcopy(command) if command and command["enabled"] else None

    # 先保存新快照再替换内存状态，失败时保留上次成功配置。
    async def change(self, mutate: Callable[[Record], T]) -> T:
        async with self.lock:
            draft = self.snapshot()
            result = mutate(draft)
            if draft != self.data:
                self._write(draft)
                self.data = draft  # 提交后立即刷新聊天入口读取的配置。
            return deepcopy(result)

    # 临时文件和目标文件同目录，避免半写状态被读取。
    def _write(self, draft: Record) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, prefix=".state-", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(draft, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())  # 落盘后再原子替换现有状态。
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
