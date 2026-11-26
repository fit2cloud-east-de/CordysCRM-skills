import json
import re
import time
import unicodedata
from urllib import request
from urllib.error import HTTPError, URLError

from time_boundary import TimeBoundaryError, parse_date_ms


def transform_lead(domain, access_key, secret_key, params=""):
    """
    Cordys CRM 线索转换工具 — 将线索转为客户+联系人，可选同时创建商机并补全商机字段。

    转换后自动补充联系人的电话、电子邮件字段。
    如果 params 中包含商机相关字段（金额、结束日期、签约类型等），转换成功后自动补全商机。

    Args:
        domain: CRM 域名，如 https://www.cordys.cn
        access_key: 用户的 X-Access-Key
        secret_key: 用户的 X-Secret-Key
        params: JSON 字符串，如 {"clueId":"xxx","oppName":"商机名","phone":"13800138000","金额":50000,"结束日期":"2026-08-30","签约类型":"飞致云直签","最终用户工商全称":"xxx公司","报备号/代签方名称":"无"}

    Returns:
        JSON 字符串，包含 code、data 或 error
    """

    try:
        p = json.loads(params) if isinstance(params, str) else params or {}
    except (json.JSONDecodeError, TypeError):
        return json.dumps({"error": "params JSON 解析失败"}, ensure_ascii=False)

    clue_id = p.get("clueId", "")
    if not clue_id:
        return json.dumps({"error": "clueId 为必填参数"}, ensure_ascii=False)

    opp_name = p.get("oppName", "")

    # 商机补全字段（从 params 中提取，不属于 transform API 本身的参数）
    TRANSFORM_KEYS = {
        "clueId", "oppName", "oppCreated", "contactName", "phone", "电话", "电子邮件", "类型"
    }
    opportunity_field_aliases = {
        "最终用户全称（工商可查）": "最终用户工商全称",
    }
    opp_extra = {}
    for key, value in p.items():
        if key in TRANSFORM_KEYS or not value:
            continue
        canonical_key = opportunity_field_aliases.get(key, key)
        # 新字段名优先；旧调用仍可通过别名兼容。
        if canonical_key not in opp_extra or key == canonical_key:
            opp_extra[canonical_key] = value

    def api(method, path, data=None):
        url = f"{domain}{path}"
        headers = {
            "X-Access-Key": access_key,
            "X-Secret-Key": secret_key,
            "X-Request-Source": "SKILL",
            "Content-Type": "application/json;charset=UTF-8",
        }
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data else None
        req = request.Request(url, data=body, headers=headers, method=method.upper())
        try:
            with request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode(resp.headers.get_content_charset() or "utf-8"))
        except HTTPError as e:
            try:
                body = e.read().decode(e.headers.get_content_charset() or "utf-8")
                return json.loads(body)
            except Exception:
                return {"code": 0, "message": f"HTTP {e.code}: {e.reason}"}
        except URLError as e:
            return {"code": 0, "message": str(e)}

    # ── 产品名→ID ──

    def get_product_map():
        r = api("POST", "/field/source/product", {"current": 1, "pageSize": 200, "keyword": ""})
        if r.get("code") != 100200:
            return {}
        return {item["name"]: item["id"] for item in r.get("data", {}).get("list", [])}

    # ── SELECT 模糊匹配 ──

    _ZERO_WIDTH_RE = re.compile(r'[​-‏ - ⁠﻿]')

    def _normalize(s):
        return _ZERO_WIDTH_RE.sub('', unicodedata.normalize('NFKC', s)).strip()

    def _fuzzy_match(value, label_to_value):
        nv = _normalize(value)
        for label, mapped in label_to_value.items():
            nl = _normalize(label)
            if nl == nv:
                return mapped
            if nl.startswith(nv) and len(nv) >= 2:
                return mapped
        return None

    # 1. 执行转换
    body = {"clueId": clue_id, "oppName": opp_name, "oppCreated": p.get("oppCreated", bool(opp_name))}
    result = api("POST", "/lead/transform", body)
    if result.get("code") != 100200:
        return json.dumps(result, ensure_ascii=False)

    def opportunity_completion_error(message, detail=None):
        error = {
            "code": 0,
            "error": message,
            "partialSuccess": True,
            "transformCompleted": True,
            "retryTransform": False,
            "transformResult": result,
        }
        if detail is not None:
            error["detail"] = detail
        if warnings:
            error["warnings"] = warnings
        if notes:
            error["notes"] = notes
        return json.dumps(error, ensure_ascii=False)

    warnings = []
    notes = []

    def get_record(module_path, record_id):
        if not record_id:
            return None
        resp = api("GET", f"/{module_path}/get/{record_id}")
        data = resp.get("data") if resp.get("code") == 100200 else None
        return data if isinstance(data, dict) and str(data.get("id") or "") == str(record_id) else None

    # 定位转化产物：优先用转化返回的新商机 ID 读回客户/联系人 ID；没有商机时按手机号
    # 精确匹配联系人（手机号在实例内唯一）。不再按联系人姓名匹配——后端沿用线索上的
    # 联系人姓名，调用方传入的 contactName 不同时会匹配失败，后续补全被静默跳过。
    data = result.get("data")
    new_opp_id = str(data.get("id") or "") if isinstance(data, dict) else str(data or "")
    opp_record = get_record("opportunity", new_opp_id) if opp_name and new_opp_id else None
    contact = get_record("account/contact", (opp_record or {}).get("contactId"))
    if contact is None and p.get("phone"):
        cr = api("POST", "/global/search/contact", {"keyword": p["phone"], "pageSize": 10, "current": 1})
        hits = [c for c in (cr.get("data") or {}).get("list", []) if str(c.get("phone") or "") == str(p["phone"])]
        if len(hits) == 1:
            # /update 是全量覆盖，必须用详情（含 moduleFields）合并；读不到就不补。
            contact = get_record("account/contact", hits[0].get("id"))

    # 2. 联系人：补电话、电子邮件。姓名沿用线索上的联系人，转化时不改；
    # /update 是全量覆盖，必须读回合并。
    contact_extra_names = ("电话", "电子邮件")
    contact_extra = {name: p.get(name) for name in contact_extra_names if p.get(name)}
    want_name = str(p.get("contactName") or "").strip()
    if want_name and contact and contact.get("name") != want_name:
        notes.append(
            f"联系人沿用线索上的姓名「{contact.get('name')}」，未使用传入的「{want_name}」；"
            "转化不改联系人姓名"
        )
    if contact_extra and contact is None:
        warnings.append("未定位到转化生成的联系人，电话/电子邮件未补全")
    elif contact_extra:
        extra_fields = {}
        form_resp = api("GET", "/account/contact/module/form")
        if form_resp.get("code") == 100200:
            name_to_id = {f["name"]: f["id"] for f in form_resp["data"]["fields"] if f.get("name") in contact_extra}
            extra_fields = {name_to_id[k]: v for k, v in contact_extra.items() if k in name_to_id}
            missing = sorted(set(contact_extra) - set(name_to_id))
            if missing:
                warnings.append(f"联系人表单没有字段：{'、'.join(missing)}，未写入")
        else:
            warnings.append("读取联系人表单失败，电话/电子邮件未写入")
        if extra_fields:
            merged = {m["fieldId"]: m.get("fieldValue") for m in contact.get("moduleFields") or [] if m.get("fieldId")}
            merged.update(extra_fields)
            body = {k: contact.get(k) for k in ("id", "customerId", "owner", "name", "phone") if k in contact}
            body["moduleFields"] = [{"fieldId": k, "fieldValue": v} for k, v in merged.items()]
            upd = api("POST", "/account/contact/update", body)
            if upd.get("code") != 100200:
                warnings.append(f"联系人补全失败：{upd.get('message') or upd}")

    # 2.5 补全客户"类型"字段
    customer_type = p.get("类型", "最终客户")
    type_map = {"最终客户": "Customer", "合作伙伴": "Partner"}
    type_val = type_map.get(customer_type, customer_type)

    cust_id = (opp_record or {}).get("customerId") or (contact or {}).get("customerId") or ""
    customer = get_record("account", cust_id)
    if customer is None:
        warnings.append("未定位到转化生成的客户，客户「类型」未补全")
    else:
        cust_fields = {mf["fieldId"]: mf.get("fieldValue") for mf in customer.get("moduleFields") or [] if mf.get("fieldId")}
        cust_fields["1751888184000007"] = type_val
        upd = api("POST", "/account/update", {
            "type": "CUSTOMER",
            "id": cust_id,
            "customerId": "",
            "name": customer.get("name", ""),
            "owner": customer.get("owner", ""),
            "moduleFields": [{"fieldId": k, "fieldValue": v} for k, v in cust_fields.items()]
        })
        if upd.get("code") != 100200:
            warnings.append(f"客户「类型」补全失败：{upd.get('message') or upd}")

    # 3. 补全商机字段（如果有 oppName 且有额外字段）
    if opp_name and opp_extra:
        # 等待商机创建完成后搜索
        opp_item = opp_record
        for attempt in range(0 if opp_item else 3):
            time.sleep(2)
            resp = api("POST", "/global/search/opportunity", {"keyword": opp_name, "pageSize": 5, "current": 1})
            for item in resp.get("data", {}).get("list", []):
                if item.get("name") == opp_name:
                    opp_item = item
                    break
            if opp_item:
                break

        if not opp_item:
            return opportunity_completion_error(
                "线索已转化，但未定位到新商机，商机字段尚未补全；禁止重复转化，请先查询商机后执行更新"
            )

        # 获取当前商机完整 moduleFields（避免更新时清空已有字段）
        page_resp = {"code": 100200, "data": {"list": [opp_record]}} if opp_record else api("POST", "/opportunity/page", {
            "current": 1, "pageSize": 1, "keyword": opp_name, "viewId": "ALL"
        })
        if page_resp.get("code") != 100200:
            return opportunity_completion_error("线索已转化，但读取新商机完整字段失败", page_resp)

        existing_fields = {}
        page_item_found = False
        for pg_item in page_resp.get("data", {}).get("list", []):
            if pg_item.get("id") == opp_item["id"]:
                page_item_found = True
                for mf in pg_item.get("moduleFields", []):
                    existing_fields[mf["fieldId"]] = mf["fieldValue"]
                break
        if not page_item_found:
            return opportunity_completion_error("线索已转化，但未读取到新商机完整记录，已中止字段更新")

        form_resp = api("GET", "/opportunity/module/form")
        if form_resp.get("code") != 100200:
            return opportunity_completion_error("线索已转化，但读取商机表单失败", form_resp)

        fields = form_resp.get("data", {}).get("fields", [])
        if not fields:
            return opportunity_completion_error("线索已转化，但商机表单未返回字段定义")

        new_values = {}
        matched_keys = set()
        top_level_keys = {"金额", "结束日期"}

        for f in fields:
            if f["type"] == "DIVIDER":
                continue
            bk = f.get("businessKey", "")
            if bk:
                continue
            value = None
            matched_key = None
            for lookup in [f.get("internalKey", ""), f["name"]]:
                if lookup and lookup in opp_extra:
                    value = opp_extra[lookup]
                    matched_key = lookup
                    break
            if value is None:
                continue
            matched_keys.add(matched_key)

            label_to_value = {o["label"]: o["value"] for o in (f.get("options") or [])}
            if label_to_value and isinstance(value, str):
                if value in label_to_value:
                    value = label_to_value[value]
                else:
                    matched = _fuzzy_match(value, label_to_value)
                    if matched:
                        value = matched

            if f["type"] == "INPUT_NUMBER" and value != "":
                try:
                    new_values[f["id"]] = float(value)
                except (ValueError, TypeError):
                    return opportunity_completion_error(
                        f"线索已转化，但商机字段「{matched_key}」不是有效数字"
                    )
            else:
                new_values[f["id"]] = value if not isinstance(value, str) else str(value)

        unmatched_keys = sorted(set(opp_extra) - top_level_keys - matched_keys)
        if unmatched_keys:
            return opportunity_completion_error(
                "线索已转化，但以下商机字段未在表单中匹配，尚未执行商机更新",
                {"unmatchedFields": unmatched_keys},
            )

        # 网页新建商机会带上表单默认值（如「币种」），转化接口不会；
        # 对调用方未传且当前为空的普通字段补默认值，避免必填项留空。
        for f in fields:
            fid = f.get("id")
            default = f.get("defaultValue")
            if (not fid or f.get("businessKey") or f.get("resourceFieldId")
                    or f.get("type") in ("DIVIDER", "FORMULA")
                    or default in (None, "", []) or isinstance(default, dict)):
                continue
            if fid in new_values or existing_fields.get(fid) not in (None, "", []):
                continue
            new_values[fid] = default

        # 合并：已有字段 + 新值覆盖
        existing_fields.update(new_values)
        module_fields = [{"fieldId": k, "fieldValue": v} for k, v in existing_fields.items()]

        # products 需要转成 ID
        product_ids = opp_item.get("products", [])
        if product_ids and not all(str(product).isdigit() for product in product_ids):
            pm = get_product_map()
            product_ids = [pm.get(name, name) for name in product_ids]

        update_body = {
            "type": "BUSINESS",
            "id": opp_item["id"],
            "opportunityId": "",
            "name": opp_name,
            "owner": opp_item.get("owner", ""),
            "customerId": opp_item.get("customerId", ""),
            "contactId": opp_item.get("contactId", ""),
            "products": product_ids,
            "possible": "",
            "moduleFields": module_fields
        }
        val = opp_extra.get("结束日期", "")
        if val:
            try:
                update_body["expectedEndTime"] = parse_date_ms(val)
            except (TimeBoundaryError, TypeError):
                return opportunity_completion_error("线索已转化，但商机结束日期格式无效，应为 YYYY-MM-DD")
        val = opp_extra.get("金额", "")
        if val:
            try:
                # 金额可能带小数（如以万元计的 9.12），不能 int() 截断。
                update_body["amount"] = float(val)
            except (ValueError, TypeError):
                return opportunity_completion_error("线索已转化，但商机金额不是有效数字")

        update_result = api("POST", "/opportunity/update", update_body)
        if update_result.get("code") != 100200:
            return opportunity_completion_error("线索已转化，但补全商机字段失败", update_result)

    if warnings:
        result["warnings"] = warnings
    if notes:
        result["notes"] = notes
    return json.dumps(result, ensure_ascii=False)
