# ✏️ 写入操作引擎

Cordys CRM 通用写入操作的权威文档：创建、查重、更新、批量更新、线索转化、公海/线索池操作。**订单创建例外**：先转 `sop/order-operations.md` 的“创建订单 / 自动拆单”，该文件是订单创建默认值与拆单编排的唯一业务流程权威；订单更新仍以本文档为准。
支持模块：`lead`（线索）、`account`（客户）、`opportunity`（商机）、`contact`（联系人）、`opportunity/quotation`（报价单）、`contract`（合同）、`contract/payment-plan`（回款计划）、`contract/payment-record`（回款记录）、`invoice`（发票）、`contract/business-title`（工商抬头）、`order`（订单）。

> **创建/更新/批量入口为 `cordys.sh crm create/update/batch-update`**（body 用 fieldId 双层结构，见 §0.4）。
> **线索转化唯一入口为 `cordys_ext.sh transform`**；查重、省市代码、公海/线索池用 `cordys_ext.sh check/loc/pool`。
> `cordys.sh` 的写入命令已内置：中文 UTF-8 处理、owner 默认剥离交后端兜底、HTTP 500 假失败检测。

---

## 0. 核心设计原则

### 0.1 高度抽象，统一流程

除创建订单外，所有模块的写入遵循相同通用流程，不按模块重复实现。识别到 `create order`、按合同生成订单或拆订单时，立即转 `sop/order-operations.md` 的“创建订单 / 自动拆单”，不得先按本节生成普通订单 payload。

```
用户意图 → 识别模块/操作 → sync-if-needed → 读表单定义(forms)+读推断规则(inference-rules) → 校验+推断 → 查重 → 展示确认 → 执行写入 → 验证结果 → 输出
```

### 0.2 两阶段写入：先懂表单 + 推断规则，再写入

创建/更新前先执行 `cordys_ext.sh sync-if-needed`。某个模块同步失败时保留该模块最后有效的本地 forms/schema，其他模块继续刷新；整体同步异常也只告警，不得仅因同步失败停止查重、确认或写入。后续仍必须从本地 forms 取 fieldId/option ID，不得凭经验猜测。`.last_sync` 是本机运行时文件，不随 Skill 发布，因此新部署第一次写入会尝试同步。

> **同步失败诊断**：`sync-if-needed` 会把单模块失败打印为警告，并用该模块最后有效的本地 forms/schema 继续；其他模块仍正常提交。若同步器本身异常，也会保留整份本地快照并继续业务命令。可单独执行一次 `cordys_ext.sh sync` 查看直接错误；该错误只用于排查，不构成阻断后续任务的理由。

同步尝试结束后**必须再读这两份文档**，缺一不可：

1. **`references/forms/{module}.md`** —— 了解字段、类型、必填项、SELECT 合法值、以及构建 body 所需的 **fieldId** 和 **选项 value/ID**。合同、订单、发票等包含子表的模块还必须读取同文件的「子表字段参考」，按父 fieldId 找对应子字段，禁止把不同父表中的同名子字段混用。
2. **`sop/inference-rules.md`** —— 字段推断/补全规则(区域、行业、**省市代码格式**、来源联动、商机名生成、默认值等)。**这不是可选参考,而是执行"校验+推断"步骤前的强制前置**：省市直辖市规则、区域推断等只在此文档定义,不读就会凭常识乱猜(典型：直辖市省市代码,见该文档 §省市格式)。

> 所有可写模块都从本地 `references/forms/*.md` 读取字段、必填项和选项值；模块到文件的精确映射见 `SKILL.md`「字段参考」。同步失败时使用保留下来的最后有效本地快照，不得凭经验盲写；只有目标本地表单本身缺失或无法解析、因而无法安全组装字段时才停止。`crm form` 只保留为接口诊断；合同、发票、报价单、订单等子表模块写入所需的实时 `moduleFormConfigDTO` 由 CLI 自动读取并注入，不替代本地字段事实，调用方不得手抄。
> 字段值的推断/默认/格式换算（含省市代码怎么查）一律以 `sop/inference-rules.md` 为准，不要自行发挥。

### 0.3 owner 与假失败（cordys.sh 已内置处理）

- **owner（负责人）**：
  - **创建**默认剥离 owner，后端自动设为当前用户。要归到他人名下：先创建（归自己）再 `crm update` 改 `owner`=**userId**，或用 `pool assign`。
  - **订单创建例外**：`sop/order-operations.md` 的“创建订单 / 自动拆单”要求订单负责人继承合同顶层 `owner`；CLI 保留并校验该 userId，不得剥离或回退到当前创建人。
  - **更新**自动保留 owner（`crm update` 内置读回合并）：不改负责人就不传，改负责人直接传 `owner`=userId。**不会因不传而清空 owner**。
- **假失败**：HTTP 500、超时或 curl 非零时，`cordys.sh` 会先读响应体；body 的 `code=100200` 直接按成功终态处理。无明确成功 body 时，`crm update` 只发送一次 POST，再自动 GET 一次并核对调用方明确修改的字段：`verifiedAfterTransportError:true` 表示已确认成功；`writeState:"unknown", retryAllowed:false` 表示仍无法确认，必须停止，禁止自动重发。

### 0.4 body 构建规则

`cordys.sh crm create/update` 的 body 是**双层结构**：

```json
{
  "name": "...",              // 有 businessKey 的字段放顶层，键名就是 businessKey
  "phone": "...",
  "contact": "...",
  "products": ["产品ID"],      // 产品传 ID，从 forms「产品类型（可多选）」可选值表直接取（见下方 products 说明）
  "moduleFields": [           // 其余字段：{fieldId, fieldValue} 数组
    {"fieldId": "1751888184000015", "fieldValue": "东区"},
    {"fieldId": "175188949491200000", "fieldValue": "175188976309600000"}  // SELECT 传选项 ID
  ]
}
```

规则（与网页保存表单时一致，判断依据全部来自实时表单的字段配置，不按字段名写死；源码依据见 `useFormCreateApi.ts` 的 `saveForm`、`formCreate.ts` 的 `transformFieldValue`、后端 `BaseResourceFieldService.saveModuleField`）：

1. **放哪里看 `businessKey`**：字段配置有 `businessKey` → 放 body 顶层，键名就是 businessKey（如合同名 `name`、客户 `customerId`、联系人 KP `contactId`、累计金额 `amount`）；没有 → 放 `moduleFields`，格式 `{"fieldId":..., "fieldValue":...}`。放错进 `moduleFields` 的 businessKey 字段后端不会写进关联（记录保存成功但关联为空），`crm create` 会自动归到顶层；顶层和 `moduleFields` 给了不同值时直接拒绝。
2. **带出字段不传**：配置里有 `resourceFieldId` 的字段（fieldId 形如 `<父字段>_ref_<源字段>`，如合同从商机带出的区域、商机金额，商机从客户带出的行业、省市）只是显示和公式用的投影，网页不提交、后端也跳过。不要传；CLI 会从所选父记录读出来参与公式和必填校验，提交前剥离。子表行里的带出列同样剥离。
3. **值的格式**：单选的数据源/成员/部门传单个 ID 字符串（不是数组）；多选传数组；下拉/单选传选项 value（`crm create` 会把唯一匹配的选项文字换成 value，匹配不到的拒绝，因为网页会提交成空）；手机号去空白；数字不超过字段配置的小数位；日期传 `YYYY-MM-DD`，CLI 转毫秒时间戳。
4. **公式字段由前端算**：类型是 `FORMULA`，或 `INPUT` 且 `defaultValueType=formula` 的字段（如合同名），后端不计算，只替换编号占位符。CLI 按实时表单算好后按规则 1 放置，调用方不传（见 §2.6）。
5. **提交校验规则**：表单 `formProp.validationRules` 里启用的规则，网页提交前逐条计算，结果为假就拦截；CLI 同样计算（见 §2.6）。

- **每个字段怎么传**：直接看 `references/forms/{module}.md` 必填表的「怎么传」列和「选填」里括号中的位置（`顶层 \`xxx\`` / `\`moduleFields\` \`fieldId\`` / 带出，不传），这些都由 `sync` 按上面的规则从实时表单生成。
- **SELECT 字段的 fieldValue**：传该选项的 value/ID（从 forms「SELECT 字段可选值」表取，如 行业「高科技和互联网」→ `175188976309600000`；部分选项 value 与中文一致，如 区域「东区」→ `东区`）。
- **子表**：取同文件「子表字段参考」中的父 fieldId、子字段 fieldId 和 SELECT/RADIO 选项 value；行内键用子字段 fieldId，带出列（fieldId 含 `_ref_`）不传。
- **子表禁止扁平化**：子字段只在所属父表内解析。合同与订单中可能有多个都叫「售卖类型」「拆分规则」的子字段，不同父表里的同名子字段 fieldId 不同。
  - **新建**：父表和子字段以 `references/forms/{module}.md`「子表字段参考」为准，按各子表「新建一行怎么写」构造行。**不要读取其他已有记录来模仿子表写法**。
  - **更新已有记录**：以该记录自身读回的 `moduleFields.fieldId` 确定父表，再在该父表内解析子字段。
- **products**：传产品 ID 数组，**直接从 `references/forms/{module}.md`（lead/opportunity）「SELECT 字段可选值」里的「产品类型（可多选）」表读 ID**（该表已含全部产品的中文→ID 映射，先经 `sop/inference-rules.md` 把简称归一成产品全名再查表）。仅当该表里查不到（如新上架产品）才 fallback `cordys.sh crm product '{"keyword":"名称"}'` 查 id。

---

## 1. 数据校验与推断

### 1.1 内置校验（基于 forms/{module}.md）

| 规则 | 来源 | 处理 |
|------|------|------|
| 必填字段为空 | `references/forms/{module}.md` 必填清单 | 阻止提交，向用户索取 |
| 条件必填触发 | 必填清单的「条件必填」列 | 当前取值满足条件时按必填处理（如签约类型=代签 → 报备号必填） |
| 枚举值不合法 | forms 的 SELECT 可选值 | 提示并列出合法选项 |

### 1.2 智能推断（先推断，再问用户）

对缺失字段，先用 `sop/inference-rules.md` 自动填充，只有推断不了的才问用户：区域（按部门）、行业（按公司名）、来源联动、省市代码（`cordys_ext.sh loc`）、商机名生成、最终用户工商全称、各类默认值。

### 1.3 自定义规则（运行时加载边界）

| 路径 | 运行时 | 动作 |
|------|--------|------|
| `rules/field-mapping/lead-to-*.md` | **启用** | 转化时**必须读**（§5 权威源） |
| `rules/form-rules/*` | **未启用** | 内容为「技术站位，不加载」或等价占位 → **不要读、不要当校验规则** |
| `rules/business-rules/*` | **未启用** | 同上，**跳过** |
| `rules/README.md` | 开发说明 | **运行时不要加载**；格式与扩展约定给人看，不参与执行 |

以后若 form/business 落地：文件须含可执行规则正文（非站位句），再在创建/更新校验步骤显式加载。未落地前只用 `references/forms/` + 本节推断与内置规则。

---

## 2. 创建操作

> **订单创建路由守卫**：本节不定义订单名、合同字段继承、订单默认值或拆单逻辑。创建 `order` 必须先完整执行 `sop/order-operations.md` 的“创建订单 / 自动拆单”；该 SOP 仅复用本文档的通用 body、确认、安全与错误处理机制。

### 2.1 创建流程（5 步）

```
前置：识别模块 → 执行 `cordys_ext.sh sync-if-needed` → 读取目标实例 forms
1. 提取字段并应用 inference-rules
2. 按模块执行冲突检查
3. 解析父记录/关联实体 ID
4. 组装请求体 → `crm create <模块> <JSON> --dry-run` 预检 → 把预检报出的问题一次性问用户 → 补齐后再预检，直到通过
5. 用预检结果展示完整确认表 → 用户确认 → 执行 create（提交时 CLI 会再校验一次，作为兜底）
```

前置同步失败只告警并沿用最后有效的本地 forms，不阻断后续步骤；不得先调用实时 `crm form` 再跳过本地流程。

### 步骤 1：提取 + 补全关键字段

从用户输入提取字段值，应用 `sop/inference-rules.md` 自动推断补充。

`lead/account/opportunity/contact` 进入通用查重前，先收集可用的客户名和手机号；字段是否必填仍以对应 forms 为准。报价单、合同、回款计划/记录、发票、工商抬头、订单不机械索取手机号，先解析商机、客户、合同或订单等父记录，再按单据名、编号及 forms 中的唯一字段检查冲突。

客户名、手机号只按用户输入和 forms 必填规则收集，不得为了查重强行索取原本非必填的手机号；统一查重至少使用已知的客户名或手机号之一。forms 中真正缺失的必填字段在步骤 4 一次性询问，不要分多轮逐个询问。

> ⚠️ 冲突检查是创建流程的**强制步骤**，直接按模块执行，不要询问用户"是否需要查重"。

### 步骤 2：冲突检查

**客户实体类**（`lead/account/opportunity/contact`）使用统一查重：

```bash
cordys_ext.sh check '{"客户名":"<名称>","手机":"<手机号>"}'
```

- `hasMatches: false` → 未查到相关记录，继续
- `hasMatches: true` → 任一分类查到相关记录；统一提醒用户“可能存在冲突”，展示命中记录并询问是否继续

查重不按产品、负责人或商机阶段细分，也不区分 conflict / warning。**查重结果解读、展示模板、规则说明见 `sop/duplicate-check.md`**（该文件是查重的权威规范）。

**业务单据类**（报价单、合同、回款计划/记录、发票、工商抬头）先按 `core/linkage-engine.md` 解析父记录 ID（父记录不唯一时列候选让用户选择，禁止猜 ID），然后**只查一次**：
- 有父记录的单据，用该模块 `crm page` 以父记录字段为条件查（如合同按所选商机、发票/回款按所选合同；条件的 `name` 取对应 forms「查询字段参考」）。没有父记录的（如工商抬头）按名称关键词查。
- 命中 0 条直接继续；有命中时，在确认表里列出命中记录的名称、编号、金额和状态，由用户决定是否继续。
- 不再另按关键词重复搜，不读取命中记录或其他同类记录的详情。
- 订单查重按 `sop/order-operations.md`。

### 步骤 3：解析 DATA_SOURCE 字段 ID

所有模块都按本地 forms 解析格式列标记为「⚠️ xx ID」的字段，格式列写明要传哪类记录（如签约客户名、最终客户名是「⚠️ 工商抬头 ID」，不能传客户 ID）。商机和联系人通常解析客户/KP；报价单、合同、回款、发票、工商抬头、订单按 `core/linkage-engine.md` 解析商机、客户、合同、订单或工商抬头 ID。

**解析客户 ID**：
```bash
cordys.sh crm page account '{"keyword":"<客户名>","current":1,"pageSize":5,"viewId":"ALL"}'
```

**解析联系人 ID（KP）**：优先按联系人姓名/手机号直接查询；若已知客户 ID，也可以获取该客户下联系人列表再按姓名匹配。
```bash
cordys.sh crm search contact '{"keyword":"<联系人姓名或手机号>","current":1,"pageSize":5,"viewId":"SELF"}'
```

已知客户 ID 时：
```bash
cordys.sh crm contact account <客户ID>
```

- 1 条 → 取 `id`
- 多条 → 列出候选，问用户
- 0 条 → 提示未找到，停止

> **联系人搜索使用 `/account/contact/page`，支持 `keyword`；`crm search contact` 已自动路由到该端点。只有在客户 ID 已知且需要枚举客户联系人时，才使用 `crm contact account <客户ID>`。同一定位目标不要重复调用多个命令。**

### 步骤 4：预检并一次性补齐

先对照 `references/forms/{module}.md` 把能确定的字段填好：用户给的值、`sop/inference-rules.md` 能推断的值（区域、行业、来源联动、省市代码、商机名、最终用户工商全称等）、解析好的关联记录 ID。然后组装完整请求体，执行预检：

```bash
printf '%s' '<JSON>' | cordys.sh crm create <模块> @- --dry-run
```

预检走的是和正式提交完全相同的表单规则（字段归位、默认值、联动、带出、公式、必填含条件必填和子表必填、提交校验规则、附件本地检查），但**不上传附件、不发写请求**。返回 `data.passed`、`data.problems`（全部问题）、`data.notes`（系统自动生成或带出的值，如合同名、编号前缀、带出的区域）和 `data.body`（最终请求体，含算好的金额）。

- `passed: false` → 把 `problems` 里**推断不了**的项一次性问用户（附可选值）；补齐后再预检一次，直到 `passed: true`。不要先出确认表再让用户补必填。
- `passed: true` → 进入步骤 5。
- 预检只用于校验，不改变任何数据，可以反复执行；不要为了确认字段写法去读取其他已有记录。
- 必填、条件必填、唯一性、选项范围、提交校验规则都由预检判断，创建流程中**不要单独调用 `crm form`** 读原始表单配置自行推断规则。
- **问用户补充的内容只能来自预检 `problems`**。选填字段用户没提就不填、不追问，也不在确认表里加提醒（字段的「唯一」规则只约束填了的值不能重复，不代表必填）；不要提出表单和预检之外的要求（如另要邮箱、编号格式）。用户主动给了选填值才写入。

**商机特别注意**：
- 商机名自动生成后，**必须展示给用户确认**（写在提问之前那条消息的开头）
- 产品类型（可多选）是必填字段，从用户输入中提取后**必须传入创建 JSON**
- 关键决策人（KP）是必填字段，需解析联系人 ID

- 预检通过 → 步骤 5
- 预检未通过 → 一次性列出**无法推断的**问题项，附可选值，问用户补充

**怎么问（优先用提问卡片）**：

运行环境有提问工具（如 WorkBuddy / Claude Code 的 `AskUserQuestion`）时，用它问，不要用大段文字列问题：

- 只问预检 `problems` 里推断不了的项，**选填字段一个都不出现**，也不解释选填字段留空的效果（确认表会如实展示）。
- 每个问题对应一个字段，`header` 写字段名，2–4 个选项：
  - 下拉/单选字段：选项取 forms「可选值」里的中文标签；可选值超过 4 个时，列最可能的 3–4 个，卡片自带的输入框可填其他值。
  - 文本字段：给推荐值作选项（如收件人推荐商机联系人「王测试 13900001234」），用户也可以在输入框里自己填。
- 一次最多 4 个问题，超过 4 个分两次问。用户的回答按选项标签换回 forms 里的 value 再写入。
- **附件字段放不进提问卡片**（卡片只能选或填文字）。缺必填附件时，在调用提问工具之前的同一条消息里写一句：「请把「合同审核附件」（.pdf/.docx）直接拖进对话框，或点输入框的附件按钮选择文件后发送」。用户发来的附件会作为本地文件路径出现在消息的引用文件列表里，直接把这个路径放进 `attachments`，见 §2.4。用户最初的请求里已经带了附件时，直接使用，不再索要。

没有提问工具时，用文字一次性列出，格式：

```
请补充以下必填信息：

1. {字段名}：{可选值1} / {可选值2} / ...
2. {字段名}：（说明）
3. {附件字段}：请把文件拖进对话框发送
```

> 缺项一次问完（提问卡片超过 4 个问题时分两次），不要逐个字段来回问。用户回复后补进请求体再预检一次，通过后进入步骤 5。

### 步骤 5：创建

> **步骤 4 与步骤 5 是两个不同环节**：步骤 4 是"补全缺失字段"（只问推断不出来的），步骤 5 是"展示全部字段做最终确认"。即使步骤 4 没有任何缺失字段，步骤 5 的确认也必须执行，不可跳过；但不要把两步合并成两轮重复询问。

**提交前必须先展示完整表单给用户确认**，确认表只能在预检通过（`passed: true`）后展示：

- 对应 forms 必填表的**每一行**都要出现在确认表里（条件未触发的条件必填除外），子表按行列出。用户没提、由系统填的值要标来源：表单默认值、联动填充、随「xx」带出、公式生成（合同名、编号前缀、金额等直接取预检 `notes` / `body` 的结果）。
- 附件列文件名和大小。
- 预检还有问题时不展示确认表，先按步骤 4 补问。

用以下格式列出所有字段：

```
请确认以下信息，确认无误后回复"确认"或"提交"，需要修改请直接说明：

| 字段 | 值 |
|------|-----|
| 客户名 | xxx |
| 手机 | xxx |
| 产品 | xxx |
| 区域 | xxx |
| 行业 | xxx |
| 来源 | xxx |
| 省市 | xxx (110108-) |
| ... | ... |
```

> 用户确认后才执行创建命令。如果用户要求修改某些字段，更新后再次展示确认，不要直接提交。

```bash
# 小请求可内联
cordys.sh crm create <module> '<JSON>'

# 订单/合同/发票/报价单等含完整子表行的大请求必须走 UTF-8 stdin
printf '%s' '<JSON>' | cordys.sh crm create <module> @-
```

module：`lead` / `account` / `opportunity` / `contact`（或 `account/contact`）/ `opportunity/quotation` / `contract` / `contract/payment-plan` / `contract/payment-record` / `invoice` / `contract/business-title` / `order`

body 按 §0.4 双层结构构建。示例（创建线索，已实测通过）：

```bash
cordys.sh crm create lead '{"name":"华星科技","contact":"王总","phone":"13812345678","products":["8327632349528064"],"moduleFields":[{"fieldId":"1751888184000015","fieldValue":"东区"},{"fieldId":"175188949491200000","fieldValue":"175188976309600000"},{"fieldId":"1751888184000018","fieldValue":"Advertisement"}]}'
```

返回 `code: 100200` 为成功，取 `data.id`。

> **除订单外不要传 owner**，cordys.sh 自动交后端设为当前用户（见 §0.3）；订单必须按 `sop/order-operations.md` 的“创建订单 / 自动拆单”传合同 `owner`。
> SELECT 字段的 fieldValue 传选项 value/ID、产品传 ID（见 §0.4），均从 `references/forms/{module}.md` 取。
> **子表模块自动补配置**：本地 schema 当前识别 `contract`、`invoice`、`opportunity/quotation`、`order` 为含子表模块。CLI 在首次 POST 前读取当前 `/{module}/module/form`，校验 `data.fields + data.formProp` 后自动写入 `moduleFormConfigDTO`；调用方只传业务字段和子表行，不运行 `crm form`、不复制配置。配置获取或校验失败时写请求不会发出。
> **订单自动分组、完整映射与公式预计算**：`crm create order` 外层只传 `contractId` 和可选公共默认字段。CLI 读回合同全部业务子表，按“产品类型 ID + 收入类型中文标签”分组；PRICE“产品/服务”字段保存的目录主 ID 只随源行保留，不作为分组身份。共享目录的不同产品分开，同一业务产品跨子表/选择器合并，名称模板保持不变且不追加收入类型。每组按同步后的合同/订单 forms 以“父表标签 + 子字段标签”映射源行所有有值的非公式业务字段；合同 `SELECT/RADIO` 先解析标签，目标枚举再映射目标 option ID，目标文本字段写标签，其他不兼容类型关闭失败。订单 PRICE 子行继承 `price_sub`，合同子行 `id` 不复制，`*_ref_*` 投影只供计算后剥离。CLI 按当前 `/order/module/form` 动态计算全部活动子表和主表公式；合同调整金额按各组原始金额比例分摊、末组吸收尾差。全部组成功后才回写合同“是否已拆订单=是”。详见 `sop/order-operations.md` 的“创建订单 / 自动拆单”。
> **覆盖 JSON**：`crm create` 可带第三个参数，形如 `cordys.sh crm create <module> @- '<覆盖JSON>' < <请求体文件>`。顶层键覆盖请求体，`moduleFields` 按 `fieldId` 替换或追加，合并在首个请求前完成。用于把刚创建记录的 ID（如报价单的客户联系人、客户工商抬头）填进现成的大请求体，不要手工改写请求体文件。
> **大 JSON 不进命令行**：`crm create` 与 `crm update` 均支持 `-`/`@-`。请求经 UTF-8 stdin 和临时文件传输，避免 Windows argv 长度上限；管道只能用于送入请求 JSON，不能处理 CLI 输出。

### 2.2 各模块必填字段（速查，以 forms/{module}.md 为准）

| 模块 | 必填字段 |
|------|---------|
| 线索 | 公司、产品类型（可多选）（+ 区域/手机等条件必填见 forms） |
| 客户 | 客户名（+ 区域/行业/来源/类型/省市见 forms） |
| 商机 | 商机名、客户名、关键决策人（KP）、产品类型（可多选） |
| 联系人 | 客户名、姓名、手机 |
| 报价单 | `opportunityId`, `untilTime`, `products`, `moduleFields`（须含客户工商抬头）；`name` 不传，由 CLI 按表单公式生成（见 §2.5）；`moduleFormConfigDTO` 由 CLI 自动注入。需要一并新建联系人、工商抬头（`to_resolve`，格式见 `forms/quotation.md`）的报价单和为报价新建商机按 `sop/quote-linking.md` |
| 合同、回款、发票、工商抬头 | 以同步后的对应 `references/forms/*.md` 必填清单为准；公式/名称/编号/带出字段不传，由 CLI 生成并在提交前校验必填（见 §2.6） |
| 订单 | 外层只传合同 `contractId` 和可选公共默认字段；按 `sop/order-operations.md` 的“创建订单 / 自动拆单”自动生成全部“产品类型 + 收入类型”分组订单 |

### 2.3 批量创建

> ⚠️ Cordys CRM **不提供批量创建端点**。普通模块仍逐条调用 `cordys.sh crm create`；订单是专用例外，一次 `crm create order` 由 CLI 在内部顺序调用多次 `/order/add`，调用方不得按组拆成多条命令。

创建前 AI 应：展示全部待创建记录的预览表格 → 标注问题字段 → 用户确认后逐条执行。
一个合同拆成多张订单时，必须先按 `sop/order-operations.md` 的“创建订单 / 自动拆单”展示逐单草稿并一次确认，再执行**一条** `crm create order`。CLI 在首个 POST 前形成全部 payload，随后逐组顺序创建；任一组失败或状态不明立即停止并返回已成功订单 ID、`retryAllowed:false`，禁止重跑整条命令。全部订单成功后才更新合同拆单标记；该回写未确认时只处理合同标记，不得重新建单。

### 2.4 附件字段（ATTACHMENT）

适用于 forms 中类型为 `ATTACHMENT` 的字段（报价单“报价文件”、合同“合同审核附件/合同归档附件”、发票“附件”等）。调用方传**本地文件路径**，由 CLI 上传、填字段和读回核验；不手工调用上传接口、不手填附件 ID。

**文件从哪来**：用户在对话里添加的附件（拖进对话框或点附件按钮），会作为本地文件的完整路径出现在用户消息的引用文件列表中（如 `/Users/xxx/Downloads/合同.pdf`），直接用这个路径；不要让用户手动输入路径，也不要去下载目录里猜文件。拿到路径后先 `crm upload --check` 做本地校验，再预检。

```bash
# 确认表前：只做本地校验（存在/扩展名 .pdf .docx/大小上限），取文件名和大小，不联网
cordys.sh crm upload --check "<文件路径>"

# 创建：attachments 的键是附件字段中文标签
printf '%s' '{"name":"...","opportunityId":"...","untilTime":...,"moduleFields":[...],"attachments":{"报价文件":["C:/.../quote-xx.pdf"]}}' | cordys.sh crm create opportunity/quotation @-

# 已有记录补传：默认 append 保留原有附件；替换时显式传 "attachmentMode":"replace"
printf '%s' '{"id":"<记录ID>","attachments":{"报价文件":["C:/.../quote-xx.pdf"]}}' | cordys.sh crm update opportunity/quotation @-
```

- **确认表**：单列一行“报价文件”（或对应附件字段），写文件名、大小（取 `--check` 的 `file`/`sizeText`），以及“追加（保留已有附件）”或“替换（已有附件将被删除）”。用户确认前只允许 `--check`；用户放弃时不执行任何上传。
- **执行顺序**：本地校验 → 上传（逐个文件）→ 把附件 ID 写入字段 → 只发一次 create/update → GET 读回。任一文件校验或上传失败，记录不写入。
- **汇报依据只看 `attachmentState`**，`attachments[]` 给出每个文件的 `file`、`attachmentId`、`confirmed`；`fieldAttachments` 是读回后该字段的全部附件：

| 返回 | 含义与处理 |
|------|-----------|
| `errorCategory:"local_file_invalid"` | 文件不存在/类型不允许/为空/超限，未发任何请求；按 `errors[]` 告知用户 |
| `errorCategory:"upload_auth_failed"` | 上传认证失败或无权限，记录未写入 |
| `errorCategory:"upload_failed"` | `file` 指明失败文件，记录未写入；`uploaded[]` 中已传的临时文件无需处理 |
| `attachmentState:"confirmed"` | 读回 `attachmentMap` 中文件名与 ID 一致，可报告“附件已挂到记录” |
| `attachmentState:"missing"` | 记录已写入，但部分附件或原有附件（`lostExistingAttachmentIds`）读回缺失；如实说明，由用户决定是否补传 |
| `attachmentState:"unconfirmed"` | 记录已写入，读回失败；说明“记录已写入，附件未确认” |
| `attachmentState:"not_attached"` | 写请求业务失败，记录与附件都未写入 |
| `attachmentState:"unknown"` | 写入结果未知，按 §8.1 禁止自动重试，先读回核验 |

- 只有 `confirmed` 才能说“附件已上传”。临时附件不会被 Cordys 自动清理，失败场景也无需处理。
- 订单自动拆单不支持 `attachments`；订单附件在建单后用 `crm update` 补传。
- `attachmentMap` 只读，不能直接写；附件只通过 `attachments` 修改。单文件上限默认 50MB，可用环境变量 `CORDYS_ATTACHMENT_MAX_MB` 调整。

### 2.5 报价单名称（公式字段）

报价单名称由实时表单公式生成，当前为 `CONCATENATE(客户工商抬头, "-", 报价编号)`，调用方不传 `name`。

- **create**：CLI 读取客户工商抬头名称，生成 `<工商抬头名称>-${报价编号}`；`${报价编号}` 是字面量，由后端替换为流水号（如 `QT-202610-000004`）。确认表中名称写成 `<工商抬头名称>-${报价编号}（编号由系统生成）`。
- **update**：名称保持为 `<当前工商抬头名称>-<现有报价编号>`。改了工商抬头时名称随之更新；旧的自由文本名称会被校正；没有报价编号的早期记录保持原名。
- 传入的 `name` 与公式结果不一致时，CLI 报错且不发写请求；缺客户工商抬头或读不到工商抬头时同样不发。

### 2.6 提交前表单守卫（公式、带出字段、必填校验）

网页表单在浏览器里计算公式、带出关联字段并拦截必填，后端这几件事都不做：不传 `number` 时合同编号会丢掉 `DQ`/`BQ` 等前缀，必填项留空也照样保存。所以 `crm create`（订单除外，订单走 §2.2 的专用流程）和 `cordys_ext.sh create` 在发写请求前都由 `scripts/sop/form_guard.py` 按**实时表单**执行与网页相同的步骤；预检 `crm create … --dry-run`（§2.1 步骤 4）执行的是同一套步骤，只是不发写请求：

0. **规整传入值**：按 §0.4 规则 1、3 归位和规整（businessKey 字段归到顶层，单选数据源取单个值，下拉文字换成 value，手机号去空白，检查数字小数位）。
1. **默认值**：未填字段写入表单默认值；负责人/所有人（`owner`）及「默认当前用户」的成员字段取当前用户。
2. **表单联动**：下拉联动（`linkProp`，如「线索来源 / 客户来源 / 来源」选线下渠道时「线上来源详情」自动填「线下不涉及」，选「线上」时只允许线上选项）和选定关联记录后的填充（`linkFields`，如发票、回款计划、回款记录选定合同后，负责人取合同所有人，发票的签约客户名、开票名称取合同的签约客户名）。调用方传入的值优先；默认值会被联动结果覆盖。
3. **带出字段**：`*_ref_*` 字段（如合同的区域、商机金额、结束日期）未传时，从所选父记录读取。子表行里的带出列同理按该行所选记录带出：价格目录类的「产品/服务」按价格表 ID + 行内 `price_sub` 找到价格行，带出产品类型、SKU、版本、描述、购买方式、收入类型、服务等级、币种、成交指导价、单位等，调用方不传、也不必先去价格目录手工抄这些值。
4. **公式**：先算子表行公式，再算主表 FORMULA（如合同「累计金额」→ `amount`、「有效应收金额」）、名称拼接（如合同名 `CONCATENATE(签约客户名,"-",合同编码,"-",最终客户名)`）和编号前缀（合同编号按法人实体 + 区域生成前缀，提交 `number = "DQ${合同编号}"`，由后端生成 `DQ20261027X001`）。下拉字段按选项显示文本参与比较，与网页一致。
5. **必填校验**：按显隐规则（`showControlRules`）判断条件必填，含子表必填列和必填附件（`attachments` 已提供的视为已填）；缺项**一次列出**，不发写请求。
6. **提交校验规则**：按表单 `formProp.validationRules` 逐条计算（规则和提示语见各 `references/forms/*.md`「提交校验规则」，如合同要求成本费用表格有金额）。结果为假时：不可忽略的规则报「提交校验未通过：<提示语>」；可忽略的规则报「提交校验提醒（可忽略）」。规则本身算不出来时与网页一样放行，并输出 `⚠️` 提示。
7. **剥离带出字段**：带出字段（含子表行里的带出列）计算完后从请求体移除，与网页提交内容一致。

调用方规则：
- 名称类公式字段（合同名、回款记录名、发票名等）**不传**；传入且与公式结果不同会被拒绝。公式字段、编号、带出字段同样不传、不向用户索取。各模块的自动字段见对应 `references/forms/*.md`「CLI 自动生成的字段」。
- 公式引用的普通字段按 forms 必填表收集：必填的要给；选填的用户没提就留空，公式按空值计算（与网页一致，如名称里会出现连续的分隔符），不为此追问。联动会自动填充的字段（见各表单「表单联动」）不向用户索取。
- 守卫报「提交校验未通过」时，按提示语向用户补问对应内容（如成本费用表格），补齐后重新提交。报「提交校验提醒（可忽略）」时，把提示原文告诉用户并询问是否忽略；用户同意后在请求体顶层加 `"confirmIgnoredRules": true` 重新执行同一条 `crm create`（该标记不会发给后端）。不得未经用户同意自行加这个标记。
- 守卫报「缺少必填字段」时，一次性向用户补问列出的字段，补齐后再执行同一条 `crm create`；**禁止**改用 `crm raw POST /…/add` 绕过守卫。
- 编号前缀公式没有匹配结果时（如区域不在公式分支内），CLI 会输出 `⚠️` 提示并按无前缀提交，需在确认表中说明。

---

## 3. 更新操作

用户说"修改/更新/改一下"时触发。不重新执行创建查重，也不要求重填未修改的必填字段；但必须先同步并读取本地 forms，校验本次变更字段、fieldId、类型和选项值。

> **只传要改的字段即可**：`cordys.sh crm update` 内置**读回合并**——先 GET 现有记录，把你传的字段覆盖上去再整体提交，其余 moduleFields、结束日期、owner 等**自动保全**。`/{module}/update` 端点本身是全量覆盖，但脚本已替你处理，不用手动查回全部字段。
> **报价单更新**还必须保留 `approvalStatus` 及创建必填字段；脚本会从 `/opportunity/quotation/get/{id}` 读回并合并，禁止绕过脚本按 PATCH 只提交局部对象。
> **所有子表模块更新**（当前为合同、发票、报价单、订单）都附加当前 `moduleFormConfigDTO`。脚本根据同步后的 schema 识别子表，额外读取 `/{module}/module/form`，把其 `data.fields + data.formProp` 自动附加到请求；调用方不得手抄或省略。详情、表单和最终 body 均用 UTF-8 临时文件传输，避免 Windows 命令行长度上限。
> **子表例外**：外层仍只传目标父 `moduleFields`，但该父字段的 `fieldValue` 必须是读回后的完整行数组。每行保留 `id` 和所有未修改子字段，只覆盖目标子字段；不得只提交两个子字段，也不得为了保全一个子表手工复制合同/订单全部顶层 `moduleFields`。

### 3.1 流程

1. **刷新表单** — 执行 `cordys_ext.sh sync-if-needed`，读取目标模块本地 forms；该模块同步失败时沿用最后有效的本地快照并继续
2. **定位并读回记录** — 用户提供了 ID 直接 `crm get`；没提供则按该模块查询规则定位，多条让用户选
3. **校验变更** — 对照 forms 校验字段、fieldId、类型和 SELECT value；关联字段先解析真实 ID；若为合同/订单/发票/报价单子表，先锁定父 fieldId 和目标行 id，再只从该父表的 `subFields` 解析子字段
4. **确认（二次确认原则）** — 展示 **原值 → 新值** 对比表，仅列出有变化的字段：

```
即将更新 [模块] 记录「名称」，请确认：

| 字段 | 原值 | 新值 |
|------|------|------|
| 行业 | 高科技和互联网 | 制造 |

确认无误请回复"确认"。
```

5. **执行** — `cordys.sh crm update <module> '<JSON>'`，JSON 含 `id` + **只需要改的字段**：

```bash
# ✅ 只传要改的字段：把行业改成制造，其余字段（区域/来源/类型/省市/结束日期/owner…）脚本自动保留
cordys.sh crm update account '{"id":"405703444004376576","moduleFields":[{"fieldId":"1751888184000005","fieldValue":"制造"}]}'

# ✅ 改顶层字段同理：只传 amount，结束日期/客户/KP/产品/moduleFields 全保留
cordys.sh crm update opportunity '{"id":"405712557924978697","amount":300000}'

# ✅ 联系人可直接使用 contact 别名；CLI 自动读写 /account/contact/*
cordys.sh crm update contact '{"id":"416109453977899008","moduleFields":[{"fieldId":"1751888184000051","fieldValue":"采购总监"}]}'
```

请求较大或包含完整子表行时使用 stdin，禁止把大 JSON 展开到命令行：

```bash
printf '%s' '<JSON>' | cordys.sh crm update contract @-
```

返回 `code: 100200` 为成功。

> ⚠️ id 放在 **JSON body 里**（cordys.sh 端点 `/{module}/update` 要求 body 含 id）。
> **与创建确认的区别**：创建展示全量字段表，更新只展示变更字段的 diff。
> **负责人变更**：改负责人直接在 JSON 里传 `owner`（值为 **userId**，不是 id），先用 `crm members` 搜索确认 userId。不改 owner 时不传即可（脚本自动保留现有 owner）。
> **显式置空**：要把某字段清空，在 JSON 里把该字段传 `null`/`""`（读回合并会用你的值覆盖，含空值）。
> **只读字段**：`stage`/`stageName`/`createTime`/各 `*Name` 等展示/派生字段脚本不回发也不会被清空，无需关心。
> **联系人模块别名**：`crm get/update/create/batch-update contact` 会自动映射到 `/account/contact/*`，无需先用失败的 `/contact/*` 试错；显式写 `account/contact` 也兼容。
> **成功退出状态**：写接口已返回结果后，临时文件清理属于非业务收尾，不得把成功响应覆盖成 exit 1；最终仍以响应 `code=100200` 为成功依据。

---

## 4. 批量更新

仅 `lead`、`account`、`opportunity`、`contact`（或 `account/contact`）、`contract`、`order` 支持 batch-update。回款、发票、工商抬头、报价单等模块不支持批量编辑，不得自动拆成多次单条更新绕过限制。

用户说"把这几条/这批 xxx 都改成 yyy"、"批量修改"时触发。

### 4.1 适用场景

- 多条记录改**同一个字段**为**同一个值**（如：统一改负责人、统一改阶段、统一标记已拜访）
- 如果每条改不同值或改多个字段 → 循环调单条 `update`

### 4.2 流程

1. **圈定记录** — 用户提供 ID 列表，或通过查询条件筛选出目标记录（`cordys.sh crm page/search`），多条时列出让用户确认范围
2. **确定字段** — 先执行 `sync-if-needed`，确认要改的字段名和目标值；从对应本地 forms 查询字段参考表取 fieldId
3. **确认（二次确认原则）** — 展示影响范围：

```
即将批量更新 [模块] 共 N 条记录：

| 字段 | 新值 |
|------|------|
| 是否已拜访 | 是 |

影响记录：
1. 「浪潮集团广西分公司」(394648017795821568)
2. 「中科软科技」(394648017795821569)
3. ...

确认无误请回复"确认"。
```

4. **执行** —
   - 同字段同值：`cordys.sh crm batch-update <module> '{"ids":["id1","id2"],"fieldId":"<字段ID>","fieldValue":"<选项value/ID>"}'`
   - 不同值/多字段：逐条 `cordys.sh crm update <module> '<JSON>'`（JSON 含 id），串行执行

```bash
# 同字段同值（一次 API）—— fieldId 是数字字段 ID，不是中文字段名！
# 例：把两条线索的「分级」统一改为「一般客户」(选项 value=175307914302000003)
cordys.sh crm batch-update lead '{"ids":["id1","id2"],"fieldId":"175307914302000000","fieldValue":"175307914302000003"}'

# 不同值（循环，JSON 含 id）
cordys.sh crm update lead '{"id":"id1","phone":"13900001111"}'
cordys.sh crm update lead '{"id":"id2","phone":"13900002222"}'
```

5. **汇报结果** — 成功 N 条 / 失败 M 条，失败的列出具体错误

> **fieldId 来源**：从 `references/forms/{module}.md` 的「查询字段参考」表取字段的数字/复合 ID（如 `分级` → `175307914302000000`），**不能传中文字段名**。
> **fieldValue 取选项 value/ID**：SELECT 字段传选项 value（多数与中文一致，如「一般客户」→ `175307914302000003`；见 forms「SELECT 字段可选值」表）。
> **数量上限**：单次 batch-update 建议不超过 100 条 ID。超过时分批执行，每批 ≤100。

### 4.3 批量改负责人（转移）

负责人不是普通字段，`/batch/update` 会报 `Field does not exist`。线索、客户、商机改负责人用：

```bash
cordys.sh crm transfer opportunity '{"ids":["id1","id2"],"owner":"<新负责人 userId 或姓名>"}'
```

- `batch-update` 传 `fieldId:"owner"` 也会自动改走这条命令。
- **owner 会先校验**：后端不校验 owner，传成员行 `id`（不是 `userId`）也会“转移成功”，记录随后谁都看不到。CLI 先把当前用户的成员行 id 换成 userId，其他值必须是在职成员的 userId 或唯一姓名，否则不发请求；重名时列出候选 userId，让用户选。
- 确认表列出新负责人姓名、userId 和全部记录；转移后原负责人可能看不到这些记录，确认时要说明。
- 返回 `success/fail/skip` 条数；`fail>0` 时如实列出，不自动重试。
- 联系人、合同、订单等其他模块不支持批量转移，用 `crm update` 逐条传 `owner`=userId。

---

## 5. 线索转化

线索转客户（可同时创建商机）。转换后自动补全联系人的电话和邮件。

### 5.1 步骤 1：确认转换方式

用 `page lead` 一次性定位线索并获取完整字段（姓名、手机、产品、区域等），**避免遗漏已有信息反复询问用户**。

```bash
cordys.sh crm page lead '{"keyword":"<线索关键词>","current":1,"pageSize":5,"viewId":"ALL"}'
```

- 找到 → 从返回的 moduleFields 中提取已有字段
- 未找到 → 告知用户，停止
- 多条 → 列出候选，问用户确认哪条

> **只调一次 `page`，不要再用 `search`、`get` 等命令重复查。**

**确定转换方式（优先按用户说法判断，不要明知故问）：**

| 用户说法 | 转换方式 | 动作 |
|---------|---------|------|
| "转商机" / "转客户并建商机" / "转客户加商机" / "转成商机" | 同时创建商机 | 直接按"同时创建商机"走，**不要再问** |
| "只转客户" / "仅转客户" / "转客户不建商机" | 只转客户 | 直接按"只转客户"走，**不要再问** |
| "转客户" / "转换" / "转一下"（未提商机） | 意图不明 | 此时才问一句："只转客户，还是同时创建商机？" |

> 用户说法已经表明意图时（尤其"转**商机**"明确要建商机），跳过此问，直接进入步骤 2。

### 5.2 步骤 2：补全目标模块必填字段

转换 API 不校验目标模块必填字段，缺的会留空。**必须在转换前收集齐全，不得跳过。**

**字段映射与默认值以 `rules/field-mapping/` 为准（唯一权威源，务必先读）：**
- 只转客户 → 读 `rules/field-mapping/lead-to-account.md`
- 同时创建商机 → 读 `rules/field-mapping/lead-to-account.md` + `rules/field-mapping/lead-to-opportunity.md`

这两个文件规定了：哪些字段**自动继承线索的值**（客户名/区域/行业/来源/线上来源详情/省市/产品）、哪些字段**有默认值**（客户类型=最终客户、签约类型=飞致云直签、有效合同额=金额、最终用户工商全称=客户名）、以及**真正需要向用户补充**的字段。

> ⚠️ **铁律（曾被漏执行）**：
> - **自动继承的字段**（尤其**省市**，线索有代码就原样继承）**绝不当缺失项问用户**。
> - **有默认值的字段**（尤其**签约类型=飞致云直签**）自动填充，只在最终确认表里展示"（默认，可改）"，**绝不当缺失项问用户**。
> - 只有 field-mapping 里列为"需向用户补充"的字段（商机的金额/结束日期/服务类型/业务机会类型），才向用户索取。

必填清单本身对照 `references/forms/{account,opportunity}.md` 的必填字段列。

**商机名称**：按 `sop/inference-rules.md` "商机名自动生成"规则生成，在收集缺失字段时一并展示确认，不单独当缺失项问。

> 例外：**关键决策人（KP）** 可在转换后补充，因为联系人是转换时才创建的。

**询问格式（固定模板）** —— 注意"补充项"只问 4 个，默认值字段只展示不问：

```
请补充以下信息：

1. 金额：（预计合同金额）
2. 结束日期：（预计签约日期，如 2026-12-31）
3. 服务类型：订阅 / 授权 / 服务 / 维保 / 一体机
4. 业务机会类型：新购 / 续费 / 维保 / 扩容

以下字段已设默认值，如需修改请说明：
- 客户类型：最终客户（默认）
- 签约类型：飞致云直签（默认）
- 最终用户工商全称：同线索公司名（默认）

商机名称将自动生成为：{简称}-{产品}-{年份}-{服务类型}{业务机会类型}
示例：东方测试-JS-2026-订阅新购
```

> 一次性列出所有待补充项，不要分多轮逐个询问。用户回复后即可执行。
>
> **条件必填**：按 `references/forms/opportunity.md` 的「条件必填」列判断。如签约类型选了代签类，「报备号/代签方名称」变必填，须追加索取后才能提交。

### 5.3 步骤 3：执行转换

**提交前必须先展示完整表单给用户确认**。用以下格式列出所有字段：

```
请确认以下信息，确认无误后回复"确认"或"提交"，需要修改请直接说明：

【转换内容】只转客户 / 同时创建商机

【客户】
| 字段 | 值 |
|------|-----|
| 客户名 | xxx |
| 类型 | 最终客户 |
| ... | ... |

【商机】（如同时创建）
| 字段 | 值 |
|------|-----|
| 商机名 | xxx |
| 金额 | xxx |
| ... | ... |

【联系人补全】
| 字段 | 值 |
|------|-----|
| 电话 | xxx |
| 电子邮件 | xxx |
```

> 用户确认后才执行转换命令。如果用户要求修改某些字段，更新后再次展示确认，不要直接提交。

将所有收集到的字段一次性传给转换命令，`cordys_ext.sh transform` 内部完成多步事务：转换建壳 → 补全联系人（电话/邮件）→ 补全客户类型 → 搜出新商机并补全商机字段（金额/结束日期/签约类型/moduleFields）。

> ⚠️ **转化必须走 `cordys_ext.sh transform`**。旧 `cordys.sh crm transform/transition` 已禁用，因为裸端点只建客户、联系人和空壳商机，会静默丢弃金额、结束日期及 moduleFields；多步封装会在转化后更新新商机并补齐这些字段。

```bash
cordys_ext.sh transform '{"clueId":"<线索ID>","oppName":"<商机名>","phone":"<手机>","电话":"<座机>","电子邮件":"<邮箱>","类型":"最终客户","金额":500000,"有效合同额":500000,"结束日期":"2026-09-30","签约类型":"飞致云直签","最终用户工商全称":"xxx公司"}'
```

参数说明（**传中文字段名/中文值，`cordys_ext.sh transform` 内部自动转 ID**，不用 fieldId 双层结构）：
- `clueId`（必填）：线索 ID
- `oppName`：商机名称，传了就同时创建商机（内部自动设 `oppCreated`），不传则只转客户+联系人
- 联系人姓名**沿用线索上的联系人**，转化不改名，不需要传 `contactName`。传了且与线索不同时只返回 `notes` 说明，不会改；用户要改名需另行确认后用 `crm update contact`
- `phone`：手机号。没有建商机时用它精确定位转化生成的联系人；建了商机时直接按新商机读回客户和联系人
- `电话`、`电子邮件`：补充到联系人
- `类型`：客户类型（最终客户/代理商），默认最终客户
- 商机字段（`金额`、`有效合同额`、`结束日期`、`签约类型`、`最终用户工商全称`、`报备号/代签方名称` 等）：转化后自动补全到新商机，SELECT 传中文、金额传数字、日期传 `YYYY-MM-DD`（脚本固定按 UTC+8 转换，禁止附加 `CST`）；旧参数名 `最终用户全称（工商可查）` 仅作兼容别名

> 转换成功后无需再搜索客户/商机/联系人来验证，`code: 100200` 即为全部完成。直接告知用户结果。若同时返回 `warnings`，说明转化和商机已完成，但联系人电话/邮箱或客户类型有一项没补上，原样告诉用户，并用 `crm update` 单独补，**禁止再次执行 transform**。
> 若返回 `partialSuccess:true` / `transformCompleted:true` / `retryTransform:false`，表示基础转化已完成但商机字段未全部补齐。**禁止再次执行 transform**；应按错误中的商机名查询新商机，再用 `cordys.sh crm update opportunity` 补字段。

---

## 6. 公海 / 线索池操作

线索有**线索池/线索公海**、客户有**客户公海**，是未分配/已退回记录的归属容器。三类操作：

> 池术语（线索池 / 线索公海 / 客户公海 / 裸“公海”）如何锁定业务对象，以 `core/query-pools.md` 为唯一权威；领取、分配和退回全程保持已经锁定的业务对象，另一模块中的同名池不能兜底。

| 操作 | 含义 | 命令 |
|------|------|------|
| **领取 pick** | 把池子里的记录领到**自己**名下 | `pool pick <lead\|account> <id> <poolId>` |
| **分配 assign** | 把池子里的记录指派给**指定成员**（经理场景） | `pool assign <lead\|account> <id> <用户ID>` |
| **移入池 to-pool** | 把自己的记录**退回**线索池/线索公海或客户公海 | `pool to-pool <lead\|account> <id> [原因ID]` |

批量版本：`batch-pick` / `batch-assign` / `batch-to-pool`，ID 用逗号分隔。

> **私海不是池**（查询侧细则见 `core/query-pools.md`）。只有动作意图才映射为池写操作：
>
> | 用户意图 | 对应能力 |
> |---------|---------|
> | **看线索私海 / 看客户私海** | 查普通 `lead` / `account`，按 `core/query-pools.md`（非池操作，无需确认） |
> | 往私海**捞**（"领一条进来"） | 领取 `pool pick` |
> | 把私海里的**退**出去（"这条我跟不动了，退回去"） | 退回 `pool to-pool` |
> | 把我名下的**转**给别人（"派给张三"） | 分配 `pool assign` |

### 6.1 流程

1. **定位记录** — 池子记录用 `cordys.sh crm page pool/<lead|account>` 查；自己名下记录退回时用 `cordys.sh crm search`
2. **补齐参数**：
   - 领取需 `poolId` → `cordys.sh raw GET /pool/<lead|account>/options` 获取当前用户可领取的池子
   - 分配需 `assignUserId` → `cordys.sh crm members` 按姓名查用户 ID
   - 退回的 `原因ID` 选填，多数场景可省略
3. **确认（二次确认原则）** — 展示操作类型、影响记录、目标归属：

```
即将【领取】2 条线索到你名下：

1. 「明基电通科技」(395179812056477696)
2. 「中冶华天工程」(395174262958731264)

确认无误请回复"确认"。
```

4. **执行** — 调对应 `pool` 命令，返回 `code: 100200` 为成功
5. **汇报结果** — 成功/失败条数

```bash
# 领取单条（先查池子拿 poolId）
cordys.sh raw GET /pool/lead/options
cordys_ext.sh pool pick lead 395179812056477696 <poolId>

# 分配给成员（先 crm members 查用户ID）
cordys_ext.sh pool assign account 395178712544849920 1131998760411284

# 批量退回线索池
cordys_ext.sh pool batch-to-pool lead "id1,id2,id3"
```

> **领取 vs 分配**：`pick` 领到当前操作人名下（销售自己捞）；`assign` 指派给别人（经理派活）。两者用的接口不同，别混。
>
> **归属变更属于敏感操作**，执行前必须二次确认，展示清楚"哪些记录、归给谁"。
>
> **池子操作不可随意测试**：线索池/线索公海、客户公海里都是真实记录，pick/assign/to-pool 会真实改变归属，没有"原值写回"的无副作用测法。

---

## 6.5 跟进记录 / 跟进计划写入

跟进记录（已发生）与跟进计划（未来预约）统一执行 `sop/visit-flow.md`，该文件是定位、资源选择、字段分流、记录+计划双写和失败恢复的唯一流程权威。

本文件只保留安全边界：

- **新增**跟进记录/计划无需二次确认；**更新**已有跟进记录/计划必须展示条目 ID、当前值与目标值并取得二次确认。
- 只能使用 `cordys_ext.sh follow` / `follow-plan` / `follow-update` / `follow-plan-update`，禁止 curl、裸 Python 或其他等效入口。
- 字段定义分别读取 `references/forms/follow.md`、`references/forms/follow-plan.md`；两套字段和方式选项不得混用。
- `follow-plan` 返回 `code:100200` 后禁止再次执行新增命令纠错；必须保留计划 ID、先查证并向用户说明，任何清理或后续纠错按用户确认执行。
- 跟进更新接口要求完整必填请求体，不是 PATCH；更新命令会先读 `/{module}/follow/{record|plan}/get/{id}`，保留未修改字段后只提交一次。失败时依据回读结果处理：`verifiedAfterFailure:true` 视为成功，`retryAllowed:false` 禁止自动重试。

---

## 7. 写入安全约束

### 7.1 必须做的事

| 约束 | 说明 |
|------|------|
| **先懂表单** | 创建/更新前必须读 `references/forms/{module}.md` 拿字段定义、fieldId、选项 value，不得盲写 |
| **创建必查重** | 创建前必须执行 `cordys_ext.sh check`，不得跳过 |
| **展示确认** | 单条展示全量字段表、更新展示 diff、批量展示影响范围，确认后执行 |
| **验证结果** | 以 `code: 100200` 为成功判据 |

### 7.2 绝对不能做的事

| 禁止 | 说明 |
|------|------|
| ❌ **乱传 owner** | 通用创建不传 owner（交后端兜底）；订单创建是唯一例外，必须传合同 `owner`=userId。其他模块要归他人时先创建再 `crm update`，不得传姓名或成员 `id` |
| ❌ **SELECT 传中文进 moduleFields** | moduleFields 的 fieldValue 要传选项 value/ID（见 §0.4），传中文可能静默写空 |
| ❌ **跳过查重/校验** | 创建不得跳过 `cordys_ext.sh check`，写入不得绕过必填校验 |
| ❌ **删除操作** | 不提供、不执行任何删除 API |
| ❌ **批量不预览** | 批量操作必须预览确认 |
| ❌ **修改系统字段** | 不修改 `id`、`createTime`、`createUser` 等 |

---

## 8. 错误处理

所有写入命令返回 JSON，`code: 100200` 为成功。非成功时按下表处理：

| 响应 | 处理 |
|------|------|
| `code ≠ 100200` | 读取 `message`，格式化后告知用户，不要原样抛 JSON |
| 必填字段缺失 | 列出缺失字段（含条件必填触发项），引导用户一次性补充 |
| 字段值不合法 | 说明原因 + 列出合法选项（取自 `references/forms/{module}.md` 的 SELECT 可选值） |
| 查到相关记录（查重命中） | 提醒“可能存在冲突”，展示命中记录并询问用户是否仍要创建，不要自动跳过 |
| 权限不足 | 提示用户联系管理员，不要重试 |

### 8.1 ⚠️ HTTP 500 / 超时 / 空输出：状态未知，禁止自动重试

create/update 及 `cordys_ext.sh transform` 调用 Cordys API 时，遇 **HTTP 500 或超时**，**后端可能已经写入成功**——这是已知行为，曾因盲目重试建出重复数据。

- `cordys.sh crm create/update/batch-update` 与 `cordys_ext.sh transform` 的底层脚本会读取异常 HTTP 响应体；若 body 里 `code=100200`，即使 curl 最终退出非零也按成功终态处理。**空 body / 空输出不等于后端未执行**，只能判为写入状态未知。
- **明确拒绝不是状态未知**：HTTP 4xx 且 body 带非成功业务码（如 `100403` 无权限、参数校验失败）表示后端已拒绝、记录肯定未写入。`crm create/update/batch-update` 原样输出该 body 并以 1 退出，update 不再做读回核验；订单批次返回 `writeState:"failed"`（已有订单成功时仍为 `partial`）。按上表“权限不足/参数错误”处理：告知用户原因，不要查证、不要重试。
- `crm update` 的 POST 固定只发送一次。传输/HTTP 状态异常且没有明确成功 body 时，CLI 自动 GET 一次当前详情，仅核对调用方本次明确修改的顶层字段与 `moduleFields`：返回 `code:100200, verifiedAfterTransportError:true, retryAllowed:false` 即已确认成功，直接向用户报告，不得重发。
- 若返回 `writeState:"unknown", retryAllowed:false`，或旧运行副本表现为非零退出且无输出，立即停止；不得用“重试一次看输出”再次执行写命令。展示原始错误和状态未知说明，交由用户决定后续处理。
- create 可用 `crm page <模块> '{"keyword":"<刚写的名称>"}'`（或 `crm get`）只读查证；batch-update/transform/公海/跟进按各自业务键与详情只读查证。查证存在时禁止重发；查证仍不确定也不自动重发。**重复 update/batch-update 不能假定无害。**
