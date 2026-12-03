#!/usr/bin/env python3
"""A19 到货补证场景的真实 HTTP 走查脚本（仅用标准库）。

用法：
  python scripts/run_arrival_scenario.py phase1   # 重启前：受理/更正/保留/排队/确认11件
  # 随后由外部重启仓库服务（kill uvicorn 再启动）
  python scripts/run_arrival_scenario.py phase2   # 重启后：补报中转/终点、移库、末件补收、队列续办、终态核对

状态文件默认 /tmp/arrival_scenario_state.json，可用 SCENARIO_STATE 覆盖；
服务地址用 SCENARIO_BASE_URL 覆盖。脚本内断言全部业务不变量，失败时退出码非 0。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import urllib.parse
from pathlib import Path

BASE = os.environ.get("SCENARIO_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
STATE_PATH = Path(os.environ.get("SCENARIO_STATE", "/tmp/arrival_scenario_state.json"))
WH = "WH-WH01"
CD = "WH-CD01"


def q(**params: str) -> str:
    return "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})

checks: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    checks.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f" — {detail}" if detail and not condition else ""))


def call(method: str, path: str, body: dict | None = None, *, expect_error: int | None = None):
    url = f"{BASE}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {"_raw": raw}
    if expect_error is not None:
        check(f"{method} {path} 预期 HTTP {expect_error}", status == expect_error,
              f"实际 {status}: {str(payload)[:200]}")
    elif status >= 400:
        print(f"  ⚠️  {method} {path} -> HTTP {status}: {str(payload)[:300]}")
    return status, payload


def show(title: str, payload: dict, keys: list[str] | None = None) -> None:
    print(f"\n── {title} ──")
    if keys:
        slim = {k: payload.get(k) for k in keys if k in payload}
        print(json.dumps(slim, ensure_ascii=False, indent=2)[:4000])
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2)[:6000])


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[state] 已写入 {STATE_PATH}")


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    # 兜底：按纸单发现原受理号/签收编号
    _, accs = call("GET", "/api/arrival-proof/acceptances" + q(**{"纸单编号": "A19"}))
    accept_no = accs[0]["accept_no"]
    return {"accept_no": accept_no, "sign_no": "QS-A19", "request_no": None}


def phase1() -> None:
    print("=" * 78)
    print("阶段一（服务重启前）：A19 受理 12 件 → 更正末件 → 补证回执 → 货位之争 → 确认前 11 件")
    print("=" * 78)

    _, meta = call("GET", "/api/arrival-proof/meta")
    check("凭证规则包含两类有效终证",
          set(meta.get("valid_final_proof", [])) == {"终点上报", "终点仓核实纸单"})
    check("中转上报/预约时间列为无效终证",
          set(meta.get("invalid_final_proof", [])) == {"中转站上报", "预约时间"})

    print("\n[1] 登记签字纸单 A19（武汉终点仓，当班收货员林晓，申报 12 件）")
    _, a19 = call("POST", "/api/arrival-proof/papers", {
        "纸单编号": "A19", "终点仓编号": WH, "终点仓名称": "武汉终点仓",
        "关联运单": "WAYB-A19", "货主": "华中货主",
        "收货员编号": "C-REC-LX", "申报件数": 12,
    })
    check("A19 纸单首次登记", a19.get("created") is True)

    print("\n[2] 登记另一票 B20（一件、凭证齐备）")
    _, b20 = call("POST", "/api/arrival-proof/papers", {
        "纸单编号": "B20", "终点仓编号": WH, "终点仓名称": "武汉终点仓",
        "关联运单": "WAYB-B20", "货主": "华东货主",
        "收货员编号": "C-REC-LX", "申报件数": 1,
    })
    check("B20 纸单登记", b20.get("created") is True)

    print("\n[3] 登记成都终点仓的同名纸单 A19（其他仓相同编号，规则上无效）")
    _, a19_cd = call("POST", "/api/arrival-proof/papers", {
        "纸单编号": "A19", "终点仓编号": CD, "终点仓名称": "成都终点仓",
        "收货员编号": "C-REC-CF", "申报件数": 12,
    })
    check("跨仓同名 A19 独立登记但不并入武汉资格", a19_cd.get("created") is True)

    print("\n[4] 车辆在最终货台卸下 11 件 → 自动占用 CW-01..CW-11")
    _, un = call("POST", "/api/arrival-proof/unloads", {
        "纸单编号": "A19", "仓库编号": WH, "实际卸货件数": 11, "货位分配": "自动",
    })
    check("登记卸货 11 件", len(un.get("卸货明细", [])) == 11)

    print("\n[5] B20 的一件已卸（暂无货位，状态待位）")
    _, un_b = call("POST", "/api/arrival-proof/unloads", {
        "纸单编号": "B20", "仓库编号": WH, "件号": ["B20-P01"], "货位分配": "不分配",
    })
    check("B20 一件已卸待位", un_b["卸货明细"][0]["状态"] == "待位")

    print("\n[6] 当班收货员凭签字纸单 A19 提交 12 件入库，取得受理号")
    _, acc_resp = call("POST", "/api/arrival-proof/acceptances", {
        "纸单编号": "A19", "仓库编号": WH, "收货员编号": "C-REC-LX", "提交件数": 12,
        "备注": "凭签字纸单 A19 提交 12 件入库，已拿到受理号",
    })
    accept_no = acc_resp["受理号"]
    print(f"    >>> 原受理号 = {accept_no}")
    check("受理号生成 SL-A19-001", accept_no == "SL-A19-001", accept_no)

    print("\n[7] 负向核对：成都仓收货员陈芳尝试确认武汉 A19 → 403")
    call("POST", f"/api/arrival-proof/acceptances/{accept_no}/confirm",
         {"收货员编号": "C-REC-CF"}, expect_error=403)

    print("\n[8] 核验员郑核更正第 12 件卸货情况（仍在车上）→ 出具到货补证回执")
    _, corr = call("POST", "/api/arrival-proof/corrections", {
        "受理号": accept_no, "核验员编号": "C-VERIFY-ZH",
        "实际卸货件数": 11, "仍在车上件数": 1, "更正件号": ["A19-P12"],
        "更正原因": "第12件还在车上，司机离线，没有终点凭证",
    })
    receipt = corr["receipt"]
    show("到货补证回执", receipt,
         ["receipt_no", "reason", "qualified_qty", "pending_qty", "next_step", "status"])
    check("补证回执可入库数量=11", receipt["qualified_qty"] == 11, str(receipt["qualified_qty"]))
    check("待补数量=1（第12件）", receipt["pending_qty"] == 1)
    check("回执指明前11件办确认", "办确认" in receipt["next_step"])
    check("回执指明第12件补证", "补证" in receipt["next_step"])

    print("\n[9] 仓库行使政策一：为已受理且未核完的 A19 保留最后货位 CW-12")
    _, res = call("POST", "/api/arrival-proof/slots/reserve", {
        "受理号": accept_no, "货位编号": "CW-12", "预留件号": "A19-P12",
        "用途": "A19 更正处理期间为末件保留最后货位",
    })
    check("CW-12 状态=预留", res["slot"]["status"] == "预留")

    print("\n[10] 另一票 B20（一件已卸、凭证齐备）申请最后一个货位 CW-12")
    _, applied = call("POST", "/api/arrival-proof/slots/apply", {
        "纸单编号": "B20", "仓库编号": WH, "货位编号": "CW-12", "件数": 1,
    })
    show("B20 货位申请结果", {k: applied.get(k) for k in
         ["能否入库", "状态", "分配货位", "排队位置", "续办说明", "request"]})
    req_no = applied["request"]["request_no"]
    b_accept_no = applied["request"]["accept_no"]
    check("B20 此刻不能入库", applied["能否入库"] is False)
    check("B20 进入续办队列（排队中）", applied["状态"] == "排队中")
    check("队列位置=1", applied["排队位置"] == 1)

    print("\n[11] 排他核对：B20 的受理再申请已被 A19 预留的 CW-12 → 409")
    call("POST", "/api/arrival-proof/slots/reserve",
         {"受理号": b_accept_no, "货位编号": "CW-12"}, expect_error=409)

    print("\n[12] 无空位时驱动队列 → 仍无法分配")
    _, pump = call("POST", "/api/arrival-proof/slots/queue/pump", {})
    check("队列泵无处理", pump["processed"] == [] and pump["剩余排队"] == 1)

    print("\n[13] 用 A19 原受理号确认前 11 件（签收回执此前未生成，此刻生成原签收编号）")
    _, conf = call("POST", f"/api/arrival-proof/acceptances/{accept_no}/confirm", {
        "收货员编号": "C-REC-LX",
        "备注": "更正后按实际卸货的前11件确认",
    })
    show("前11件确认结果", conf,
         ["sign_no", "本次确认件数", "累计签收件数", "总件数", "签收状态", "可核账件数"])
    sign_no = conf["sign_no"]
    check("原签收编号 QS-A19", sign_no == "QS-A19", sign_no)
    check("本次确认 11 件", conf["本次确认件数"] == 11)
    check("状态=部分签收", conf["签收状态"] == "部分签收")
    check("第12件卸货前 A19 可核账 11 件", conf["可核账件数"] == 11, str(conf["可核账件数"]))

    print("\n[14] 按原签收编号 QS-A19 读取货位与核账")
    _, trace = call("GET", f"/api/arrival-proof/signoffs/{sign_no}")
    check("QS-A19 核账记录=11", trace["核账件数"] == 11)
    check("A19 到货资格只有 1 次", trace["到货资格数"] == 1)

    print("\n[15] 当前 12 货位全景")
    _, slots = call("GET", "/api/arrival-proof/slots" + q(**{"仓库编号": WH}))
    for s in slots:
        print(f"    {s['slot_no']}: {s['status']:<2} 受理={s.get('accept_no') or '-':<12} "
              f"纸单={s.get('paper_no') or '-':<5} 件={s.get('piece_code') or '-'}")
    occupied = [s for s in slots if s["status"] != "空闲"]
    check("11 占用 + 1 预留 = 12 个有效占用", len(occupied) == 12)
    check("CW-12 仍为 A19 预留",
          next(s for s in slots if s["slot_no"] == "CW-12")["reserved_for_accept"] == accept_no)

    save_state({"accept_no": accept_no, "sign_no": sign_no, "request_no": req_no,
               "b_accept_no": b_accept_no, "receipt_no": receipt["receipt_no"]})

    print("\n" + "=" * 78)
    print("阶段一核对结论")
    print("=" * 78)
    print("1) 另一票 B20 此刻【不能入库】：CW-12 已作为 A19「已受理且未核完」的")
    print("   保留货位构成有效占用，货位排他；B20 凭证齐备但只能进入续办队列")
    print(f"   （申请号 {req_no}，排队第 1 位），凭证/已卸状态保留，货位释放后按原申请自动续办。")
    print("2) A19 在第 12 件真正卸货前【只能核账 11 件】：前 11 件有终点仓核实纸单")
    print("   且实际卸下并经原受理号 QS-A19 确认；第 12 件未交付、缺有效终证，不进核账。")
    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n阶段一断言：{len(checks) - len(failed)}/{len(checks)} 通过")
    if failed:
        print("失败项：" + "；".join(failed))
        sys.exit(1)


def phase2() -> None:
    print("=" * 78)
    print("阶段二（仓库服务重启后）：司机补报中转/终点 → 移库腾位 → 末件卸货补收 → 两票终态核对")
    print("=" * 78)
    state = load_state()
    accept_no = state["accept_no"]
    sign_no = state.get("sign_no", "QS-A19")
    req_no = state.get("request_no")

    _, overview = call("GET", "/api/arrival-proof/overview")
    show("重启后看板（持久化核对）", overview)
    check("重启后受理单仍在", overview["受理"] >= 2, str(overview["受理"]))
    check("重启后补证回执仍在", overview["补证回执"] == 1, str(overview["补证回执"]))
    # 阶段一结束时只有 QS-A19 一个签收编号（B20 仍在队列）
    check("重启后签收编号仍为 QS-A19（1 个）", overview["签收编号"] == 1,
          str(overview["签收编号"]))

    print("\n[1] 司机重启后依次补报：中转站上报（无效终证，只记录）")
    _, r1 = call("POST", "/api/arrival-proof/reports", {
        "纸单编号": "A19", "仓库编号": WH, "上报节点": "中转站",
        "司机": "司机老周", "坐标": "长沙中转场", "上报时间": "2026-12-03 08:10",
    })
    check("中转站上报不构成最终到货凭证", r1["valid_final_proof"] is False)
    check("中转补报后 A19 到货资格仍为 1", r1["到货资格数"] == 1)

    print("\n[2] 司机补报终点上报（有效终证，补齐第12件件级凭证）")
    _, r2 = call("POST", "/api/arrival-proof/reports", {
        "纸单编号": "A19", "仓库编号": WH, "上报节点": "终点",
        "司机": "司机老周", "坐标": "武汉终点仓", "上报时间": "2026-12-03 09:05",
    })
    check("终点上报是有效终证", r2["valid_final_proof"] is True)
    check("终点上报补齐 A19-P12 凭证", "A19-P12" in r2.get("补齐凭证件号", []))
    check("终点补报后到货资格仍为 1（纸单+多次补报只一次资格）", r2["到货资格数"] == 1)

    print("\n[3] 重复终点上报（同内容）→ 幂等去重，不新增记录/资格")
    _, r3 = call("POST", "/api/arrival-proof/reports", {
        "纸单编号": "A19", "仓库编号": WH, "上报节点": "终点",
        "司机": "司机老周", "坐标": "武汉终点仓", "上报时间": "2026-12-03 09:05",
    })
    check("重复补报返回原记录", r3.get("created") is False)
    check("补报计数=2（中转+终点）", r3.get("补报次数") == 2, str(r3.get("补报次数")))

    print("\n[4] 前 11 件中的 A19-P01 从货台移入仓内 IN-A-01，腾出 CW-01")
    _, mv = call("POST", "/api/arrival-proof/slots/move-internal", {
        "受理号": accept_no, "件号": "A19-P01", "目标仓内货位": "IN-A-01",
    })
    show("移库结果", mv, ["件号", "腾出貨台货位", "仓内货位"])
    check("腾出 CW-01", mv.get("腾出貨台货位") == "CW-01")

    print("\n[5] 第 12 件真正卸货，卸入腾出的 CW-01")
    _, ul12 = call("POST", "/api/arrival-proof/unloads", {
        "纸单编号": "A19", "仓库编号": WH, "件号": ["A19-P12"], "货位编号": "CW-01",
    })
    check("A19-P12 卸入 CW-01", ul12["卸货明细"][0]["货位"] == "CW-01")

    print("\n[6] 库管王库沿 A19 原受理号补收并重试（复用 QS-A19，驱动队列续办）")
    _, retry = call("POST", f"/api/arrival-proof/acceptances/{accept_no}/supplement-retry", {
        "操作人编号": "C-KEEPER-WK", "补收件号": ["A19-P12"],
    })
    show("补收重试结果（补收部分）", retry["补收"],
         ["sign_no", "本次确认件数", "累计签收件数", "总件数", "签收状态", "可核账件数"])
    check("复用原签收编号 QS-A19", retry["补收"]["sign_no"] == "QS-A19")
    check("QS-A19 累计签收 12 件", retry["补收"]["累计签收件数"] == 12)
    check("QS-A19 核账增至 12 件", retry["补收"]["可核账件数"] == 12)
    check("补证回执已办结", retry["receipt"]["status"] == "已补证办结")
    check("CW-12 预留已释放", "CW-12" in retry.get("释放预留货位", []))
    qproc = retry.get("queue", {}).get("processed", [])
    check("队列处理 1 个申请", len(qproc) == 1, str(qproc))
    if qproc:
        cont = qproc[0]
        check("B20 沿原申请续办分到 CW-12", cont.get("货位") == "CW-12", str(cont))
        check("B20 已自动完成入库确认", cont.get("已入库") is True)
    check("队列剩余 0", retry.get("queue", {}).get("剩余排队") == 0)

    print("\n[7] 按原签收编号 QS-A19 查关联货位与核账记录")
    _, ta = call("GET", f"/api/arrival-proof/signoffs/{sign_no}")
    print(f"    签收状态={ta['签收状态']} 确认={ta['确认件数']}/{ta['总件数']} "
          f"核账={ta['核账件数']} 到货资格数={ta['到货资格数']} 补报次数={ta['补报次数']}")
    for item in ta["件与货位"]:
        print(f"      {item['件号']}: {item['当前位置']}（{item['区域']}）凭证={item['凭证来源']}")
    check("QS-A19 核账记录=12", ta["核账件数"] == 12)
    loc = {x["件号"]: x for x in ta["件与货位"]}
    check("P01 在仓内 IN-A-01", loc["A19-P01"]["当前位置"] == "IN-A-01")
    check("P12 在 CW-01", loc["A19-P12"]["当前位置"] == "CW-01")
    check("P02..P11 仍在 CW-02..CW-11",
          all(loc[f"A19-P{i:02d}"]["当前位置"] == f"CW-{i:02d}" for i in range(2, 12)))
    check("迟到报站未多产生收货资格（仍=1）", ta["到货资格数"] == 1)

    print("\n[8] 按 B20 原签收编号 QS-B20 查货位与核账")
    _, tb = call("GET", "/api/arrival-proof/signoffs/QS-B20")
    show("QS-B20 追溯", {k: tb.get(k) for k in
         ["来源", "签收编号", "原受理号", "签收状态", "确认件数", "核账件数", "件与货位"]})
    check("B20 核账 1 件", tb["核账件数"] == 1)
    check("B20 关联货位 CW-12", tb["件与货位"][0]["当前位置"] == "CW-12")

    print("\n[9] 终态货位排他核对（12 个货位每个至多一个有效占用）")
    _, slots = call("GET", "/api/arrival-proof/slots" + q(**{"仓库编号": WH}))
    seen: dict[str, str] = {}
    for s in slots:
        flag = "" if s["status"] == "空闲" else f" -> {s['piece_code']}"
        print(f"    {s['slot_no']}: {s['status']:<2} {s.get('paper_no') or '-':<5}{flag}")
        if s["status"] != "空闲":
            check(f"{s['slot_no']} 唯一占用", s["slot_no"] not in seen)
            seen[s["slot_no"]] = s["piece_code"]
    check("12 个货位全部有效占用", len(seen) == 12, f"实际 {len(seen)}")
    check("CW-01 = A19-P12", seen.get("CW-01") == "A19-P12", str(seen.get("CW-01")))
    check("CW-12 = B20-P01", seen.get("CW-12") == "B20-P01", str(seen.get("CW-12")))

    print("\n[10] 续办队列记录")
    _, queue = call("GET", "/api/arrival-proof/queue")
    for r in queue["requests"]:
        print(f"    申请 {r['request_no']}({r['paper_no']}) 状态={r['status']} "
              f"货位={r['slot_no'] or '-'} 重试={r['retry_count']}")
    for log in queue["logs"]:
        print(f"      日志 {log['request_no']} {log['action']}: {log['detail']}")
    if req_no:
        bq = next(r for r in queue["requests"] if r["request_no"] == req_no)
        check("B20 原申请最终=已入库", bq["status"] == "已入库")

    print("\n[11] 财务核账视图")
    _, ra = call("GET", "/api/arrival-proof/reconciliations" + q(**{"签收编号": "QS-A19"}))
    _, rb = call("GET", "/api/arrival-proof/reconciliations" + q(**{"签收编号": "QS-B20"}))
    check("A19 可核账 12 件", ra["核账件数"] == 12 and ra["可复核已交货件数"] == 12)
    check("B20 可核账 1 件", rb["核账件数"] == 1)

    print("\n[12] 历史已签收运单按原回执读取（种子 RECE-0001 / 运单2 已签收）")
    _, legacy = call("GET", "/api/arrival-proof/signoffs/RECE-0001")
    check("历史回执可按原编号读取", legacy.get("来源") == "历史签收回执（原回执读取）")
    check("历史运单仍为已签收", legacy.get("签收状态") == "已签收")

    print("\n[13] 到货资格总表：A19 两仓各一条，武汉这条补报多次仍唯一")
    _, quals = call("GET", "/api/arrival-proof/qualifications")
    for qual in quals:
        print(f"    {qual['qual_key']}: 来源={qual['source']} 凭证={qual['proof_kinds']} 补报次数={qual['report_count']}")
    a19wh = next(qual for qual in quals if qual["qual_key"] == f"A19@{WH}")
    check("A19@武汉 仅 1 条资格且补报 2 次", a19wh["report_count"] == 2)
    check("A19 跨仓共 2 条资格（成都条目不参与武汉交付）",
          sum(1 for qual in quals if qual["paper_no"] == "A19") == 2)

    result = {
        "A19_受理号": accept_no, "A19_签收编号": sign_no,
        "B20_申请号": req_no, "B20_签收编号": "QS-B20",
        "A19_最终核账件数": ta["核账件数"], "B20_核账件数": tb["核账件数"],
        "终态货位": seen,
        "A19_武汉到货资格数": 1,
    }
    (STATE_PATH.with_suffix(".result.json")).write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 78)
    print("阶段二核对结论（任务三问）")
    print("=" * 78)
    print("1) 另一票 B20 在 A19 已受理、更正未办完时申请最后货位：")
    print("   当时 CW-12 被 A19 的保留占用锁定，B20 不能入库；它以原申请号 SQ-B20-001")
    print("   进入续办队列，凭证与已卸状态保留；待 A19 末件改入腾出的 CW-01、CW-12 预留")
    print("   释放后，队列沿原申请自动分配 CW-12 并完成 QS-B20 确认与 1 件核账，无需重交凭证。")
    print("2) A19 在第 12 件真正卸货前可核账 11 件（前 11 件，QS-A19 部分签收）。")
    print("3) 重启后中转补报无效、终点补报有效但不新增资格；P01 移入仓内腾出 CW-01 供 P12")
    print("   实际卸货，库管沿原受理 SL-A19-001 补收重试，QS-A19 复用并增至 12 件核账；")
    print("   按原签收编号核对：A19 占 CW-01(P12)/CW-02..11(P02..P11)+IN-A-01(P01)，")
    print("   B20 占 CW-12；12 货位唯一占用；迟到报站未多产生任何收货资格。")
    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n阶段二断言：{len(checks) - len(failed)}/{len(checks)} 通过")
    if failed:
        print("失败项：" + "；".join(failed))
        sys.exit(1)


def main() -> None:
    phase = sys.argv[1] if len(sys.argv) > 1 else "all"
    if phase == "phase1":
        phase1()
    elif phase == "phase2":
        phase2()
    elif phase == "all":
        phase1()
        phase2()
    else:
        print(f"未知阶段 {phase}")
        sys.exit(2)


if __name__ == "__main__":
    main()
