"""Unit tests for pt-mqtt-collector routing, ESP32 MAC correlation, SQLite buffer, and snapshots."""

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

    # 1. /SysCtrl with MCID="-" must NOT become "-" machine_id; still extracts model, ip, mac, fw, sts
    h_sys = router.extract_machine_hint(
        "/SysCtrl",
        b'{"IOT_MAC":"24:6f:28:aa:bb:cc","AP_MAC":"11:22:33:44:55:66","IOT_SPPL_CD":"SSFT","IOT_MODEL":"LHZ-034H","MCIP":"10.109.25.120","MCID":"-","STS":"ON","VER":"HPM55-0001"}',
    )
    assert h_sys.mac == "24:6F:28:AA:BB:CC"
    assert h_sys.machine_id is None
    assert h_sys.explicit_sts == 1.0
    assert h_sys.metadata["model"] == "LHZ-034H"
    assert h_sys.metadata["ip"] == "10.109.25.120"
    assert h_sys.metadata["firmware"] == "HPM55-0001"
    assert h_sys.metadata["supplier"] == "SSFT"

    # 2. /Event/Cnt
    h_cnt = router.extract_machine_hint(
        "/Event/Cnt",
        b'{"YEAR":2026,"MON":12,"DAY":1,"HOUR":11,"MIN":10,"SEC":5,"PROCESSID":"0-0","MAC":"24:6F:28:AA:BB:CC","TYPE":"OUTPUT","DATA":0,"CUR_CYCLE":12,"SUM_CYCLE":150,"UID":""}',
    )
    assert h_cnt.is_cycle_event is True
    assert h_cnt.metrics["cur_cycle"] == 12.0
    assert h_cnt.metrics["sum_cycle"] == 150.0
    assert "year" not in h_cnt.metrics

    # 3. /HeatPress/NonSewing/Data
    h_hp = router.extract_machine_hint(
        "/HeatPress/NonSewing/Data",
        b'{"YEAR":2026,"MON":12,"DAY":1,"HOUR":11,"MIN":10,"SEC":5,"MAC":"24:6F:28:AA:BB:CC","PV":165,"SV":170}',
    )
    assert h_hp.machine_id is None  # all 3 topic segments are generic
    assert h_hp.mac == "24:6F:28:AA:BB:CC"
    assert h_hp.metrics["temp_pv"] == 165.0
    assert h_hp.metrics["temp_sv"] == 170.0
    assert h_hp.metrics["temp_diff"] == -5.0

    # 4. /Event/Mchn_time
    h_mt = router.extract_machine_hint(
        "/Event/Mchn_time",
        b'{"YEAR":2026,"MON":12,"DAY":1,"HOUR":11,"MIN":10,"SEC":5,"MAC":"24:6F:28:AA:BB:CC","POW_TIME":1000,"MOTO_TIME":300,"ACT_TIME":250,"SUM_STI":12}',
    )
    assert h_mt.metrics["pow_time_sec"] == 1000.0
    assert h_mt.metrics["moto_time_sec"] == 300.0
    assert h_mt.metrics["act_time_sec"] == 250.0
    assert h_mt.metrics["utilization_pct"] == 25.0

    # 5. /Event/Handling
    h_hnd = router.extract_machine_hint(
        "/Event/Handling",
        b'{"MAC":"24:6F:28:AA:BB:CC","PROCESS_ID":"0-0","HANDLING_TIME":60}',
    )
    assert h_hnd.metrics["handling_time_sec"] == 60.0

    # 6. /Event/Teaching DATA list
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


def test_mac_correlation_promotion_lwt_offline_and_multi_device(tmp_path):
    cfg = CollectorConfig(
        buffer_db_path=str(tmp_path / "queue.db"),
        tracked_machines=[],
    )
    buf = SQLiteBuffer(cfg.buffer_db_path, max_messages=100)
    router = MessageRouter(prefix=cfg.topic_prefix, exclude_prefixes=cfg.exclude_prefixes)
    dest = FakeDestination(connected=True)
    service = CollectorService(cfg, buffer=buf, router=router, destination=dest)
    service.set_source_connected(True)

    # Device 1 sends /HeatPress BEFORE /SysCtrl -> temporary MAC key, then promoted cleanly to LHZ-034H
    service.handle_source_message(
        "/HeatPress/NonSewing/Data",
        b'{"MAC":"24:6F:28:11:22:33","PV":172,"SV":175}',
    )
    assert "24:6F:28:11:22:33" in service.build_machine_snapshots()

    service.handle_source_message(
        "/SysCtrl",
        b'{"IOT_MAC":"24:6F:28:11:22:33","IOT_SPPL_CD":"SSFT","IOT_MODEL":"LHZ-034H","MCIP":"10.109.25.120","MCID":"-","STS":"ON","VER":"HPM55-0001"}',
    )
    service.handle_source_message(
        "/Event/Cnt",
        b'{"MAC":"24:6F:28:11:22:33","CUR_CYCLE":7,"SUM_CYCLE":88}',
    )
    service.handle_source_message(
        "/Event/Mchn_time",
        b'{"MAC":"24:6F:28:11:22:33","POW_TIME":500,"MOTO_TIME":120,"ACT_TIME":100,"SUM_STI":7}',
    )
    service.handle_source_message(
        "/Event/Teaching",
        b'{"MAC":"24:6F:28:11:22:33","DATA":[{"SEQ_NAME":"STI","SEQ_VALUE":1},{"SEQ_NAME":"TRI","SEQ_VALUE":2},{"SEQ_NAME":"DLY","SEQ_VALUE":3}]}',
    )

    # Second device with same model LHZ-034H gets disambiguated suffix cleanly
    service.handle_source_message(
        "/SysCtrl",
        b'{"IOT_MAC":"AA:BB:CC:DD:EE:FF","IOT_MODEL":"LHZ-034H","MCIP":"10.109.25.121","MCID":"-","STS":"ON","VER":"HPM55-0001"}',
    )

    snaps = service.build_machine_snapshots(now=time.time())
    assert set(snaps.keys()) == {"LHZ-034H", "LHZ-034H-EEFF"}
    m1 = snaps["LHZ-034H"]
    assert m1["online"] == 1
    assert m1["messages_total"] == 5
    assert m1["temp_pv"] == 172.0
    assert m1["temp_sv"] == 175.0
    assert m1["cur_cycle"] == 7.0
    assert m1["sum_cycle"] == 88.0
    assert m1["utilization_pct"] == 20.0
    assert m1["teach_sti"] == 1.0
    assert m1["ip"] == "10.109.25.120"

    # LWT "STS": "OFF" immediately flips LHZ-034H offline
    service.handle_source_message(
        "/SysCtrl",
        b'{"IOT_MAC":"24:6F:28:11:22:33","IOT_MODEL":"LHZ-034H","MCID":"-","STS":"OFF"}',
    )
    snaps_after_lwt = service.build_machine_snapshots(now=time.time())
    assert snaps_after_lwt["LHZ-034H"]["online"] == 0
    assert snaps_after_lwt["LHZ-034H-EEFF"]["online"] == 1

    # Raw payload forwarded untouched + instant machine snapshots published on SysCtrl / Event/Cnt
    forwarded_topics = [t for t, _, _, _ in dest.published]
    assert "company/pt/HeatPress/NonSewing/Data" in forwarded_topics
    assert "company/pt/SysCtrl" in forwarded_topics
    assert "company/pt/_collector/machine/LHZ-034H" in forwarded_topics
    buf.close()


def test_load_topics_yaml_from_repo():
    topics_yaml = COLLECTOR_ROOT / "config" / "topics.yaml"
    cfg = load_config(topics_path=str(topics_yaml))
    assert cfg.topic_prefix == "company/pt"
    assert cfg.tracked_machines == []
    assert cfg.subscriptions == ["#"]
