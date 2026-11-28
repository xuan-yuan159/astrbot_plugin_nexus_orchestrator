import asyncio

import aiohttp
import yaml
from packaging.version import InvalidVersion, Version

from .state import UserError

PLUGIN_NAME = "astrbot_plugin_nexus_orchestrator"  # 同时用于插件路径和市场搜索。
GITHUB_PROJECT = f"xuan-yuan159/{PLUGIN_NAME}"  # 用仓库地址匹配记录，排除市场同名插件。
REPOSITORY_URL = f"https://github.com/{GITHUB_PROJECT}"  # 更新记录须指向本插件仓库。
CLOUD_SEARCH_URL = "https://cloud.astrbot.app/api/v1/market/plugins"  # 公开的市场列表接口。
GITHUB_METADATA_URL = f"https://api.github.com/repos/{GITHUB_PROJECT}/contents/metadata.yaml"  # 读取公开仓库默认分支的元数据。
UPDATE_TIMEOUT = 12  # 市场查询和仓库回退共用的总时限，单位为秒。


# 从公开市场定位本仓库对应的已发布版本。
async def published_version(client: aiohttp.ClientSession) -> str | None:
    async with client.get(CLOUD_SEARCH_URL, params={"search": PLUGIN_NAME, "page_size": "20"}) as response:
        response.raise_for_status()
        payload = await response.json()
    data = payload.get("data") if isinstance(payload, dict) and payload.get("code") == 200 else None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise UserError("AstrBot Cloud 未返回有效的插件列表。")
    for item in items:
        if not isinstance(item, dict) or item.get("name") != PLUGIN_NAME:
            continue
        repository = item.get("repository_url")
        if not isinstance(repository, str):
            continue
        normalized = repository.strip().rstrip("/").removesuffix("/tree/main").removesuffix(".git")
        if normalized.casefold() != REPOSITORY_URL.casefold():
            continue
        version = item.get("published_version")  # 只比较市场已公开的版本。
        if isinstance(version, str) and version.strip():
            return version
    return None


# 市场尚未收录时读取固定 GitHub 仓库的版本元数据。
async def repository_version(client: aiohttp.ClientSession) -> str:
    # 请求原始 YAML，避免解码 GitHub 默认返回的 Base64 内容。
    async with client.get(GITHUB_METADATA_URL, headers={"Accept": "application/vnd.github.raw+json"}) as response:
        response.raise_for_status()
        metadata = yaml.safe_load(await response.text())
    if not isinstance(metadata, dict) or metadata.get("name") != PLUGIN_NAME:
        raise UserError("GitHub 未返回本插件的版本元数据。")
    version = metadata.get("version")
    if not isinstance(version, str) or not version.strip():
        raise UserError("GitHub 仓库缺少插件版本号。")
    return version


# 手动比较安装版本和公开版本，返回可直接显示的结果。
async def check_update(installed: str) -> str:
    try:
        current = Version(installed)  # 同时兼容旧版 v0.1.2 和标准版本号 0.1.3。
    except InvalidVersion:
        raise UserError("已安装插件的版本号无效。") from None
    source = "AstrBot Cloud"
    try:
        async with asyncio.timeout(UPDATE_TIMEOUT), aiohttp.ClientSession() as client:
            version = await published_version(client)
            if version is None:
                source = "GitHub 仓库"
                version = await repository_version(client)
        latest = Version(version)
    except aiohttp.ClientResponseError as error:
        raise UserError(f"检查更新失败。{source} 返回 HTTP {error.status}。") from None
    except (aiohttp.ClientError, TimeoutError, ValueError, yaml.YAMLError) as error:
        raise UserError(f"无法读取 {source} 版本（{type(error).__name__}）。") from None
    if latest > current:
        return f"检测到新版本 {latest}（{source}），当前版本为 {current}。"
    if latest == current:
        return f"当前版本 {current} 已是 {source} 的最新版本。"
    return f"当前版本 {current} 高于 {source} 的版本 {latest}。"
