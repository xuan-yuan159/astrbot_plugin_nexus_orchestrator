const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const elements = {
  notice: document.querySelector("#notice"),
  commandRows: document.querySelector("#command-rows"),
  commandEmpty: document.querySelector("#commands-empty"),
  commandCount: document.querySelector("#command-count"),
  commandSearch: document.querySelector("#command-search"),
  jobRows: document.querySelector("#job-rows"),
  jobEmpty: document.querySelector("#jobs-empty"),
  timezone: document.querySelector("#job-timezone"),
};

const dialogs = {
  command: document.querySelector("#command-dialog"),
  preview: document.querySelector("#preview-dialog"),
  job: document.querySelector("#job-dialog"),
  remove: document.querySelector("#delete-dialog"),
};

let state = {
  commands: [],
  jobs: [],
  timezone: "Asia/Shanghai",
  providers: [],
};
let editingCommand = null;
let editingJob = null;
let pendingRemoval = null;
let stateRequest = 0; // 保留最后一次请求对应的管理页状态。
const previewObjectUrls = []; // 仅在试运行窗口中保留当前结果的媒体引用。

/** 从 Dashboard bridge 的返回形态中读取业务数据。 */
function unwrap(value) {
  if (value && value.status === "error") {
    throw new Error(value.message || "操作失败");
  }
  return value && value.status === "ok" && Object.hasOwn(value, "data") ? value.data : value;
}

/** 将用户可见的错误显示在页面顶部，并保留可继续操作的状态。 */
function showNotice(message, tone = "") {
  elements.notice.textContent = message || "";
  elements.notice.dataset.tone = tone;
}

/** 显示对话框内的短状态，避免异常内容覆盖表单。 */
function showDialogStatus(dialog, message, tone = "") {
  const status = dialog.querySelector("[data-status]");
  status.textContent = message || "";
  status.hidden = !message;
  status.dataset.tone = tone;
}

/** 调用插件后端并统一处理 bridge 错误。 */
async function callApi(method, endpoint, body) {
  const result = method === "GET" ? await bridge.apiGet(endpoint) : await bridge.apiPost(endpoint, body);
  return unwrap(result);
}

/** 手动查询公开版本并在管理页顶部显示结果。 */
async function checkForUpdate(event) {
  const button = event.currentTarget;
  button.disabled = true; // 等待检查完成，避免重复提交。
  showNotice("正在检查更新…");
  try {
    const result = await callApi("POST", "updates/check", {});
    showNotice(result.message, result.failed ? "error" : "success");
  } catch (error) {
    showNotice(error.message || "检查更新失败。", "error");
  } finally {
    button.disabled = false;
  }
}

/** 将文本安全插入 HTML 表格，避免配置内容变成页面标记。 */
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", "\"": "&quot;",
  }[character]));
}

/** 按任务的调度时区显示时间，不依赖浏览器所在的时区。 */
function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString("zh-CN", {
    hourCycle: "h23", timeZone: state.timezone,
  });
}

/** 显示最近一次运行结果，区分全部提交、部分提交和失败。 */
function formatRun(run) {
  if (!run) return "—";
  const labels = { submitted: "已提交", partial: "部分提交", skipped: "已跳过", error: "失败", running: "执行中" };
  return `<span class="run-status" data-state="${escapeHtml(run.status)}">${escapeHtml(labels[run.status] || run.status)}</span><span class="cell-meta">${escapeHtml(formatDate(run.at))} · ${escapeHtml(run.message || "")}</span>`;
}

/** 初始化一个空 JSON 对象文本框，方便用户从最小配置开始。 */
function objectText(value) {
  return JSON.stringify(value || {}, null, 2);
}

/** 解析管理页 JSON 文本框，并确保顶层是对象。 */
function parseObject(text, label) {
  if (!String(text || "").trim()) return {};
  let result;
  try {
    result = JSON.parse(text);
  } catch {
    throw new Error(`${label}不是有效的 JSON。`);
  }
  if (!result || Array.isArray(result) || typeof result !== "object") {
    throw new Error(`${label}必须是 JSON 对象。`);
  }
  return result;
}

/** 刷新状态并重新渲染当前管理页。 */
async function refreshState(message = "") {
  const currentRequest = ++stateRequest;
  showNotice("正在读取配置…");
  try {
    const nextState = await callApi("GET", "state");
    if (currentRequest !== stateRequest) return; // 丢弃后到的旧快照。
    state = nextState;
    renderAll();
    showNotice(message, message ? "success" : "");
  } catch (error) {
    if (currentRequest !== stateRequest) return;
    const detail = error.message || "无法读取插件状态。";
    showNotice(message ? `${message}。刷新失败：${detail}` : detail, "error");
  }
}

/** 刷新模型列表，并保留已保存但暂不可用的模型。 */
function renderProviders(target, selected) {
  target.replaceChildren();
  const follow = document.createElement("option");
  follow.value = "";
  follow.textContent = "跟随会话模型";
  target.append(follow);
  state.providers.forEach((provider) => {
    const option = document.createElement("option");
    option.value = provider.id;
    option.textContent = `${provider.label}（${provider.id}）`;
    target.append(option);
  });
  if (selected && !state.providers.some((provider) => provider.id === selected)) {
    target.append(new Option(`已不可用（${selected}）`, selected));
  }
  target.value = selected;
}

/** 显示自定义触发词列表和每条指令的管理操作。 */
function renderCommands() {
  const query = elements.commandSearch.value.trim().toLocaleLowerCase();
  const rows = state.commands.filter((command) => command.trigger.toLocaleLowerCase().includes(query));
  elements.commandRows.replaceChildren(...rows.map((command) => {
    const row = document.createElement("tr");
    row.innerHTML = `
      <td><span class="trigger">${escapeHtml(command.trigger)}</span></td>
      <td>${command.mode === "api" ? "HTTP API" : "本地 Python"}</td>
      <td>${command.param_required ? "必填" : "可选"}</td>
      <td>${command.access === "everyone" ? "所有用户" : "管理员"}</td>
      <td><label class="check"><input type="checkbox" data-action="command-toggle" data-id="${escapeHtml(command.id)}" ${command.enabled ? "checked" : ""} aria-label="启用 ${escapeHtml(command.trigger)}"></label></td>
      <td class="actions-cell"><span class="row-actions">
        <button type="button" data-action="preview-command" data-id="${escapeHtml(command.id)}">试运行</button>
        <button type="button" data-action="edit-command" data-id="${escapeHtml(command.id)}">编辑</button>
        <button type="button" data-action="delete-command" data-id="${escapeHtml(command.id)}" data-kind="delete">删除</button>
      </span></td>`;
    return row;
  }));
  elements.commandCount.textContent = query ? `${rows.length} / ${state.commands.length}` : `${state.commands.length} 条`;
  elements.commandEmpty.textContent = state.commands.length ? "没有匹配的触发词。" : "还没有自定义指令。点击“新建指令”开始。";
  elements.commandEmpty.hidden = rows.length > 0;
}

/** 按列显示任务名称和运行信息，多目标只显示首个会话及总数。 */
function renderJobs() {
  const commandMap = new Map(state.commands.map((command) => [command.id, command]));
  elements.jobRows.replaceChildren(...state.jobs.map((job) => {
    const row = document.createElement("tr");
    const command = commandMap.get(job.command_id);
    const name = escapeHtml(job.name);
    const firstUmo = escapeHtml(job.umos[0]); // 列表只展示第一项，编辑时可查看全部。
    const moreTargets = job.umos.length > 1
      ? `<span class="job-target-more"><span class="muted" aria-hidden="true">...... -</span><span class="job-target-count">共${job.umos.length}个</span></span>`
      : "";
    row.innerHTML = `
      <td><strong>${name}</strong></td>
      <td>${escapeHtml(command?.trigger || "已删除指令")}</td>
      <td><span class="job-target-summary"><span>${firstUmo}</span>${moreTargets}</span></td>
      <td><code>${escapeHtml(job.cron)}</code></td>
      <td><label class="check"><input type="checkbox" data-action="job-toggle" data-id="${escapeHtml(job.id)}" ${job.enabled ? "checked" : ""} aria-label="启用任务 ${name}"></label></td>
      <td>${escapeHtml(formatDate(job.next_run_at))}</td>
      <td>${formatRun(job.last_run)}</td>
      <td class="actions-cell"><span class="row-actions">
        <button type="button" data-action="edit-job" data-id="${escapeHtml(job.id)}">编辑</button>
        <button type="button" data-action="delete-job" data-id="${escapeHtml(job.id)}" data-kind="delete">删除</button>
      </span></td>`;
    return row;
  }));
  elements.jobEmpty.textContent = "还没有定时推送任务。点击“新建任务”开始。";
  elements.jobEmpty.hidden = state.jobs.length > 0;
  elements.timezone.textContent = `时区 ${state.timezone}`;
}

/** 更新页面主题和语言，跟随 AstrBot Dashboard 的 iframe 上下文。 */
function applyContext(context) {
  document.documentElement.dataset.theme = context?.isDark ? "dark" : "light";
}

/** 刷新指令和 Cron 任务表格。 */
function renderAll() {
  renderCommands();
  renderJobs();
}

/** 设置选项区的显示状态，避免隐藏字段参与表单提交。 */
function setDisabled(container, disabled) {
  container.hidden = disabled;
  container.disabled = disabled; // fieldset 自动控制后代，保留嵌套选项区自己的开关。
}

/** 等待一项对话框操作完成，避免重复保存、运行或试推。 */
async function runDialogAction(dialog, message, action) {
  if (dialog.getAttribute("aria-busy") === "true") return;
  dialog.setAttribute("aria-busy", "true");
  const buttons = dialog.querySelectorAll("button:not(:disabled)");
  for (const button of buttons) button.disabled = true;
  try {
    showDialogStatus(dialog, message);
    await action();
  } catch (error) {
    showDialogStatus(dialog, error.message || "操作失败。", "error");
  } finally {
    dialog.removeAttribute("aria-busy");
    for (const button of buttons) button.disabled = false;
  }
}

/** 根据 HTTP 方法显示或隐藏 POST 请求体。 */
function syncMethodFields(form) {
  setDisabled(document.querySelector("#body-fields"), form.elements.method.value !== "POST");
}

/** 根据鉴权位置显示密钥环境变量引用字段。 */
function syncAuthFields(form) {
  setDisabled(document.querySelector("#auth-fields"), form.elements.auth_location.value === "none");
}

/** 根据模型开关显示模型选择和提示词。 */
function syncLlmFields(form) {
  setDisabled(document.querySelector("#llm-fields"), !form.elements.llm_enabled.checked);
}

/** 根据当前指令模式显示 API 或本地 Python 配置。 */
function syncCommandMode(form) {
  const mode = form.elements.mode.value;
  setDisabled(document.querySelector("#api-fields"), mode !== "api");
  setDisabled(document.querySelector("#python-fields"), mode !== "python");
}

/** 准备指令表单，回显请求参数、可选鉴权和模型总结设置。 */
function openCommandDialog(command = null) {
  editingCommand = command;
  const form = document.querySelector("#command-form");
  form.reset();
  document.querySelector("#command-title").textContent = command ? `编辑 ${command.trigger}` : "新建指令";
  form.elements.enabled.checked = command?.enabled ?? true;
  form.elements.param_required.checked = command?.param_required ?? false;
  form.elements.mode.value = command?.mode || "api";
  form.elements.access.value = command?.access || "admin";
  const api = command?.api || {};
  form.elements.trigger.value = command?.trigger || "";
  form.elements.method.value = api.method || "GET";
  form.elements.url.value = api.url || "";
  form.elements.query.value = objectText(api.query);
  form.elements.headers.value = objectText(api.headers);
  form.elements.body.value = objectText(api.body);
  form.elements.auth_location.value = api.auth?.location || "none";
  form.elements.auth_name.value = api.auth?.name || "";
  form.elements.auth_env.value = api.auth?.env || "";
  form.elements.auth_prefix.value = api.auth?.prefix || "";
  const authOptions = document.querySelector("#auth-options");
  if (authOptions) authOptions.open = form.elements.auth_location.value !== "none"; // 仅编辑已有环境变量鉴权时展开。
  form.elements.llm_enabled.checked = api.llm?.enabled || false;
  renderProviders(form.elements.provider_id, api.llm?.provider_id || "");
  form.elements.prompt.value = api.llm?.prompt || "";
  form.elements.source.value = command?.source || "";
  showDialogStatus(dialogs.command, "");
  syncCommandMode(form);
  syncMethodFields(form);
  syncAuthFields(form);
  syncLlmFields(form);
  dialogs.command.showModal();
}

/** 清空并准备指令试运行表单。 */
function openPreviewDialog(command) {
  editingCommand = command;
  const form = document.querySelector("#preview-form");
  form.reset();
  document.querySelector("#preview-title").textContent = `试运行 · ${command.trigger}`;
  const needsUmo = command.mode === "api" && command.api?.llm?.enabled && !command.api?.llm?.provider_id;
  setDisabled(document.querySelector("#preview-umo"), !needsUmo);
  form.elements.param.required = command.param_required;
  resetPreviewResult();
  showDialogStatus(dialogs.preview, "");
  dialogs.preview.showModal();
}

/** 清理上一份试运行结果和浏览器中的临时媒体。 */
function resetPreviewResult() {
  const result = document.querySelector("#preview-result");
  result.hidden = true;
  result.replaceChildren();
  for (const url of previewObjectUrls) URL.revokeObjectURL(url); // 关闭或重新运行时释放全部媒体。
  previewObjectUrls.length = 0;
}

/** 还原单项媒体，为图片添加预览，给文件提供下载链接。 */
function appendPreviewMedia(result, media) {
  const decoded = atob(media.data);
  const bytes = new Uint8Array(decoded.length);
  for (let index = 0; index < decoded.length; index += 1) {
    bytes[index] = decoded.charCodeAt(index); // 从桥接层的 Base64 还原原始文件字节。
  }
  const type = media.is_image ? media.mime_type : "application/octet-stream";
  const url = URL.createObjectURL(new Blob([bytes], { type }));
  previewObjectUrls.push(url); // 记录这项媒体的链接，供关闭试运行窗口时清理。
  if (media.is_image) {
    const image = document.createElement("img");
    image.alt = media.filename;
    image.addEventListener("error", () => { image.hidden = true; }, { once: true }); // 无法预览时保留下载入口。
    image.src = url;
    result.append(image);
  }
  const download = document.createElement("a");
  download.download = media.filename;
  download.href = url;
  download.textContent = `下载 ${media.filename}`;
  result.append(download);
}

/** 按执行顺序显示所有输出，原始错误作为纯文本呈现。 */
function renderPreviewResult(response, tone) {
  const result = document.querySelector("#preview-result");
  const parts = response.empty ? [{ text: "脚本未输出。" }] : response.parts;
  for (const part of parts) {
    if (part.media) {
      appendPreviewMedia(result, part.media);
      continue;
    }
    const output = document.createElement("pre");
    output.className = "result";
    output.dataset.tone = tone;
    output.textContent = part.text; // 保留原始错误的换行和缩进。
    result.append(output);
  }
  result.hidden = false;
}

/** 编辑时回显任务名称、全部目标会话和原 Cron 表达式。 */
function openJobDialog(job = null) {
  editingJob = job;
  const form = document.querySelector("#job-form");
  form.reset();
  document.querySelector("#job-title").textContent = job ? "编辑任务" : "新建任务";
  const choices = state.commands.map((command) => new Option(
    command.enabled ? command.trigger : `${command.trigger}（已停用）`, command.id,
  ));
  form.elements.command_id.replaceChildren(new Option("请选择指令", ""), ...choices);
  if (job) {
    form.elements.name.value = job.name;
    form.elements.command_id.value = job.command_id;
    form.elements.param.value = job.param || "";
    form.elements.umos.value = job.umos.join("\n"); // 每个已保存的目标单独显示一行。
    form.elements.cron.value = job.cron;
    form.elements.enabled.checked = job.enabled;
  } else {
    form.elements.enabled.checked = false;
  }
  syncJobParam(form);
  showDialogStatus(dialogs.job, "");
  dialogs.job.showModal();
}

/** 用任务名称和触发周期区分同名任务的删除操作。 */
function openRemovalDialog(kind, record) {
  pendingRemoval = { kind, record };
  const label = kind === "command" ? `触发词“${record.trigger}”` : `任务“${record.name}”（${record.cron}）`;
  document.querySelector("#delete-description").textContent = `确定删除${label}吗？此操作不能撤销。`;
  showDialogStatus(dialogs.remove, "");
  dialogs.remove.showModal();
}

/** 保存指令表单，API 响应只保存可选的模型总结设置。 */
async function submitCommand(event) {
  event.preventDefault();
  const form = event.currentTarget;
  await runDialogAction(dialogs.command, "正在保存…", async () => {
    const command = {
      ...(editingCommand ? { id: editingCommand.id } : {}),
      trigger: form.elements.trigger.value,
      enabled: form.elements.enabled.checked,
      param_required: form.elements.param_required.checked,
      access: form.elements.access.value,
      mode: form.elements.mode.value,
    };
    if (command.mode === "api") {
      command.api = {
        method: form.elements.method.value,
        url: form.elements.url.value,
        query: parseObject(form.elements.query.value, "附加查询参数"), // 可留空，只使用地址自带的参数。
        headers: parseObject(form.elements.headers.value, "请求头"),
        body: form.elements.method.value === "POST" ? parseObject(form.elements.body.value, "JSON 请求体") : null,
        auth: {
          location: form.elements.auth_location.value,
          name: form.elements.auth_name.value,
          env: form.elements.auth_env.value,
          prefix: form.elements.auth_prefix.value,
        },
        llm: {
          enabled: form.elements.llm_enabled.checked,
          provider_id: form.elements.provider_id.value,
          prompt: form.elements.prompt.value,
        },
      };
    } else {
      command.source = form.elements.source.value;
    }
    await callApi("POST", "commands/save", command);
    dialogs.command.close();
    await refreshState("指令已保存");
  });
}

/** 试运行指令并展示返回的文本、媒体或原始错误。 */
async function submitPreview(event) {
  event.preventDefault();
  const form = event.currentTarget;
  await runDialogAction(dialogs.preview, "正在运行…", async () => {
    resetPreviewResult();
    const response = await callApi("POST", "commands/preview", {
      id: editingCommand.id,
      param: form.elements.param.value,
      umo: form.elements.umo.value,
    });
    const tone = response.failed ? "error" : "success";
    renderPreviewResult(response, tone);
    showDialogStatus(dialogs.preview, response.failed ? "运行失败" : "运行完成", tone);
  });
}

/** 按关联指令同步参数约束和试推按钮的操作名称。 */
function syncJobParam(form) {
  const command = state.commands.find((item) => item.id === form.elements.command_id.value);
  form.elements.param.required = Boolean(command?.param_required);
  form.querySelector("#send-test").textContent = command ? "试推指令结果" : "发送测试文本"; // 区分执行指令和固定文本测试。
}

/** 按行提取非空会话标识，供保存和试推共用。 */
function readJobTargets(form) {
  const umos = form.elements.umos.value.split("\n").map((line) => line.trim()).filter(Boolean);
  if (!umos.length) throw new Error("请至少填写一个目标会话。");
  return umos;
}

/** 保存任务名称、目标会话列表和触发周期。 */
async function submitJob(event) {
  event.preventDefault();
  const form = event.currentTarget;
  await runDialogAction(dialogs.job, "正在保存…", async () => {
    const payload = {
      ...(editingJob ? { id: editingJob.id } : {}),
      name: form.elements.name.value, // 留空使用后端的默认名称。
      command_id: form.elements.command_id.value,
      param: form.elements.param.value,
      umos: readJobTargets(form),
      cron: form.elements.cron.value, // 后端校验表达式的格式和取值范围。
      enabled: form.elements.enabled.checked,
    };
    await callApi("POST", "jobs/save", payload);
    dialogs.job.close();
    await refreshState("定时任务已保存");
  });
}

/** 执行删除确认。 */
async function submitRemoval(event) {
  event.preventDefault();
  await runDialogAction(dialogs.remove, "正在删除…", async () => {
    await callApi("POST", `${pendingRemoval.kind === "command" ? "commands" : "jobs"}/delete`, { id: pendingRemoval.record.id });
    dialogs.remove.close();
    pendingRemoval = null;
    await refreshState("已删除");
  });
}

/** 切换指令或任务启用状态，失败时恢复开关原值。 */
async function toggleRecord(kind, input) {
  const enabled = input.checked;
  input.disabled = true;
  try {
    await callApi("POST", `${kind === "command" ? "commands" : "jobs"}/toggle`, { id: input.dataset.id, enabled });
    await refreshState("状态已更新");
  } catch (error) {
    input.checked = !enabled;
    showNotice(error.message || "状态更新失败。", "error");
  } finally {
    input.disabled = false;
  }
}

/** 使用当前表单试推指令结果或固定文本，并显示投递状态。 */
async function testJobSession() {
  const form = document.querySelector("#job-form");
  const commandId = form.elements.command_id.value;
  await runDialogAction(dialogs.job, commandId ? "正在运行并发送…" : "正在发送测试文本…", async () => {
    const response = await callApi("POST", "sessions/test", {
      command_id: commandId, // 选中指令时执行同一套定时推送逻辑。
      param: form.elements.param.value,
      umos: readJobTargets(form),
    });
    const tones = { submitted: "success", partial: "partial", error: "error" };
    showDialogStatus(dialogs.job, response.message, tones[response.delivery_status]);
  });
}

/** 处理指令表格里的编辑、预览、删除和启用切换。 */
function handleCommandAction(event) {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const command = state.commands.find((item) => item.id === target.dataset.id);
  if (target.dataset.action === "edit-command" && command) openCommandDialog(command);
  if (target.dataset.action === "preview-command" && command) openPreviewDialog(command);
  if (target.dataset.action === "delete-command" && command) openRemovalDialog("command", command);
  if (event.type === "change" && target.dataset.action === "command-toggle") toggleRecord("command", target);
}

/** 处理定时任务表格里的编辑、删除和启用切换。 */
function handleJobAction(event) {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  const job = state.jobs.find((item) => item.id === target.dataset.id);
  if (target.dataset.action === "edit-job" && job) openJobDialog(job);
  if (target.dataset.action === "delete-job" && job) openRemovalDialog("job", job);
  if (event.type === "change" && target.dataset.action === "job-toggle") toggleRecord("job", target);
}

/** 切换指令和任务两个主面板。 */
function switchTab(tab) {
  const commands = tab === "commands";
  const commandTab = document.querySelector("#commands-tab");
  const jobTab = document.querySelector("#jobs-tab");
  commandTab.setAttribute("aria-selected", String(commands));
  jobTab.setAttribute("aria-selected", String(!commands));
  commandTab.tabIndex = commands ? 0 : -1;
  jobTab.tabIndex = commands ? -1 : 0;
  document.querySelector("#commands-panel").hidden = !commands;
  document.querySelector("#jobs-panel").hidden = commands;
}

/** 用方向键在两个管理标签之间移动焦点。 */
function moveTabFocus(event) {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  const next = event.target.id === "commands-tab" ? "jobs" : "commands";
  event.preventDefault();
  switchTab(next);
  document.querySelector(`#${next}-tab`).focus();
}

/** 绑定指令、定时推送和手动检查更新。 */
function bindEvents() {
  document.querySelector("#refresh").addEventListener("click", () => refreshState());
  document.querySelector("#check-update").addEventListener("click", checkForUpdate); // 点击后才连接版本来源。
  document.querySelector("#commands-tab").addEventListener("click", () => switchTab("commands"));
  document.querySelector("#jobs-tab").addEventListener("click", () => switchTab("jobs"));
  document.querySelector(".tabs").addEventListener("keydown", moveTabFocus);
  document.querySelector("#command-search").addEventListener("input", renderCommands);
  document.querySelector("#new-command").addEventListener("click", () => openCommandDialog());
  document.querySelector("#new-job").addEventListener("click", () => openJobDialog());
  elements.commandRows.addEventListener("click", handleCommandAction);
  elements.commandRows.addEventListener("change", handleCommandAction);
  elements.jobRows.addEventListener("click", handleJobAction);
  elements.jobRows.addEventListener("change", handleJobAction);
  document.querySelector("#command-form").addEventListener("submit", submitCommand);
  document.querySelector("#preview-form").addEventListener("submit", submitPreview);
  dialogs.preview.addEventListener("close", resetPreviewResult); // 关闭试运行窗口时释放当前媒体。
  document.querySelector("#job-form").addEventListener("submit", submitJob);
  document.querySelector("#delete-form").addEventListener("submit", submitRemoval);
  document.querySelector("#send-test").addEventListener("click", testJobSession);
  document.querySelector("#job-form [name=command_id]").addEventListener("change", (event) => syncJobParam(event.target.form));
  document.querySelector("#command-form [name=mode]").closest("form").addEventListener("change", (event) => {
    const form = event.currentTarget;
    if (event.target.name === "mode") syncCommandMode(form);
    if (event.target.name === "method") syncMethodFields(form);
    if (event.target.name === "auth_location") syncAuthFields(form);
    if (event.target.name === "llm_enabled") syncLlmFields(form);
  });
  document.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  // 操作进行中保留对话框，直到后端返回结果。
  for (const dialog of Object.values(dialogs)) {
    dialog.addEventListener("cancel", (event) => {
      if (dialog.getAttribute("aria-busy") === "true") event.preventDefault();
    });
  }
}

/** 启动管理页，先等待 bridge 就绪再请求插件状态。 */
async function start() {
  if (!bridge) {
    showNotice("AstrBot 页面桥接不可用，请从插件详情页打开。", "error");
    return;
  }
  try {
    const context = await bridge.ready();
    applyContext(context);
    bridge.onContext(applyContext);
    bindEvents();
    switchTab("commands");
    await refreshState();
  } catch (error) {
    showNotice(error.message || "管理页初始化失败。", "error");
  }
}

start();
