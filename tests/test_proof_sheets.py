"""Tests for the 校样单 (before/after same-frame proof sheet) feature.

Covers the spec's hard cases:
  * the greedy first-pair trap where taking one obvious pair loses a shot —
    the exact mask-DP optimizer must return the maximum shot count;
  * passes still unreported: open on reported results first, then re-collect
    the frozen original table after new reports and after a "restart";
  * wait mode listing pending passes without issuing;
  * no pair -> reason + reusable sheet number; same number + changed groups
    is refused (409); same number + same groups replays the original;
  * re-reads that the deduped ledger collapsed still count for the later
    pass that reported them;
  * validation, aliases, top-level route, docs exposure and concurrency.
"""

from __future__ import annotations

import itertools
import concurrent.futures

import pytest
from fastapi.testclient import TestClient

from app import db, service
from app.main import app
from app.service import ApiError, ProofChoice, maximize_proof_pairs


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def make_shift(client, loads: int = 8, frames: int = 1000) -> int:
    resp = client.post("/api/shifts", json={"label": "proof-test", "max_loads": loads, "max_frames": frames})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def make_order(client, shift_id: int, shots: list[dict], offset: int = 0, reel: str = "PROOF-REEL") -> int:
    resp = client.post(
        f"/api/orders?shift_id={shift_id}",
        json={"reel_code": reel, "offset": offset, "shots": shots},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def shot(code: str, start: int, end: int) -> dict:
    return {"code": code, "pic_start": start, "pic_end": end}


def seed_scan(
    client,
    order_id: int,
    seq: int,
    pic_range: tuple[int, int],
    pic_read: list[int] | None,
    offset: int = 0,
    explicit_id: int | None = None,
) -> int:
    """Insert one scan directly, then report its picture frames through the
    real report endpoint (so per-pass evidence is persisted by production
    code).  ``pic_read=None`` leaves the pass open (未回报)."""
    ps, pe = pic_range
    with db.tx() as conn:
        if explicit_id is not None:
            cur = conn.execute(
                """
                INSERT INTO scans
                    (id, order_id, seq, pic_start, pic_end, sound_start, sound_end,
                     frames_charged, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (explicit_id, order_id, seq, ps, pe, ps + offset, pe + offset,
                 pe - ps + 1, service._now()),
            )
            scan_id = explicit_id
        else:
            cur = conn.execute(
                """
                INSERT INTO scans
                    (order_id, seq, pic_start, pic_end, sound_start, sound_end,
                     frames_charged, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (order_id, seq, ps, pe, ps + offset, pe + offset,
                 pe - ps + 1, service._now()),
            )
            scan_id = int(cur.lastrowid)

    if pic_read is not None:
        resp = client.post(
            f"/api/scans/{scan_id}/report",
            json={"pic_read": list(pic_read), "sound_read": []},
        )
        assert resp.status_code == 200, resp.text
    return scan_id


def scan_id_of(order_id: int, seq: int) -> int:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id FROM scans WHERE order_id = ? AND seq = ?", (order_id, seq)
        ).fetchone()
    assert row is not None
    return int(row["id"])


def open_sheet(client, order_id: int, sheet_no: str, before, after, mode: str | None = None,
               path_style: str = "order"):
    body: dict = {"sheet_no": sheet_no, "before_passes": list(before), "after_passes": list(after)}
    if mode is not None:
        body["pending_mode"] = mode
    if path_style == "order":
        return client.post(f"/api/orders/{order_id}/proof-sheets", json=body)
    body["order_id"] = order_id
    return client.post("/api/proof-sheets", json=body)


# ---------------------------------------------------------------------------
# the required greedy trap
# ---------------------------------------------------------------------------


def test_greedy_first_pair_loses_shot_optimizer_maximizes(client):
    """Topology:

    shots  JIA@100  YI@200  BING@300

    before group [1, 2]:
      seq1 (B1) segment 100-200 reports {100,200}
      seq2 (B2) segment 300    reports {300}
    after group [3, 4]:
      seq3 (A1) segment 100-300 reports {100,300}
      seq4 (A2) segment 200    reports {200}

    A naive first-fit that takes JIA's obvious pair (frame 100, B1+A1)
    consumes the only passes for YI (needs B1) and BING (needs A1),
    yielding 1 shot.  The optimum is YI=(B1,A2)+BING=(B2,A1) -> 2 shots.
    """
    shift = make_shift(client)
    order = make_order(
        client, shift,
        [shot("JIA", 100, 100), shot("YI", 200, 200), shot("BING", 300, 300)],
        reel="PROOF-TRAP",
    )

    seed_scan(client, order, 1, (100, 200), [100, 200])
    seed_scan(client, order, 2, (300, 300), [300])
    seed_scan(client, order, 3, (100, 300), [100, 300])
    seed_scan(client, order, 4, (200, 200), [200])

    resp = open_sheet(client, order, "PS-TRAP-1", [1, 2], [3, 4])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "issued"
    assert body["pair_count"] == 2
    assert body["max_sampled_shots"] == 2

    picked = {
        (p["shot_code"], p["frame_no"], p["before_pass_seq"], p["after_pass_seq"])
        for p in body["pairs"]
    }
    assert picked == {
        ("YI", 200, 1, 4),
        ("BING", 300, 2, 3),
    }
    # The tempting JIA pair was deliberately not taken.
    assert all(p["shot_code"] != "JIA" for p in body["pairs"])

    # Film order and workstation-facing fields.
    assert [p["shot_code"] for p in body["pairs"]] == ["YI", "BING"]
    first = body["pairs"][0]
    assert first["frame_no"] == 200
    assert first["before_pass_seq"] == 1 and first["after_pass_seq"] == 4
    assert first["before_scan_id"] > 0 and first["after_scan_id"] > 0
    assert first["workstation_pick"]["before_pass"] == "第 1 趟"

    # Every pass is used at most once.
    used = [p["before_pass_seq"] for p in body["pairs"]] + [
        p["after_pass_seq"] for p in body["pairs"]
    ]
    assert sorted(used) == [1, 2, 3, 4]


def test_matcher_is_exact_against_bruteforce_random():
    """Random tiny instances: the mask DP must equal exhaustive search."""
    rng = __import__("random").Random(20261205)

    def brute(option_layers):
        best = 0
        for combo in itertools.product(*[[None, *opts] for opts in option_layers]):
            bm = am = 0
            count = 0
            ok = True
            for opt in combo:
                if opt is None:
                    continue
                bbit, abit, _choice = opt
                if bm & bbit or am & abit:
                    ok = False
                    break
                bm |= bbit
                am |= abit
                count += 1
            if ok:
                best = max(best, count)
        return best

    for trial in range(300):
        n_shots = rng.randint(0, 6)
        nb = rng.randint(1, 3)
        na = rng.randint(1, 3)
        layers = []
        for s in range(n_shots):
            opts = []
            for bi in range(nb):
                for ai in range(na):
                    if rng.random() < 0.45:
                        choice = ProofChoice(
                            shot_code=f"S{s}", shot_order=s, frame_no=bi * 10 + ai,
                            before_seq=bi + 1, after_seq=ai + 1,
                            before_scan_id=bi + 1, after_scan_id=ai + 1,
                        )
                        opts.append((1 << bi, 1 << ai, choice))
            layers.append(opts)

        result = maximize_proof_pairs(layers)
        assert len(result) == brute(layers), trial

        # Feasibility: distinct shots and distinct passes.
        assert len({c.shot_code for c in result}) == len(result)
        assert len({c.before_scan_id for c in result}) == len(result)
        assert len({c.after_scan_id for c in result}) == len(result)


# ---------------------------------------------------------------------------
# unreported passes: partial open, frozen re-collect, restart
# ---------------------------------------------------------------------------


def test_partial_open_freezes_table_against_new_reports_and_restart(client):
    shift = make_shift(client)
    order = make_order(
        client, shift, [shot("A", 100, 102), shot("B", 200, 202)], reel="PROOF-PEND"
    )

    seq1 = seed_scan(client, order, 1, (100, 102), [100, 101, 102])   # before, A
    seq2 = seed_scan(client, order, 2, (200, 202), None)             # before, B — 未回报
    seq3 = seed_scan(client, order, 3, (100, 102), [100, 101, 102]) # after, A
    seq4 = seed_scan(client, order, 4, (200, 202), [200, 201, 202]) # after, B

    # Default mode opens on reported results: only A can be paired now.
    resp = open_sheet(client, order, "PS-PEND-1", [1, 2], [3, 4])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "issued"
    assert body["pair_count"] == 1
    assert body["pairs"][0]["shot_code"] == "A"
    assert body["pairs"][0]["frame_no"] == 100
    assert body["pairs"][0]["before_pass_seq"] == 1
    assert body["pairs"][0]["after_pass_seq"] == 3
    assert body["pending_count"] == 1
    assert [p["seq"] for p in body["pending_passes"]] == [2]
    assert body["pending_passes"][0]["scan_id"] == seq2
    assert "仍有 1 趟未回报" in body["note"]

    frozen_pairs = body["pairs"]

    # The pending pass reports afterwards: B becomes matchable.
    report = client.post(
        f"/api/scans/{seq2}/report", json={"pic_read": [200, 201, 202], "sound_read": []}
    )
    assert report.status_code == 200, report.text

    # Same number + same groups -> original table, not recomputed.
    again = open_sheet(client, order, "PS-PEND-1", [1, 2], [3, 4])
    assert again.status_code == 200, again.text
    replay = again.json()
    assert replay["recollect"] is True
    assert replay["pair_count"] == 1
    assert replay["pairs"] == frozen_pairs
    assert all(p["shot_code"] != "B" for p in replay["pairs"])

    # GET by sheet number and by order scope both return the frozen table.
    got = client.get("/api/proof-sheets/PS-PEND-1")
    assert got.status_code == 200
    assert got.json()["pairs"] == frozen_pairs
    got_order = client.get(f"/api/orders/{order}/proof-sheets/PS-PEND-1")
    assert got_order.status_code == 200
    assert got_order.json()["pair_count"] == 1

    # Simulate a process restart: a brand-new app client against the same
    # SQLite file must serve the persisted original table.
    with TestClient(app) as restarted:
        r = restarted.get("/api/proof-sheets/PS-PEND-1")
        assert r.status_code == 200, r.text
        restart_body = r.json()
        assert restart_body["pair_count"] == 1
        assert restart_body["pairs"] == frozen_pairs
        assert restart_body["pending_passes"] == body["pending_passes"]


def test_wait_mode_lists_pending_and_does_not_issue(client):
    shift = make_shift(client)
    order = make_order(client, shift, [shot("A", 100, 102)], reel="PROOF-WAIT")

    seed_scan(client, order, 1, (100, 102), [100, 101, 102])  # before reported
    seed_scan(client, order, 2, (100, 102), [100, 101, 102])  # after reported
    seed_scan(client, order, 3, (100, 102), None)             # before extra, pending

    resp = open_sheet(client, order, "PS-WAIT-1", [1, 3], [2], mode="wait")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "pending_reports"
    assert body["issued"] is False
    assert body["pair_count"] == 0
    assert [p["seq"] for p in body["pending_passes"]] == [3]
    assert "稍后再领" in body["message"] or "再次开单" in body["message"]

    # Nothing was persisted under that number.
    assert client.get("/api/proof-sheets/PS-WAIT-1").status_code == 404

    # The restorer comes back and opens with the default partial mode: the
    # reported passes already yield the A pair; the pending pass stays listed.
    issued = open_sheet(client, order, "PS-WAIT-1", [1, 3], [2])
    assert issued.status_code == 201, issued.text
    ib = issued.json()
    assert ib["status"] == "issued"
    assert ib["pair_count"] == 1
    pair = ib["pairs"][0]
    assert pair["shot_code"] == "A"
    assert pair["frame_no"] == 100
    assert pair["before_pass_seq"] == 1
    assert pair["after_pass_seq"] == 2
    assert pair["before_scan_id"] == scan_id_of(order, 1)
    assert pair["after_scan_id"] == scan_id_of(order, 2)
    assert [p["seq"] for p in ib["pending_passes"]] == [3]


# ---------------------------------------------------------------------------
# no pairs -> reason + reusable number; same number group change refused
# ---------------------------------------------------------------------------


def test_no_pairs_reason_reuses_number_and_group_change_is_rejected(client):
    shift = make_shift(client)
    order = make_order(
        client, shift, [shot("A", 100, 104), shot("B", 200, 204)], reel="PROOF-EMPTY"
    )

    seed_scan(client, order, 1, (100, 104), [100, 101, 102, 103, 104])  # before: A frames
    seed_scan(client, order, 2, (200, 204), [200, 201, 202, 203, 204])  # after: B frames only

    resp = open_sheet(client, order, "PS-EMPTY-1", [1], [2])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "no_pairs"
    assert body["issued"] is False
    assert body["pair_count"] == 0
    assert body["reason_code"] == "NO_COMMON_REPORTED_FRAME"
    assert body["sheet_no_reusable"] is True
    assert body["diagnostics"]["common_pic_frames_between_groups"] == []
    assert client.get("/api/proof-sheets/PS-EMPTY-1").status_code == 404

    # A new after pass covering A makes the same sheet number usable.
    seed_scan(client, order, 3, (100, 104), [100, 101, 102, 103, 104])
    reused = open_sheet(client, order, "PS-EMPTY-1", [1], [3])
    assert reused.status_code == 201, reused.text
    assert reused.json()["pair_count"] == 1
    assert reused.json()["pairs"][0]["shot_code"] == "A"

    # Same number + same groups -> original table (200 replay).
    replay = open_sheet(client, order, "PS-EMPTY-1", [1], [3])
    assert replay.status_code == 200
    assert replay.json()["recollect"] is True
    assert replay.json()["pairs"] == reused.json()["pairs"]

    # Same number + changed groups -> 409 and the original stays intact.
    changed = open_sheet(client, order, "PS-EMPTY-1", [1], [2])
    assert changed.status_code == 409
    err = changed.json()["error"]
    assert err["code"] == "PROOF_SHEET_GROUP_MISMATCH"
    assert err["details"]["stored_groups"] == {"before": [1], "after": [3]}
    assert err["details"]["requested_groups"] == {"before": [1], "after": [2]}

    still = client.get("/api/proof-sheets/PS-EMPTY-1").json()
    assert still["pair_count"] == 1
    assert still["pairs"][0]["after_pass_seq"] == 3

    listing = client.get(f"/api/orders/{order}/proof-sheets").json()
    assert [s["sheet_no"] for s in listing["sheets"]] == ["PS-EMPTY-1"]
    assert listing["sheets"][0]["pair_count"] == 1


def test_all_passes_unreported_gives_distinct_reason(client):
    shift = make_shift(client)
    order = make_order(client, shift, [shot("A", 100, 100)], reel="PROOF-ALLPEND")
    seed_scan(client, order, 1, (100, 100), None)
    seed_scan(client, order, 2, (100, 100), None)

    resp = open_sheet(client, order, "PS-ALLPEND", [1], [2])
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "no_pairs"
    assert body["reason_code"] == "NO_PASS_REPORTED"
    assert client.get("/api/proof-sheets/PS-ALLPEND").status_code == 404


# ---------------------------------------------------------------------------
# re-reads count per reporting pass
# ---------------------------------------------------------------------------


def test_reread_collapsed_in_ledger_still_counts_for_later_pass(client):
    shift = make_shift(client)
    order = make_order(client, shift, [shot("A", 100, 100)], reel="PROOF-REREAD")

    first_id = seed_scan(client, order, 1, (100, 100), [100])
    second_id = seed_scan(client, order, 2, (100, 100), [100])  # 重读同一格
    third_id = seed_scan(client, order, 3, (100, 100), [100])

    # The deduped legacy ledger keeps only the first attribution...
    with db.connect() as conn:
        ledger = conn.execute(
            "SELECT scan_id FROM reads WHERE order_id=? AND path='pic' AND frame_no=100",
            (order,),
        ).fetchall()
        assert len(ledger) == 1
        assert int(ledger[0]["scan_id"]) == first_id
        # ...while per-pass evidence records the re-read on every pass.
        per_pass = {
            (int(r["scan_id"]), int(r["frame_no"]))
            for r in conn.execute("SELECT scan_id, frame_no FROM scan_pic_frames")
        }
    assert per_pass == {(first_id, 100), (second_id, 100), (third_id, 100)}

    # Open with the LATER re-reading pass as the sole before pass.
    resp = open_sheet(client, order, "PS-REREAD", [2], [3])
    assert resp.status_code == 201, resp.text
    pair = resp.json()["pairs"][0]
    assert pair["shot_code"] == "A"
    assert pair["frame_no"] == 100
    assert pair["before_pass_seq"] == 2
    assert pair["before_scan_id"] == second_id
    assert pair["after_pass_seq"] == 3
    assert pair["after_scan_id"] == third_id


# ---------------------------------------------------------------------------
# validation, aliases, routing, docs
# ---------------------------------------------------------------------------


def test_request_validation_and_alias_and_id_fallback(client):
    shift = make_shift(client)
    order = make_order(client, shift, [shot("A", 100, 102)], reel="PROOF-VALID")
    seed_scan(client, order, 1, (100, 102), [100, 101, 102])
    seed_scan(client, order, 2, (100, 102), [100, 101, 102])
    # A scan whose global id differs from its order-local seq.
    seed_scan(client, order, 7, (100, 102), [100], explicit_id=9001)

    # 9 passes exceeds the 1..8 limit.
    r = client.post(
        f"/api/orders/{order}/proof-sheets",
        json={"sheet_no": "X-TOO-MANY", "before_passes": list(range(1, 10)), "after_passes": [2]},
    )
    assert r.status_code == 422

    # Empty group.
    r = open_sheet(client, order, "X-EMPTY", [], [2])
    assert r.status_code == 422

    # Duplicate ref inside one group.
    r = client.post(
        f"/api/orders/{order}/proof-sheets",
        json={"sheet_no": "X-DUP", "before_passes": [1, 1], "after_passes": [2]},
    )
    assert r.status_code == 422

    # Bad pending mode.
    r = client.post(
        f"/api/orders/{order}/proof-sheets",
        json={"sheet_no": "X-MODE", "before_passes": [1], "after_passes": [2], "pending_mode": "later"},
    )
    assert r.status_code == 422

    # Overlapping groups (same pass on both sides) -> semantic 422 envelope.
    r = open_sheet(client, order, "X-OVERLAP", [1], [1])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "PASS_GROUPS_OVERLAP"

    # Unknown pass ref.
    r = open_sheet(client, order, "X-UNKNOWN", [99], [2])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "PASS_NOT_IN_ORDER"
    assert 1 in r.json()["error"]["details"]["available_seqs"]

    # Top-level route + alias field names + scan-id fallback resolution.
    r = client.post(
        "/api/proof-sheets",
        json={
            "order_id": order,
            "proof_sheet_no": "PS-ALIAS-1",
            "before_pass_seqs": [1],
            "after_pass_ids": [9001],  # global scan id of seq 7
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["pair_count"] == 1
    pair = body["pairs"][0]
    assert pair["before_pass_seq"] == 1
    assert pair["after_pass_seq"] == 7
    assert pair["after_scan_id"] == 9001

    # Top-level route without order_id is a clear 422.
    r = client.post("/api/proof-sheets", json={"sheet_no": "X-NOORDER", "before_passes": [1], "after_passes": [2]})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "ORDER_ID_REQUIRED"

    # Sheet number cannot cross orders.
    other = make_order(client, shift, [shot("B", 500, 500)], reel="PROOF-OTHER")
    seed_scan(client, other, 1, (500, 500), [500])
    seed_scan(client, other, 2, (500, 500), [500])
    r = client.post(
        f"/api/orders/{other}/proof-sheets",
        json={"sheet_no": "PS-ALIAS-1", "before_passes": [1], "after_passes": [2]},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SHEET_NO_TAKEN"


def test_docs_and_openapi_expose_proof_endpoints(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/orders/{order_id}/proof-sheets" in spec["paths"]
    assert "/api/proof-sheets" in spec["paths"]
    assert "/api/proof-sheets/{sheet_no}" in spec["paths"]
    assert "post" in spec["paths"]["/api/orders/{order_id}/proof-sheets"]
    assert "get" in spec["paths"]["/api/orders/{order_id}/proof-sheets"]
    assert "post" in spec["paths"]["/api/proof-sheets"]
    assert "get" in spec["paths"]["/api/proof-sheets/{sheet_no}"]
    tags = {t["name"] for t in spec["tags"]}
    assert "校样单" in tags


# ---------------------------------------------------------------------------
# concurrency: same new sheet number opened twice at once -> one row, same table
# ---------------------------------------------------------------------------


def test_concurrent_open_same_sheet_no_persists_once(client):
    shift = make_shift(client)
    order = make_order(client, shift, [shot("A", 100, 100), shot("B", 200, 200)], reel="PROOF-RACE")
    seed_scan(client, order, 1, (100, 200), [100, 200])
    seed_scan(client, order, 2, (200, 200), [200])
    seed_scan(client, order, 3, (100, 200), [100, 200])
    seed_scan(client, order, 4, (100, 100), [100])

    def open_one():
        try:
            return "ok", service.open_proof_sheet(order, "PS-RACE", [1, 2], [3, 4], "open")
        except ApiError as exc:  # pragma: no cover - race must not error
            return "err", exc.code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: open_one(), range(2)))

    assert all(status == "ok" for status, _ in results), results
    with db.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM proof_sheets WHERE sheet_no = 'PS-RACE'"
        ).fetchone()["c"]
        pair_rows = conn.execute(
            "SELECT COUNT(*) AS c FROM proof_pairs ps JOIN proof_sheets s ON s.id = ps.sheet_id "
            "WHERE s.sheet_no = 'PS-RACE'"
        ).fetchone()["c"]
    assert count == 1
    assert pair_rows >= 1
    bodies = [body for _, body in results]
    assert {b["pair_count"] for b in bodies} == {bodies[0]["pair_count"]}
    assert bodies[0]["pair_count"] >= 1
