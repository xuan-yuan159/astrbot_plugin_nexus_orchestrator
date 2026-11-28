import json
from pathlib import Path
import sys
import traceback


# 执行本地源码，将 bot_Print 输出或原始异常写入本次调用的结果文件。
def main() -> None:
    payload = json.load(sys.stdin.buffer)
    if (site_packages := payload["site_packages"]) and site_packages not in sys.path:
        sys.path.append(site_packages)  # 恢复 AstrBot 启动时加入的依赖目录。
    limit = payload["limit"]
    pieces: list[str] = []
    size = 0
    truncated = False

    # 只收集 bot_Print 调用，普通 print 仍走子进程标准输出。
    def bot_Print(text: str) -> None:
        nonlocal size, truncated
        if not isinstance(text, str):
            raise TypeError("bot_Print 需要文本参数")
        if truncated:
            return
        line = f"\n{text}" if pieces else text
        remaining = limit - size
        pieces.append(line[:remaining])
        size += min(len(line), remaining)
        truncated = len(line) > remaining

    namespace = {"__name__": "__main__", "param": payload["param"], "bot_Print": bot_Print}
    try:
        exec(compile(payload["source"], "<自定义指令>", "exec"), namespace)
    except BaseException:
        error = traceback.format_exc()  # 保留 Python 给出的异常类型、消息和调用栈。
        error_limit = payload["error_limit"]
        if len(error) > error_limit:
            error = "…\n" + error[-(error_limit - 2):]  # 超长调用栈保留末尾的异常消息。
        result = {"status": "error", "error": error.encode("utf-8", errors="replace").decode("utf-8")}
    else:
        text = "".join(pieces)
        if truncated:
            text = f"{text[:limit - 1]}…"
        result = {"status": "ok", "text": text.encode("utf-8", errors="replace").decode("utf-8")}
    Path(sys.argv[1]).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
