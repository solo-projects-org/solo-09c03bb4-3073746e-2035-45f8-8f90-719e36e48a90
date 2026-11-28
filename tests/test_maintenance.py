"""检修记录与轮缘磨耗速度配对核算测试。

覆盖：
- 检修记录按 (轮对, 卸车时刻) 补录/更正（含可空厚度）；
- 相邻测量配对、以后测归月、跨月配对、月末落单失配；
- 补测落入两次测量之间拆开原配对，失配测量保留在顺序里；
- 镟修阻断、台账对不上（单号/轮对/卸车时刻）、计程缺数/倒退/总里程为零；
- 磨耗速度数值与每万公里换算；
- 快照一致性：补测、改单、更正读数交错后样本来自同一已提交状态。
"""

from __future__ import annotations

import pytest

from app import db, service
from app.models import MaintenanceIn
from app.timeutil import TimeError, parse_utc

from .conftest import LOCO, LOCO2, POS, POS2, WS, WS2

# 两次测量：1 月 3 日（前测）与 2 月 1 日（后测），配对归属 2 月。
JAN1 = "2026-01-01T08:00:00Z"
JAN3 = "2026-01-03T08:00:00Z"
JAN7 = "2026-01-07T08:00:00Z"
JAN9 = "2026-01-09T08:00:00Z"
FEB1 = "2026-02-01T08:00:00Z"
FEB5 = "2026-02-05T08:00:00Z"


def _order(n, loco=LOCO, pos=POS, ws=WS, loaded=JAN1, unloaded=JAN3):
    from app.models import OrderIn

    return OrderIn(
        order_no=f"MO-{n:04d}",
        locomotive=loco,
        wheel_pos=pos,
        wheelset_id=ws,
        loaded_at=parse_utc(loaded, "loaded_at"),
        unloaded_at=parse_utc(unloaded, "unloaded_at"),
    )


def _reading(loco, ts, km):
    from app.models import ReadingIn

    return ReadingIn(locomotive=loco, read_at=parse_utc(ts, "read_at"), km=km)


def _maint(ws, ts, order_no, flange, reprofiled=False):
    return MaintenanceIn(
        wheelset_id=ws,
        unloaded_at=parse_utc(ts, "unloaded_at"),
        order_no=order_no,
        flange_mm=flange,
        reprofiled=reprofiled,
    )


def _seed_two_segment_ledger(conn):
    """两段完整落在 [JAN3, FEB1] 内的装车单，读数齐全，合计 1000 km。"""
    service.upsert_reading(conn, _reading(LOCO, JAN3, 1000.0))
    service.upsert_reading(conn, _reading(LOCO, JAN7, 1400.0))
    service.upsert_reading(conn, _reading(LOCO2, JAN7, 500.0))
    service.upsert_reading(conn, _reading(LOCO2, JAN9, 800.0))
    service.upsert_reading(conn, _reading(LOCO, JAN9, 1700.0))
    service.upsert_reading(conn, _reading(LOCO, FEB1, 2000.0))
    service.replace_orders(
        conn,
        [
            _order(1, loaded=JAN3, unloaded=JAN7),
            _order(2, loco=LOCO2, pos=POS2, loaded=JAN7, unloaded=JAN9),
            _order(3, loaded=JAN9, unloaded=FEB1),
            # JAN1->JAN3 是前测之前的段，不应计入两次卸车之间的里程
            _order(9, loaded=JAN1, unloaded=JAN3),
        ],
    )


# ---------- 检修记录 upsert ----------

def test_maintenance_upsert_insert_and_correct(tmp_db):
    with db.write_tx(tmp_db) as c:
        out = service.upsert_maintenance(
            c, _maint(WS, JAN3, "MO-0001", 32.0, True)
        )
    assert out.flange_mm == 32.0
    assert out.reprofiled is True
    assert out.unloaded_at == JAN3

    # 同键更正：厚度改空、单号与镟修标记一并更新，仍只有一行
    with db.write_tx(tmp_db) as c:
        out = service.upsert_maintenance(
            c, _maint(WS, JAN3, "MO-0009", None, False)
        )
    assert out.flange_mm is None
    assert out.order_no == "MO-0009"
    assert out.reprofiled is False
    with db.read_tx(tmp_db) as c:
        rows = c.execute(
            "SELECT COUNT(*) AS n FROM maintenance_records WHERE wheelset_id=?",
            (WS,),
        ).fetchone()
        assert rows["n"] == 1
        assert service.list_maintenance(c, WS)[0].flange_mm is None


def test_timezone_normalized_and_naive_rejected(tmp_db):
    with db.write_tx(tmp_db) as c:
        out = service.upsert_maintenance(
            c,
            MaintenanceIn(
                wheelset_id=WS,
                unloaded_at=parse_utc("2026-01-03T16:00:00+08:00", "unloaded_at"),
                order_no="MO-0001",
                flange_mm=30.0,
                reprofiled=False,
            ),
        )
    assert out.unloaded_at == JAN3

    with pytest.raises(Exception):
        MaintenanceIn(
            wheelset_id=WS,
            unloaded_at=__import__("datetime").datetime(2026, 1, 3, 8, 0, 0),
            order_no="MO-0001",
            flange_mm=30.0,
            reprofiled=False,
        )


# ---------- 配对、归月与磨耗速度 ----------

def test_happy_path_pair_cross_month_wear_rate(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))

    with db.read_tx(tmp_db) as c:
        report = service.wheelset_wear(c, WS, "2026-02")

    assert report.sample_count == 1
    assert report.paired_count == 1
    s = report.samples[0]
    assert s.kind == "pair"
    assert s.month == "2026-02"
    assert s.first_measurement.unloaded_at == JAN3
    assert s.second_measurement.unloaded_at == FEB1
    # 两次卸车 JAN3..FEB1 之间只含装车时刻晚于 JAN3 的段：
    # MO-0002(300) + MO-0003(300) = 600；MO-0001 装车于 JAN3 被排除，
    # MO-0009 在前测之前也排除
    assert [seg.order_no for seg in s.mileage_orders] == [
        "MO-0002",
        "MO-0003",
    ]
    assert s.total_km == pytest.approx(600.0)
    assert s.thickness_loss_mm == pytest.approx(1.5)
    # 1.5 mm / 600 km -> 25 mm 每万公里
    assert s.wear_per_10k_km == pytest.approx(25.0)
    assert s.reasons == []

    # 1 月查不到该跨月配对（以后测归月）
    with db.read_tx(tmp_db) as c:
        assert service.wheelset_wear(c, WS, "2026-01").sample_count == 0


def test_odd_measurement_kept_as_unpaired(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))
        service.upsert_maintenance(c, _maint(WS, FEB5, "MO-0003", 29.0))

    with db.read_tx(tmp_db) as c:
        report = service.wheelset_wear(c, WS, "2026-02")

    assert report.sample_count == 2
    assert report.paired_count == 1
    assert report.unpaired_count == 1
    pair, singleton = report.samples
    assert pair.kind == "pair"
    assert singleton.kind == "unpaired"
    assert singleton.first_measurement.unloaded_at == FEB5
    assert singleton.second_measurement is None
    assert singleton.wear_per_10k_km is None
    assert singleton.reasons[0].reason == "unpaired_measurement"
    # 失配项保留在配对顺序里（排在配对之后）
    assert singleton.seq == 2


def test_supplementary_measurement_splits_original_pair(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.0))

    # 原始配对 (JAN3, FEB1)
    with db.read_tx(tmp_db) as c:
        before = service.wheelset_wear(c, WS, "2026-02")
    assert before.sample_count == 1
    assert before.samples[0].first_measurement.unloaded_at == JAN3

    # 补测 JAN9 落入两次测量之间 -> 拆成 (JAN3,JAN9) 与 (FEB1 落单)
    with db.write_tx(tmp_db) as c:
        service.upsert_maintenance(c, _maint(WS, JAN9, "MO-0002", 31.2))

    with db.read_tx(tmp_db) as c:
        jan = service.wheelset_wear(c, WS, "2026-01")
        feb = service.wheelset_wear(c, WS, "2026-02")

    assert jan.sample_count == 1
    split_pair = jan.samples[0]
    assert split_pair.kind == "pair"
    assert [m.unloaded_at for m in (
        split_pair.first_measurement, split_pair.second_measurement
    )] == [JAN3, JAN9]
    # JAN3..JAN9 之间完整段：MO-0002 装车 JAN7（晚于 JAN3），里程 300
    assert [seg.order_no for seg in split_pair.mileage_orders] == ["MO-0002"]
    assert split_pair.total_km == pytest.approx(300.0)
    # 厚度损失 0.8 mm / 300 km -> 26.666667 mm 每万公里
    assert split_pair.wear_per_10k_km == pytest.approx(0.8 / 300.0 * 10000.0)

    assert feb.sample_count == 1
    leftover = feb.samples[0]
    assert leftover.kind == "unpaired"
    assert leftover.first_measurement.unloaded_at == FEB1


def test_null_flange_records_are_not_measurements_but_count_for_reprofile(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        # JAN7 缺测（厚度空），但记录了镟修
        service.upsert_maintenance(c, _maint(WS, JAN7, "MO-0001", None, True))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))

    with db.read_tx(tmp_db) as c:
        report = service.wheelset_wear(c, WS, "2026-02")

    # 缺测记录不参与配对，两笔测量仍配成一对
    assert report.sample_count == 1
    s = report.samples[0]
    reasons = {r.reason for r in s.reasons}
    assert "reprofiled_between_measurements" in reasons
    assert s.wear_per_10k_km is None
    # 厚度损失仍列出
    assert s.thickness_loss_mm == pytest.approx(1.5)


def test_reprofiled_at_first_unloading_blocks(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(
            c, _maint(WS, JAN3, "MO-0001", 32.0, reprofiled=True)
        )
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert any(
        r.reason == "reprofiled_between_measurements" for r in s.reasons
    )
    assert s.wear_per_10k_km is None


def test_reprofiled_at_second_unloading_does_not_block(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        # 后测卸车后的镟修不属于“两次测量之间”
        service.upsert_maintenance(
            c, _maint(WS, FEB1, "MO-0003", 30.5, reprofiled=True)
        )
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert not any(
        r.reason == "reprofiled_between_measurements" for r in s.reasons
    )
    assert s.wear_per_10k_km == pytest.approx(25.0)


# ---------- 台账对不上 ----------

def test_ledger_mismatch_order_missing(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-7777", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    reasons = {r.reason for r in s.reasons}
    assert "maintenance_order_not_in_ledger" in reasons
    assert s.wear_per_10k_km is None
    # 里程段仍照常列出（两次卸车之间 2 段）
    assert len(s.mileage_orders) == 2

def test_ledger_mismatch_wheelset_and_unloaded_at(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        # 单号存在但属于别的轮对（MO-0002 属 LOCO2/WS-777？见 _seed：MO-0002
        # 仍是 WS-777，故这里临时造一张 WS-888 的单号 MO-9001 再引用）
        service.replace_orders(
            c,
            [
                _order(1, loaded=JAN3, unloaded=JAN7),
                _order(2, loco=LOCO2, pos=POS2, loaded=JAN7, unloaded=JAN9),
                _order(3, loaded=JAN9, unloaded=FEB1),
                _order(
                    9001, loco=LOCO2, pos=POS2, ws=WS2,
                    loaded=JAN1, unloaded=JAN3,
                ),
            ],
        )
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-9001", 32.0))
        # MO-0001 本轮到对但改单后卸车时刻被提前到测量时刻之前
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0001", 30.5))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    reasons = {r.reason for r in s.reasons}
    assert "maintenance_wheelset_mismatch" in reasons
    assert "maintenance_unloaded_at_mismatch" in reasons
    assert s.wear_per_10k_km is None


def test_order_change_after_submission_detected_at_query(tmp_db):
    # 先提交与台账一致的检修记录，随后改单（整批替换），查询时应检出对不上
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))

    with db.write_tx(tmp_db) as c:
        # 改单：MO-0001 卸车时刻从 JAN7 提前到严格早于测量时刻 JAN3，
        # JAN3 的测量时刻已落在 MO-0001 区间之外
        service.replace_orders(
            c,
            [
                _order(1, loaded=JAN1, unloaded=JAN1),
                _order(3, loaded=JAN9, unloaded=FEB1),
            ],
        )
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert any(
        r.reason == "maintenance_unloaded_at_mismatch" for r in s.reasons
    )
    assert s.wear_per_10k_km is None


# ---------- 计程段缺数 / 倒退 / 总里程为零 ----------

def test_missing_reading_in_segment_blocks_wear(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))
        # 删掉 MO-0002 卸车端读数（直连连接删除，模拟读数缺失）
        c.execute(
            "DELETE FROM readings WHERE locomotive=? AND read_at=?",
            (LOCO2, JAN9),
        )
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    seg = next(x for x in s.mileage_orders if x.order_no == "MO-0002")
    assert seg.issues == ["missing_unloaded_reading"]
    assert any(
        r.reason == "missing_unloaded_reading" for r in s.reasons
    )
    assert s.total_km is None
    assert s.wear_per_10k_km is None


def test_km_regression_in_segment_blocks_wear(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))
        # 把窗口内 MO-0002（LOCO2, JAN7->JAN9）卸车读数改到装车读数之下 -> 倒退
        service.upsert_reading(conn=c, payload=_reading(LOCO2, JAN9, 400.0))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert any(r.reason == "km_regression" for r in s.reasons)
    assert s.total_km is None
    assert s.wear_per_10k_km is None


def test_zero_total_km_blocks_wear(tmp_db):
    with db.write_tx(tmp_db) as c:
        # 区间内只有一段（装车严格晚于前测卸车），两端读数相等 -> 总里程 0
        service.upsert_reading(conn=c, payload=_reading(LOCO, JAN7, 1000.0))
        service.upsert_reading(conn=c, payload=_reading(LOCO, FEB1, 1000.0))
        service.replace_orders(
            c, [_order(1, loaded=JAN7, unloaded=FEB1)]
        )
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0001", 31.0))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert s.total_km == 0.0
    assert any(r.reason == "zero_total_km" for r in s.reasons)
    assert s.wear_per_10k_km is None


def test_no_orders_in_window_is_zero_total_km(tmp_db):
    with db.write_tx(tmp_db) as c:
        # 无任何装车单：没有计程段，总里程 0
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0001", 31.0))
    with db.read_tx(tmp_db) as c:
        s = service.wheelset_wear(c, WS, "2026-02").samples[0]
    assert s.mileage_orders == []
    assert s.total_km == 0.0
    assert any(r.reason == "zero_total_km" for r in s.reasons)
    assert s.wear_per_10k_km is None


# ---------- 月份参数与快照一致性 ----------

def test_cross_month_pair_attributed_to_later_month(tmp_db):
    # 前测 1 月、后测 2 月；计程段也跨月，配对只在 2 月样本里出现
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(conn=c, payload=_reading(LOCO, JAN3, 1000.0))
        service.upsert_reading(conn=c, payload=_reading(LOCO, JAN9, 1300.0))
        service.upsert_reading(conn=c, payload=_reading(LOCO, FEB1, 1600.0))
        service.replace_orders(
            c,
            [
                _order(1, loaded=JAN3, unloaded=JAN9),
                _order(2, loaded=JAN9, unloaded=FEB1),
            ],
        )
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 30.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0002", 27.0))

    with db.read_tx(tmp_db) as c:
        jan = service.wheelset_wear(c, WS, "2026-01")
        feb = service.wheelset_wear(c, WS, "2026-02")

    assert jan.sample_count == 0
    assert feb.sample_count == 1
    s = feb.samples[0]
    assert s.kind == "pair"
    assert s.month == "2026-02"
    # 窗口 (JAN3, FEB1] 只含 MO-0002（MO-0001 装车于 JAN3 被排除），里程 300
    assert [seg.order_no for seg in s.mileage_orders] == ["MO-0002"]
    assert s.total_km == pytest.approx(300.0)
    assert s.wear_per_10k_km == pytest.approx(100.0)


def test_invalid_month_rejected(tmp_db):
    for bad in ("2026/02", "2026-13", "abc", "2026-2"):
        with pytest.raises(TimeError):
            with db.read_tx(tmp_db) as c:
                service.wheelset_wear(c, WS, bad)


def test_wear_report_snapshot_consistent_under_interleaved_writes(tmp_db):
    """补测、改单和更正读数交错时，单次响应来自同一份已提交数据。"""
    import threading

    with db.write_tx(tmp_db) as c:
        _seed_two_segment_ledger(c)
        service.upsert_maintenance(c, _maint(WS, JAN3, "MO-0001", 32.0))
        service.upsert_maintenance(c, _maint(WS, FEB1, "MO-0003", 30.5))

    db_file = tmp_db.execute("PRAGMA database_list").fetchone()["file"]
    errors: list[Exception] = []

    def reader() -> None:
        try:
            ro = db.connect(db_file)
            for _ in range(30):
                with db.read_tx(ro) as rc:
                    report = service.wheelset_wear(rc, WS, "2026-02")
                    for s in report.samples:
                        if s.wear_per_10k_km is not None:
                            # 快照自洽：有速度必无阻断原因，且总里程 > 0
                            assert s.reasons == []
                            assert s.total_km and s.total_km > 0
                            assert s.wear_per_10k_km == pytest.approx(
                                s.thickness_loss_mm / s.total_km * 10000.0
                            )
                        else:
                            assert s.reasons
            ro.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    # 交错写入：补测拆对、读数更正、改单
    with db.write_tx(tmp_db) as c:
        service.upsert_maintenance(c, _maint(WS, JAN7, "MO-0001", 31.2))
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(conn=c, payload=_reading(LOCO, JAN7, 1450.0))
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, loaded=JAN3, unloaded=JAN7),
                _order(3, loaded=JAN9, unloaded=FEB1),
            ],
        )
    t.join()
    assert not errors


# ---------- API 端到端 ----------

def _api_seed(client):
    for ts, loco, km in (
        (JAN3, LOCO, 1000.0),
        (JAN7, LOCO, 1400.0),
        (JAN9, LOCO, 1700.0),
        (FEB1, LOCO, 2000.0),
    ):
        r = client.put(
            "/readings",
            json={"locomotive": loco, "read_at": ts, "km": km},
        )
        assert r.status_code == 200
    r = client.put(
        "/orders/batch",
        json={"orders": [
            {
                "order_no": "MO-0001", "locomotive": LOCO, "wheel_pos": POS,
                "wheelset_id": WS, "loaded_at": JAN3, "unloaded_at": JAN7,
            },
            {
                "order_no": "MO-0002", "locomotive": LOCO, "wheel_pos": POS,
                "wheelset_id": WS, "loaded_at": JAN7, "unloaded_at": JAN9,
            },
            {
                "order_no": "MO-0003", "locomotive": LOCO, "wheel_pos": POS,
                "wheelset_id": WS, "loaded_at": JAN9, "unloaded_at": FEB1,
            },
        ]},
    )
    assert r.status_code == 200


def test_api_maintenance_and_wear_workflow(client):
    _api_seed(client)

    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS, "unloaded_at": JAN3, "order_no": "MO-0001",
            "flange_mm": 32.0, "reprofiled": False,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["flange_mm"] == 32.0

    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS, "unloaded_at": FEB1, "order_no": "MO-0003",
            "flange_mm": None, "reprofiled": True,
        },
    )
    assert r.status_code == 200
    assert r.json()["flange_mm"] is None

    r = client.get(f"/wheelsets/{WS}/maintenance-records")
    assert r.status_code == 200
    assert [x["unloaded_at"] for x in r.json()] == [JAN3, FEB1]

    # 补上后测厚度，配成一对：两次卸车之间里程 300 + 300 = 600，损失 1.5
    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS, "unloaded_at": FEB1, "order_no": "MO-0003",
            "flange_mm": 30.5, "reprofiled": True,
        },
    )
    assert r.status_code == 200

    r = client.get(f"/wheelsets/{WS}/wear", params={"month": "2026-02"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sample_count"] == 1
    s = body["samples"][0]
    assert s["total_km"] == pytest.approx(600.0)
    assert s["wear_per_10k_km"] == pytest.approx(25.0)
    assert s["second_measurement"]["reprofiled"] is True

    # 健康检查包含检修记录计数
    h = client.get("/health").json()
    assert h["maintenance_count"] == 2


def test_api_wear_bad_month_and_validation(client):
    r = client.get(f"/wheelsets/{WS}/wear", params={"month": "2026-13"})
    assert r.status_code == 422

    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS,
            "unloaded_at": "2026-01-03T08:00:00",  # 缺时区
            "order_no": "MO-0001",
            "flange_mm": 32.0,
            "reprofiled": False,
        },
    )
    assert r.status_code == 422

    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS, "unloaded_at": JAN3, "order_no": "MO-0001",
            "flange_mm": -1, "reprofiled": False,  # 负厚度
        },
    )
    assert r.status_code == 422

    r = client.put(
        "/maintenance-records",
        json={
            "wheelset_id": WS, "unloaded_at": JAN3, "order_no": "MO-0001",
            "flange_mm": 32.0, "reprofiled": False, "bogus": 1,
        },
    )
    assert r.status_code == 422


def test_api_wear_unknown_wheelset_empty_report(client):
    r = client.get("/wheelsets/NOPE/wear", params={"month": "2026-02"})
    assert r.status_code == 200
    body = r.json()
    assert body["sample_count"] == 0
    assert body["samples"] == []
    assert body["paired_count"] == 0
