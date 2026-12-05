"""Domain logic for the sound-film re-scan order service.

Vocabulary used throughout:
  * shift   – 班次.  Carries the two hard limits: loads and scanned frames.
  * order   – 返扫单 for one reel.  One order holds several shots.
  * shot    – 镜头.  A contiguous picture range; its sound range is the
              picture range shifted by the order's fixed offset.
  * scan    – 一趟/装片.  One contiguous picture segment actually scanned.
  * pass    – 计划中的一趟 from the planner (before it is claimed).

Accounting rules implemented here:
  * A claim charges the *whole* segment length plus one load, immediately.
    A failed pass is never refunded.
  * Only one scan may be open per order; the next claim waits for the report.
  * Reports list the frames actually read on each path.  A report is idempotent
    (same body -> one accounting entry) and immutable (different body -> 409).
  * The planner rebuilds from confirmed reads and the remaining shift allowance;
    it bridges gaps only when the load limit forces it (scanned gaps are charged).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from . import db


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return body


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compress_frames(frames: Iterable[int]) -> list[list[int]]:
    """Collapse a set of frame numbers into inclusive [start, end] ranges."""
    nums = sorted(set(frames))
    if not nums:
        return []
    out: list[list[int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        out.append([start, prev])
        start = prev = n
    out.append([start, prev])
    return out


# ---------------------------------------------------------------------------
# shifts
# ---------------------------------------------------------------------------


def create_shift(label: str | None, max_loads: int, max_frames: int) -> dict[str, Any]:
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO shifts (label, max_loads, max_frames, created_at) VALUES (?, ?, ?, ?)",
            (label, max_loads, max_frames, _now()),
        )
        shift_id = int(cur.lastrowid)
        row = _shift_row(conn, shift_id)
    return _shift_view(row)


def get_shift(shift_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = _shift_row(conn, shift_id)
        if row is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"班次 {shift_id} 不存在")
        return _shift_view(row)
    finally:
        conn.close()


def _shift_row(conn: sqlite3.Connection, shift_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)).fetchone()


def _shift_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "label": row["label"],
        "max_loads": row["max_loads"],
        "max_frames": row["max_frames"],
        "loads_used": row["loads_used"],
        "frames_used": row["frames_used"],
        "remaining": {
            "loads": row["max_loads"] - row["loads_used"],
            "frames": row["max_frames"] - row["frames_used"],
        },
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# orders
# ---------------------------------------------------------------------------


def create_order(
    shift_id: int,
    reel_code: str,
    offset: int,
    shots: list[dict[str, Any]],
) -> dict[str, Any]:
    codes: set[str] = set()
    prepared: list[dict[str, Any]] = []

    for shot in shots:
        code = str(shot["code"]).strip()
        if not code:
            raise ApiError(422, "INVALID_SHOT", "镜头编号不能为空")
        if code in codes:
            raise ApiError(422, "INVALID_SHOT", f"镜头编号重复: {code}")
        codes.add(code)

        pic_start = int(shot["pic_start"])
        pic_end = int(shot["pic_end"])
        if pic_start < 0 or pic_end < pic_start:
            raise ApiError(
                422,
                "INVALID_SHOT_RANGE",
                f"镜头 {code} 的画格范围无效: {pic_start}-{pic_end}",
            )
        sound_start = pic_start + offset
        sound_end = pic_end + offset
        if sound_start < 0:
            raise ApiError(
                422,
                "INVALID_SOUND_RANGE",
                f"镜头 {code} 的声带范围经偏移后为负: {sound_start}",
            )

        pre_pic = sorted({int(f) for f in shot.get("pre_read_pic", [])})
        pre_sound = sorted({int(f) for f in shot.get("pre_read_sound", [])})
        bad_pic = [f for f in pre_pic if not (pic_start <= f <= pic_end)]
        if bad_pic:
            raise ApiError(
                422,
                "INVALID_PRE_READ",
                f"镜头 {code} 的已读画格超出画幅范围",
                {"frame_path": "pic", "frames": bad_pic},
            )
        bad_sound = [f for f in pre_sound if not (sound_start <= f <= sound_end)]
        if bad_sound:
            raise ApiError(
                422,
                "INVALID_PRE_READ",
                f"镜头 {code} 的已读声带格超出声幅范围",
                {"frame_path": "sound", "frames": bad_sound},
            )
        prepared.append(
            {
                "code": code,
                "pic_start": pic_start,
                "pic_end": pic_end,
                "sound_start": sound_start,
                "sound_end": sound_end,
                "pre_pic": pre_pic,
                "pre_sound": pre_sound,
            }
        )

    # Overlapping picture ranges would make a frame ambiguous for delivery
    # marking, so reject them up front.
    ordered = sorted(prepared, key=lambda s: s["pic_start"])
    for prev, cur in zip(ordered, ordered[1:]):
        if cur["pic_start"] <= prev["pic_end"]:
            raise ApiError(
                422,
                "SHOTS_OVERLAP",
                f"镜头 {prev['code']} 与 {cur['code']} 的画格范围重叠",
                {
                    "first": {"code": prev["code"], "range": [prev["pic_start"], prev["pic_end"]]},
                    "second": {"code": cur["code"], "range": [cur["pic_start"], cur["pic_end"]]},
                },
            )

    with db.tx() as conn:
        shift = _shift_row(conn, shift_id)
        if shift is None:
            raise ApiError(404, "SHIFT_NOT_FOUND", f"班次 {shift_id} 不存在")
        exists = conn.execute(
            "SELECT id FROM orders WHERE shift_id = ? AND reel_code = ?",
            (shift_id, reel_code),
        ).fetchone()
        if exists:
            raise ApiError(
                409,
                "REEL_ALREADY_ORDERED",
                f"该班次下胶片 {reel_code} 已有返扫单",
                {"order_id": exists["id"]},
            )

        cur = conn.execute(
            "INSERT INTO orders (shift_id, reel_code, offset, created_at) VALUES (?, ?, ?, ?)",
            (shift_id, reel_code, offset, _now()),
        )
        order_id = int(cur.lastrowid)

        for shot in prepared:
            cur = conn.execute(
                """
                INSERT INTO shots
                    (order_id, code, pic_start, pic_end, sound_start, sound_end)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    shot["code"],
                    shot["pic_start"],
                    shot["pic_end"],
                    shot["sound_start"],
                    shot["sound_end"],
                ),
            )
            shot_id = int(cur.lastrowid)
            for frame in shot["pre_pic"]:
                _insert_read(conn, order_id, "pic", frame, "preread", None)
            for frame in shot["pre_sound"]:
                _insert_read(conn, order_id, "sound", frame, "preread", None)

        _refresh_shot_statuses(conn, order_id)
        detail = _order_detail(conn, order_id)
    return detail


def _insert_read(
    conn: sqlite3.Connection,
    order_id: int,
    path: str,
    frame: int,
    source: str,
    scan_id: int | None,
) -> bool:
    """Insert a read; return True only if this frame was not read before."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO reads (order_id, path, frame_no, source, scan_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (order_id, path, frame, source, scan_id),
    )
    return cur.rowcount == 1


def _reads(conn: sqlite3.Connection, order_id: int, path: str) -> set[int]:
    rows = conn.execute(
        "SELECT frame_no FROM reads WHERE order_id = ? AND path = ?",
        (order_id, path),
    )
    return {int(r["frame_no"]) for r in rows}


def _shot_missing(shot: sqlite3.Row, pic_read: set[int], sound_read: set[int]) -> tuple[list[int], list[int]]:
    missing_pic = [f for f in range(shot["pic_start"], shot["pic_end"] + 1) if f not in pic_read]
    missing_sound = [
        f for f in range(shot["sound_start"], shot["sound_end"] + 1) if f not in sound_read
    ]
    return missing_pic, missing_sound


def _refresh_shot_statuses(conn: sqlite3.Connection, order_id: int) -> None:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")
    shots = list(conn.execute("SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)))
    all_done = True
    for shot in shots:
        missing_pic, missing_sound = _shot_missing(shot, pic_read, sound_read)
        status = "deliverable" if not missing_pic and not missing_sound else "pending"
        if status != shot["status"]:
            conn.execute("UPDATE shots SET status = ? WHERE id = ?", (status, shot["id"]))
        if status != "deliverable":
            all_done = False
    status = "complete" if shots and all_done else "open"
    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


# ---------------------------------------------------------------------------
# order detail
# ---------------------------------------------------------------------------


def get_order(order_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _order_detail(conn, order_id)
    finally:
        conn.close()


def _order_detail(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
    shift = _shift_row(conn, order["shift_id"])
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")

    shot_views: list[dict[str, Any]] = []
    deliverable: list[str] = []
    for shot in conn.execute(
        "SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)
    ):
        missing_pic, missing_sound = _shot_missing(shot, pic_read, sound_read)
        if shot["status"] == "deliverable":
            deliverable.append(shot["code"])
        shot_views.append(
            {
                "code": shot["code"],
                "status": shot["status"],
                "pic_range": [shot["pic_start"], shot["pic_end"]],
                "sound_range": [shot["sound_start"], shot["sound_end"]],
                "pic_frames_total": shot["pic_end"] - shot["pic_start"] + 1,
                "sound_frames_total": shot["sound_end"] - shot["sound_start"] + 1,
                "pic_frames_read": (shot["pic_end"] - shot["pic_start"] + 1) - len(missing_pic),
                "sound_frames_read": (shot["sound_end"] - shot["sound_start"] + 1) - len(missing_sound),
                "missing_pic_ranges": compress_frames(missing_pic),
                "missing_sound_ranges": compress_frames(missing_sound),
                "missing_pic_frames": len(missing_pic),
                "missing_sound_frames": len(missing_sound),
            }
        )

    scans = []
    for scan in conn.execute(
        "SELECT * FROM scans WHERE order_id = ? ORDER BY seq", (order_id,)
    ):
        scans.append(_scan_view(scan))

    return {
        "id": order["id"],
        "reel_code": order["reel_code"],
        "offset": order["offset"],
        "status": order["status"],
        "created_at": order["created_at"],
        "shift": _shift_view(shift),
        "usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
        "shots": shot_views,
        "deliverable_shots": deliverable,
        "pending_shots": [s["code"] for s in shot_views if s["status"] != "deliverable"],
        "scans": scans,
    }


def _scan_view(scan: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": scan["id"],
        "seq": scan["seq"],
        "status": scan["status"],
        "pic_range": [scan["pic_start"], scan["pic_end"]],
        "sound_range": [scan["sound_start"], scan["sound_end"]],
        "frames_charged": scan["frames_charged"],
        "pic_read_count": scan["pic_read_count"],
        "sound_read_count": scan["sound_read_count"],
        "note": scan["note"],
        "created_at": scan["created_at"],
        "reported_at": scan["reported_at"],
    }


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------


@dataclass
class _Run:
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def _required_frames(shots: list[sqlite3.Row], pic_read: set[int], sound_read: set[int], offset: int):
    required: set[int] = set()
    missing: list[dict[str, Any]] = []
    pic_missing_total = sound_missing_total = 0
    for shot in shots:
        miss_pic, miss_sound = _shot_missing(shot, pic_read, sound_read)
        pic_missing_total += len(miss_pic)
        sound_missing_total += len(miss_sound)
        required.update(miss_pic)
        # A missing sound frame at s is scanned together with picture frame
        # s - offset, so that coordinate must be inside a scanned segment too.
        required.update(s - offset for s in miss_sound)
        if miss_pic or miss_sound:
            missing.append(
                {
                    "shot_code": shot["code"],
                    "pic_ranges": compress_frames(miss_pic),
                    "sound_ranges": compress_frames(miss_sound),
                    "pic_frames": len(miss_pic),
                    "sound_frames": len(miss_sound),
                }
            )
    return sorted(required), missing, pic_missing_total, sound_missing_total


def _runs(frames: list[int]) -> list[_Run]:
    out: list[_Run] = []
    for f in frames:
        if out and f == out[-1].end + 1:
            out[-1].end = f
        else:
            out.append(_Run(f, f))
    return out


def _gap_frames_in(start: int, end: int, required: list[int]) -> int:
    """Frames inside the pass that are scanned only to bridge a gap."""
    needed = set(required)
    return sum(1 for f in range(start, end + 1) if f not in needed)


def _group_runs(runs: list[_Run], max_groups: int) -> tuple[int, list[tuple[int, int]]]:
    """Merge the cheapest gaps until at most ``max_groups`` contiguous passes.

    All runs together are the frame-optimal plan.  Merging two adjacent groups
    bridges their gap and charges it, so reducing the number of passes by k
    costs exactly the k smallest gaps.  Returns (peak frame charge, pass list).
    """
    if not runs:
        return 0, []
    max_groups = max(1, min(max_groups, len(runs)))
    merge_needed = len(runs) - max_groups
    gaps = [(runs[i + 1].start - runs[i].end - 1, i) for i in range(len(runs) - 1)]
    bridge = {i for _, i in sorted(gaps, key=lambda x: (x[0], x[1]))[:merge_needed]}

    passes: list[tuple[int, int]] = []
    start = runs[0].start
    end = runs[0].end
    for i in range(len(runs) - 1):
        if i in bridge:
            end = runs[i + 1].end
        else:
            passes.append((start, end))
            start, end = runs[i + 1].start, runs[i + 1].end
    passes.append((start, end))

    frames = sum(end - start + 1 for start, end in passes)
    return frames, passes


def get_plan(order_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _build_plan(conn, order_id)
    finally:
        conn.close()


def _build_plan(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
    shift = _shift_row(conn, order["shift_id"])
    shots = list(conn.execute("SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id", (order_id,)))
    pic_read = _reads(conn, order_id, "pic")
    sound_read = _reads(conn, order_id, "sound")
    required, missing, pic_missing_total, sound_missing_total = _required_frames(
        shots, pic_read, sound_read, order["offset"]
    )
    runs = _runs(required)

    loads_left = shift["max_loads"] - shift["loads_used"]
    frames_left = shift["max_frames"] - shift["frames_used"]
    open_scan = conn.execute(
        "SELECT * FROM scans WHERE order_id = ? AND status = 'open' ORDER BY seq LIMIT 1",
        (order_id,),
    ).fetchone()

    total_required = sum(r.length for r in runs)
    feasible = True
    shortfall: dict[str, Any] = {}
    passes_view: list[dict[str, Any]] = []
    plan_loads = plan_frames = 0

    if runs:
        if loads_left <= 0:
            feasible = False
            shortfall = {
                "loads": len(runs),
                "frames": total_required,
                "missing_frames": total_required,
            }
        else:
            plan_frames, grouped = _group_runs(runs, loads_left)
            plan_loads = len(grouped)
            if plan_frames > frames_left:
                feasible = False
                shortfall = {
                    "loads": 0,
                    "frames": plan_frames - frames_left,
                    "missing_frames": total_required,
                    "frames_needed_with_remaining_loads": plan_frames,
                }
            else:
                for idx, (start, end) in enumerate(grouped, start=1):
                    passes_view.append(
                        {
                            "index": idx,
                            "pic_range": [start, end],
                            "sound_range": [start + order["offset"], end + order["offset"]],
                            "frames_charged": end - start + 1,
                            "bridged_gap_frames": _gap_frames_in(start, end, required),
                        }
                    )

    complete = bool(shots) and all(not _shot_missing(s, pic_read, sound_read)[0] and not _shot_missing(s, pic_read, sound_read)[1] for s in shots)
    claimable = (not complete) and (not open_scan) and feasible and bool(passes_view)

    return {
        "order_id": order_id,
        "feasible": feasible,
        "claimable": claimable,
        "complete": complete,
        "passes": passes_view if feasible else [],
        "plan_usage": {"loads": plan_loads if feasible else 0, "frames": plan_frames if feasible else 0},
        "required_frames": total_required,
        "missing": missing,
        "missing_frames_total": {"pic": pic_missing_total, "sound": sound_missing_total},
        "order_usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
        "usage_if_completed": {
            "loads": order["loads_used"] + (plan_loads if feasible else 0),
            "frames": order["frames_used"] + (plan_frames if feasible else 0),
        },
        "shift_remaining": {"loads": loads_left, "frames": frames_left},
        "shortfall": shortfall,
        "open_scan": _scan_view(open_scan) if open_scan else None,
        "note": _plan_note(feasible, complete, open_scan, len(passes_view)),
    }


def _plan_note(feasible: bool, complete: bool, open_scan: sqlite3.Row | None, pass_count: int) -> str:
    if complete:
        return "所有镜头画面与对应声带已读齐，整单可交片。"
    if open_scan is not None:
        return f"第 {open_scan['seq']} 趟尚未回报，回报后才能领下一趟。"
    if not feasible:
        return "余量不足以补齐，缺格见 missing / shortfall。"
    if pass_count:
        return f"余量够补齐，共 {pass_count} 趟。"
    return "计划已生成。"


# ---------------------------------------------------------------------------
# claiming a pass
# ---------------------------------------------------------------------------


def claim(order_id: int, note: str | None) -> dict[str, Any]:
    with db.tx() as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")

        open_scan = conn.execute(
            "SELECT * FROM scans WHERE order_id = ? AND status = 'open' ORDER BY seq LIMIT 1",
            (order_id,),
        ).fetchone()
        if open_scan:
            raise ApiError(
                409,
                "PREVIOUS_SCAN_OPEN",
                f"第 {open_scan['seq']} 趟尚未回报，不能领下一趟",
                {"scan_id": open_scan["id"], "seq": open_scan["seq"]},
            )
        if order["status"] == "complete":
            raise ApiError(409, "ORDER_COMPLETE", "整单已齐，无可领的趟")

        plan = _build_plan(conn, order_id)
        if plan["complete"]:
            raise ApiError(409, "ORDER_COMPLETE", "整单已齐，无可领的趟")
        if not plan["feasible"]:
            raise ApiError(
                409,
                "INSUFFICIENT_ALLOWANCE",
                "班次余量不足以补齐缺格",
                {"missing": plan["missing"], "shortfall": plan["shortfall"], "shift_remaining": plan["shift_remaining"]},
            )
        if not plan["passes"]:
            raise ApiError(409, "NOTHING_TO_SCAN", "没有待补的格")

        first = plan["passes"][0]
        pic_start, pic_end = first["pic_range"]
        shift = _shift_row(conn, order["shift_id"])

        # Re-check after planning (plan already used the same snapshot, but
        # keep the invariant explicit).
        frames = pic_end - pic_start + 1
        if shift["max_frames"] - shift["frames_used"] < frames:
            raise ApiError(409, "INSUFFICIENT_FRAMES", "班次扫描格数余量不足")
        if shift["max_loads"] - shift["loads_used"] < 1:
            raise ApiError(409, "INSUFFICIENT_LOADS", "班次装片次数余量不足")

        seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM scans WHERE order_id = ?", (order_id,)
            ).fetchone()[0]
        )
        cur = conn.execute(
            """
            INSERT INTO scans
                (order_id, seq, pic_start, pic_end, sound_start, sound_end,
                 frames_charged, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
            """,
            (
                order_id,
                seq,
                pic_start,
                pic_end,
                pic_start + order["offset"],
                pic_end + order["offset"],
                frames,
                _now(),
            ),
        )
        scan_id = int(cur.lastrowid)
        # Charge the whole segment and one load now; failures are not refunded.
        conn.execute(
            "UPDATE orders SET loads_used = loads_used + 1, frames_used = frames_used + ? WHERE id = ?",
            (frames, order_id),
        )
        conn.execute(
            "UPDATE shifts SET loads_used = loads_used + 1, frames_used = frames_used + ? WHERE id = ?",
            (frames, shift["id"]),
        )

        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        order_after = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        shift_after = _shift_row(conn, shift["id"])
        shots = list(conn.execute("SELECT code, status FROM shots WHERE order_id = ?", (order_id,)))

    return {
        "order_id": order_id,
        "scan": _scan_view(scan),
        "charged": {"frames": frames, "loads": 1, "note": "领单即扣，失败不退还"},
        "order_usage": {"loads": order_after["loads_used"], "frames": order_after["frames_used"]},
        "shift_usage": {"loads": shift_after["loads_used"], "frames": shift_after["frames_used"]},
        "shift_remaining": {
            "loads": shift_after["max_loads"] - shift_after["loads_used"],
            "frames": shift_after["max_frames"] - shift_after["frames_used"],
        },
        "shots": [{"code": s["code"], "status": s["status"]} for s in shots],
    }


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------


def get_scan(scan_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if scan is None:
            raise ApiError(404, "SCAN_NOT_FOUND", f"趟次 {scan_id} 不存在")
        return _scan_view(scan)
    finally:
        conn.close()


def _report_hash(failed: bool, pic: list[int], sound: list[int]) -> str:
    canonical = json.dumps(
        {"failed": failed, "pic": sorted(set(pic)), "sound": sorted(set(sound))},
        separators=(",", ":"),
        sort_keys=True,
    )
    return canonical


def report_scan(scan_id: int, pic_frames: list[int], sound_frames: list[int], failed: bool, note: str | None) -> dict[str, Any]:
    pic_set = {int(f) for f in pic_frames}
    sound_set = {int(f) for f in sound_frames}
    # A failed pass may still have turned up usable frames; whatever was
    # actually read is recorded, but the segment is already paid for.
    body_hash = _report_hash(failed, list(pic_set), list(sound_set))

    with db.tx() as conn:
        scan = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if scan is None:
            raise ApiError(404, "SCAN_NOT_FOUND", f"趟次 {scan_id} 不存在")
        if scan["status"] != "open":
            if scan["report_hash"] == body_hash:
                receipt = json.loads(scan["report_json"])
                receipt["duplicate"] = True
                receipt["note"] = "同一回报重传，未重复入账"
                return receipt
            raise ApiError(
                409,
                "SCAN_ALREADY_REPORTED",
                "同一趟已回报，改报不予受理",
                {"scan_id": scan_id, "seq": scan["seq"], "status": scan["status"]},
            )

        pic_start, pic_end = scan["pic_start"], scan["pic_end"]
        sound_start, sound_end = scan["sound_start"], scan["sound_end"]
        bad_pic = [f for f in pic_set if not (pic_start <= f <= pic_end)]
        if bad_pic:
            raise ApiError(
                422,
                "FRAME_OUT_OF_SCAN",
                "画格不在本趟扫幅内",
                {"frame_path": "pic", "frames": sorted(bad_pic)},
            )
        bad_sound = [f for f in sound_set if not (sound_start <= f <= sound_end)]
        if bad_sound:
            raise ApiError(
                422,
                "FRAME_OUT_OF_SCAN",
                "声带格不在本趟扫幅内",
                {"frame_path": "sound", "frames": sorted(bad_sound)},
            )

        new_pic = new_sound = 0
        for frame in sorted(pic_set):
            if _insert_read(conn, scan["order_id"], "pic", frame, "scan", scan_id):
                new_pic += 1
            # Per-pass evidence: record the report verbatim even when the
            # frame was already in the deduped reads ledger (a 重读).
            conn.execute(
                "INSERT OR IGNORE INTO scan_pic_frames (scan_id, frame_no) VALUES (?, ?)",
                (scan_id, frame),
            )
        for frame in sorted(sound_set):
            if _insert_read(conn, scan["order_id"], "sound", frame, "scan", scan_id):
                new_sound += 1

        status = "failed" if failed else "reported"
        conn.execute(
            """
            UPDATE scans
               SET status = ?, pic_read_count = ?, sound_read_count = ?,
                   report_hash = ?, note = ?, reported_at = ?
             WHERE id = ?
            """,
            (
                status,
                len(pic_set),
                len(sound_set),
                body_hash,
                note,
                _now(),
                scan_id,
            ),
        )
        _refresh_shot_statuses(conn, scan["order_id"])

        order = conn.execute("SELECT * FROM orders WHERE id = ?", (scan["order_id"],)).fetchone()
        shots = list(conn.execute("SELECT code, status FROM shots WHERE order_id = ? ORDER BY pic_start, id", (scan["order_id"],)))
        receipt = {
            "scan_id": scan_id,
            "order_id": scan["order_id"],
            "seq": scan["seq"],
            "status": status,
            "duplicate": False,
            "charged": {"frames": scan["frames_charged"], "loads": 1, "refunded": False},
            "new_reads": {"pic": new_pic, "sound": new_sound},
            "reported_reads": {"pic": len(pic_set), "sound": len(sound_set)},
            "shots": [{"code": s["code"], "status": s["status"]} for s in shots],
            "deliverable_shots": [s["code"] for s in shots if s["status"] == "deliverable"],
            "pending_shots": [s["code"] for s in shots if s["status"] != "deliverable"],
            "order_status": order["status"],
            "order_usage": {"loads": order["loads_used"], "frames": order["frames_used"]},
            "note": note,
            "accounting_note": "失败不退还：该趟扣的格数与一次装片照扣" if failed else "领单已扣的格数与装片按全段计",
            "reported_at": _now(),
        }
        conn.execute(
            "UPDATE scans SET report_json = ? WHERE id = ?",
            (json.dumps(receipt, ensure_ascii=False), scan_id),
        )
    return receipt


# ---------------------------------------------------------------------------
# 校样单 (before/after same-frame comparison sheets)
# ---------------------------------------------------------------------------
#
# A proof sheet names one 返扫单 (order), one workshop sheet number and two
# disjoint groups of 趟 (scans): the 调光前 (before) group and the 调光后
# (after) group, 1..8 passes each.  A sample pair is a *picture frame number*
# that was actually reported as read by at least one pass in each group and
# that belongs to a shot.  The selection must satisfy:
#
#   * each shot contributes at most one pair (one sampled frame);
#   * each pass is used by at most one pair;
#   * the number of sampled shots is maximal.
#
# Because every pair consumes one before-pass and one after-pass and each
# group holds at most eight passes, an exact bit-mask DP over the two pass
# masks solves the optimisation (no greedy first-fit trap).  The issued
# table is persisted verbatim and never recomputed: same sheet number with
# the same two groups replays the original table, and later reports or a
# process restart do not change the sample.


@dataclass(frozen=True)
class ProofChoice:
    shot_code: str
    shot_order: int          # pic_start, for stable film-order output
    frame_no: int
    before_seq: int
    after_seq: int
    before_scan_id: int
    after_scan_id: int


def maximize_proof_pairs(
    shot_options: list[list[tuple[int, int, ProofChoice]]],
) -> list[ProofChoice]:
    """Exact maximum-cardinality selection over per-shot options.

    ``shot_options[i]`` is the list of feasible choices for shot ``i`` as
    ``(before_bit, after_bit, choice)``; picking one consumes the two passes
    named by its bits.  State ``(used_before_mask, used_after_mask)`` is
    reachable exactly when the two masks have equal popcount (each selected
    pair adds one bit to each side), so the objective is the mask popcount.
    """
    dp: set[tuple[int, int]] = {(0, 0)}
    transitions: list[dict[tuple[int, int], tuple[tuple[int, int], tuple[int, int, ProofChoice]]]] = []

    for options in shot_options:
        new_dp = set(dp)  # skip this shot
        layer: dict[tuple[int, int], tuple[tuple[int, int], tuple[int, int, ProofChoice]]] = {}
        for bm, am in sorted(dp):
            for bbit, abit, choice in options:
                if bm & bbit or am & abit:
                    continue
                nxt = (bm | bbit, am | abit)
                new_dp.add(nxt)
                # Options are sorted deterministically; keep the first path.
                layer.setdefault(nxt, ((bm, am), (bbit, abit, choice)))
        dp = new_dp
        transitions.append(layer)

    if not dp:
        return []

    best = max(dp, key=lambda st: (st[0].bit_count(), st[0], st[1]))
    chosen: list[ProofChoice] = []
    state = best
    for i in range(len(shot_options) - 1, -1, -1):
        record = transitions[i].get(state)
        if record is not None:
            prev_state, (_bbit, _abit, choice) = record
            chosen.append(choice)
            state = prev_state
        # No record: shot i was skipped and the state carries forward.

    chosen.sort(key=lambda c: (c.shot_order, c.shot_code, c.frame_no))
    return chosen


def _resolve_pass_group(
    conn: sqlite3.Connection,
    order_id: int,
    refs: list[int],
    label: str,
) -> list[sqlite3.Row]:
    """Resolve requested 趟号 to scans of the order.

    A ref is first interpreted as the order-local ``seq`` (the workshop
    趟号 shown as 第 N 趟); if no seq matches it falls back to the global
    scan ``id`` so clients that only know the scan id still work.
    """
    scans = list(
        conn.execute(
            "SELECT * FROM scans WHERE order_id = ? ORDER BY seq, id",
            (order_id,),
        )
    )
    by_seq = {int(s["seq"]): s for s in scans}
    by_id = {int(s["id"]): s for s in scans}

    resolved: list[sqlite3.Row] = []
    seen_scan_ids: set[int] = set()
    for raw in refs:
        ref = int(raw)
        scan = by_seq.get(ref)
        if scan is None:
            scan = by_id.get(ref)
        if scan is None:
            raise ApiError(
                422,
                "PASS_NOT_IN_ORDER",
                f"{label}组趟号 {ref} 不属于返扫单 {order_id}，请填该单已领趟的趟号",
                {
                    "group": label,
                    "ref": ref,
                    "order_id": order_id,
                    "available_seqs": [int(s["seq"]) for s in scans],
                    "available_scan_ids": [int(s["id"]) for s in scans],
                },
            )
        scan_id = int(scan["id"])
        if scan_id in seen_scan_ids:
            raise ApiError(
                422,
                "PASS_GROUP_DUPLICATE",
                f"{label}组中趟号 {ref} 重复解析到同一趟（第 {scan['seq']} 趟）",
                {"group": label, "ref": ref, "scan_id": scan_id},
            )
        seen_scan_ids.add(scan_id)
        resolved.append(scan)
    return resolved


def _pic_frames_by_scan(
    conn: sqlite3.Connection, scan_ids: list[int]
) -> dict[int, set[int]]:
    """Picture frames reported by each pass.

    Primary evidence is the per-pass ``scan_pic_frames`` table (every report,
    including re-reads).  The deduped legacy ``reads`` ledger is unioned in
    with its first-writer ``scan_id`` attribution so databases written by
    the old code still contribute the reads they recorded.
    """
    out: dict[int, set[int]] = {sid: set() for sid in scan_ids}
    if not scan_ids:
        return out
    placeholders = ",".join("?" for _ in scan_ids)
    for row in conn.execute(
        f"SELECT scan_id, frame_no FROM scan_pic_frames WHERE scan_id IN ({placeholders})",
        scan_ids,
    ):
        out.setdefault(int(row["scan_id"]), set()).add(int(row["frame_no"]))
    for row in conn.execute(
        f"""
        SELECT scan_id, frame_no FROM reads
         WHERE path = 'pic' AND scan_id IS NOT NULL
           AND scan_id IN ({placeholders})
        """,
        scan_ids,
    ):
        out.setdefault(int(row["scan_id"]), set()).add(int(row["frame_no"]))
    return out


def _pass_ref_view(scan: sqlite3.Row) -> dict[str, Any]:
    return {
        "scan_id": int(scan["id"]),
        "seq": int(scan["seq"]),
        "status": scan["status"],
        "pic_range": [scan["pic_start"], scan["pic_end"]],
        "pic_read_count": scan["pic_read_count"],
        "reported_at": scan["reported_at"],
        "pending": scan["status"] == "open",
    }


def _proof_pair_view(choice: ProofChoice, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "shot_code": choice.shot_code,
        "frame_no": choice.frame_no,
        "before_pass_seq": choice.before_seq,
        "after_pass_seq": choice.after_seq,
        "before_scan_id": choice.before_scan_id,
        "after_scan_id": choice.after_scan_id,
        "workstation_pick": {
            "shot_code": choice.shot_code,
            "frame_no": choice.frame_no,
            "before_pass": f"第 {choice.before_seq} 趟",
            "after_pass": f"第 {choice.after_seq} 趟",
        },
    }


def _proof_options_for_shots(
    shots: list[sqlite3.Row],
    before_scans: list[sqlite3.Row],
    after_scans: list[sqlite3.Row],
    frames_by_scan: dict[int, set[int]],
) -> list[list[tuple[int, int, ProofChoice]]]:
    options_by_shot: list[list[tuple[int, int, ProofChoice]]] = []
    for shot in shots:
        lo = int(shot["pic_start"])
        hi = int(shot["pic_end"])
        options: list[tuple[int, int, ProofChoice]] = []
        for bi, before in enumerate(before_scans):
            before_frames = frames_by_scan.get(int(before["id"]), set())
            if not before_frames:
                continue
            for ai, after in enumerate(after_scans):
                after_frames = frames_by_scan.get(int(after["id"]), set())
                if not after_frames:
                    continue
                common = sorted(f for f in (before_frames & after_frames) if lo <= f <= hi)
                if not common:
                    continue
                frame_no = common[0]  # deterministic concrete frame for the (shot, passes)
                options.append(
                    (
                        1 << bi,
                        1 << ai,
                        ProofChoice(
                            shot_code=str(shot["code"]),
                            shot_order=lo,
                            frame_no=frame_no,
                            before_seq=int(before["seq"]),
                            after_seq=int(after["seq"]),
                            before_scan_id=int(before["id"]),
                            after_scan_id=int(after["id"]),
                        ),
                    )
                )
        options.sort(
            key=lambda opt: (
                opt[2].before_seq,
                opt[2].after_seq,
                opt[2].frame_no,
                opt[2].shot_code,
            )
        )
        options_by_shot.append(options)
    return options_by_shot


def open_proof_sheet(
    order_id: int,
    sheet_no: str,
    before_refs: list[int],
    after_refs: list[int],
    pending_mode: str = "open",
) -> dict[str, Any]:
    """Open (or idempotently re-collect) a proof sheet.

    Returns a public response dict carrying ``_http_status`` (popped by the
    route).  Outcomes that do not issue a sheet (``pending_reports`` /
    ``no_pairs``) are never persisted, so the sheet number stays reusable.
    """
    sheet_no = str(sheet_no).strip()
    if not sheet_no:
        raise ApiError(422, "INVALID_SHEET_NO", "校样单号不能为空")
    if pending_mode not in ("open", "wait"):
        raise ApiError(422, "INVALID_PENDING_MODE", "pending_mode 只支持 open 或 wait")

    with db.tx() as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")

        existing = conn.execute(
            "SELECT * FROM proof_sheets WHERE sheet_no = ?", (sheet_no,)
        ).fetchone()
        if existing is not None:
            if int(existing["order_id"]) != order_id:
                raise ApiError(
                    409,
                    "SHEET_NO_TAKEN",
                    f"校样单号 {sheet_no} 已开在返扫单 {existing['order_id']} 上，不能跨单使用",
                    {"sheet_no": sheet_no, "order_id": int(existing["order_id"])},
                )
            stored_before = [int(x) for x in json.loads(existing["before_refs"])]
            stored_after = [int(x) for x in json.loads(existing["after_refs"])]
            if sorted(stored_before) == sorted(before_refs) and sorted(stored_after) == sorted(after_refs):
                # 同号同组重领：原表，不重算、不换样。
                body = json.loads(existing["result_json"])
                body["recollect"] = True
                body["_http_status"] = 200
                return body
            raise ApiError(
                409,
                "PROOF_SHEET_GROUP_MISMATCH",
                f"校样单号 {sheet_no} 已用原两组趟号开单；同号改组退回，请换单号或沿用原两组重领",
                {
                    "sheet_no": sheet_no,
                    "sheet_id": int(existing["id"]),
                    "stored_groups": {"before": stored_before, "after": stored_after},
                    "requested_groups": {"before": list(before_refs), "after": list(after_refs)},
                },
            )

        before_scans = _resolve_pass_group(conn, order_id, list(before_refs), "前组(调光前)")
        after_scans = _resolve_pass_group(conn, order_id, list(after_refs), "后组(调光后)")

        before_ids = {int(s["id"]) for s in before_scans}
        after_ids = {int(s["id"]) for s in after_scans}
        overlap_ids = before_ids & after_ids
        if overlap_ids:
            overlap_scans = [s for s in (*before_scans, *after_scans) if int(s["id"]) in overlap_ids]
            raise ApiError(
                422,
                "PASS_GROUPS_OVERLAP",
                "前后两组不能包含同一趟",
                {
                    "overlap_scan_ids": sorted(overlap_ids),
                    "overlap_seqs": sorted({int(s["seq"]) for s in overlap_scans}),
                },
            )

        all_scans = [*before_scans, *after_scans]
        pending_scans = [s for s in all_scans if s["status"] == "open"]
        pending_views = [_pass_ref_view(s) for s in pending_scans]

        groups_view = {
            "before": [_pass_ref_view(s) for s in before_scans],
            "after": [_pass_ref_view(s) for s in after_scans],
        }
        base: dict[str, Any] = {
            "sheet_no": sheet_no,
            "order_id": order_id,
            "reel_code": order["reel_code"],
            "created_at": _now(),
            "groups": groups_view,
            "requested_passes": {"before": list(before_refs), "after": list(after_refs)},
            "pending_passes": pending_views,
            "pending_count": len(pending_views),
        }

        # 有趟未回报且调用方选择“只列待报趟”：不开单，返回待报清单。
        if pending_scans and pending_mode == "wait":
            base.update(
                {
                    "status": "pending_reports",
                    "issued": False,
                    "recollect": False,
                    "pair_count": 0,
                    "pairs": [],
                    "reason_code": "PENDING_PASSES",
                    "message": (
                        f"所选两组中还有 {len(pending_scans)} 趟未回报，"
                        "请修复师待回报后用同一校样单号与相同两组趟号再次开单；"
                        "也可用 pending_mode=open 按已报结果先开单。"
                    ),
                    "sheet_no_reusable": True,
                    "_http_status": 200,
                }
            )
            return base

        scan_ids = [int(s["id"]) for s in all_scans]
        frames_by_scan = _pic_frames_by_scan(conn, scan_ids)
        shots = list(
            conn.execute(
                "SELECT * FROM shots WHERE order_id = ? ORDER BY pic_start, id",
                (order_id,),
            )
        )
        options_by_shot = _proof_options_for_shots(
            shots, before_scans, after_scans, frames_by_scan
        )
        choices = maximize_proof_pairs(options_by_shot)

        before_union: set[int] = set()
        after_union: set[int] = set()
        for scan in before_scans:
            before_union |= frames_by_scan.get(int(scan["id"]), set())
        for scan in after_scans:
            after_union |= frames_by_scan.get(int(scan["id"]), set())
        common_all = before_union & after_union
        shot_ranges = [(int(s["pic_start"]), int(s["pic_end"])) for s in shots]
        common_in_shots = {
            f for f in common_all if any(lo <= f <= hi for lo, hi in shot_ranges)
        }
        candidate_shots = [
            str(shots[i]["code"]) for i, opts in enumerate(options_by_shot) if opts
        ]

        if not choices:
            # 凑不出一对：说明原因，且不落库 —— 校样单号可再用。
            if len(pending_scans) == len(all_scans):
                reason_code = "NO_PASS_REPORTED"
                message = "所选前后两组趟次均未回报，没有任何实报读成的画格可供配对。"
            elif not common_in_shots:
                if common_all:
                    reason_code = "COMMON_FRAME_OUTSIDE_SHOT"
                    message = (
                        f"两组有 {len(common_all)} 个同号画格都读成，但都落在镜头画幅之外"
                        "（扫幅过桥格），不能作为镜头对照样片。"
                    )
                else:
                    reason_code = "NO_COMMON_REPORTED_FRAME"
                    message = (
                        "两组已回报趟次中没有同一个画格号在前后两侧都实报读成；"
                        "请核对两组趟号或待相关趟回报后再开单。"
                    )
            else:  # pragma: no cover - 有候选就必有最优解
                reason_code = "NO_MATCH"
                message = "未能配出对照样片。"
            base.update(
                {
                    "status": "no_pairs",
                    "issued": False,
                    "recollect": False,
                    "pair_count": 0,
                    "pairs": [],
                    "reason_code": reason_code,
                    "message": message,
                    "diagnostics": {
                        "order_shot_count": len(shots),
                        "candidate_shot_codes": candidate_shots,
                        "common_pic_frames_between_groups": sorted(common_all),
                        "common_frames_inside_shots": sorted(common_in_shots),
                        "reported_pass_count": {
                            "before": sum(1 for s in before_scans if s["status"] != "open"),
                            "after": sum(1 for s in after_scans if s["status"] != "open"),
                        },
                        "pending_pass_seqs": [int(s["seq"]) for s in pending_scans],
                    },
                    "sheet_no_reusable": True,
                    "hint": "本单未占用校样单号；补充回报或调整两组趟号后可用同一单号重新开单。",
                    "_http_status": 200,
                }
            )
            return base

        pairs_view = [_proof_pair_view(c, i) for i, c in enumerate(choices, start=1)]
        body = dict(base)
        body.update(
            {
                "status": "issued",
                "issued": True,
                "recollect": False,
                "frozen": True,
                "pair_count": len(pairs_view),
                "max_sampled_shots": len(pairs_view),
                "pairs": pairs_view,
                "optimization": {
                    "objective": "入样镜头数最多",
                    "constraints": ["每个镜头最多取一对", "每趟最多取一对", "前后两组不重叠"],
                    "method": "两组各 1~8 趟，按趟位掩码做精确最大配对（非贪心）",
                },
                "note": (
                    "样表已冻结：同单号同两组重领返回原表；后续新回报与服务重启均不换样。"
                    + (
                        f" 仍有 {len(pending_views)} 趟未回报（见 pending_passes），"
                        "本次仅按已报结果开单。"
                        if pending_views
                        else ""
                    )
                ),
                "_http_status": 201,
            }
        )

        conn.execute(
            """
            INSERT INTO proof_sheets
                (sheet_no, order_id, before_refs, after_refs, before_scan_ids,
                 after_scan_ids, pending_refs, pair_count, status, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?)
            """,
            (
                sheet_no,
                order_id,
                json.dumps(list(before_refs)),
                json.dumps(list(after_refs)),
                json.dumps([int(s["id"]) for s in before_scans]),
                json.dumps([int(s["id"]) for s in after_scans]),
                json.dumps([int(s["seq"]) for s in pending_scans]),
                len(pairs_view),
                json.dumps({k: v for k, v in body.items() if k != "_http_status"}, ensure_ascii=False),
                body["created_at"],
            ),
        )
        sheet_id = int(
            conn.execute("SELECT id FROM proof_sheets WHERE sheet_no = ?", (sheet_no,)).fetchone()["id"]
        )
        for pair in pairs_view:
            conn.execute(
                """
                INSERT INTO proof_pairs
                    (sheet_id, pair_index, shot_code, frame_no,
                     before_seq, after_seq, before_scan_id, after_scan_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sheet_id,
                    pair["index"],
                    pair["shot_code"],
                    pair["frame_no"],
                    pair["before_pass_seq"],
                    pair["after_pass_seq"],
                    pair["before_scan_id"],
                    pair["after_scan_id"],
                ),
            )
        body["sheet_id"] = sheet_id
        return body


def get_proof_sheet(sheet_no: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM proof_sheets WHERE sheet_no = ?", (sheet_no,)
        ).fetchone()
        if row is None:
            raise ApiError(
                404,
                "PROOF_SHEET_NOT_FOUND",
                f"校样单号 {sheet_no} 不存在；凑不成对的开单不保留单号记录",
            )
        body = json.loads(row["result_json"])
        body["retrieved"] = True
        return body
    finally:
        conn.close()


def get_order_proof_sheet(order_id: int, sheet_no: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        order = conn.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
        row = conn.execute(
            "SELECT * FROM proof_sheets WHERE sheet_no = ?", (sheet_no,)
        ).fetchone()
        if row is None or int(row["order_id"]) != order_id:
            raise ApiError(
                404,
                "PROOF_SHEET_NOT_FOUND",
                f"返扫单 {order_id} 下没有校样单号 {sheet_no}",
            )
        body = json.loads(row["result_json"])
        body["retrieved"] = True
        return body
    finally:
        conn.close()


def list_proof_sheets(order_id: int) -> dict[str, Any]:
    conn = db.connect()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"返扫单 {order_id} 不存在")
        rows = conn.execute(
            "SELECT * FROM proof_sheets WHERE order_id = ? ORDER BY id", (order_id,)
        ).fetchall()
        sheets = []
        for row in rows:
            sheets.append(
                {
                    "sheet_no": row["sheet_no"],
                    "sheet_id": int(row["id"]),
                    "status": row["status"],
                    "pair_count": row["pair_count"],
                    "before_passes": [int(x) for x in json.loads(row["before_refs"])],
                    "after_passes": [int(x) for x in json.loads(row["after_refs"])],
                    "pending_passes": [int(x) for x in json.loads(row["pending_refs"])],
                    "created_at": row["created_at"],
                }
            )
        return {"order_id": order_id, "reel_code": order["reel_code"], "sheets": sheets}
    finally:
        conn.close()
