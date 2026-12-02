"""Unit tests for pt-mqtt-collector routing, persistent MAC registry, conflict alerts, and buffering."""

from pathlib import Path
import sys
import time

COLLECTOR_ROOT = Path(__file__).resolve().parent.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

from app.buffer import SQLiteBuffer
from app.config import CollectorConfig, load_config
from app.main import CollectorService
from app.message_router import MessageRouter
from app.registry import MachineRegistry


class FakeDestination:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.published = []
        self.fail_next = False

    def publish(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> bool:
        if not self.connected or self.fail_next:
            self.fail_next = False
            return False
        self.published.append((topic, payload, qos, retain))
        return True


def test_esp32_schema_parsing_all_six_topics():
    router = MessageRouter(prefix="company/pt", exclude_prefixes=["$SYS/", "company/pt/"])

    h_sys = router.extract_machine_hint(
        "/SysCtrl",
        b'{"IOT_MAC":"24:6f:28:aa:bb:cc","AP_MAC":"11:22:33:44:55:66","IOT_SPPL_CD":"SSFT","IOT_MODEL":"LHZ-034H","MCIP":"10.109.25.120","MCID":"-","STS":"ON","VER":"HPM55-0001"}',
    )
    assert h_sys.mac == "24:6F:28:AA:BB:CC"
    assert h_sys.machine_id is None
    assert h_sys.explicit_sts == 1.0
    assert h_sys.metadata["model"] == "LHZ-034H"
    assert h_sys.metadata["ip"] == "10.109.25.120"

    h_cnt = router.extract_machine_hint(
        "/Event/Cnt",
        b'{"YEAR":2026,"MON":12,"DAY":1,"HOUR":11,"MIN":10,"SEC":5,"PROCESSID":"0-0","MAC":"24:6F:28:AA:BB:CC","TYPE":"OUTPUT","DATA":0,"CUR_CYCLE":12,"SUM_CYCLE":150,"UID":""}',
    )
    assert h_cnt.is_cycle_event is True
    assert h_cnt.metrics["cur_cycle"] == 12.0
    assert h_cnt.metrics["sum_cycle"] == 150.0
    assert "year" not in h_cnt.metrics

    h_hp = router.extract_machine_hint(
        "/HeatPress/NonSewing/Data",
        b'{"YEAR":2026,"MON":12,"DAY":1,"HOUR":11,"MIN":10,"SEC":5,"MAC":"24:6F:28:AA:BB:CC","PV":165,"SV":170}',
    )
    assert h_hp.metrics["temp_pv"] == 165.0
    assert h_hp.metrics["temp_sv"] == 170.0
    assert h_hp.metrics["temp_diff"] == -5.0

    h_mt = router.extract_machine_hint(
        "/Event/Mchn_time",
        b'{"MAC":"24:6F:28:AA:BB:CC","POW_TIME":1000,"MOTO_TIME":300,"ACT_TIME":250,"SUM_STI":12}',
    )
    assert h_mt.metrics["utilization_pct"] == 25.0

    h_tch = router.extract_machine_hint(
        "/Event/Teaching",
        b'{"MAC":"24:6F:28:AA:BB:CC","PROCESS_ID":"0-0","DATA":[{"SEQ_NAME":"STI","SEQ_VALUE":1},{"SEQ_NAME":"TRI","SEQ_VALUE":2},{"SEQ_NAME":"DLY","SEQ_VALUE":3}]}',
    )
    assert h_tch.metrics["teach_sti"] == 1.0
    assert h_tch.metrics["teach_tri"] == 2.0
    assert h_tch.metrics["teach_dly"] == 3.0


def test_sqlite_buffer_persistence_fifo_and_prune(tmp_path):
    db_file = tmp_path / "collector.db"
    buf = SQLiteBuffer(str(db_file), max_messages=3)

    buf.enqueue("company/pt/SysCtrl", b'{"seq":1}', qos=1)
    buf.enqueue("company/pt/Event/Cnt", b'{"seq":2}', qos=1)
    buf.enqueue("company/pt/Event/Handling", b'{"seq":3}', qos=1)
    buf.enqueue("company/pt/HeatPress/NonSewing/Data", b'{"seq":4}', qos=1)
    assert buf.count() == 3
    buf.close()

    reopened = SQLiteBuffer(str(db_file), max_messages=3)
    batch = reopened.peek_batch(limit=10)
    assert [m.payload for m in batch] == [b'{"seq":2}', b'{"seq":3}', b'{"seq":4}']
    reopened.delete_ids([batch[0].row_id])
    assert reopened.count() == 2
    reopened.close()


def test_persistent_mac_registry_and_conflict_alerts(tmp_path):
    db_path = str(tmp_path / "collector.db")
    reg = MachineRegistry(db_path)
    t0 = 1000.0

    # 1. Pre-SysCtrl packet creates temp MAC entry, then /SysCtrl promotes cleanly to LHZ-034H
    r1 = reg.upsert_machine(mac="48:9D:31:2F:9A:C8", now=t0)
    assert r1.machine.machine_id == "48:9D:31:2F:9A:C8"
    r2 = reg.upsert_machine(
        mac="48:9D:31:2F:9A:C8",
        iot_model="LHZ-034H",
        ip="192.168.137.148",
        firmware="HPM55-0001",
        now=t0 + 1,
    )
    assert r2.machine.machine_id == "LHZ-034H"
    assert r2.promoted_from == "48:9D:31:2F:9A:C8"
    assert r2.alerts == []

    # 2. Second physical device with SAME IOT_MODEL and NO unique MCID -> disambiguated + WARNING alert
    r3 = reg.upsert_machine(
        mac="AA:BB:CC:DD:EE:FF",
        iot_model="LHZ-034H",
        ip="192.168.137.149",
        now=t0 + 2,
    )
    assert r3.machine.machine_id == "LHZ-034H-EEFF"
    assert len(r3.alerts) == 1
    assert r3.alerts[0].alert_type == "DUPLICATE_MODEL_NO_MCID"
    assert r3.alerts[0].severity == 1

    # 3. Same MAC + Same IOT_MODEL suddenly active from DIFFERENT IP -> CRITICAL DUPLICATE_MAC_AND_MODEL alert
    r4 = reg.upsert_machine(
        mac="48:9D:31:2F:9A:C8",
        iot_model="LHZ-034H",
        ip="10.109.25.222",
        now=t0 + 5,
    )
    assert any(a.alert_type == "DUPLICATE_MAC_AND_MODEL" and a.severity == 2 for a in r4.alerts)

    # 4. Same MAC suddenly reports DIFFERENT IOT_MODEL -> CRITICAL CONFLICT_MAC_DIFF_MODEL alert
    r5 = reg.upsert_machine(
        mac="AA:BB:CC:DD:EE:FF",
        iot_model="SSE-03A",
        now=t0 + 6,
    )
    assert any(a.alert_type == "CONFLICT_MAC_DIFF_MODEL" and a.severity == 2 for a in r5.alerts)

    # 5. Two distinct MACs claim the same explicit MCID -> CRITICAL DUPLICATE_MCID alert
    reg.upsert_machine(mac="11:22:33:44:55:66", explicit_mcid="PRESS-01", now=t0 + 7)
    r6 = reg.upsert_machine(mac="11:22:33:44:55:77", explicit_mcid="PRESS-01", now=t0 + 8)
    assert r6.machine.machine_id == "PRESS-01-5577"
    assert any(a.alert_type == "DUPLICATE_MCID" and a.severity == 2 for a in r6.alerts)
    reg.close()

    # 6. Reopen SQLite DB -> all machines & alerts survive restart without duplication
    reopened = MachineRegistry(db_path)
    machines = reopened.list_machines()
    assert len(machines) == 4
    assert {m.machine_id for m in machines} == {"LHZ-034H", "LHZ-034H-EEFF", "PRESS-01", "PRESS-01-5577"}
    assert len(reopened.list_alerts()) == 4
    reopened.close()


def test_collector_ignores_non_mac_junk_and_persists_across_restart(tmp_path):
    db_file = str(tmp_path / "collector.db")
    cfg = CollectorConfig(buffer_db_path=db_file, tracked_machines=[])
    buf = SQLiteBuffer(db_file, max_messages=100)
    router = MessageRouter(prefix=cfg.topic_prefix, exclude_prefixes=cfg.exclude_prefixes)
    dest = FakeDestination(connected=True)
    svc = CollectorService(cfg, buffer=buf, router=router, destination=dest)
    svc.set_source_connected(True)

    # Packet WITHOUT MAC (e.g. stray Data/Teaching noise) still forwards raw MQTT, but MUST NOT pollute registry
    svc.handle_source_message("/HeatPress/NonSewing/Data", b'{"PV": 50}')
    assert svc.build_machine_snapshots() == {}

    # Valid ESP32 packets anchored by MAC
    svc.handle_source_message(
        "/SysCtrl",
        b'{"IOT_MAC":"48:9D:31:2F:9A:C8","IOT_MODEL":"LHZ-034H","MCIP":"192.168.137.148","MCID":"-","STS":"ON","VER":"HPM55-0001"}',
    )
    svc.handle_source_message(
        "/Event/Cnt",
        b'{"MAC":"48:9D:31:2F:9A:C8","CUR_CYCLE":40,"SUM_CYCLE":40}',
    )
    snaps = svc.build_machine_snapshots(now=time.time())
    assert list(snaps.keys()) == ["LHZ-034H"]
    assert snaps["LHZ-034H"]["cur_cycle"] == 40.0
    assert snaps["LHZ-034H"]["alert_level"] == 0

    # Simulate conflict from duplicate MAC + Model on another IP -> triggers alert publish
    svc.handle_source_message(
        "/SysCtrl",
        b'{"IOT_MAC":"48:9D:31:2F:9A:C8","IOT_MODEL":"LHZ-034H","MCIP":"10.109.25.250","MCID":"-","STS":"ON"}',
    )
    assert svc.build_status_snapshot()["active_alerts_count"] == 1
    assert any("company/pt/_collector/alert/" in t for t, _, _, _ in dest.published)
    svc.close()
    buf.close()

    # Restart CollectorService -> machine stays remembered immediately in registry
    buf2 = SQLiteBuffer(db_file, max_messages=100)
    svc2 = CollectorService(cfg, buffer=buf2, router=router, destination=dest)
    rehydrated = svc2.build_machine_snapshots(now=time.time())
    assert "LHZ-034H" in rehydrated
    assert rehydrated["LHZ-034H"]["mac"] == "48:9D:31:2F:9A:C8"
    assert rehydrated["LHZ-034H"]["alert_level"] == 2
    svc2.close()
    buf2.close()


def test_load_topics_yaml_from_repo():
    topics_yaml = COLLECTOR_ROOT / "config" / "topics.yaml"
    cfg = load_config(topics_path=str(topics_yaml))
    assert cfg.topic_prefix == "company/pt"
    assert cfg.tracked_machines == []
    assert cfg.subscriptions == ["#"]
