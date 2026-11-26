"""批量转移负责人：POST /{lead|account|opportunity}/batch/transfer {ids, owner}。

后端对 owner 不做校验：传 whoami 的成员行 id（不是 userId）也会“转移成功”，
记录随后对任何人都不可见。所以发请求前必须把 owner 解析成真实 userId：
  - 当前用户的成员行 id → 换成 userId；
  - 其余数字 ID 必须出现在 /user/option（全部在职成员，id 即 userId）；
  - 也可传姓名，唯一精确匹配才使用，重名则列出候选并停止；
  - 内置管理员 "admin" 原样放行。
只发一次写请求，不自动重试。
"""

from __future__ import annotations

import json
import os
import sys

from order_batch import ApiResult, OrderBatchError, UrllibTransport
from payload_io import PayloadTransportError, is_definitive_rejection, read_utf8

TRANSFER_MODULES = ("lead", "account", "opportunity")
MAX_IDS = 200


class TransferError(RuntimeError):
    pass


def _json(result: ApiResult, context: str) -> dict:
    try:
        value = json.loads(result.text or "")
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict) or str(value.get("code")) != "100200":
        detail = (value or {}).get("message") if isinstance(value, dict) else result.transport_error
        raise TransferError(f"{context}失败：{detail or result.transport_error or '响应无效'}")
    return value


def _count(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_request(module: str, raw: str) -> tuple[list[str], str]:
    if module not in TRANSFER_MODULES:
        raise TransferError(
            f"批量改负责人只支持 {', '.join(TRANSFER_MODULES)}；其他模块请用 crm update 逐条修改 owner"
        )
    try:
        body = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise TransferError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(body, dict):
        raise TransferError("请求体必须是 JSON 对象")
    owner = body.get("owner")
    if owner is None and body.get("fieldId") == "owner":
        owner = body.get("fieldValue")
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, (str, int)) and str(i).strip() for i in ids):
        raise TransferError("ids 必须是非空的记录 ID 数组")
    ids = list(dict.fromkeys(str(i).strip() for i in ids))
    if len(ids) > MAX_IDS:
        raise TransferError(f"一次最多转移 {MAX_IDS} 条，请分批")
    if not isinstance(owner, (str, int)) or not str(owner).strip():
        raise TransferError("owner 必须是新负责人的 userId 或姓名")
    return ids, str(owner).strip()


def resolve_owner(transport, owner: str) -> tuple[str, str]:
    """返回 (userId, 显示名)。无法确认是在职成员时抛错，不发写请求。"""
    me = _json(transport.request("GET", "/personal/center/info"), "读取当前用户").get("data") or {}
    my_user_id = str(me.get("userId") or me.get("id") or "")
    if owner == str(me.get("id") or "") and my_user_id:
        name = str(me.get("userName") or me.get("name") or "")
        return my_user_id, name or ("Administrator" if my_user_id == "admin" else "")
    if owner == "admin":
        return "admin", "Administrator"
    options = _json(transport.request("GET", "/user/option"), "读取成员列表").get("data") or []
    by_id = {str(o.get("id")): o for o in options if isinstance(o, dict) and o.get("enable", True)}
    if owner in by_id:
        return owner, str(by_id[owner].get("name") or "")
    named = [o for o in by_id.values() if str(o.get("name") or "") == owner]
    if len(named) == 1:
        return str(named[0]["id"]), owner
    if len(named) > 1:
        ids = "、".join(str(o["id"]) for o in named)
        raise TransferError(f"有 {len(named)} 位在职成员叫「{owner}」（userId：{ids}），请先用 crm members 确认后传 userId")
    raise TransferError(
        f"「{owner}」不是在职成员的 userId 或姓名（成员行 id 不能当负责人）；请先用 crm members --name 查 userId"
    )


def transfer(transport, module: str, raw: str) -> tuple[dict, int]:
    ids, owner = parse_request(module, raw)
    user_id, owner_name = resolve_owner(transport, owner)
    body = {"ids": ids, "owner": user_id}
    result = transport.request("POST", f"/{module}/batch/transfer", body)
    try:
        value = json.loads(result.text or "")
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict) and str(value.get("code")) == "100200":
        data = value.get("data") if isinstance(value.get("data"), dict) else {}
        fail = _count(data.get("fail"))
        skip = _count(data.get("skip"))
        out = {
            "code": 100200 if fail == 0 else 0,
            "message": (
                f"已转移 {data.get('success', 0)} 条给 {owner_name or user_id}"
                + (f"，跳过 {skip} 条" if skip else "")
                + (f"，失败 {fail} 条：{data.get('errorMessages') or ''}" if fail else "")
            ),
            "writeState": "complete" if fail == 0 else "partial",
            "retryAllowed": False,
            "data": {"owner": user_id, "ownerName": owner_name, "ids": ids,
                     "success": data.get("success"), "fail": fail, "skip": skip},
        }
        return out, 0 if fail == 0 else 1
    if is_definitive_rejection(result.http_status, result.text) or (
        not result.transport_error and isinstance(value, dict)
    ):
        return {**(value or {}), "writeState": "failed", "retryAllowed": False}, 1
    return {
        "code": 0,
        "message": "批量转移状态不明，禁止自动重试；请用 crm get 逐条核对负责人",
        "writeState": "unknown",
        "retryAllowed": False,
        "transportError": result.transport_error,
        "response": (result.text or "")[:2000],
    }, 1


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("用法: owner_transfer.py <lead|account|opportunity> < JSON", file=sys.stderr)
        return 2
    try:
        transport = UrllibTransport(
            os.environ.get("CORDYS_CRM_DOMAIN", ""),
            os.environ.get("CORDYS_ACCESS_KEY", ""),
            os.environ.get("CORDYS_SECRET_KEY", ""),
        )
        out, status = transfer(transport, args[0], read_utf8())
    except (TransferError, OrderBatchError, PayloadTransportError) as exc:
        print(json.dumps({"code": 0, "error": str(exc), "writeState": "not_sent"}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
