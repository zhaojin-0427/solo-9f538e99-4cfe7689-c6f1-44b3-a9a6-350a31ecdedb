"""Command-line demo for the 校样单 (before/after same-frame proof sheet) API.

Uses only the Python standard library and talks to a running service, e.g.

    docker compose up --build
    python scripts/demo_proof_sheet.py --base-url http://localhost:8000

The script seeds its own data through the ordinary shift/order/claim/report
endpoints.  The key topology is produced with the service's tight-load
bridging: the first pass reads only the middle frame; the next claimed pass
is the merged segment and re-reads that same frame, so the two 趟 groups
have a genuine 同号画格 pair even though the deduped ledger records the frame
only once per order/path.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def must(base: str, method: str, path: str, body: dict | None = None, expect: int = 200) -> dict:
    status, payload = call(base, method, path, body)
    if status != expect:
        raise SystemExit(f"{method} {path} -> {status} (expected {expect}): "
                         f"{json.dumps(payload, ensure_ascii=False)}")
    return payload


def show(title: str, body: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def open_sheet(base: str, order_id: int, sheet_no: str, before: list[int], after: list[int],
               mode: str | None = None):
    body: dict = {"sheet_no": sheet_no, "before_passes": before, "after_passes": after}
    if mode:
        body["pending_mode"] = mode
    return call(base, "POST", f"/api/orders/{order_id}/proof-sheets", body)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    # ------------------------------------------------------------------
    # Scenario A: one shot, two passes sharing frame 105 (a re-read).
    # ------------------------------------------------------------------
    print("########## 场景 A：调光前后两趟同格 105 对照（含重读） ##########")
    shift = must(base, "POST", "/api/shifts",
                 {"label": "proof-demo-A", "max_loads": 2, "max_frames": 100}, 201)
    order_a = must(base, "POST", f"/api/orders?shift_id={shift['id']}", {
        "reel_code": "PROOF-DEMO-A",
        "offset": 0,
        "shots": [{"code": "A", "pic_start": 100, "pic_end": 110}],
    }, 201)
    oa = order_a["id"]

    claim1 = must(base, "POST", f"/api/orders/{oa}/claims", {"note": "前组第 1 趟"}, 201)
    scan1 = claim1["scan"]["id"]
    assert claim1["scan"]["seq"] == 1
    must(base, "POST", f"/api/scans/{scan1}/report",
         {"pic_read": [105], "sound_read": [105]})

    plan = must(base, "GET", f"/api/orders/{oa}/plan")
    print("合并后计划扫幅:", [(p["pic_range"], p["frames_charged"]) for p in plan["passes"]])

    claim2 = must(base, "POST", f"/api/orders/{oa}/claims", {"note": "后组第 2 趟（过桥合并）"}, 201)
    scan2 = claim2["scan"]["id"]
    assert claim2["scan"]["seq"] == 2
    must(base, "POST", f"/api/scans/{scan2}/report",
         {"pic_read": list(range(100, 111)), "sound_read": list(range(100, 111))})

    status, sheet = open_sheet(base, oa, "PROOF-DEMO-001", [1], [2])
    show("开校样单 PROOF-DEMO-001（前=[1] 后=[2]）", sheet)
    assert status == 201 and sheet["pair_count"] == 1, sheet
    pair = sheet["pairs"][0]
    assert (pair["shot_code"], pair["frame_no"],
            pair["before_pass_seq"], pair["after_pass_seq"]) == ("A", 105, 1, 2), pair
    print(f"[OK] 配出一对：镜头 {pair['shot_code']} 画格 {pair['frame_no']} "
          f"前第 {pair['before_pass_seq']} 趟 / 后第 {pair['after_pass_seq']} 趟")

    status, replay = open_sheet(base, oa, "PROOF-DEMO-001", [1], [2])
    show("同号同组重领（应回原表，recollect=true）",
         {"http_status": status, "recollect": replay.get("recollect"),
          "pair_count": replay.get("pair_count"), "pairs": replay.get("pairs")})
    assert status == 200 and replay["recollect"] is True and replay["pairs"] == sheet["pairs"]

    status, conflict = open_sheet(base, oa, "PROOF-DEMO-001", [2], [1])
    show("同号改组（应 409 退回）", {"http_status": status, "error": conflict.get("error")})
    assert status == 409 and conflict["error"]["code"] == "PROOF_SHEET_GROUP_MISMATCH"

    # ------------------------------------------------------------------
    # Scenario B: no common frame -> reason, number stays reusable.
    # ------------------------------------------------------------------
    print("\n########## 场景 B：两组无同号画格，凑不出一对 ##########")
    shift_b = must(base, "POST", "/api/shifts",
                   {"label": "proof-demo-B", "max_loads": 4, "max_frames": 50}, 201)
    order_b = must(base, "POST", f"/api/orders?shift_id={shift_b['id']}", {
        "reel_code": "PROOF-DEMO-B",
        "offset": 0,
        "shots": [{"code": "A", "pic_start": 200, "pic_end": 200},
                  {"code": "B", "pic_start": 300, "pic_end": 300}],
    }, 201)
    ob = order_b["id"]
    c1 = must(base, "POST", f"/api/orders/{ob}/claims", {}, 201)
    must(base, "POST", f"/api/scans/{c1['scan']['id']}/report",
         {"pic_read": [200], "sound_read": [200]})
    c2 = must(base, "POST", f"/api/orders/{ob}/claims", {}, 201)
    must(base, "POST", f"/api/scans/{c2['scan']['id']}/report",
         {"pic_read": [300], "sound_read": [300]})

    status, empty = open_sheet(base, ob, "PROOF-DEMO-EMPTY", [1], [2])
    show("开单结果（no_pairs + 原因）", empty)
    assert status == 200 and empty["status"] == "no_pairs"
    assert empty["reason_code"] == "NO_COMMON_REPORTED_FRAME"
    status, _ = call(base, "GET", "/api/proof-sheets/PROOF-DEMO-EMPTY")
    assert status == 404  # 不成单不占号

    # ------------------------------------------------------------------
    # Scenario C: a pass is still open -> partial open freezes a real pair;
    # wait mode lists the pending pass; later report does not reshuffle.
    #
    # Topology via the real planner: the first pass reads three isolated
    # frames (402/405/408) inside one wide shot, leaving four required runs
    # with three 1-frame gaps.  With 4 loads the planner merges exactly the
    # smallest first gap, so seq2's segment is [400,404] (which re-reads
    # frame 402 from seq1).  Seq3 is then claimed over [406,407] and left
    # unreported.
    # ------------------------------------------------------------------
    print("\n########## 场景 C：有趟未回报：先开单 / 列待报 / 重领不换样 ##########")
    shift_c = must(base, "POST", "/api/shifts",
                   {"label": "proof-demo-C", "max_loads": 4, "max_frames": 300}, 201)
    order_c = must(base, "POST", f"/api/orders?shift_id={shift_c['id']}", {
        "reel_code": "PROOF-DEMO-C",
        "offset": 0,
        "shots": [{"code": "C", "pic_start": 400, "pic_end": 420}],
    }, 201)
    oc = order_c["id"]

    c1 = must(base, "POST", f"/api/orders/{oc}/claims", {}, 201)  # seq1 [400,420]
    assert c1["scan"]["pic_range"] == [400, 420]
    must(base, "POST", f"/api/scans/{c1['scan']['id']}/report",
         {"pic_read": [402, 405, 408], "sound_read": [402, 405, 408]})

    plan = must(base, "GET", f"/api/orders/{oc}/plan")
    print("拆出的待补 runs / 计划扫幅:",
          [(p["pic_range"], p["frames_charged"]) for p in plan["passes"]])
    c2 = must(base, "POST", f"/api/orders/{oc}/claims", {}, 201)  # seq2 merged [400,404]
    assert c2["scan"]["seq"] == 2 and c2["scan"]["pic_range"] == [400, 404], c2["scan"]
    must(base, "POST", f"/api/scans/{c2['scan']['id']}/report",
         {"pic_read": list(range(400, 405)), "sound_read": list(range(400, 405))})

    plan2 = must(base, "GET", f"/api/orders/{oc}/plan")
    print("第二次回报后计划扫幅:", [(p["pic_range"], p["frames_charged"]) for p in plan2["passes"]])
    c3 = must(base, "POST", f"/api/orders/{oc}/claims", {}, 201)  # seq3 [406,407]，先不回报
    assert c3["scan"]["seq"] == 3 and c3["scan"]["pic_range"] == [406, 407], c3["scan"]

    status, partial = open_sheet(base, oc, "PROOF-DEMO-PEND", [1], [2, 3])
    show("按已报结果先开单（后组含未回报第 3 趟）", partial)
    assert status == 201 and partial["pair_count"] == 1, partial
    p = partial["pairs"][0]
    assert (p["shot_code"], p["frame_no"], p["before_pass_seq"], p["after_pass_seq"]) == (
        "C", 402, 1, 2), p
    assert [x["seq"] for x in partial["pending_passes"]] == [3]
    frozen = partial["pairs"]

    status, waiting = open_sheet(base, oc, "PROOF-DEMO-WAIT", [1, 3], [2], mode="wait")
    show("wait 模式：只列待报趟", {"http_status": status, **waiting})
    assert status == 200 and waiting["status"] == "pending_reports"
    assert [x["seq"] for x in waiting["pending_passes"]] == [3]

    # The pending pass reports; re-collecting the first sheet still gives the
    # original table.
    must(base, "POST", f"/api/scans/{c3['scan']['id']}/report",
         {"pic_read": [406, 407], "sound_read": [406, 407]})
    status, replay = open_sheet(base, oc, "PROOF-DEMO-PEND", [1], [2, 3])
    assert status == 200 and replay["recollect"] is True and replay["pairs"] == frozen
    show("待报趟回报后重领 PROOF-DEMO-PEND（原表不变）",
         {"recollect": replay["recollect"], "pairs": replay["pairs"],
          "pending_passes": replay["pending_passes"]})

    print("\n[ALL DEMO CHECKS PASSED] 校样单接口流程演示完成。")


if __name__ == "__main__":
    main()
