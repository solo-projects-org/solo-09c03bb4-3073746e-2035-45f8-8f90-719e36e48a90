"""业务逻辑：读数补录/更正、装车单整批替换与重叠校验、轮对走行公里查询、
检修记录补录/更正与同侧轮缘磨耗速度配对核算。

设计要点：
- 走行公里与待核项在查询时现算，读数表只按 (机车, 时刻) 做单行 upsert，
  改一笔读数不触碰该机车任何装车单，无需重扫。
- 一次查询在同一个只读快照事务内完成，累计公里、待核项、磨耗样本必然来自
  同一已提交状态。
- 装车单整批替换在一个写事务内：先删后插再全量校验，任一重叠即回滚，
  调用方失败后仍读到原台账。
- 检修记录按 (轮对, 卸车 UTC 时刻) upsert；磨耗配对在查询时现算，
  补测落入会自动拆开原配对，失配测量保留在配对顺序里。
"""

from __future__ import annotations

import re
import sqlite3

from .models import (
    MaintenanceIn,
    MaintenanceOut,
    MeasurementBrief,
    MileageSegment,
    MountRecord,
    OrderIn,
    PendingItem,
    ReadingIn,
    ReadingOut,
    ReplaceResult,
    SampleReason,
    WearReport,
    WearSample,
    WheelsetHistory,
)
from .timeutil import TimeError, canon, now_iso, parse_utc

# 未卸车的开口区间用远期哨兵值参与重叠比较；规范 UTC 字符串字典序即时间序。
_OPEN_END = "9999-12-31T23:59:59Z"


class LedgerError(Exception):
    """台账校验未通过（区间重叠等），整笔写事务已回滚。"""

    def __init__(self, message: str, violations: list[str] | None = None) -> None:
        super().__init__(message)
        self.violations = violations or []


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='ledger_version'").fetchone()
    return int(row["value"])


def _bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key='ledger_version'"
    )
    return get_version(conn)


# ---------- 机车累计公里读数 ----------

def upsert_reading(conn: sqlite3.Connection, payload: ReadingIn) -> ReadingOut:
    """按 (机车, UTC 时刻) 补录或更正一笔读数；不存在则插，存在则改。"""
    read_at = canon(parse_utc(payload.read_at, "read_at"))
    stamp = now_iso()
    existing = conn.execute(
        "SELECT 1 FROM readings WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO readings(locomotive, read_at, km, updated_at) VALUES(?,?,?,?)",
            (payload.locomotive, read_at, payload.km, stamp),
        )
    else:
        # 只动这一行；装车单表完全不参与，O(1) 更正。
        conn.execute(
            "UPDATE readings SET km=?, updated_at=? WHERE locomotive=? AND read_at=?",
            (payload.km, stamp, payload.locomotive, read_at),
        )
    row = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    return ReadingOut(**dict(row))


def list_readings(conn: sqlite3.Connection, locomotive: str) -> list[ReadingOut]:
    rows = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? ORDER BY read_at",
        (locomotive,),
    ).fetchall()
    return [ReadingOut(**dict(r)) for r in rows]


# ---------- 装车单整批替换 ----------

def _overlap_violations(conn: sqlite3.Connection) -> list[str]:
    """全量台账重叠校验：同一轮对、或同一机车同一轮位，装车区间不得相交。

    首尾相接（一单 unloaded_at 等于另一单 loaded_at）允许，故用严格不等号。
    未卸车单按开口区间（终点取远期哨兵值）参与判断。
    """
    rows = conn.execute(
        """
        SELECT a.order_no AS a_no, b.order_no AS b_no,
               a.wheelset_id AS a_ws, b.wheelset_id AS b_ws,
               a.locomotive AS loco, a.wheel_pos AS pos,
               a.loaded_at AS a_loaded,
               COALESCE(a.unloaded_at, :open_end) AS a_end,
               b.loaded_at AS b_loaded,
               COALESCE(b.unloaded_at, :open_end) AS b_end
        FROM orders a
        JOIN orders b
          ON a.order_no < b.order_no
         AND (
               a.wheelset_id = b.wheelset_id
            OR (a.locomotive = b.locomotive AND a.wheel_pos = b.wheel_pos)
         )
        WHERE a_end > b_loaded
          AND b_end > a_loaded
        ORDER BY a_no, b_no
        """,
        {"open_end": _OPEN_END},
    ).fetchall()

    violations: list[str] = []
    for r in rows:
        if r["a_ws"] == r["b_ws"]:
            violations.append(
                f"轮对 {r['a_ws']} 的装车区间重叠: 单号 {r['a_no']} "
                f"[{r['a_loaded']}, {r['a_end']}) 与 {r['b_no']} "
                f"[{r['b_loaded']}, {r['b_end']})"
            )
        else:
            violations.append(
                f"机车 {r['loco']} 轮位 {r['pos']} 的装车区间重叠: "
                f"单号 {r['a_no']} [{r['a_loaded']}, {r['a_end']}) 与 "
                f"{r['b_no']} [{r['b_loaded']}, {r['b_end']})"
            )
    return violations


def replace_orders(conn: sqlite3.Connection, batch: list[OrderIn]) -> ReplaceResult:
    """按批整体替换台账：替换后全量校验，不通过则回滚并抛 LedgerError。"""
    stamp = now_iso()
    normalized = [
        (
            o.order_no,
            o.locomotive,
            o.wheel_pos,
            o.wheelset_id,
            canon(parse_utc(o.loaded_at, "loaded_at")),
            canon(parse_utc(o.unloaded_at, "unloaded_at"))
            if o.unloaded_at is not None
            else None,
            stamp,
        )
        for o in batch
    ]
    conn.execute("DELETE FROM orders")
    conn.executemany(
        "INSERT INTO orders(order_no, locomotive, wheel_pos, wheelset_id, "
        "loaded_at, unloaded_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        normalized,
    )
    violations = _overlap_violations(conn)
    if violations:
        # 抛出后由 write_tx 回滚：DELETE+INSERT 全部撤销，原台账继续供数。
        raise LedgerError(
            f"台账校验未通过，发现 {len(violations)} 处区间重叠，已整批回滚",
            violations,
        )
    version = _bump_version(conn)
    return ReplaceResult(
        replaced_orders=len(normalized), ledger_version=version, violations=[]
    )


# ---------- 轮对历次装车走行公里与待核 ----------

def _reading_km(
    conn: sqlite3.Connection, locomotive: str, read_at: str
) -> float | None:
    row = conn.execute(
        "SELECT km FROM readings WHERE locomotive=? AND read_at=?",
        (locomotive, read_at),
    ).fetchone()
    return None if row is None else float(row["km"])


def wheelset_history(conn: sqlite3.Connection, wheelset_id: str) -> WheelsetHistory:
    """同一快照内汇总某轮对历次装车：走行公里现算，待核项逐条列出。"""
    version = get_version(conn)
    rows = conn.execute(
        "SELECT order_no, locomotive, wheel_pos, wheelset_id, loaded_at, unloaded_at "
        "FROM orders WHERE wheelset_id=? ORDER BY loaded_at, order_no",
        (wheelset_id,),
    ).fetchall()

    records: list[MountRecord] = []
    pending_items: list[PendingItem] = []
    confirmed_total = 0.0

    for r in rows:
        loaded_km = _reading_km(conn, r["locomotive"], r["loaded_at"])
        unloaded_km = (
            _reading_km(conn, r["locomotive"], r["unloaded_at"])
            if r["unloaded_at"] is not None
            else None
        )

        pending: list[str] = []
        if loaded_km is None:
            reason = "missing_loaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺装车时刻 {r['loaded_at']} 的机车累计公里读数",
                )
            )
        if r["unloaded_at"] is None:
            # 还在装车中：没有卸车端读数是正常状态，不列为待核，也不计走行公里。
            pass
        elif unloaded_km is None:
            reason = "missing_unloaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺卸车时刻 {r['unloaded_at']} 的机车累计公里读数",
                )
            )

        km: float | None = None
        if loaded_km is not None and unloaded_km is not None:
            km = unloaded_km - loaded_km
            if km < 0:
                reason = "km_regression"
                pending.append(reason)
                pending_items.append(
                    PendingItem(
                        order_no=r["order_no"],
                        locomotive=r["locomotive"],
                        wheel_pos=r["wheel_pos"],
                        reason=reason,
                        detail=(
                            f"读数倒退: 装车 {loaded_km} -> 卸车 {unloaded_km}，"
                            f"差值 {km}；公里数仍按差值计入，待人工核"
                        ),
                    )
                )
            # 核得的公里照常计入（含倒退单）。
            confirmed_total += km

        records.append(
            MountRecord(
                order_no=r["order_no"],
                locomotive=r["locomotive"],
                wheel_pos=r["wheel_pos"],
                loaded_at=r["loaded_at"],
                unloaded_at=r["unloaded_at"],
                loaded_km=loaded_km,
                unloaded_km=unloaded_km,
                km=km,
                pending=pending,
            )
        )

    return WheelsetHistory(
        wheelset_id=wheelset_id,
        ledger_version=version,
        record_count=len(records),
        confirmed_km_total=round(confirmed_total, 6),
        pending_count=len(pending_items),
        pending_items=pending_items,
        records=records,
    )


def health_stats(conn: sqlite3.Connection) -> dict:
    reading_count = conn.execute("SELECT COUNT(*) AS c FROM readings").fetchone()["c"]
    order_count = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
    maintenance_count = conn.execute(
        "SELECT COUNT(*) AS c FROM maintenance_records"
    ).fetchone()["c"]
    return {
        "status": "ok",
        "ledger_version": get_version(conn),
        "reading_count": reading_count,
        "order_count": order_count,
        "maintenance_count": maintenance_count,
    }


# ---------- 检修记录（轮缘厚度 / 镟修）补录与更正 ----------

def upsert_maintenance(
    conn: sqlite3.Connection, payload: MaintenanceIn
) -> MaintenanceOut:
    """按 (轮对, 卸车 UTC 时刻) 补录或更正一笔检修记录。

    写时不与装车台账做一致性校验：改单/更正台账可能晚于检修记录提交，
    是否对得上现台账统一在磨耗查询时判定，保证一次响应来自同一已提交状态。
    """
    unloaded_at = canon(parse_utc(payload.unloaded_at, "unloaded_at"))
    stamp = now_iso()
    existing = conn.execute(
        "SELECT 1 FROM maintenance_records WHERE wheelset_id=? AND unloaded_at=?",
        (payload.wheelset_id, unloaded_at),
    ).fetchone()
    insert_params = (
        payload.wheelset_id,
        unloaded_at,
        payload.order_no,
        payload.flange_mm,
        1 if payload.reprofiled else 0,
        stamp,
    )
    update_params = (
        payload.order_no,
        payload.flange_mm,
        1 if payload.reprofiled else 0,
        stamp,
        payload.wheelset_id,
        unloaded_at,
    )
    if existing is None:
        conn.execute(
            "INSERT INTO maintenance_records(wheelset_id, unloaded_at, order_no, "
            "flange_mm, reprofiled, updated_at) VALUES (?,?,?,?,?,?)",
            insert_params,
        )
    else:
        conn.execute(
            "UPDATE maintenance_records SET order_no=?, flange_mm=?, reprofiled=?, "
            "updated_at=? WHERE wheelset_id=? AND unloaded_at=?",
            update_params,
        )
    row = conn.execute(
        "SELECT wheelset_id, unloaded_at, order_no, flange_mm, reprofiled, updated_at "
        "FROM maintenance_records WHERE wheelset_id=? AND unloaded_at=?",
        (payload.wheelset_id, unloaded_at),
    ).fetchone()
    return MaintenanceOut(
        wheelset_id=row["wheelset_id"],
        unloaded_at=row["unloaded_at"],
        order_no=row["order_no"],
        flange_mm=row["flange_mm"],
        reprofiled=bool(row["reprofiled"]),
        updated_at=row["updated_at"],
    )


def list_maintenance(
    conn: sqlite3.Connection, wheelset_id: str
) -> list[MaintenanceOut]:
    rows = conn.execute(
        "SELECT wheelset_id, unloaded_at, order_no, flange_mm, reprofiled, updated_at "
        "FROM maintenance_records WHERE wheelset_id=? ORDER BY unloaded_at",
        (wheelset_id,),
    ).fetchall()
    return [
        MaintenanceOut(
            wheelset_id=r["wheelset_id"],
            unloaded_at=r["unloaded_at"],
            order_no=r["order_no"],
            flange_mm=r["flange_mm"],
            reprofiled=bool(r["reprofiled"]),
            updated_at=r["updated_at"],
        )
        for r in rows
    ]


# ---------- 同侧轮缘磨耗速度：相邻测量配对核算 ----------

_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def validate_month(month: str) -> str:
    """校验 UTC 月参数，形如 2026-02；非法则抛 TimeError。"""
    m = _MONTH_RE.match(month.strip())
    if not m:
        raise TimeError(f"month 必须是 YYYY-MM 格式: {month!r}")
    year, mon = int(m.group(1)), int(m.group(2))
    if not 1 <= mon <= 12:
        raise TimeError(f"month 月份越界: {month!r}")
    if not 1 <= year <= 9998:
        raise TimeError(f"month 年份越界: {month!r}")
    return f"{year:04d}-{mon:02d}"


def _measurement_brief(row: sqlite3.Row) -> MeasurementBrief:
    return MeasurementBrief(
        unloaded_at=row["unloaded_at"],
        order_no=row["order_no"],
        flange_mm=float(row["flange_mm"]),
        reprofiled=bool(row["reprofiled"]),
    )


def _check_ledger_match(
    conn: sqlite3.Connection,
    wheelset_id: str,
    start_unloaded: str,
    end_unloaded: str,
) -> list[SampleReason]:
    """样本范围内检修记录与现台账逐笔核对（两端点均包含）。

    检修记录按测量时的卸车时刻留痕。引用单号必须能在现台账中解释该测量时刻：
    测量时刻应落在该单半开区间 [loaded_at, unloaded_at) 内（卸车即测，
    测量时刻等于单号卸车时刻属正常，下一单的装车时刻与之首尾相接）；
    未卸车单以开口区间参与判断。核对：
    1) 单号在现台账中存在；
    2) 单号归属轮对一致；
    3) 测量时刻仍落在该单区间内；改单把区间挪走即对不上。
    """
    reasons: list[SampleReason] = []
    rows = conn.execute(
        "SELECT order_no, unloaded_at FROM maintenance_records "
        "WHERE wheelset_id=? AND unloaded_at>=? AND unloaded_at<=? "
        "ORDER BY unloaded_at",
        (wheelset_id, start_unloaded, end_unloaded),
    ).fetchall()
    for r in rows:
        order = conn.execute(
            "SELECT wheelset_id, loaded_at, unloaded_at FROM orders "
            "WHERE order_no=?",
            (r["order_no"],),
        ).fetchone()
        if order is None:
            reasons.append(
                SampleReason(
                    reason="maintenance_order_not_in_ledger",
                    detail=(
                        f"检修记录单号 {r['order_no']}（卸车 {r['unloaded_at']}）"
                        "在现装车台账中不存在"
                    ),
                )
            )
        elif order["wheelset_id"] != wheelset_id:
            reasons.append(
                SampleReason(
                    reason="maintenance_wheelset_mismatch",
                    detail=(
                        f"检修记录单号 {r['order_no']} 在台账中归属轮对 "
                        f"{order['wheelset_id']}，与检修记录轮对 {wheelset_id} 不一致"
                    ),
                )
            )
        else:
            measured_at = r["unloaded_at"]
            # 卸车即测：测量时刻恰为该单卸车时刻是合法的（与下一单装车时刻
            # 首尾相接）；只有测量时刻早于装车、或严格晚于卸车才算落到区间外。
            outside = measured_at < order["loaded_at"] or (
                order["unloaded_at"] is not None
                and measured_at > order["unloaded_at"]
            )
            if outside:
                reasons.append(
                    SampleReason(
                        reason="maintenance_unloaded_at_mismatch",
                        detail=(
                            f"检修记录单号 {r['order_no']} 的测量卸车时刻 "
                            f"{measured_at} 已不在台账该单区间 "
                            f"[{order['loaded_at']}, "
                            f"{order['unloaded_at'] or '开口'}) 内，改单后对不上"
                        ),
                    )
                )
    return reasons


def _mileage_segments(
    conn: sqlite3.Connection,
    wheelset_id: str,
    start_unloaded: str,
    end_unloaded: str,
) -> tuple[list[MileageSegment], float | None, list[SampleReason]]:
    """核算两次卸车之间的装车里程。

    只含完整落在两次卸车之间的已卸车单：装车时刻严格晚于前测卸车时刻
    （前测所在单的装车发生在前测卸车之前，不属于“两次卸车之间”），
    卸车时刻不晚于后测卸车时刻。

    计程段缺读数或表值倒退时收集原因并把总里程置空；全部段可算但总里程为 0
    单独给原因。
    """
    order_rows = conn.execute(
        "SELECT order_no, locomotive, wheel_pos, loaded_at, unloaded_at "
        "FROM orders WHERE wheelset_id=? AND unloaded_at IS NOT NULL "
        "AND loaded_at>? AND unloaded_at<=? ORDER BY loaded_at, order_no",
        (wheelset_id, start_unloaded, end_unloaded),
    ).fetchall()

    segments: list[MileageSegment] = []
    reasons: list[SampleReason] = []
    blocked = False
    total = 0.0

    for r in order_rows:
        loaded_km = _reading_km(conn, r["locomotive"], r["loaded_at"])
        unloaded_km = _reading_km(conn, r["locomotive"], r["unloaded_at"])
        issues: list[str] = []
        km: float | None = None
        if loaded_km is None:
            issues.append("missing_loaded_reading")
            reasons.append(
                SampleReason(
                    reason="missing_loaded_reading",
                    detail=(
                        f"计程段 {r['order_no']} 缺装车时刻 {r['loaded_at']} "
                        "的机车累计公里读数"
                    ),
                )
            )
        if unloaded_km is None:
            issues.append("missing_unloaded_reading")
            reasons.append(
                SampleReason(
                    reason="missing_unloaded_reading",
                    detail=(
                        f"计程段 {r['order_no']} 缺卸车时刻 {r['unloaded_at']} "
                        "的机车累计公里读数"
                    ),
                )
            )
        if loaded_km is not None and unloaded_km is not None:
            km = unloaded_km - loaded_km
            if km < 0:
                issues.append("km_regression")
                reasons.append(
                    SampleReason(
                        reason="km_regression",
                        detail=(
                            f"计程段 {r['order_no']} 表值倒退: 装车 {loaded_km} "
                            f"-> 卸车 {unloaded_km}，差值 {km}"
                        ),
                    )
                )
        if issues:
            blocked = True
        else:
            total += km  # type: ignore[operator]
        segments.append(
            MileageSegment(
                order_no=r["order_no"],
                locomotive=r["locomotive"],
                wheel_pos=r["wheel_pos"],
                loaded_at=r["loaded_at"],
                unloaded_at=r["unloaded_at"],
                loaded_km=loaded_km,
                unloaded_km=unloaded_km,
                km=km,
                issues=issues,
            )
        )

    if blocked:
        return segments, None, reasons
    if total == 0.0:
        reasons.append(
            SampleReason(
                reason="zero_total_km",
                detail=(
                    "两次卸车之间纳入核算的装车里程合计为 0，无法计算每万公里磨耗"
                ),
            )
        )
        return segments, 0.0, reasons
    return segments, round(total, 6), reasons


def wheelset_wear(
    conn: sqlite3.Connection, wheelset_id: str, month: str
) -> WearReport:
    """按轮对查指定 UTC 月的轮缘磨耗配对样本（同一只读快照内现算）。

    配对基于该轮对全部测量（厚度非空的检修记录）按卸车时刻排序后的相邻两两：
    (1,2)(3,4)...，因此补测落入两次测量之间会自动拆开原配对，末尾落单的测量
    保留为失配项。配对以后测卸车时刻归月，允许跨月配对。
    """
    month = validate_month(month)
    version = get_version(conn)

    measurements = conn.execute(
        "SELECT wheelset_id, unloaded_at, order_no, flange_mm, reprofiled "
        "FROM maintenance_records WHERE wheelset_id=? AND flange_mm IS NOT NULL "
        "ORDER BY unloaded_at",
        (wheelset_id,),
    ).fetchall()

    samples: list[WearSample] = []
    paired_count = 0
    unpaired_count = 0

    for i in range(0, len(measurements), 2):
        first = measurements[i]
        second = measurements[i + 1] if i + 1 < len(measurements) else None

        if second is None:
            # 落单测量：保留在配对顺序里，归属其自身所在 UTC 月。
            m_month = first["unloaded_at"][:7]
            if m_month != month:
                continue
            unpaired_count += 1
            samples.append(
                WearSample(
                    seq=len(samples) + 1,
                    kind="unpaired",
                    month=m_month,
                    first_measurement=_measurement_brief(first),
                    second_measurement=None,
                    mileage_orders=[],
                    total_km=None,
                    thickness_loss_mm=None,
                    wear_per_10k_km=None,
                    reasons=[
                        SampleReason(
                            reason="unpaired_measurement",
                            detail=(
                                "该测量之后没有相邻测量可配对，"
                                "无法计算区间磨耗速度"
                            ),
                        )
                    ],
                )
            )
            continue

        sample_month = second["unloaded_at"][:7]
        if sample_month != month:
            continue
        paired_count += 1

        reasons: list[SampleReason] = []
        first_brief = _measurement_brief(first)
        second_brief = _measurement_brief(second)
        start, end = first["unloaded_at"], second["unloaded_at"]

        # 1) 镟修检查：前测卸车后（含前测自身）到后测卸车前（不含后测）。
        turned = conn.execute(
            "SELECT unloaded_at, order_no FROM maintenance_records "
            "WHERE wheelset_id=? AND unloaded_at>=? AND unloaded_at<? "
            "AND reprofiled=1 ORDER BY unloaded_at",
            (wheelset_id, start, end),
        ).fetchall()
        if turned:
            joined = "、".join(
                f"{r['order_no']}@{r['unloaded_at']}" for r in turned
            )
            reasons.append(
                SampleReason(
                    reason="reprofiled_between_measurements",
                    detail=(
                        "前测卸车后到后测卸车前存在镟修记录: "
                        f"{joined}；镟修会改变轮缘厚度，磨耗速度不可比"
                    ),
                )
            )

        # 2) 样本范围内（含两端）检修记录与现台账逐笔核对。
        reasons.extend(_check_ledger_match(conn, wheelset_id, start, end))

        # 3) 两次卸车之间的装车里程核算。
        segments, total_km, km_reasons = _mileage_segments(
            conn, wheelset_id, start, end
        )
        reasons.extend(km_reasons)

        thickness_loss = round(
            float(first["flange_mm"]) - float(second["flange_mm"]), 6
        )
        # 仅在没有任何阻断原因时给磨耗速度；原因存在则留空，样本照常列出。
        wear = (
            round(thickness_loss / total_km * 10000.0, 6)
            if not reasons and total_km
            else None
        )

        samples.append(
            WearSample(
                seq=len(samples) + 1,
                kind="pair",
                month=sample_month,
                first_measurement=first_brief,
                second_measurement=second_brief,
                mileage_orders=segments,
                total_km=total_km,
                thickness_loss_mm=thickness_loss,
                wear_per_10k_km=wear,
                reasons=reasons,
            )
        )

    return WearReport(
        wheelset_id=wheelset_id,
        month=month,
        ledger_version=version,
        sample_count=len(samples),
        paired_count=paired_count,
        unpaired_count=unpaired_count,
        samples=samples,
    )
