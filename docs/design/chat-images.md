# 聊天框直接发送图片架构设计

Verified against: feat/model-settings@a0bfdb3 (2026-12-05)

上游产品决策、安全底线与分片验收标准见 [聊天框直接发送图片设计决策记录](../decisions-chat-images.md)、[领域术语](../../GLOSSARY.md)、[首版架构](../architecture.md)、[桌面指南](../desktop.md)、[包边界配置](../../pyproject.toml) 与 [共用验证脚本](../../scripts/verify.py)。

---

## 1. 架构目标与包边界守恒

本设计严格遵守仓库 `import-linter` 跨包边界与持久化隔离规则：

1. **消息领域模型（`virtualmate.messages`）**：仅定义纯 Pydantic 值模型 `ImageContent`、`UserContent`、`UserMessage` 与轻量占位格式化函数，不依赖 `PIL`、SQLite 或任何仓储。
2. **会话存储与附件管理（`virtualmate.conversations`）**：`AttachmentStore` 位于 [attachments.py](../../src/virtualmate/conversations/attachments.py)，直接使用 `PIL` 执行图片安全解码、预处理与托管目录落盘，受 `import-linter` 保护仅通过 `virtualmate.conversations` 对外导出；`conversations` 不反向依赖 `agent`、`application`、`desktop` 或 `adapters`。
3. **Agent 运行时（`virtualmate.agent`）**：通过 [provider.py](../../src/virtualmate/adapters/provider.py) 的 `ModelInput.ephemeral_user_images`、`InlineUserNotice` 与 `ImageDescriber` 窄协议接收瞬态图片或文本描述，不直接访问 `AttachmentStore` 或 `conversations`。
4. **应用编排层（`virtualmate.application`）**：[chat.py](../../src/virtualmate/application/chat.py) 与 [\_turn\_runner.py](../../src/virtualmate/application/_turn_runner.py) 负责在发送前做能力预检与附件落盘/回滚，在可取消运行流中从 `AttachmentStore` 按需读取最新用户消息图片并路由至直连视觉或 `ImageDescriber` 桥接；[roles.py](../../src/virtualmate/application/roles.py) 在删除角色时先收集角色历史引用附件再删库并尽力清理文件。

---

## 2. 消息领域模型与会话仓储（Slice 1）

### 2.1 [message.py](../../src/virtualmate/messages/message.py)

- **常量与文件名正则**：
  - `MAX_USER_IMAGES = 4`
  - `MAX_IMAGE_LABEL_CHARS = 120`
  - `ATTACHMENT_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp|gif)\Z")`
- **`class ImageContent(BaseModel)`**（`ConfigDict(strict=True, extra="forbid", frozen=True)`）：
  - `type: Literal["image"] = "image"`
  - `filename: Annotated[str, AfterValidator(_validate_image_filename)]`
  - `mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]`
  - `width: PositiveInt`
  - `height: PositiveInt`
  - `label: Annotated[str, AfterValidator(_normalize_image_label)] = ""`（去除首尾空白、折叠换行/连续空白并截断至 120 字符）
- **联合内容与校验**：
  - `type UserContent = Annotated[TextContent | ImageContent, Field(discriminator="type")]`
  - `UserMessage.content: Annotated[tuple[UserContent, ...], Field(min_length=1)]`
  - `@model_validator(mode="after")`：校验 `ImageContent` 数量 `<= MAX_USER_IMAGES`（4）；若无任何 `ImageContent`，必须包含非空白文本（合并 `TextContent` 后调用 `require_visible_text`）；含至少一张 `ImageContent` 时允许无文本或仅空白文本。
- **辅助函数**：
  - `message_text(message)` 保持仅拼接 `TextContent.text`，跳过 `ImageContent` 与 `ToolCallContent`。
  - `user_image_placeholder(image: ImageContent) -> str` 返回轻量占位文案 `f"[用户发送了图片（{image.mime_type}，{image.width}×{image.height}）]"`，供 `adapters` 与 `agent.context` 共享。

### 2.2 [repository.py](../../src/virtualmate/conversations/repository.py)

- **FTS 检索与纯图消息**：
  - `_message_search_text(message)` 对无文本的纯图 `UserMessage` 返回 `""`，不写入冗余占位词到 FTS5；
  - `search_history_for_role` 若纯图消息作为命中消息的邻近上下文窗口返回，以 `"[图片]"` 作为安全摘要展示。
- **侧栏会话预览（`ConversationPreview`）**：
  - `_extract_preview_text(message)` 当折叠文本为空且消息包含 `ImageContent` 时返回 `"[图片]"`。
- **附件文件名收集接口（只读）**：
  - `Conversations.list_attachment_filenames(role_id: str) -> set[str]`：扫描指定角色 `kind='message'` 且 `role='user'` 的历史记录，提取所有 `ImageContent.filename`；
  - `Conversations.list_all_attachment_filenames() -> set[str]`：扫描全库全部角色用户消息中的 `ImageContent.filename`，供启动期孤儿回收使用。

---

## 3. `AttachmentStore` 安全存储与生命周期管理（Slice 1）

### 3.1 [attachments.py](../../src/virtualmate/conversations/attachments.py)

镜像 `AvatarStore` 的文件边界防御与异步读图安全管线：

- **边界与常量**：
  - `MAX_RAW_ATTACHMENT_BYTES = 20 * 1024 * 1024`（20 MiB）
  - `MAX_ATTACHMENT_BASE64_CHARS = ((MAX_RAW_ATTACHMENT_BYTES + 2) // 3) * 4`
  - `MAX_ATTACHMENT_DIMENSION = 1568`
  - `MAX_ENCODED_ATTACHMENT_BYTES = 2 * 1024 * 1024`（2 MiB）
  - `_DEFAULT_MAX_IMAGE_PIXELS = 50_000_000`
  - `_JPEG_QUALITY_LADDER = (85, 75, 65, 55, 45)`
- **`save_base64(encoded: str, *, label: str = "") -> ImageContent`**：
  1. 校验 Base64 字符长度与格式（`base64.b64decode(..., validate=True)`），拒绝空串与超出 `20 MiB` 载荷；
  2. 魔数嗅探真实类型（PNG / JPEG / WebP / GIF），并用 Pillow 打开校验 `opened.format` 与魔数一致；
  3. 启用 `warnings.simplefilter("error", Image.DecompressionBombWarning)` 并结合 `Image.MAX_IMAGE_PIXELS` 与 `_DEFAULT_MAX_IMAGE_PIXELS` 拦截解压炸弹；
  4. 动态 GIF 仅提取第 0 帧（`opened.seek(0)`），非动图按 EXIF Orientation（`2..8`）执行 `ImageOps.exif_transpose`；
  5. 若 `max(width, height) > 1568`，使用 `Image.Resampling.LANCZOS` 等比缩放长边至 `1568px`；
  6. 若未变换且原始字节 `<= 2 MiB`，直接保留原字节与原格式；否则尝试在 `2 MiB` 内保持原格式（PNG/WebP 编码，动图首帧转无损 PNG），超出则按 `85/75/65/55/45` 质量阶梯渐进式压缩为 JPEG `<= 2 MiB`；
  7. 校验 `attachments_dir` 非符号链接后，写入 `<uuid32>.tmp` 并通过 `os.replace` 原子落盘为 `<uuid32>.<ext>`，返回 `ImageContent`。
- **`load_as_attachment(image: ImageContent) -> ImageAttachment | None`**：
  - 经 `_resolve_managed_path(image.filename)` 验证正则、禁止符号链接、验证 `resolve().parent == attachments_dir.resolve()`；
  - 若文件在磁盘缺失或为空返回 `None`；否则读取并 Base64 编码返回内存瞬态 `ImageAttachment`。
- **`delete_best_effort(filename)` & `prune_orphans(active_filenames)`**：
  - 复用与 `AvatarStore` 一致的路径边界校验、瞬时 IO 容错及非递归一级目录清理逻辑。

### 3.2 级联删除与启动孤儿清理

- **[roles.py](../../src/virtualmate/application/roles.py)**：`RoleLifecycle` 新增可选参数 `attachments: AttachmentStore | None = None`。执行 `delete(role_id)` 时，先通过 `conversations.list_attachment_filenames(role_id)` 收集附件文件名，待 `roles.delete(role_id)` 事务级联删除数据库记录后，逐个调用 `attachments.delete_best_effort(...)`。
- **[desktop/\_\_main\_\_.py](../../src/virtualmate/desktop/__main__.py)**：在 `serve()` 初始化阶段构造 `AttachmentStore(data_dir / "attachments")`，启动时执行 `attachments.prune_orphans(conversations.list_all_attachment_filenames())`，并将其同时注入 `Chat(..., attachments=attachments)` 与 `RoleLifecycle(..., attachments=attachments)`。

---

## 4. 模型投递、Token 治理与 `ImageDescriber` 桥接（Slice 1）

```text
Chat.start / Chat.send(role_id, text, images=[(b64, label), ...])
  ├─ 若 images 非空：预检 runtime.vision_enabled or runtime.image_describer is not None（失败立即抛 ValueError）
  ├─ AttachmentStore.save_base64() 保存最多 4 张图（任一失败或 DB 落盘失败即刻回滚已写文件）
  └─ 构造 UserMessage(content=(TextContent?, *ImageContent)) 入库，启动可取消异步 run

_ChatTurnRunner.run() -> 定位 active_history 最新 UserMessage
  ├─ Case A: runtime.vision_enabled=True
  │     └─ 从 AttachmentStore 加载 ImageAttachment -> ephemeral_user_images
  │        -> run_turn(..., ephemeral_user_images=...) -> OpenAIChatModel 输出多模态 content 数组
  ├─ Case B: runtime.vision_enabled=False 且 runtime.image_describer is not None
  │     └─ 在 run_agent_loop 启动后的可取消钩子 prepare_context(request, stop) 中：
  │        逐张调用 image_describer.describe(att, path=..., stop=stop)
  │        -> 组装 InlineUserNotice(target_message_id=latest_user.message_id, content=...)
  │        -> 主模型按文本接收客观描述，SQLite conversation_entries 零修改
  └─ Case C: 更早轮次 UserMessage 或无视觉能力回退
        └─ OpenAIChatModel 自动将未在 ephemeral_user_images 中的 ImageContent 投射为占位文本
```

- **[provider.py](../../src/virtualmate/adapters/provider.py)**：`ModelInput` 新增 `ephemeral_user_images: tuple[tuple[str, tuple[ImageAttachment, ...]], ...] = ()`，以 `UserMessage.message_id` 为键。
- **[openai_chat.py](../../src/virtualmate/adapters/openai_chat.py)**：
  - 当 `UserMessage.message_id` 命中 `ephemeral_user_images` 时，按 `summary -> inline_notices -> recalled -> user_text` 拼接文本块（若非空）与 `*image_url_parts`，发送 `{"role": "user", "content": parts}`；
  - 当 `UserMessage` 未命中 `ephemeral_user_images` 但含 `ImageContent` 时，追加 `user_image_placeholder(block)` 保证历史多轮语义连贯且 `content` 永不为空。
- **[tokens.py](../../src/virtualmate/agent/context/tokens.py)、[splitting.py](../../src/virtualmate/agent/context/splitting.py)、[governor.py](../../src/virtualmate/agent/compaction/governor.py)**：
  - `estimate_ephemeral_images_tokens` 与 `ContextGovernor` 同时计入 `ephemeral_tool_images` 与 `ephemeral_user_images` 的视觉切片 token，并在压缩切分（`prefix` / `kept`）后按 `kept` 中的 `UserMessage.message_id` 同步裁剪 `ephemeral_user_images`；
  - `build_compaction_transcript`（`_render_transcript_message`）将用户消息中的 `ImageContent` 渲染为 `[用户发送了图片]`。
- **[harness.py](../../src/virtualmate/agent/harness.py) & [loop.py](../../src/virtualmate/agent/loop.py)**：
  - `run_turn` 支持 `ephemeral_user_images` 与可取消的异步 `prepare_context(request, stop)` 钩子；`run_agent_loop` 在发出 `AgentStartEvent` 后执行 `prepare_context`，遇 `stop` 或 `ToolError` 时发布标准 `AgentEndEvent`（满足 `verify_agent_event_producers` 仅在 `loop.py` 构造事件约束）。

---

## 5. `virtualmate-attachment://` 协议与前端 UI 契约（Slice 2 规划）

### 5.1 Electron `virtualmate-attachment://` 协议

- **URI 格式**：`virtualmate-attachment://file/<filename>`，其中 `<filename>` 必须匹配 `^[0-9a-f]{32}\.(png|jpg|webp|gif)\Z`。
- **安全边界**（与 `virtualmate-avatar://` 对齐）：
  - `protocol.registerSchemesAsPrivileged` 注册 `standard: true, secure: true, supportFetchAPI: false, bypassCSP: false`；
  - 仅放行 `GET` 请求（其他返回 `405`），非法 URL/hostname/文件名返回 `400`；
  - 对 `<dataDir>/attachments` 与目标文件执行 `lstat` 与 `realpath` 校验，拒绝符号链接与目录穿越；
  - 根据扩展名返回精确 `Content-Type`（`image/png`、`image/jpeg`、`image/webp`、`image/gif`），携带 `X-Content-Type-Options: nosniff` 与 `Cache-Control: public, max-age=31536000, immutable`。

### 5.2 前端与 `chat.send` 契约

- **`SendMessage`（JSON-RPC `chat.send`）**：`text: str = ""`（允许纯图留空），`images: list[UserImageInput] = []`（最多 `4` 张，每张携带受控 Base64 长度限制与可选 `label`）。
- **聊天输入区交互**：`+` 文件选择器、`Ctrl+V` 粘贴图片、拖拽释放图片；底部待发缩略图预览条支持单张删除；当模型配置既无视觉能力也未选识图模型时显示内联警告引导至「全局设置 → 模型」或底栏 `ModelPicker`。
- **消息渲染与预览**：`UserMessage` 气泡渲染文本与缩略图网格（`<img src="virtualmate-attachment://file/<filename>">`），点击打开 Lightbox 放大查看；侧栏对话预览纯图消息展示 `[图片]`。
