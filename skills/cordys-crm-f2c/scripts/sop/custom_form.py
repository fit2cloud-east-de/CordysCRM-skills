"""自定义表单数据的查、建、改（/custom-form/*）。

自定义表单的个数、字段、选项随时会被管理员改，而且每个账号能看到的表单不同，所以这里
**不读本地 references/forms，也不缓存**：每条命令都现查表单列表和表单定义。

- 表单用名称或 ID 指定；名称必须在当前账号可见的启用表单里唯一完全一致。
- 写入时字段用中文标签（或字段 ID），下拉写选项文字，成员写姓名或 userId，数据源写记录名称
  或 ID，日期写 ``YYYY-MM-DD``；CLI 按实时表单翻译成 ID，对不上就报错、不发请求。
- 新建复用 form_guard 的网页规则（默认值、带出、公式、必填、提交校验）。
- 修改接口是全量覆盖（实测只传一个字段会清空其他字段），所以先读回、合并后整条提交；
  与 ``crm update`` 一致，不重算公式。
- 附件复用 attachment_upload：上传临时文件 → 写附件 ID → 读回 attachmentMap 确认。
- 每个写请求只发一次，不自动重试；不支持删除和表单设计（建表、改字段、启停）。
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import attachment_upload as au
import form_guard as fg
from order_batch import OrderBatchError, UrllibTransport
from owner_transfer import TransferError, resolve_owner
from payload_io import PayloadTransportError, is_definitive_rejection, read_utf8

UTC8 = timezone(timedelta(hours=8))
SUCCESS = "100200"
DATA_PATH = "custom-form/data"
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
# 不承载用户输入、不能直接写的字段类型。
READ_ONLY_TYPES = {"FORMULA", "SERIAL_NUMBER", "DIVIDER"}
DATE_TYPES = {"DATE_TIME", "DATE"}
OPTION_TYPES = fg.SINGLE_OPTION_TYPES | fg.MULTI_OPTION_TYPES
MULTI_TYPES = fg.MULTI_OPTION_TYPES | {"DATA_SOURCE_MULTIPLE", "MEMBER_MULTIPLE", "DEPARTMENT_MULTIPLE"}
# 读回记录里只读/展示/审批字段：合并提交时不回发。
UPDATE_DENY = {
    "attachmentMap", "optionMap", "ownerName", "departmentName", "departmentId", "organizationId",
    "createUser", "updateUser", "createUserName", "updateUserName", "createTime", "updateTime",
    "approvalStatus", "approved", "firstApproved", "submitterId", "isAdmin",
}
# 审批状态是系统字段（不在表单 fields 里）；取值与网页「审批状态」一致。
APPROVAL_LABELS = {
    "APPROVED": "已通过", "APPROVING": "审批中", "UNAPPROVED": "已驳回", "REVOKED": "已撤销",
    "PENDING": "待提审", "NONE": "未走审批",
}
# 口语说法 → 取值；“待审批”有歧义（待提审 / 审批中），不收，报错时列出可选值。
APPROVAL_ALIASES = {
    "通过": "APPROVED", "审批通过": "APPROVED", "已审批通过": "APPROVED", "已审批": "APPROVED",
    "驳回": "UNAPPROVED", "审批驳回": "UNAPPROVED", "已拒绝": "UNAPPROVED", "撤销": "REVOKED",
    "未提审": "PENDING", "无需审批": "NONE", "无": "NONE",
}
APPROVAL_FIELD = {"id": "approvalStatus", "name": "审批状态", "type": "SELECT",
                  "options": [{"label": label, "value": value} for value, label in APPROVAL_LABELS.items()]}
# 表单里没有、但可以作为查询条件的系统字段。
SYSTEM_CONDITION_FIELDS = {
    "createTime": "DATE_TIME", "updateTime": "DATE_TIME", "createUser": "MEMBER",
    "updateUser": "MEMBER", "departmentId": "DEPARTMENT", "approvalStatus": "SELECT",
}
SYSTEM_LABELS = {"创建时间": "createTime", "更新时间": "updateTime", "创建人": "createUser",
                 "更新人": "updateUser", "部门": "departmentId", "审批状态": "approvalStatus"}
# readable() 里固定输出、不来自表单字段的列（fields 投影可用）。
SYSTEM_OUTPUT_LABELS = ("名称", "负责人", "部门", "创建时间", "更新时间", "审批状态")
ID_PATTERN = re.compile(r"^\d{15,}$")
DATE_ONLY = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")
# "all":true 时最多取这么多条，超出明确标为不完整。
MAX_ALL_RECORDS = 5000
# 按名称包含匹配数据源记录时，最多接受这么多条。
MAX_SOURCE_MATCHES = 100


class CustomFormError(RuntimeError):
    """请求不符合实时表单或接口报错；写命令抛出时未发送写请求。"""


# ── 接口 ──────────────────────────────────────────────────────────────
class Api:
    def __init__(self, transport) -> None:
        self.transport = transport
        headers = getattr(transport, "headers", None)
        if isinstance(headers, dict):
            # 标准模块的表单定义按语言返回字段名；不带时是英文。
            headers.setdefault("Accept-Language", "zh-CN")

    def _data(self, result, context: str):
        try:
            value = json.loads(result.text or "")
        except (TypeError, ValueError):
            value = None
        if not isinstance(value, dict) or str(value.get("code")) != SUCCESS:
            detail = value.get("message") if isinstance(value, dict) else None
            raise CustomFormError(f"{context}失败：{detail or result.transport_error or '响应无效'}")
        return value.get("data")

    def get(self, path: str, context: str):
        return self._data(self.transport.request("GET", path), context)

    def post(self, path: str, body: dict, context: str):
        return self._data(self.transport.request("POST", path, body), context)

    def text_get(self, path: str) -> str:
        return self.transport.request("GET", path).text

    def text_post(self, path: str, body: dict) -> str:
        return self.transport.request("POST", path, body).text


def _field_id(field: dict) -> str:
    return str(field.get("id") or "")


def _label(field: dict) -> str:
    return str(field.get("name") or field.get("label") or _field_id(field))


def _required(field: dict) -> bool:
    return any(isinstance(r, dict) and r.get("key") == "required" for r in field.get("rules") or [])


def _children(field: dict) -> list[dict]:
    sub = field.get("subFields")
    if isinstance(sub, dict):
        sub = list(sub.values())
    return [c for c in sub or [] if isinstance(c, dict)]


def _is_ref(field: dict) -> bool:
    """随关联记录带出的显示字段（``X_ref_Y`` 或配置了 resourceFieldId），不能直接写。"""
    return "_ref_" in _field_id(field) or bool(field.get("resourceFieldId"))


def _empty(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


# ── 表单 ──────────────────────────────────────────────────────────────
def list_forms(api: Api) -> list[dict]:
    data = api.get("/custom-form/list", "读取自定义表单列表")
    return [f for f in data or [] if isinstance(f, dict) and f.get("enable", True)]


def resolve_form(api: Api, ref: str, forms: list[dict] | None = None) -> dict:
    ref = str(ref or "").strip()
    if not ref:
        raise CustomFormError("缺少表单：请传自定义表单名称或 ID（先用 crm custom forms 查看）")
    forms = list_forms(api) if forms is None else forms
    by_id = [f for f in forms if str(f.get("id")) == ref]
    named = by_id or [f for f in forms if str(f.get("name") or "") == ref]
    if len(named) == 1:
        return named[0]
    visible = "、".join(str(f.get("name")) for f in forms) or "（无）"
    if named:
        ids = "、".join(str(f.get("id")) for f in named)
        raise CustomFormError(f"有 {len(named)} 张表单叫「{ref}」（ID：{ids}），请改传表单 ID")
    raise CustomFormError(f"当前账号看不到启用的自定义表单「{ref}」；可见表单：{visible}")


class Form:
    def __init__(self, meta: dict, data: dict, forms: list[dict]) -> None:
        self.meta = meta
        self.id = str(meta.get("id"))
        self.name = str(meta.get("name") or "")
        self.data = data
        self.fields = [f for f in data.get("fields") or [] if isinstance(f, dict)]
        self.by_id: dict[str, dict] = {}
        for field in self.fields:
            self.by_id[_field_id(field)] = field
            for child in _children(field):
                self.by_id[_field_id(child)] = child
        self.forms = forms
        self.form_names = {str(f.get("id")): str(f.get("name") or "") for f in forms}

    @property
    def can_create(self) -> bool:
        return self.meta.get("hasCreateDataPermission") is not False

    def inputs(self) -> list[dict]:
        return [f for f in self.fields if f.get("type") != "DIVIDER"]

    def lookup(self, key: str, fields: list[dict] | None = None, where: str = "") -> dict:
        """按字段 ID、businessKey 或中文标签找字段；标签重名时要求改传 ID。"""
        pool = self.inputs() if fields is None else fields
        key = str(key)
        for field in pool:
            if key == _field_id(field) or (field.get("businessKey") and key == field.get("businessKey")):
                return field
        named = [f for f in pool if _label(f) == key]
        if len(named) == 1:
            return named[0]
        scope = where or f"表单「{self.name}」"
        if named:
            ids = "、".join(_field_id(f) for f in named)
            raise CustomFormError(f"{scope}有 {len(named)} 个字段叫「{key}」（ID：{ids}），请改传字段 ID")
        labels = "、".join(_label(f) for f in pool)
        raise CustomFormError(f"{scope}没有字段「{key}」；可用字段：{labels}")

    def source_label(self, field: dict) -> str:
        source = str(field.get("dataSourceType") or "")
        if fg.is_custom_form_source(source):
            return f"自定义表单「{self.form_names.get(source) or source}」"
        return fg.DATA_SOURCE_LABELS.get(source, source)


def load_form(api: Api, ref: str) -> Form:
    forms = list_forms(api)
    meta = resolve_form(api, ref, forms)
    data = api.get(f"/custom-form/get/{meta['id']}", f"读取表单「{meta.get('name')}」的字段")
    if not isinstance(data, dict) or not isinstance(data.get("fields"), list):
        raise CustomFormError(f"表单「{meta.get('name')}」的定义缺少 fields")
    return Form(meta, data, forms)


def describe_field(form: Form, field: dict) -> dict:
    ftype = str(field.get("type") or "")
    item = {"label": _label(field), "fieldId": _field_id(field), "type": ftype}
    if field.get("businessKey"):
        item["key"] = field["businessKey"]
    if _required(field):
        item["required"] = True
    if ftype in READ_ONLY_TYPES or _is_ref(field):
        item["readOnly"] = True
        if _is_ref(field):
            parent = form.by_id.get(_field_id(field).split("_ref_")[0])
            item["note"] = f"随「{_label(parent)}」带出" if parent else "随关联记录带出"
        elif ftype == "FORMULA":
            item["note"] = "公式，新建时自动计算"
        elif ftype == "SERIAL_NUMBER":
            item["note"] = "编号，后端生成"
    elif fg._formula_kind(field) == "default":
        item["formulaDefault"] = True
        item["note"] = "由表单公式自动生成，新建时不用传（传了不一致会被拦下）"
    options = [str(o.get("label")) for o in field.get("options") or [] if isinstance(o, dict)]
    if options:
        item["options"] = options
    if ftype in fg.DATA_SOURCE_TYPES:
        item["dataSource"] = form.source_label(field)
    if ftype == "ATTACHMENT":
        item["note"] = '用 attachments 传本地文件路径：{"attachments":{"' + _label(field) + '":["文件路径"]}}'
    children = _children(field)
    if children:
        item["children"] = [describe_field(form, c) for c in children]
    return item


# ── 值翻译（写入、查询条件共用）──────────────────────────────────────
def _parse_date(value, where: str):
    if isinstance(value, bool):
        raise CustomFormError(f"{where}要传日期，收到「{value}」")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit() and len(text) != 8:
        return int(text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d", "%Y%m%d"):
        try:
            moment = datetime.strptime(text, fmt).replace(tzinfo=UTC8)
        except ValueError:
            continue
        return int(moment.timestamp() * 1000)
    raise CustomFormError(f"{where}要传日期（如 2026-11-26），收到「{value}」")


class Translator:
    """把调用方给的中文值换成接口要的 ID；结果按 (类型, 值) 缓存，同一条命令内不重复查。"""

    def __init__(self, api: Api, form: Form) -> None:
        self.api = api
        self.form = form
        self.cache: dict[tuple, str] = {}
        self.notes: list[str] = []

    def member(self, value, where: str) -> str:
        text = str(value.get("id") if isinstance(value, dict) else value).strip()
        key = ("member", text)
        if key not in self.cache:
            try:
                self.cache[key] = resolve_owner(self.api.transport, text)[0]
            except (TransferError, OrderBatchError) as exc:
                raise CustomFormError(f"{where}：{exc}") from exc
        return self.cache[key]

    def _search(self, field: dict, text: str, where: str) -> tuple[list[dict], int]:
        """在数据源指向的表里按关键词查（只查当前账号能看到的）。返回 (记录, 命中总数)。"""
        source = str(field.get("dataSourceType") or "")
        target = self.form.source_label(field)
        query = {"current": 1, "pageSize": MAX_SOURCE_MATCHES, "keyword": text, "sort": {}, "viewId": "ALL",
                 "filters": [], "combineSearch": {"searchMode": "AND", "conditions": []}}
        if fg.is_custom_form_source(source):
            data = self.api.post("/custom-form/data/page", {**query, "customFormId": source}, f"在{target}里查「{text}」")
        elif source in fg.DATA_SOURCE_MODULES:
            module = fg.DATA_SOURCE_MODULES[source]
            data = self.api.post(f"/{module}/page", query, f"在{target}里查「{text}」")
        else:
            raise CustomFormError(f"{where}指向{target}，CLI 不能按名称查，请传记录 ID")
        rows = [r for r in (data or {}).get("list") or [] if isinstance(r, dict)]
        try:
            total = int((data or {}).get("total") or len(rows))
        except (TypeError, ValueError):
            total = len(rows)
        return rows, total

    def record_matches(self, field: dict, value, where: str) -> list[str]:
        """查询条件用：名称完全一致优先；没有就按“名称包含”匹配（如只给纯公司名），并记进 notes。"""
        text = str(value.get("id") if isinstance(value, dict) else value).strip()
        if ID_PATTERN.match(text):
            return [text]
        target = self.form.source_label(field)
        rows, total = self._search(field, text, where)
        exact = [r for r in rows if str(r.get("name") or "").strip() == text]
        if exact:
            return [str(r["id"]) for r in exact]
        partial = [r for r in rows if text in str(r.get("name") or "")]
        if not partial:
            raise CustomFormError(f"{where}：在{target}里找不到名称是或包含「{text}」的记录（只查当前账号能看到的）")
        if total > len(rows):
            raise CustomFormError(f"{where}：{target}里名称含「{text}」的记录超过 {MAX_SOURCE_MATCHES} 条，请写更完整的名称")
        names = "、".join(str(r.get("name")) for r in partial[:10]) + (" 等" if len(partial) > 10 else "")
        self.notes.append(f"{where}：{target}里没有名称完全是「{text}」的记录，按名称包含匹配到 {len(partial)} 条：{names}")
        return [str(r["id"]) for r in partial]

    def record(self, field: dict, value, where: str) -> str:
        """写入用：必须名称完全一致且唯一，不做模糊匹配。"""
        text = str(value.get("id") if isinstance(value, dict) else value).strip()
        if ID_PATTERN.match(text):
            return text
        source = str(field.get("dataSourceType") or "")
        key = ("record", source, text)
        if key in self.cache:
            return self.cache[key]
        target = self.form.source_label(field)
        rows, total = self._search(field, text, where)
        hits = [r for r in rows if str(r.get("name") or "").strip() == text]
        if hits and total > len(rows):
            raise CustomFormError(f"{where}：{target}里含「{text}」的记录超过 {MAX_SOURCE_MATCHES} 条，无法确认同名记录唯一，请改传 ID")
        if not hits:
            raise CustomFormError(f"{where}：在{target}里找不到名称完全是「{text}」的记录（只查当前账号能看到的）")
        if len(hits) > 1:
            ids = "、".join(str(r.get("id")) for r in hits[:10])
            raise CustomFormError(f"{where}：{target}里有 {len(hits)} 条叫「{text}」（ID：{ids}），请改传 ID")
        self.cache[key] = str(hits[0]["id"])
        return self.cache[key]

    def options(self, field: dict, value, where: str):
        """选项文字 → 选项值；已经是选项值的原样保留。"""
        opts = [o for o in field.get("options") or [] if isinstance(o, dict)]
        by_value = {str(o.get("value")): str(o.get("value")) for o in opts}
        by_label = {}
        for o in opts:
            by_label.setdefault(str(o.get("label")), []).append(str(o.get("value")))
        values = value if isinstance(value, list) else [value]
        out = []
        for v in values:
            text = str(v).strip()
            if field is APPROVAL_FIELD:
                text = APPROVAL_ALIASES.get(text, text)
            if text in by_value:
                out.append(by_value[text])
            elif len(by_label.get(text, [])) == 1:
                out.append(by_label[text][0])
            else:
                labels = "、".join(str(o.get("label")) for o in opts) or "（无）"
                raise CustomFormError(f"{where}没有选项「{text}」；可选：{labels}")
        return out

    def write_value(self, field: dict, value, where: str):
        ftype = str(field.get("type") or "")
        if _empty(value):
            return [] if ftype in MULTI_TYPES or ftype in fg.SUBTABLE_TYPES else value
        if ftype in fg.SUBTABLE_TYPES:
            return self.rows(field, value, where)
        if ftype in OPTION_TYPES:
            values = self.options(field, value, where)
            if ftype in fg.SINGLE_OPTION_TYPES:
                if len(values) != 1:
                    raise CustomFormError(f"{where}只能选一个")
                return values[0]
            return values
        if ftype in fg.MEMBER_TYPES:
            values = [self.member(v, where) for v in (value if isinstance(value, list) else [value])]
            return values if ftype == "MEMBER_MULTIPLE" else self._single(values, where)
        if ftype in fg.DATA_SOURCE_TYPES:
            values = [self.record(field, v, where) for v in (value if isinstance(value, list) else [value])]
            return values if ftype == "DATA_SOURCE_MULTIPLE" else self._single(values, where)
        if ftype in DATE_TYPES:
            return _parse_date(value, where)
        return value

    @staticmethod
    def _single(values: list, where: str):
        if len(values) != 1:
            raise CustomFormError(f"{where}只能选一个，收到 {len(values)} 个")
        return values[0]

    def rows(self, parent: dict, value, where: str) -> list[dict]:
        if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
            raise CustomFormError(f"{where}要传行数组：[{{\"子字段\":值, ...}}, ...]")
        children = _children(parent)
        out = []
        for index, row in enumerate(value, start=1):
            new_row = {}
            for key, cell in row.items():
                if key in ("id", "price_sub"):
                    new_row[key] = cell
                    continue
                cell_where = f"{where}第 {index} 行"
                child = self.form.lookup(key, children, cell_where)
                if str(child.get("type")) in READ_ONLY_TYPES or _is_ref(child):
                    raise CustomFormError(f"{cell_where}「{_label(child)}」是只读字段，不能传")
                new_row[child.get("businessKey") or _field_id(child)] = self.write_value(
                    child, cell, f"{cell_where}「{_label(child)}」"
                )
            out.append(new_row)
        return out


def build_changes(form: Form, translator: Translator, caller: dict) -> tuple[dict, dict]:
    """调用方的字段 → (顶层 businessKey 值, moduleFields 值)。所有问题一次报出。"""
    items = []
    for key, value in caller.items():
        if key == "moduleFields":
            if not isinstance(value, list):
                raise CustomFormError("moduleFields 必须是 [{fieldId, fieldValue}] 数组")
            items.extend((str(m.get("fieldId")), m.get("fieldValue")) for m in value if isinstance(m, dict))
        else:
            items.append((key, value))
    top, module_fields, problems, seen = {}, {}, [], set()
    for key, value in items:
        try:
            field = form.lookup(key)
            fid, ftype, where = _field_id(field), str(field.get("type") or ""), f"「{_label(field)}」"
            if fid in seen:
                raise CustomFormError(f"{where}传了不止一次")
            seen.add(fid)
            if ftype in READ_ONLY_TYPES or _is_ref(field):
                raise CustomFormError(f"{where}是只读字段（{describe_field(form, field).get('note', ftype)}），不能传")
            if ftype == "ATTACHMENT":
                raise CustomFormError(f'{where}是附件，改用 "attachments":{{"{_label(field)}":["文件路径"]}}')
            converted = translator.write_value(field, value, where)
        except CustomFormError as exc:
            problems.append(str(exc))
            continue
        if field.get("businessKey"):
            top[str(field["businessKey"])] = converted
        else:
            module_fields[fid] = converted
    if problems:
        raise CustomFormError("；".join(problems))
    return top, module_fields


def _attachment_plan(form: Form, caller: dict, operation: str):
    candidates = {
        _field_id(f): {**f, "label": _label(f)} for f in form.fields if f.get("type") == "ATTACHMENT"
    }
    try:
        return au.plan_attachments(caller, DATA_PATH, None, operation, candidates=candidates)
    except au.AttachmentError as exc:
        raise CustomFormError(exc.message) from exc


def _resolver(api: Api) -> fg.ApiResolver:
    return fg.ApiResolver(api.text_get, api.text_post)


def _module_fields_list(values: dict) -> list[dict]:
    return [{"fieldId": k, "fieldValue": v} for k, v in values.items()]


# ── 展示 ──────────────────────────────────────────────────────────────
def _date_text(value):
    try:
        moment = datetime.fromtimestamp(int(value) / 1000, UTC8)
    except (TypeError, ValueError, OverflowError, OSError):
        return value
    return moment.strftime("%Y-%m-%d") if moment.strftime("%H:%M:%S") == "00:00:00" else moment.strftime("%Y-%m-%d %H:%M")


def display_value(field: dict, value, option_map: dict):
    ftype = str(field.get("type") or "")
    fid = _field_id(field)
    names = {str(o.get("id")): o.get("name") for o in option_map.get(fid) or [] if isinstance(o, dict)}
    names.update({str(o.get("value")): o.get("label") for o in field.get("options") or [] if isinstance(o, dict)})
    if ftype in fg.SUBTABLE_TYPES and isinstance(value, list):
        children = _children(field)
        rows = []
        for row in value:
            if not isinstance(row, dict):
                continue
            shown = {}
            for child in children:
                cell = row.get(child.get("businessKey") or _field_id(child), row.get(_field_id(child)))
                if not _empty(cell):
                    shown[_label(child)] = display_value(child, cell, option_map)
            rows.append(shown)
        return rows
    if ftype in DATE_TYPES:
        return _date_text(value)
    if isinstance(value, list):
        return [names.get(str(v), v) for v in value]
    return names.get(str(value), value)


def source_value(field: dict, value, option_map: dict, expanded: dict | None = None):
    """数据源字段 → {"id", "name"}（多选为数组）；展开时再带 "record"（被关联记录的内容）。"""
    fid = _field_id(field)
    names = {str(o.get("id")): o.get("name") for o in option_map.get(fid) or [] if isinstance(o, dict)}
    found = (expanded or {}).get(fid)

    def one(v):
        item = {"id": str(v)}
        if names.get(str(v)):
            item["name"] = names[str(v)]
        if found is not None:
            item["record"] = found.get(str(v))
        return item

    if isinstance(value, list):
        return [one(v) for v in value]
    return one(value)


def readable(form: Form, record: dict, option_map: dict | None = None, expanded: dict | None = None) -> dict:
    option_map = option_map if option_map is not None else record.get("optionMap") or {}
    out = {"id": record.get("id"), "名称": record.get("name")}
    if record.get("ownerName") or record.get("owner"):
        out["负责人"] = record.get("ownerName") or record.get("owner")
    if record.get("departmentName"):
        out["部门"] = record["departmentName"]
    values = {str(m.get("fieldId")): m.get("fieldValue") for m in record.get("moduleFields") or [] if isinstance(m, dict)}
    attachments = record.get("attachmentMap") or {}
    labels_used: set[str] = set(out)
    for field in form.fields:
        ftype, fid = str(field.get("type") or ""), _field_id(field)
        if ftype == "DIVIDER" or field.get("businessKey") in ("name", "owner"):
            continue
        label = _label(field)
        if label in labels_used:
            label = f"{label}（{fid}）"
        if ftype == "ATTACHMENT":
            files = [a.get("name") for a in attachments.get(fid) or [] if isinstance(a, dict)]
            if files:
                out[label] = files
                labels_used.add(label)
            continue
        # 标准模块（如工商抬头）的字段在记录顶层；自定义表单在 moduleFields。
        value = values.get(fid)
        if _empty(value) and field.get("businessKey"):
            value = record.get(str(field["businessKey"]))
        if _empty(value):
            continue
        if ftype in fg.DATA_SOURCE_TYPES:
            out[label] = source_value(field, value, option_map, expanded)
        else:
            out[label] = display_value(field, value, option_map)
        labels_used.add(label)
    for key, label in (("createTime", "创建时间"), ("updateTime", "更新时间")):
        if record.get(key):
            out[label] = _date_text(record[key])
    status = record.get("approvalStatus")
    if status:
        out["审批状态"] = APPROVAL_LABELS.get(str(status), status)
    return out


def project(row: dict, labels: list[str] | None) -> dict:
    """只保留调用方要的列（id 总是保留）。"""
    if not labels:
        return row
    return {"id": row.get("id"), **{k: row[k] for k in labels if k in row}}


class Expander:
    """把数据源字段指向的记录取回来，按被关联表单的字段名展示（每条命令内按记录 ID 去重）。"""

    def __init__(self, api: Api, form: Form, labels: list[str]) -> None:
        self.api = api
        self.form = form
        self.fields: list[dict] = []
        problems = []
        for label in labels:
            try:
                field = form.lookup(label)
            except CustomFormError as exc:
                problems.append(str(exc))
                continue
            if str(field.get("type")) not in fg.DATA_SOURCE_TYPES:
                problems.append(f"「{_label(field)}」不是关联（数据源）字段，不能展开")
            elif not fg.source_supported(field.get("dataSourceType")):
                problems.append(f"「{_label(field)}」指向{form.source_label(field)}，CLI 不支持展开")
            else:
                self.fields.append(field)
        if problems:
            raise CustomFormError("expand 有误，未查询：" + "；".join(problems))
        self.target_forms: dict[str, Form] = {}

    def _target_form(self, field: dict) -> Form:
        source = str(field.get("dataSourceType"))
        if source not in self.target_forms:
            _, form_path, _ = fg._source_paths(source)
            label = self.form.source_label(field)
            data = self.api.get(form_path, f"读取{label}的字段")
            if not isinstance(data, dict) or not isinstance(data.get("fields"), list):
                raise CustomFormError(f"{label}的表单定义缺少 fields")
            self.target_forms[source] = Form({"id": source, "name": label}, data, self.form.forms)
        return self.target_forms[source]

    def _fetch(self, field: dict, ids: list[str]) -> dict[str, dict]:
        source = str(field.get("dataSourceType"))
        target = self._target_form(field)
        found: dict[str, dict] = {}
        if fg.is_custom_form_source(source):
            for start in range(0, len(ids), MAX_PAGE_SIZE):
                chunk = ids[start:start + MAX_PAGE_SIZE]
                data = self.api.post("/custom-form/data/page", {
                    "current": 1, "pageSize": MAX_PAGE_SIZE, "customFormId": source, "keyword": "", "sort": {},
                    "viewId": "ALL", "filters": [], "combineSearch": {"searchMode": "AND", "conditions": [
                        {"name": "id", "operator": "IN", "value": chunk, "multipleValue": True, "type": "INPUT"}]},
                }, f"读取{target.name}的关联记录") or {}
                option_map = data.get("optionMap") or {}
                for row in data.get("list") or []:
                    if isinstance(row, dict):
                        found[str(row.get("id"))] = readable(target, row, option_map)
            return found
        get_prefix = fg._source_paths(source)[0]
        for rid in ids:
            try:
                row = self.api.get(f"{get_prefix}/{rid}", f"读取{target.name}记录 {rid}")
            except CustomFormError:
                continue
            if isinstance(row, dict) and str(row.get("id")) == rid:
                found[rid] = readable(target, row)
        return found

    def run(self, records: list[dict]) -> dict[str, dict]:
        """返回 {字段 ID: {记录 ID: 展示内容或 None（读不到：无权限或已删除）}}。"""
        out = {}
        for field in self.fields:
            fid = _field_id(field)
            ids: list[str] = []
            for record in records:
                for m in record.get("moduleFields") or []:
                    if isinstance(m, dict) and str(m.get("fieldId")) == fid and not _empty(m.get("fieldValue")):
                        value = m["fieldValue"]
                        ids.extend(str(v) for v in (value if isinstance(value, list) else [value]))
            ids = list(dict.fromkeys(ids))
            found = self._fetch(field, ids) if ids else {}
            out[fid] = {rid: found.get(rid) for rid in ids}
        return out


# ── 命令 ──────────────────────────────────────────────────────────────
def cmd_forms(api: Api) -> dict:
    forms = list_forms(api)
    return {"code": 100200, "data": {
        "total": len(forms),
        "list": [{"id": f.get("id"), "name": f.get("name"), "canCreate": f.get("hasCreateDataPermission") is not False}
                 for f in forms],
        "note": "只列当前账号可见的启用表单；字段用 crm custom fields <表单名> 现查",
    }}


def cmd_fields(api: Api, ref: str) -> dict:
    form = load_form(api, ref)
    return {"code": 100200, "data": {
        "form": {"id": form.id, "name": form.name, "canCreate": form.can_create},
        "fields": [describe_field(form, f) for f in form.inputs()],
    }}


def _conditions(form: Form, translator: Translator, raw_conditions) -> list[dict]:
    if raw_conditions in (None, ""):
        return []
    if not isinstance(raw_conditions, list):
        raise CustomFormError("conditions 必须是数组")
    out, problems = [], []
    for index, cond in enumerate(raw_conditions, start=1):
        try:
            if not isinstance(cond, dict):
                raise CustomFormError(f"第 {index} 个条件必须是对象")
            key = str(cond.get("field") or cond.get("name") or "").strip()
            operator = str(cond.get("operator") or "").strip()
            if not key or not operator:
                raise CustomFormError(f"第 {index} 个条件要有 field（字段名）和 operator")
            system = SYSTEM_LABELS.get(key, key)
            value = cond.get("value")
            if system == "approvalStatus":
                name, ftype, field = system, "SELECT", APPROVAL_FIELD
            elif system in SYSTEM_CONDITION_FIELDS:
                name, ftype = system, SYSTEM_CONDITION_FIELDS[system]
                field = {"id": system, "name": key, "type": ftype}
            else:
                field = form.lookup(key)
                ftype = str(field.get("type") or "")
                name = str(field.get("businessKey") or _field_id(field))
            where = f"条件「{_label(field)}」"
            if operator not in ("DYNAMICS", "EMPTY", "NOT_EMPTY") and not _empty(value):
                if ftype in OPTION_TYPES:
                    value = translator.options(field, value, where)
                elif ftype in fg.MEMBER_TYPES:
                    value = [translator.member(v, where) for v in (value if isinstance(value, list) else [value])]
                elif ftype in fg.DATA_SOURCE_TYPES:
                    ids: list[str] = []
                    for v in value if isinstance(value, list) else [value]:
                        ids.extend(translator.record_matches(field, v, where))
                    value = list(dict.fromkeys(ids))
                    # 后端按记录 ID 比较；“等于/包含”统一成 IN，否定同理。
                    operator = {"EQUALS": "IN", "CONTAINS": "IN", "NOT_EQUALS": "NOT_IN",
                                "NOT_CONTAINS": "NOT_IN"}.get(operator, operator)
                elif ftype in DATE_TYPES:
                    if isinstance(value, list):
                        parsed = [_parse_date(v, where) for v in value]
                        # BETWEEN 的结束日只写到天时包含当天整天。
                        if operator == "BETWEEN" and len(value) == 2 and DATE_ONLY.match(str(value[1]).strip()):
                            parsed[1] += 86_400_000 - 1
                        value = parsed
                    else:
                        value = _parse_date(value, where)
            item = {"name": name, "operator": operator, "value": value, "type": ftype}
            if isinstance(value, list) and operator not in ("BETWEEN",):
                item["multipleValue"] = True
            out.append(item)
        except CustomFormError as exc:
            problems.append(str(exc))
    if problems:
        raise CustomFormError("查询条件有误，未查询：" + "；".join(problems))
    return out


def _page_request(payload: str) -> dict:
    text = (payload or "").lstrip("﻿").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise CustomFormError(f"查询 JSON 解析失败：{exc}") from exc
        if not isinstance(value, dict):
            raise CustomFormError("查询 JSON 必须是对象")
        return value
    return {"keyword": text}


def cmd_page(api: Api, ref: str, payload: str, raw: bool = False, expand_labels: list[str] | None = None) -> dict:
    form = load_form(api, ref)
    request = _page_request(payload)
    translator = Translator(api, form)
    combine = request.get("combineSearch") if isinstance(request.get("combineSearch"), dict) else {}
    conditions = _conditions(form, translator, request.get("conditions", combine.get("conditions")))
    if request.get("mine") is True:
        # 自定义表单不认 viewId（SELF/部门视图都返回全部），“我的”只能按负责人过滤。
        me = api.get("/personal/center/info", "读取当前用户") or {}
        my_id = str(me.get("userId") or me.get("id") or "")
        if not my_id:
            raise CustomFormError("读取当前用户失败：缺少 userId")
        conditions.append({"name": "owner", "operator": "IN", "value": [my_id], "multipleValue": True, "type": "MEMBER"})
    elif request.get("viewId") not in (None, "", "ALL"):
        raise CustomFormError('自定义表单不支持 viewId（传了也返回全部）；“我的”用 "mine":true，按人用负责人条件')
    fetch_all = request.get("all") is True
    try:
        asked = int(request.get("pageSize") or DEFAULT_PAGE_SIZE)
        current = 1 if fetch_all else max(int(request.get("current") or 1), 1)
    except (TypeError, ValueError) as exc:
        raise CustomFormError("current / pageSize 必须是数字") from exc
    size = MAX_PAGE_SIZE if fetch_all else min(max(asked, 1), MAX_PAGE_SIZE)
    columns = _columns(form, request.get("fields"))
    expand = _labels_arg(request.get("expand"), "expand") + list(expand_labels or [])
    expander = Expander(api, form, list(dict.fromkeys(expand))) if expand and not raw else None
    body = {
        "current": current, "pageSize": size, "customFormId": form.id,
        "keyword": str(request.get("keyword") or ""), "sort": request.get("sort") or {},
        "viewId": "ALL", "filters": [],
        "combineSearch": {"searchMode": request.get("searchMode") or combine.get("searchMode") or "AND",
                          "conditions": conditions},
    }
    rows, option_map, seen, total = [], {}, set(), None
    while True:
        data = api.post("/custom-form/data/page", body, f"查询表单「{form.name}」") or {}
        page_rows = [r for r in data.get("list") or [] if isinstance(r, dict)]
        total = data.get("total") if isinstance(data.get("total"), int) else total
        for key, items in (data.get("optionMap") or {}).items():
            option_map.setdefault(key, []).extend(items or [])
        for row in page_rows:
            if str(row.get("id")) not in seen:  # 翻页期间有新增时去重
                seen.add(str(row.get("id")))
                rows.append(row)
        if not fetch_all or not page_rows or len(page_rows) < size or (total is not None and len(rows) >= total):
            break
        if len(rows) >= MAX_ALL_RECORDS:
            break
        body["current"] += 1
    rows = rows[:MAX_ALL_RECORDS] if fetch_all else rows
    total = total if total is not None else len(rows)
    start = (current - 1) * size + 1 if rows else 0
    complete = len(rows) >= total if fetch_all else (current == 1 and len(rows) >= total)
    result = {
        "form": {"id": form.id, "name": form.name}, "total": total, "returned": len(rows), "complete": complete,
    }
    if not fetch_all:
        result.update({"current": current, "pageSize": size})
    notes = list(translator.notes)
    if not fetch_all and asked > MAX_PAGE_SIZE:
        notes.append(f"pageSize 上限 {MAX_PAGE_SIZE}，已按 {MAX_PAGE_SIZE} 查")
    if not complete:
        if fetch_all and len(rows) >= MAX_ALL_RECORDS:
            notes.append(f"共 {total} 条，超过单次上限 {MAX_ALL_RECORDS}，只返回了前 {len(rows)} 条；请加条件缩小范围")
        elif fetch_all:
            notes.append(f"共 {total} 条，翻页时数据有变动，只取到 {len(rows)} 条；请重查一次")
        else:
            notes.append(f"共 {total} 条，本次只返回第 {start}–{start + len(rows) - 1} 条；"
                         '要全部请加 "all":true（或用 current 翻页），不要把这部分当成全部')
    if notes:
        result["notes"] = notes
    if raw:
        result["list"] = rows
    else:
        expanded = expander.run(rows) if expander else None
        result["list"] = [project(readable(form, r, option_map, expanded), columns) for r in rows]
    return {"code": 100200, "data": result}


def _labels_arg(value, name: str) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [v for v in re.split(r"[,，、]", value) if v.strip()]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CustomFormError(f"{name} 必须是字段名数组，如 [\"合作伙伴名\",\"授权结束日期\"]")
    return [v.strip() for v in value]


def _columns(form: Form, value) -> list[str] | None:
    """fields 投影：校验字段名，返回展示用的列名。"""
    labels = _labels_arg(value, "fields")
    if not labels:
        return None
    out, problems = [], []
    for label in labels:
        if label in SYSTEM_OUTPUT_LABELS:
            out.append(label)
            continue
        try:
            out.append(_label(form.lookup(label)))
        except CustomFormError as exc:
            problems.append(str(exc))
    if problems:
        raise CustomFormError("fields 有误，未查询：" + "；".join(problems))
    return out


def _get_record(api: Api, form: Form, record_id: str, context: str) -> dict:
    record = api.get(f"/custom-form/data/get/{record_id}", context)
    if not isinstance(record, dict) or str(record.get("id")) != str(record_id):
        raise CustomFormError(f"{context}失败：记录 {record_id} 不存在或无权查看")
    if str(record.get("customFormId")) != form.id:
        raise CustomFormError(f"记录 {record_id} 不属于表单「{form.name}」")
    return record


def cmd_get(api: Api, ref: str, record_id: str, raw: bool = False, expand_labels: list[str] | None = None) -> dict:
    record_id = str(record_id or "").strip()
    if not record_id:
        raise CustomFormError("缺少记录 ID")
    form = load_form(api, ref)
    expander = Expander(api, form, expand_labels) if expand_labels and not raw else None
    record = _get_record(api, form, record_id, f"读取「{form.name}」记录")
    if raw:
        return {"code": 100200, "data": record}
    expanded = expander.run([record]) if expander else None
    return {"code": 100200, "data": {"form": {"id": form.id, "name": form.name}, **readable(form, record, None, expanded)}}


def _caller(payload: str) -> dict:
    try:
        caller = json.loads((payload or "").lstrip("﻿"))
    except ValueError as exc:
        raise CustomFormError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(caller, dict):
        raise CustomFormError("请求体必须是 JSON 对象")
    return caller


def _send_once(api: Api, plan, body: dict, action: str) -> tuple[dict, int, bool]:
    """POST 一次。返回 (结果, 退出码, 是否状态不明)。"""
    if plan:
        result, status = au.execute_write(plan, body, api.transport, DATA_PATH, action)
        if str(result.get("code")) == SUCCESS:
            result.setdefault("writeState", "complete")
        elif result.get("writeState") != "unknown":
            result.setdefault("writeState", "failed")
        return result, status, result.get("writeState") == "unknown"
    result = api.transport.request("POST", f"/{DATA_PATH}/{action}", body)
    try:
        value = json.loads(result.text or "")
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict) and str(value.get("code")) == SUCCESS:
        return {**value, "writeState": "complete", "retryAllowed": False}, 0, False
    if is_definitive_rejection(result.http_status, result.text) or (not result.transport_error and isinstance(value, dict)):
        return {**(value or {}), "writeState": "failed", "retryAllowed": False}, 1, False
    return {"code": 0, "writeState": "unknown", "retryAllowed": False, "transportError": result.transport_error,
            "response": (result.text or "")[:2000],
            "message": "写入状态不明，禁止自动重试；请先用 crm custom get / page 核对"}, 1, True


def cmd_create(api: Api, ref: str, payload: str, dry_run: bool = False) -> tuple[dict, int]:
    form = load_form(api, ref)
    if not form.can_create and not dry_run:
        raise CustomFormError(f"当前账号没有在「{form.name}」新建数据的权限")
    caller = _caller(payload)
    if "id" in caller:
        raise CustomFormError("新建不能带 id；修改已有记录请用 crm custom update")
    plan = _attachment_plan(form, caller, "create")
    top, module_fields = build_changes(form, Translator(api, form), caller)
    body = {**top, "moduleFields": _module_fields_list(module_fields)}
    attachment_ids = {f["fieldId"] for f in plan["fields"]} if plan else set()
    if dry_run:
        notes, problems = fg.check_create_rules(body, form.data, _resolver(api), attachment_field_ids=attachment_ids)
        if not form.can_create:
            problems.append(f"当前账号没有在「{form.name}」新建数据的权限")
        return {"code": 100200, "data": {
            "dryRun": True, "passed": not problems, "problems": problems, "notes": notes,
            "form": {"id": form.id, "name": form.name}, "body": {**body, "customFormId": form.id},
            "attachments": au.confirmation_rows(plan) if plan else [],
        }}, 0
    try:
        notes = fg.apply_create_rules(body, form.data, _resolver(api), attachment_field_ids=attachment_ids)
    except PayloadTransportError as exc:
        raise CustomFormError(str(exc)) from exc
    body["customFormId"] = form.id
    result, status, _ = _send_once(api, plan, body, "add")
    if notes:
        result["notes"] = notes
    return result, status


def _same(a, b) -> bool:
    norm = lambda v: sorted(map(str, v)) if isinstance(v, list) and not any(isinstance(x, dict) for x in v) else v  # noqa: E731
    if _empty(a) and _empty(b):
        return True
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        try:
            return float(a) == float(b)
        except (TypeError, ValueError):
            return False
    return norm(a) == norm(b)


def _verify(api: Api, form: Form, record_id: str, top: dict, module_fields: dict) -> list[str]:
    """读回一次，返回没有落库的字段标签。"""
    record = _get_record(api, form, record_id, "写后读回")
    values = {str(m.get("fieldId")): m.get("fieldValue") for m in record.get("moduleFields") or [] if isinstance(m, dict)}
    missed = [k for k, v in top.items() if not _same(record.get(k), v)]
    missed += [_label(form.by_id.get(fid, {"id": fid})) for fid, v in module_fields.items()
               if str(form.by_id.get(fid, {}).get("type")) not in fg.SUBTABLE_TYPES and not _same(values.get(fid), v)]
    return missed


def cmd_update(api: Api, ref: str, payload: str, dry_run: bool = False) -> tuple[dict, int]:
    form = load_form(api, ref)
    caller = _caller(payload)
    record_id = str(caller.pop("id", "") or "").strip()
    if not record_id:
        raise CustomFormError("修改要带记录 id")
    caller["id"] = record_id  # 附件计划需要 id
    plan = _attachment_plan(form, caller, "update")
    caller.pop("id", None)
    if not caller and not plan:
        raise CustomFormError("没有要修改的字段")
    translator = Translator(api, form)
    top, module_fields = build_changes(form, translator, caller)
    # 与网页提交一致地规整（选项、数字、单值），只针对本次改动的字段。
    partial = {**top, "moduleFields": _module_fields_list(module_fields)}
    rules = fg._FormRules(partial, form.data, _resolver(api), ())
    rules.normalize_values()
    if rules.problems:
        raise CustomFormError("表单校验未通过，未发送写请求：" + "；".join(rules.problems))
    top = {k: v for k, v in partial.items() if k != "moduleFields"}
    module_fields = {str(m["fieldId"]): m.get("fieldValue") for m in partial.get("moduleFields") or []}
    for key in ("name", "owner"):
        if key in top and _empty(top[key]):
            raise CustomFormError(f"「{'名称' if key == 'name' else '负责人'}」不能清空")

    existing = _get_record(api, form, record_id, f"读取「{form.name}」记录 {record_id}")
    body = {k: v for k, v in existing.items() if k not in UPDATE_DENY and k != "moduleFields" and v is not None}
    merged = {str(m.get("fieldId")): m.get("fieldValue") for m in existing.get("moduleFields") or [] if isinstance(m, dict)}
    changes = []
    for key, value in top.items():
        if not _same(existing.get(key), value):
            changes.append({"field": "名称" if key == "name" else "负责人" if key == "owner" else key,
                            "from": existing.get("ownerName") if key == "owner" else existing.get(key), "to": value})
        body[key] = value
    for fid, value in module_fields.items():
        field = form.by_id.get(fid, {"id": fid})
        if not _same(merged.get(fid), value):
            option_map = existing.get("optionMap") or {}
            changes.append({"field": _label(field),
                            "from": display_value(field, merged.get(fid), option_map) if not _empty(merged.get(fid)) else None,
                            "to": display_value(field, value, {})})
        merged[fid] = value
    body["moduleFields"] = _module_fields_list(merged)
    body["customFormId"] = form.id
    body["id"] = record_id
    if dry_run:
        return {"code": 100200, "data": {
            "dryRun": True, "passed": True, "form": {"id": form.id, "name": form.name}, "id": record_id,
            "changes": changes, "attachments": au.confirmation_rows(plan) if plan else [],
            "note": "修改是整条覆盖提交：未改动的字段按读回值原样带上；不重算公式",
        }}, 0
    if not changes and not plan:
        return {"code": 100200, "noOp": True, "writeState": "complete", "retryAllowed": False,
                "message": "要改的值和现有值一样，未发送写请求", "data": {"id": record_id}}, 0
    result, status, unknown = _send_once(api, plan, body, "update")
    if status == 0 or unknown:
        try:
            missed = _verify(api, form, record_id, top, module_fields)
        except CustomFormError:
            missed = None
        if status == 0 and missed:
            result.update({"code": 0, "writeState": "unknown", "mismatchedFields": missed,
                           "message": "接口返回成功，但读回发现这些字段不是新值：" + "、".join(missed)})
            status = 1
        elif unknown and missed == [] and not plan and not any(
                str(form.by_id.get(fid, {}).get("type")) in fg.SUBTABLE_TYPES for fid in module_fields):
            # 子表和附件读回不逐项核对，传输出错时不能据此宣称已落库，保持 unknown。
            result = {"code": 100200, "verifiedAfterTransportError": True, "writeState": "complete",
                      "retryAllowed": False, "data": {"id": record_id},
                      "message": "写请求传输出错，但读回确认改动已全部落库"}
            status = 0
    result["changes"] = changes
    return result, status


# ── CLI ───────────────────────────────────────────────────────────────
USAGE = """用法: custom_form.py <子命令> ...
  forms                                列出当前账号可见的自定义表单
  fields <表单名|ID>                    现查表单字段（标签、类型、必填、选项、数据源）
  page   <表单名|ID> [关键词|JSON] [--expand=字段,…] [--raw]
                                       查询；JSON 可带 keyword/current/pageSize/conditions/
                                       all(取全部)/fields(只要这些列)/expand(展开关联记录)/mine
  get    <表单名|ID> <记录ID> [--expand=字段,…] [--raw]  记录详情
  create <表单名|ID> <JSON|-> [--dry-run] 新建；字段用中文标签
  update <表单名|ID> <JSON|-> [--dry-run] 修改；JSON 须含 id，只传要改的字段"""


def run(args: list[str], stdin_text=None, transport=None) -> tuple[dict, int]:
    flags = {a for a in args if a in ("--dry-run", "--raw")}
    expand: list[str] = []
    for a in args:
        if a.startswith("--expand="):
            expand.extend(_labels_arg(a.split("=", 1)[1], "--expand"))
    args = [a for a in args if a not in flags and not a.startswith("--expand=")]
    if not args:
        raise CustomFormError(USAGE)
    sub, rest = args[0], args[1:]
    if transport is None:
        transport = UrllibTransport(
            os.environ.get("CORDYS_CRM_DOMAIN", ""), os.environ.get("CORDYS_ACCESS_KEY", ""),
            os.environ.get("CORDYS_SECRET_KEY", ""),
        )
    api = Api(transport)

    def body_arg(index: int) -> str:
        value = rest[index] if len(rest) > index else ""
        if value in ("-", "@-"):
            return read_utf8() if stdin_text is None else stdin_text
        return value

    if sub == "forms":
        return cmd_forms(api), 0
    if sub == "fields" and len(rest) == 1:
        return cmd_fields(api, rest[0]), 0
    if sub == "page" and len(rest) in (1, 2):
        return cmd_page(api, rest[0], body_arg(1), raw="--raw" in flags, expand_labels=expand), 0
    if sub == "get" and len(rest) == 2:
        return cmd_get(api, rest[0], rest[1], raw="--raw" in flags, expand_labels=expand), 0
    if sub in ("create", "update") and len(rest) == 2:
        handler = cmd_create if sub == "create" else cmd_update
        return handler(api, rest[0], body_arg(1), dry_run="--dry-run" in flags)
    raise CustomFormError(USAGE)


def main(argv=None, transport=None, stdin_text=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = list(sys.argv[1:] if argv is None else argv)
    writing = bool(args) and args[0] in ("create", "update")
    try:
        out, status = run(args, stdin_text=stdin_text, transport=transport)
    except au.AttachmentError as exc:
        # 上传临时文件阶段失败，写请求没有发出。
        error = exc.to_result()
        if writing:
            error.update({"writeState": "not_sent", "retryAllowed": False})
        print(json.dumps(error, ensure_ascii=False))
        return 1
    except (CustomFormError, OrderBatchError, PayloadTransportError) as exc:
        error = {"code": 0, "error": str(exc)}
        if writing:
            error.update({"writeState": "not_sent", "retryAllowed": False})
        print(json.dumps(error, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
