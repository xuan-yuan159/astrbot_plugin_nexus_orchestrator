import json
from pathlib import Path
import sys
import traceback


# 执行本地源码，按调用顺序记录文本、媒体地址或原始异常。
def main() -> None:
    payload = json.load(sys.stdin.buffer)
    if (site_packages := payload["site_packages"]) and site_packages not in sys.path:
        sys.path.append(site_packages)  # 恢复 AstrBot 启动时加入的依赖目录。
    limit = payload["limit"]
    parts: list[tuple[str, str]] = []
    size = 0
    truncated = False
    media_count = 0

    # 收集文本，相邻调用沿用换行合并的行为。
    def bot_Print_Text(text: str) -> None:
        nonlocal size, truncated
        if not isinstance(text, str):
            raise TypeError("bot_Print_Text 的参数必须是 str")
        if truncated:
            return
        remaining = limit - size
        joins_previous = bool(parts and parts[-1][0] == "text")
        prefix = "\n" if joins_previous else ""
        addition = prefix[:remaining] + text[:max(0, remaining - len(prefix))]  # 只拼接剩余输出额度内的文本。
        if joins_previous:
            parts[-1] = ("text", parts[-1][1] + addition)
        else:
            parts.append(("text", addition))
        size += len(addition)
        truncated = len(prefix) + len(text) > remaining

    # 子进程只记录 URL，下载和投递由 AstrBot 进程负责。
    def add_media(kind: str, url: str, function_name: str) -> None:
        nonlocal media_count
        if not isinstance(url, str):
            raise TypeError(f"{function_name} 的参数必须是 str")
        url = url.strip()
        if not url or len(url) > payload["url_limit"]:
            raise ValueError(f"{function_name} 需要非空 URL，长度最多 {payload['url_limit']} 字符")
        if media_count >= payload["media_limit"]:
            raise ValueError(f"每次运行最多输出 {payload['media_limit']} 个图片或文件")
        parts.append((kind, url))
        media_count += 1

    # 记录一张需要下载并作为图片发送的资源。
    def bot_Print_image(url: str) -> None:
        add_media("image", url, "bot_Print_image")

    # 记录一个需要下载并作为文件附件发送的资源。
    def bot_Print_files(url: str) -> None:
        add_media("file", url, "bot_Print_files")

    namespace = {
        "__name__": "__main__",
        "param": payload["param"],
        "bot_Print_Text": bot_Print_Text,
        "bot_Print_image": bot_Print_image,
        "bot_Print_files": bot_Print_files,
    }
    try:
        exec(compile(payload["source"], "<自定义指令>", "exec"), namespace)
    except BaseException:
        error = traceback.format_exc()  # 保留 Python 给出的异常类型、消息和调用栈。
        error_limit = payload["error_limit"]
        if len(error) > error_limit:
            error = "…\n" + error[-(error_limit - 2):]  # 超长调用栈保留末尾的异常消息。
        result = {"status": "error", "error": error.encode("utf-8", errors="replace").decode("utf-8")}
    else:
        if truncated:
            for index in range(len(parts) - 1, -1, -1):
                kind, value = parts[index]
                if kind == "text" and value:
                    parts[index] = (kind, value[:-1] + "…")  # 用省略号替换最后一个文本字符。
                    break
        result = {"status": "ok", "parts": parts}
    serialized = json.dumps(result, ensure_ascii=False)
    Path(sys.argv[1]).write_bytes(serialized.encode("utf-8", errors="replace"))  # 保留原来的异常与无效字符处理方式。


if __name__ == "__main__":
    main()
