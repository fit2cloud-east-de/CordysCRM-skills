# ✅ 审批操作

用户提到待审批、批一下、驳回、提审、审批进度时读本文件。端点、请求体和响应字段的完整参考见 `core/cli-reference.md` §4。

## 1. 意图 → 命令

| 用户说 | 映射命令 | 副作用 |
|--------|---------|--------|
| 我的待审批、看看谁需要我批 | `approval todo pending` | 只读 |
| 我处理过的审批 | `approval todo processed` | 只读 |
| 我发起的 | `approval todo initiated` | 只读 |
| 抄送我的 | `approval todo cc` | 只读 |
| 有多少待审批 | `approval todo count` | 只读 |
| 审批进度 | `approval resource detail <resourceId>` | 只读 |
| 审批流设置 | `approval flow list` | 只读 |
| 同意/通过这个审批 | `approval action approve` + 任务四元组 + `comment` | **写，需确认** |
| 驳回/拒绝 | `approval action reject` + 任务四元组 + `comment` | **写，需确认** |
| 退回/打回 | `approval action back` + 任务四元组 + `returnToNodeId` | **写，需确认** |
| 加签 | `approval action sign` + 任务四元组 + `signApprover` | **写，需确认** |
| 撤回自己已处理的审批 | `approval action revoke` + `id`（任务 ID，仅该任务审批人可撤回） | **写，需确认** |
| 批量同意 / 批量驳回 | `approval action batch-approve` / `batch-reject` + `ids`（任务 ID 数组） | **写，需确认** |
| 提交审批/提审 | `approval resource push` + `resourceId` + `formKey` | **写，需确认** |
| 撤销审批（发起人撤回整条申请） | `approval resource revoke` + `resourceId` + `formKey` | **写，需确认** |

### 1.1 写操作参数从哪里取

审批写操作**不接受 `resourceId` 直接审批**，后端按任务定位。先只读 `approval resource detail <resourceId>`，再取：

| 参数 | 取值 |
|---|---|
| `instanceId` | `data.id`（审批实例 ID） |
| `nodeId` | `data.currentNodeId` |
| `id` | 当前节点 `nodes[].taskNodes[]` 中 `approverId` = 本人 userId 且 `approvalStatus=APPROVING` 的 `taskId` |
| `approverId` | 本人 userId |
| `formKey` | 资源类型小写：`contract` / `quotation` / `invoice` / `order` |

以上四个（`instanceId`、`nodeId`、`id`、`approverId`）合称“任务四元组”。找不到本人的 `APPROVING` 任务时说明当前不轮到本人审批，不得用他人的任务 ID。合同新建后状态为 `PENDING`（未提审），需 `resource push` 才进入 `APPROVING`。

## 2. 二次确认（强制）

审批动作不可逆，与创建/修改同等对待：执行任何 `approval action *`、`approval resource push/revoke` 前，必须展示 **审批对象（名称、类型、发起人、当前节点）+ 将执行的动作 + 意见/备注**，用户回复「确认」或「提交」后才调用。批量操作必须逐条列出 `ids` 对应的审批记录。`approval flow add/update/enable/disable` 修改审批流配置，同样需确认。高管角色只读，不执行审批写操作。

## 3. 代办 JSON 结构

和 CRM page 参数结构一致，额外多一个可选字段 `resourceType`：`ALL` / `QUOTATION` / `CONTRACT` / `ORDER` / `INVOICE`。

```bash
cordys.sh crm approval todo pending '{"current":1,"pageSize":30,"resourceType":"CONTRACT"}'
cordys.sh crm approval todo count
cordys.sh crm approval resource detail RESOURCE_ID      # 先取任务四元组
cordys.sh crm approval action approve '{"instanceId":"<data.id>","nodeId":"<currentNodeId>","id":"<taskId>","approverId":"<本人userId>","comment":"同意"}'
cordys.sh crm approval resource push '{"resourceId":"<合同ID>","formKey":"contract"}'
```

## 4. 预警触发

审批相关预警规则见 `core/risk-engine.md` §5：在用户查看审批列表、审批详情，或经理/财务首次询问团队/财务概览时扫描；不在每次对话开始时自动调用 `approval todo count`。
