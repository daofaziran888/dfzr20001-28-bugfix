"""端到端 HTTP 验证：在真实运行的 FastAPI 上走完整故事流程。"""
from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8014/api"
BATCH = "BATCH-E2E-SPLIT"


def call(method: str, path: str, payload=None, query=None):
    url = f"{BASE}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


failures = []


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        failures.append(name)


# 健康检查
st, body = call("GET", "/health")
check("health", st == 200 and body["ok"])

# 门禁数据就绪：种子数据多为占位文本，直接登记合法的检测报告与资质证书并确认
import time
suffix = str(int(time.time()))
st, t = call("POST", "/testing", {"values": {
    "农残项目": "农残合格", "检测机构": "测试检测机构",
    "报告编号": f"RPT-{suffix}", "签发日期": "2026-01-01"}})
call("POST", f"/testing/{t['entry']['id']}/actions", {"action": "签收报告"})
st, c = call("POST", "/certification", {"values": {
    "证书类型": "有机认证", "发证机构": "测试认证机构",
    "有效期至": "2027-12-31", "证书编号": f"CERT-{suffix}"}})
call("POST", f"/certification/{c['entry']['id']}/actions", {"action": "更新资质"})

# 选一条已确认采摘，改成专属批次
picking = next(r for r in call("GET", "/picking", query={"status": "已确认"})[1]["items"])
pid = picking["id"]

# 直接用资源接口拿不到整行写入，改用推进接口；先确保批次号通过 advance 继承。
# advance 会以传入 batch_no 写入新记录，采摘行本身也需同批次，用流水线追溯即可。
def advance(module, entry_id, req_id):
    return call("POST", f"/pipeline/{BATCH}/advance",
                query={"current_module": module, "current_entry_id": entry_id,
                       "request_id": req_id})


# 采摘 -> 两条萎凋支路
w_a = advance("picking", pid, "e2e-w-a")[1]["entry"]
w_b = advance("picking", pid, "e2e-w-b")[1]["entry"]
w_a_id, w_b_id = w_a["id"], w_b["id"]

# 确认两条萎凋（直接动作）
call("POST", f"/withering/{w_a_id}/actions", {"action": "记录萎凋"})
call("POST", f"/withering/{w_b_id}/actions", {"action": "记录萎凋"})

# 甲乙各自产出杀青草稿（甲的推进请求已提交、乙同时建成）
f_a = advance("withering", w_a_id, "e2e-f-a")[1]["entry"]
f_b = advance("withering", w_b_id, "e2e-f-b")[1]["entry"]
f_a_id, f_b_id = f_a["id"], f_b["id"]

# 登记缺陷单（发现节点=萎凋甲）
st, created = call("POST", "/defect", {"values": {
    "缺陷类型": "含水率不合格",
    "发现节点": f"萎凋记录#{w_a_id}",
    "处置方式": "隔离返工",
    "责任人": "品控员",
    "批次号": BATCH,
    "process_module": "withering",
    "process_entry_id": w_a_id,
}})
defect_id = created["entry"]["id"]
call("POST", f"/defect/{defect_id}/actions", {"action": "提交确认"})

# 关闭缺陷
st, closed = call("POST", f"/defect/{defect_id}/actions", {"action": "关闭缺陷"})
entry = closed["entry"]
check("关闭缺陷成功", st == 200 and entry["status"] == "已确认",
      f"冻结数={entry.get('冻结记录数')} 清单={entry.get('冻结记录清单')}")
check("冻结清单恰为甲支路2条",
      set(entry["冻结记录清单"]) == {f"withering/{w_a_id}", f"fixing/{f_a_id}"})

# 工作台确认：甲草稿被拦
st, resp = call("POST", f"/fixing/{f_a_id}/actions", {"action": "记录杀青"})
check("甲支路杀青草稿确认被冻结拦截", st == 200 and resp["ok"] is False and "冻结" in resp["message"],
      resp.get("message", ""))
# 乙草稿可确认
st, resp = call("POST", f"/fixing/{f_b_id}/actions", {"action": "记录杀青"})
check("乙支路杀青草稿可确认", resp["ok"] and resp["entry"]["status"] == "已确认")

# 流水线推进：甲被冻结门禁拦截
st, resp = advance("withering", w_a_id, "e2e-blocked")
check("甲推进被冻结拦截", st == 400 and "冻结" in resp["detail"], resp.get("detail", ""))

# 追溯链核对冻结范围
st, trace = call("GET", f"/pipeline/{BATCH}/trace")
frozen_nodes = {(n["module"], n["entry_id"]) for n in trace["chain"] if n.get("frozen")}
check("追溯链冻结数=2", trace["frozen_count"] == 2)
check("追溯链仅甲支路冻结",
      frozen_nodes == {("withering", w_a_id), ("fixing", f_a_id)}, str(frozen_nodes))

# 处置回执
st, receipt_resp = call("GET", f"/pipeline/defect/{defect_id}/receipt")
receipt = receipt_resp["receipt"]
check("回执冻结原因可查", receipt["冻结原因"] == f"不合格处置#{defect_id}: 含水率不合格")
check("回执关联清单一致",
      set(receipt["冻结记录清单"]) == {f"withering/{w_a_id}", f"fixing/{f_a_id}"})

# 重复关闭缺陷：仍返回同一项处置与清单
st, repeat = call("POST", f"/defect/{defect_id}/actions", {"action": "关闭缺陷"})
check("重复关闭可查回清单",
      repeat["ok"] and repeat["entry"]["id"] == defect_id
      and repeat["entry"]["冻结记录清单"] == entry["冻结记录清单"],
      repeat.get("message", ""))

# 节点核查：甲草稿仅可查看
st, cap_a = call("GET", f"/pipeline/node/fixing/{f_a_id}/capabilities")
check("甲草稿核查：已冻结且仅可查看",
      cap_a["detail"]["frozen"] and cap_a["detail"]["is_draft"]
      and cap_a["detail"]["capabilities"] == ["查看"]
      and cap_a["detail"]["source_defect_id"] == defect_id)

# 乙记录核查：未冻结可继续
st, cap_b = call("GET", f"/pipeline/node/fixing/{f_b_id}/capabilities")
check("乙记录核查：未冻结", not cap_b["detail"]["frozen"])

# 乙继续推进到发运（验证正常支路完成交接）
confirm_action = {
    "rolling": "记录揉捻", "fermentation": "记录发酵", "drying": "记录干燥",
    "grading": "确认分级", "blending": "确认配方", "packing": "确认包装",
    "trace_code": "激活码段", "shipment": "确认发运",
}
cur_mod, cur_id = "fixing", f_b_id
ok_to_shipment = True
for nxt in ["rolling", "fermentation", "drying", "grading", "blending",
            "packing", "trace_code", "shipment"]:
    st, resp = advance(cur_mod, cur_id, f"e2e-b-{nxt}")
    if st != 200:
        ok_to_shipment = False
        print("   推进失败", nxt, resp)
        break
    new_id = resp["entry"]["id"]
    # 确认刚产出的记录，使其成为下一轮可推进的已确认记录
    cst, cresp = call("POST", f"/{nxt}/{new_id}/actions", {"action": confirm_action[nxt]})
    if not cresp.get("ok"):
        ok_to_shipment = False
        print("   确认失败", nxt, new_id, cresp)
        break
    cur_mod, cur_id = nxt, new_id
check("乙支路一路完成发运交接", ok_to_shipment and cur_mod == "shipment")

# 乙的发运记录未被冻结
st, ship_cap = call("GET", f"/pipeline/node/shipment/{cur_id}/capabilities")
ship_detail = ship_cap.get("detail", {})
check("乙发运记录未冻结", st == 200 and not ship_detail.get("frozen"), str(ship_cap))

# 下游支路查询
st, downstream = call("GET", f"/pipeline/node/withering/{w_a_id}/downstream",
                      query={"batch_no": BATCH})
keys = {(i["module"], i["entry_id"]) for i in downstream["items"]}
check("甲节点下游支路查询正确",
      keys == {("withering", w_a_id), ("fixing", f_a_id)}, str(keys))

print("\n==== 结果 ====")
if failures:
    print(f"{len(failures)} 项失败: {failures}")
    sys.exit(1)
print("全部端到端断言通过")
