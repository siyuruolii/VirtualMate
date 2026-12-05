# VirtualMate Tool Schema 编写与生成规范

Verified against: `main@ce09f32` (2026-12-01)

本文定义 VirtualMate 内置及后续扩展工具的 JSON Schema 构造契约、跨供应商纯净子集规则、三层文案分工与确定性守卫，作为新增、修改和评审工具声明的权威依据。上游上下文见 [工具体系、安全护栏与权限设计决策记录](../decisions-tools.md)、[工具体系与权限架构设计](tools-and-permissions.md)、[System Prompt 分层装配设计](prompt-cache-and-system-prompt.md) 与 [领域术语](../../GLOSSARY.md)。

---

## 1. 单一真相源与核心架构契约

1. **输入模型单一真相源（SSOT）**
   - 每个内置工具模块在其私有输入模型上定义 `BaseModel`（统一 `ConfigDict(extra="forbid", strict=True)`），并在构造 [Tool](../../src/virtualmate/agent/tool.py) 时同时传入 `parameters=build_tool_parameters(<Model>)` 与 `input_model=<Model>`。
   - 权限求值器 [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) 在 Stage 1A 直接读取 `tool.input_model` 执行严格校验，不再维护第二份重复的模型映射。外部动态工具（如未来的 MCP 工具）可保持 `input_model=None`。
2. **统一 Schema 净化编译器（`build_tool_parameters`）**
   - 所有内置工具必须经 [tool.py](../../src/virtualmate/agent/tool.py) 的 `build_tool_parameters()` 生成 `ToolDefinition.parameters`，禁止直接调用裸 `model.model_json_schema()` 或手写偏离模型的散装字典。
   - 编译器显式强制要求根模型声明 `ConfigDict(extra="forbid", strict=True)`，并校验生成树中全部 `"type": "object"` 节点（含嵌套对象）均带有 `additionalProperties: false`，杜绝「Schema 宣称禁止额外参数、运行期却静默放行」的分裂。
3. **运行时展示意图投影（`with_intent_schema`）**
   - 仅在装配发往模型的 `ToolDefinition` 时注入可选 `intent` 字段（不超过 `MAX_INTENT_CHARS = 60`），不修改原 `Tool.definition`、不改变 `required` 列表。
   - 运行时 [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) 的 `extract_and_strip_intent()` 仍兼容缺省、`null` 或字符串输入。
4. **安全、可自愈的字段级校验反馈（`format_validation_error`）**
   - [evaluator.py](../../src/virtualmate/agent/permission/evaluator.py) 与 [tool_execution.py](../../src/virtualmate/agent/tool_execution.py) 共用 `format_validation_error()`，将 `ValidationError` 或畸形 JSON（单键 `{"_raw_arguments": <str>}`）格式化为精简中文错误（每次最多列 3 项字段错误及路径，如 `edits.0.oldText`）。
   - **安全红线**：`exc.errors(..., include_input=False)` 严禁回显任何用户或模型输入的原始参数值，同时对 `loc` 路径段（如 `extra_forbidden` 回传的调用方键名）执行凭据脱敏、控制字符折叠与长度封顶（64 字符），防止凭据或超长未声明键名通过校验报错回流。

---

## 2. 跨供应商纯净 JSON Schema 子集规则

为兼容 DeepSeek、OpenAI、中转站及本地开源模型（不强绑 OpenAI `strict: true`），发往模型的 `parameters` 严格遵守以下最小公约数子集：

1. **顶层与嵌套对象规范**：所有 `"type": "object"` 节点必须显式包含 `properties`、`required`（无必填参时显式为 `[]`）与 `additionalProperties: false`。
2. **零内部噪音**：
   - 递归剥离所有自动生成的 `"title"` 元字段；
   - 剥离顶层 `parameters.description` 以及 `$defs` 引用的内部嵌套类 `description`，防止 Python 内部类 docstring 泄漏给模型。
3. **扁平内联结构**：
   - 递归内联所有 `#/$defs/<Name>` 引用并完全移除 `"$defs"`（避免模型在嵌套结构体或枚举上二次跳查）。
4. **扁平化可选字段**：
   - 将 Pydantic 对 `T | None = None` 生成的 `anyOf: [T, {"type": "null"}]` 与 `"default": null` 扁平化为纯 `T`，通过「不放入 `required`」表达可选；运行期 Pydantic 模型仍兼容显式传入 `null`。
   - 注入的 `intent` 同样使用扁平 `{ "type": "string", "maxLength": 60, "description": "..." }`。
5. **适配器按需升级**：若未来特定适配器需开启 `strict: true`，由对应适配器层在出站前按需转换，不污染核心 `ToolDefinition`。

---

## 3. 三层文案分工、命名与约束对齐

### 3.1 三层信息职责边界

| 层级 | 负责内容 | 禁止出现 |
| --- | --- | --- |
| [instructions.py](../../src/virtualmate/agent/instructions.py) | 跨工具全局策略、安全优先级、人设边界与记忆/时间总则 | 复述单个工具的参数名或类型细节 |
| Tool `description` | **做什么 + 与相邻工具的选择边界 + 关键副作用/输出上限/需审批提示**（建议 25–80 字，硬上限 160 字） | 堆砌逐字段用法、内部实现词（如 `role_id`、`FTS5`、`Pydantic`） |
| Parameter `description` | **字段语义、格式/单位与示例、省略默认值及跨字段前提**（必填，建议 10–40 字） | 空描述、英文残片或与运行时实际默认值不一致的说明 |

### 3.2 命名与约束一致性

1. **命名风格**：工具名与参数名统一使用 `snake_case`。
   - 已知历史例外：[edit_file.py](../../src/virtualmate/agent/tools/edit_file.py) 的 `oldText` / `newText` 为保持既有调用与测试兼容保留现状，新增工具与字段不得再引入 camelCase。
2. **约束对齐**：凡属无副作用的静态格式或上下界限制（`min_length`、`max_length`、`ge`、`le`、`gt`、`Literal` 枚举；列表长度同样使用 Pydantic v2 `min_length`/`max_length` 以生成 JSON Schema `minItems`/`maxItems`），统一直接声明在输入模型的 `Field` / 类型注解上，确保向模型暴露的 JSON Schema 引导与 Stage 1A 运行时校验完全一致。
3. **默认平台感知**：如 `bash` 等依赖宿主运行环境的工具，在工具与字段 `description` 中直接标明当前平台的实际 shell 语法（如 `PowerShell` / `Bash` / `Zsh`），减少无效试错。

---

## 4. 确定性契约守卫

由 [test_tool_schemas.py](../../tests/test_tool_schemas.py)（随 `scripts/verify.py --fast` 自动执行）持续守卫：

1. 全部内置工具必须绑定非空 `input_model`（声明 `extra="forbid"` 与 `strict=True`，且 `definition.parameters == build_tool_parameters(input_model)`），同时 `evaluator.py` 不存在重复手写 schema 表；
2. 全部工具在 `with_intent_schema()` 投影前后均满足纯净子集规则：零 `title`、零 `$defs`/`$ref`、零 `anyOf`/`oneOf`/`allOf`、零 `"default": null`、所有 `object` 节点（含嵌套项）无泄漏类 `description` 且显式带 `required` 与 `additionalProperties: false`；
3. 全部工具与参数名称遵守 `snake_case`（含 `edit_file.oldText`/`newText` 显式历史例外），顶层 `description` 非空且 `<= 160` 字符，全部参数（含嵌套对象属性）均有含中文的 `description`；
4. `format_validation_error` 覆盖常见校验失败、畸形 JSON 与 Stage 3 兜底路径，并对 `loc` 键名执行凭据脱敏与长度截断，绝不回显原始输入或密钥字符串。
