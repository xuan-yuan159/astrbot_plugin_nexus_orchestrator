# AstrBot 自定义指令与推送

管理员可以配置聊天触发词，用 HTTP API 或本地 Python 生成回复，并按上海时间向指定会话推送结果。

## 兼容性

插件要求 AstrBot `>=4.29.2,<5`。已对照 `4.29.2` 至 `4.29.4` 的插件视图、指令跟踪和消息发送接口。`4.29.0` 和 `4.29.1` 缺少本插件依赖的指令分类和同会话发送跟踪。`4.28.2` 使用旧的 `pages/` 目录，无法识别本插件的 `views/` 管理页。

市场声明的平台为 OneBot v11、QQ 官方 API、QQ 官方 Webhook、Telegram、Discord、飞书和 Slack。也已从源码核对 AstrBot 内置 WebChat 的消息回复和主动发送路径。WebChat 未列入市场支持的适配器标识。

平台范围依据 AstrBot 适配器源码核对。图片、附件和定时推送的实际送达取决于会话类型、适配器和机器人权限。OneBot v11 的附件还需要协议端支持文件上传并能读取待发送文件。QQ 官方 API 和 Webhook 共用发送逻辑，部分会话需要缓存消息 ID，主动推送还受账号权限限制。

## 安装与入口

在 **AstrBot WebUI → 插件 → 安装插件（+）→ 从链接安装** 中填写以下仓库地址。

```text
https://github.com/xuan-yuan159/astrbot_plugin_nexus_orchestrator
```

也可以将本项目放在 AstrBot 的 `data/plugins/astrbot_plugin_nexus_orchestrator/` 下并加载。安装后打开 **AstrBot WebUI → 插件 → 自定义指令与推送 → 自定义指令管理**。管理页使用 AstrBot Dashboard 管理员账号。聊天侧的权限使用 AstrBot 的聊天管理员设置，两者分别配置。

## 配置第一条指令

用本地 Python 起步。在「指令 → 新建指令」填写触发词 `/哇哦`，选择「本地 Python」，输入以下源码。

```python
bot_Print_Text("哇哦" + param)  # 把聊天参数拼进回复。
```

保存后，在授权的聊天中发送 `/哇哦 周五 晚上好`，预期回复 `哇哦周五 晚上好`。`param` 是触发词后的完整文本，无参数时为空字符串。

| Python 函数 | 行为 |
| --- | --- |
| `bot_Print_Text(text: str)` | 回复文本，相邻的文本调用以换行合并。旧脚本中的 `bot_Print(...)` 请替换为 `bot_Print_Text(...)`。 |
| `bot_Print_image(url: str)` | 下载 HTTP(S) 地址返回的图片，通过 AstrBot 发送图片。例如 `bot_Print_image("https://dummyjson.com/image/300/200")`。 |
| `bot_Print_files(url: str)` | 下载 HTTP(S) 地址返回的内容，通过 AstrBot 发送文件附件。是否送达取决于目标适配器、会话和账号的文件权限。如想群里发送文件：`bot_Print_files("https://loremfile.dev/pdf/a4-3pages.pdf")` |

脚本成功结束后，聊天回复、试运行和定时推送按调用顺序处理文本、图片和附件。每次脚本最多输出 4 个媒体，下载后的媒体合计最多 16 MiB。每个媒体地址自动跟随 HTTP 跳转。

脚本直接在管理页录入，复用 AstrBot 的 Python 解释器和已有依赖。AstrBot `v4.29.4` 官方镜像用 Python 3.12，插件无需额外配置解释器或安装依赖。单次运行有固定的 120 秒兜底，语法、导入或运行异常会显示 Python 原始 traceback。脚本由受信任的管理员编写和管理，权限与 AstrBot 的系统账号相同。

触发词按消息的第一个完整词匹配。配置 `/天气` 后直接发送 `/天气 杭州`，配置 `!天气` 则发送 `!天气 杭州`，无需或额外唤醒前缀。本插件作为最低优先级的后备，只有同一条消息未命中已启用的内置或其他插件指令，且前面的监听器未回复或终止时才接手。其他指令按各自的唤醒条件匹配。群聊中的消息需要由平台适配器转发给 AstrBot。

已启用的触发词会逐条出现在 AstrBot 插件详情的「指令」列表中。旧版升级后重载插件，再刷新详情页即可查看已有的指令。例如触发词填的是 `/ping`，就在聊天中发送 `/ping`。新建指令默认只允许 AstrBot 聊天管理员使用。插件处理指令时会阻止本条消息进入默认 Agent。成功回复后由 AstrBot 正常结束指令跟踪，执行或发送失败时记录错误状态。

## 使用 HTTP API

1. 新建触发词 `/60s`，选择「HTTP API」和 `GET`，接口地址填 `https://60s.viki.moe/v2/60s?encoding=text`。附加查询参数留空或填 `{}`，直接保存即可。指令使用管理员填写的地址，无需另配允许的源地址。
2. 附加查询参数可在字符串值中使用一个 `{param}`，运行时替换为指令参数并进行 URL 编码。URL 自带的其他参数会保留，同名参数以附加查询参数为准。`POST JSON` 请求体的字符串值也支持 `{param}`。
3. API Key 可直接填在「附加查询参数」或「请求头」。例如将 RAWG 的触发词设为 `/games` 并勾选「参数必填」，选择 `GET`，接口地址填 `https://api.rawg.io/api/games`，附加查询参数填 `{"key":"YOUR_API_KEY","dates":"{param}","ordering":"-released","page_size":10}`。发送 `/games 2026-12-01,2026-12-31` 即可把日期范围传给 `dates`。查询参数支持字符串、数字和布尔值。Bearer 鉴权可在请求头填 `{"Authorization":"Bearer YOUR_TOKEN"}`。
4. 「使用 AstrBot 模型总结」默认关闭，文本和 JSON 直接显示响应正文，图片直接发送。打开开关后，选择 AstrBot 已配置的聊天模型或跟随会话，并填写提示词。图片总结需要支持视觉的模型。跟随会话的指令在页面试运行时需要填写会话标识。

API 返回 `302` 等跳转状态时，插件会跟随 `Location`，最多跟随 5 次，整条请求共用 10 秒。使用返回图片的早报接口时，保留 API 地址并关掉模型总结，机器人会发送跳转到的 CDN 图片。开启总结时，视觉模型读取最终下载的图片。跨源跳转时会去掉原接口的自定义请求头。

其他二进制响应以文件附件发送，由适配器决定是否支持。「试运行」在面板中查看文本、预览图片或下载附件。聊天回复和定时推送共用 AstrBot 的本地图片组件，适配器负责上传和投递，发送结束后清理临时文件。已有指令会沿用模型设置，旧版的响应提取字段会自动忽略。

保存时检查基础格式。运行失败时显示 HTTP 状态与接口返回的错误正文，或客户端的原始异常类型和消息。HTTP 错误直接显示，模型总结处理成功响应。已识别的密钥会在输出中遮蔽。超长错误受长度上限约束，聊天截断时可在管理页的试运行或定时任务记录中查看详细错误。

直填的密钥会随指令配置明文保存，Dashboard 管理员编辑指令时可查看。「环境变量鉴权」是可选项，已有配置可继续使用。

## 定时推送

在「定时推送 → 新建任务」选择指令并填写预设参数、目标会话和触发周期。任务名称留空时使用「自定义任务」，允许重名。在每个目标会话发送 AstrBot 自带的 `/sid`，把返回的完整 UMO 逐行填入「目标会话」。多目标任务在列表中只显示首个会话和总数，编辑时可查看全部。点击「试推指令结果」可立即执行指令并发送实际结果，无需保存任务。未选择指令时，按钮显示「发送测试文本」。

「触发周期」使用五段式 Cron，依次为分钟、小时、日期、月份、星期。`0 10 * * *` 表示每天十点，`0 10 * * 1-5` 表示周一至周五十点，`*/15 * * * *` 表示每刻钟。任务按 `Asia/Shanghai` 时间运行，插件停机期间错过的执行会跳过。列表中的「已提交」表示 AstrBot 已调用适配器，实际送达以目标会话为准。目标平台和机器人账号需要支持主动发送。

任务每次触发只执行一次指令，将同一份结果发往全部目标。指令的模型设置为「跟随会话」时，使用首个目标会话的模型。单个目标失败后会继续尝试其余目标，最近结果显示提交和失败的数量。

业务配置保存在 AstrBot 的 `data/plugin_data/astrbot_plugin_nexus_orchestrator/state.json`，升级插件时可保留该目录。

## 示例：

1. 每日早报

<img src="./assets/%E6%AF%8F%E6%97%A5%E6%97%A9%E6%8A%A5%E9%85%8D%E7%BD%AE%E7%A4%BA%E4%BE%8B.jpg" alt="每日早报配置示例" style="zoom: 33%;" /><img src="./assets/%E9%85%8D%E7%BD%AE%E6%AF%8F%E6%97%A5%E6%97%A9%E6%8A%A5%E5%AE%9A%E6%97%B6%E4%BB%BB%E5%8A%A1.jpg" alt="配置每日早报定时任务" style="zoom:33%;" />



<img src="./assets/%E8%BF%90%E8%A1%8C%E6%95%88%E6%9E%9C.jpg" alt="运行效果" style="zoom:50%;" />

2.Python模式示例

```本地Python
import requests
bot_Print_Text("测试文本输出："+ "Pong!" + param)
bot_Print_Text("测试图片输出：当前图片URL获取代码url = \"https://api.sitetu.cn\" + requests.get(\"https://api.sitetu.cn/api/v1/random\").json()[\"data\"][0][\"url\"]")
url = "https://api.sitetu.cn" + requests.get("https://api.sitetu.cn/api/v1/random").json()["data"][0]["url"]
bot_Print_image(url ) 
bot_Print_Text("测试文件输出：当前文件地址https://loremfile.dev/pdf/a4-3pages.pdf")
bot_Print_files("https://loremfile.dev/pdf/a4-3pages.pdf")
```

![image-20261128184103456](./assets/image-20261128184103456.png)
