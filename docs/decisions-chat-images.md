# 聊天框直接发送图片设计决策记录

Verified against: feat/model-settings@a0bfdb3 (2026-12-05)

本文记录 VirtualMate「聊天框直接发送图片」功能在产品边界、安全存储、模型投递与渐进式切片拆分阶段确认的核心决策与明确排除项（Non-Goals），作为 [聊天发图架构设计](design/chat-images.md) 及各垂直实施切片的上游依据。相关基线见 [领域术语](../GLOSSARY.md)、[首版架构](architecture.md)、[桌面指南](desktop.md)、[工程协作与记录](engineering-workflow.md)、[前端模型设置设计决策记录](decisions-model-settings.md)、[ADR 0004（SQLite 与桌面进程生命周期）](adr/0004-sqlite-and-desktop-process.md) 与 [ADR 0010（统一会话记录流）](adr/0010-unified-conversation-entries.md)。

---

## 已确认产品与安全边界决策

### 1. 发送入口、输入组合与前端体验

- **三种交互入口**：聊天输入区支持通过 `+` 文件选择按钮、剪贴板粘贴（`Ctrl+V` / `Cmd+V`）与拖拽（Drag & Drop）添加图片。
- **支持格式与数量上限**：支持 `PNG`、`JPEG`、`WebP`、`GIF`（动态 GIF 仅提取首帧静态图送入与保存）；单条用户消息最多附带 **`4` 张**图片（`MAX_USER_IMAGES = 4`）。
- **单图大小与压缩策略**：前端与后端接收单图原始数据上限 **`20 MiB`**；后端落盘前执行安全校验、EXIF 方向校正、长边等比缩放至 **`<= 1568px`**，若原格式编码不超过 **`2 MiB`** 则保留原格式（`PNG`/`WebP`/`JPEG`/静态 `GIF`），否则按 `85 / 75 / 65 / 55 / 45` 质量阶梯渐进式压缩为 **`JPEG <= 2 MiB`**。
- **纯图与图文混发**：允许发送**纯图片**消息（无可见文本）或**文本 + 图片**混合消息；无图片时仍要求至少有一段非空白文本。
- **发送前预检与预览条**：
  - 输入区展示可移除的缩略图预览条；
  - 若当前生效运行时既未开启聊天模型视觉能力（`vision_enabled=False`）也未配置独立识图模型（`image_describer is None`），发送按钮旁/输入区展示内联提示，后端同时快速失败拒绝写文件与写库；
  - 用户气泡以缩略图网格渲染已发图片，点击任意缩略图打开 Lightbox 放大查看；
  - 侧栏会话摘要（`ConversationPreview`）遇到无文本纯图片消息时展示 **`[图片]`**。

### 2. 本地托管附件存储与零 Base64 持久化

- **零 SQLite 升版**：`virtualmate-v8.sqlite3` 保持 **`SCHEMA_VERSION = 8` 不变**，不新增表也不修改列结构。
- **零 Base64 落库与零 IPC 大载荷**：
  - `UserMessage` 在 `conversation_entries.payload` 中仅保存轻量的 `ImageContent` 引用元数据（`type="image"`、`filename`、`mime_type`、`width`、`height`、`label`）；
  - **严禁**将 Base64 或 `data:image/...` URL 写入 SQLite `conversation_entries`、`traces.sqlite3` 或 `MessageEntry` 历史推送载荷。
- **Append-only 不可变历史（ADR 0010）**：用户消息一旦写入 `conversation_entries`，绝不在原地改写或追加识图描述字段。
- **托管目录与安全校验**：
  - 图片由 `AttachmentStore` 原子写入 `<dataDir>/attachments/<32hex>.<ext>`（严格匹配 `^[0-9a-f]{32}\.(png|jpg|webp|gif)\Z`）；
  - 严禁目录或目标文件为符号链接，严格校验路径边界，内置 Pillow `MAX_IMAGE_PIXELS` 解压炸弹拦截与魔数/编码格式一致性校验；
  - 角色删除（`roles.delete`）前先检索该角色引用的附件文件名集合并在删库后尽力级联删除文件；应用启动时执行 `prune_orphans` 非递归回收孤儿附件。

### 3. 双路径模型投递与历史轮次退化

- **仅当前轮次最新用户消息送图**：为控制多轮视觉 token 膨胀，仅定位当前 `active_history` 中**最新一条 `UserMessage`**（覆盖正常发送 `send`、失败重试 `retry` 与中断继续 `continue`）并投递真实图片内容：
  1. **直连视觉模式（`runtime.vision_enabled=True`）**：运行开始时从 `AttachmentStore` 读取最新 `UserMessage` 关联的 `ImageContent` 转为内存瞬态 `ImageAttachment`，经 `ModelInput.ephemeral_user_images` 侧信道发送给 `OpenAIChatModel`（组装为 `{"role": "user", "content": [text_part?, *image_url_parts]}`，按序保留 `summary -> inline_notices -> recalled` 文本前缀）。
  2. **独立识图模型中转（`vision_enabled=False` 且 `image_describer is not None`）**：在可取消运行流中异步调用 `image_describer.describe(...)`（响应 `StopSignal`），将提取的客观文字描述通过瞬态 `InlineUserNotice` 锚定到该 `UserMessage.message_id` 注入模型上下文，既遵循 ADR 0010 零改库约束，又保证纯文本主模型准确理解图片。
  3. **既无视觉也无识图中转**：发送阶段立即拒绝并给出明确中文指引；若历史中已存在图片消息后用户切换为无视觉纯文本模型并执行 `retry`/`continue`，模型侧自动退化为轻量文本占位。
- **更早轮次与摘要压缩退化**：不在 `ephemeral_user_images` 中的早期 `UserMessage` 图片块自动投射为轻量文本占位（如 `[用户发送了图片（image/png，800×600）]`），绝不重复向模型重传历史图片；Layer 2 压缩转写渲染为 `[用户发送了图片]`。

### 4. Electron 自定义只读附件协议

- 桌面渲染层通过 `virtualmate-attachment://file/<filename>` 加载用户消息气泡缩略图与放大图；
- Electron 主进程注册特权只读协议，仅允许 `GET`、限定 `hostname === "file"` 与严格 UUID 文件名正则，执行 `lstat` + `realpath` 防穿越与防符号链接校验，响应附带 `X-Content-Type-Options: nosniff` 与长效不可变缓存头。

---

## 明确排除项（Non-Goals）

- 不升级 `virtualmate-v8.sqlite3` 数据库结构（`SCHEMA_VERSION` 保持 `8`）。
- 不允许任何 Base64 图片字节进入 SQLite、Trace 或 `MessageEntry` 历史推送结构。
- 不在本特性中支持非图片文件附件（如 PDF、DOCX、音频、视频等）。
- 不支持在后续多轮对话中自动重传更早历史轮次的真实图片像素（历史轮次固定退化为文本占位）。
- 不支持在模型未配置视觉能力且未选择识图模型时静默丢弃用户发送的图片。

---

## 分片验收标准

### Slice 1：决策/设计文档、`UserMessage ImageContent`、`AttachmentStore` 与视觉/识图中转送模

1. 落盘 [聊天框直接发送图片设计决策记录](decisions-chat-images.md) 与 [聊天发图架构设计](design/chat-images.md)，通过 `verify_doc_links`。
2. 在 [message.py](../src/virtualmate/messages/message.py) 新增 `ImageContent`、`UserContent`、`MAX_USER_IMAGES = 4`，升级 `UserMessage` 校验（允许纯图与图文混发）并保持 `message_text()` 跳过 `ImageContent`。
3. 在 [repository.py](../src/virtualmate/conversations/repository.py) 支持纯图消息预览 `[图片]`、FTS 安全跳过、按角色/全库收集附件文件名（`list_attachment_filenames`、`list_all_attachment_filenames`）。
4. 在 [attachments.py](../src/virtualmate/conversations/attachments.py) 实现 `AttachmentStore`（安全解码/EXIF/首帧/缩放/压缩/原子写入/读取/孤儿清理），并接入 `RoleLifecycle.delete` 级联清理与桌面端启动孤儿回收。
5. 扩展 `ModelInput.ephemeral_user_images`、`OpenAIChatModel`、上下文 token 估算/压缩转写与 `Chat` / `_ChatTurnRunner` / `harness`（直连视觉与可取消 `ImageDescriber` `InlineUserNotice` 桥接）。
6. 新增 [test_chat_images.py](../tests/test_chat_images.py) 并通过 `uv run --locked python scripts/verify.py --fast`。

### Slice 2：`chat.send` 图片协议、Electron `virtualmate-attachment` 协议与前端发图/缩略图/放大预览 UI

1. 扩展桌面协议 `SendMessage` 支持最多 4 张图片 Base64 输入，校验载荷上限并透传至 `Chat.start` / `Chat.send`。
2. 在 Electron 主进程注册 `virtualmate-attachment://` 只读协议并严格防御路径穿越与符号链接。
3. 在前端聊天输入框实现 `+` 选图、`Ctrl+V` 粘贴、拖拽上传、待发缩略图条、无视觉警示提示、气泡缩略图网格与 Lightbox 放大查看。

### Slice 3：聊天发图桌面 E2E 回归测试、架构文档同步与独立安全/隐私审查

1. 补充覆盖选图/粘贴发图、缩略图预览、Lightbox、`virtualmate-attachment://` 校验、视觉/识图中转与零 Base64 落库的 Playwright Electron E2E 测试。
2. 同步更新 [architecture.md](architecture.md) 与 [desktop.md](desktop.md)，并通过完整验证与独立审查。
