"""Unit tests for pt-mqtt-collector routing, SQLite FIFO buffering, and telemetry."""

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


def test_topic_mapping_filtering_and_machine_extraction():
    router = MessageRouter(
        prefix="company/pt",
        exclude_prefixes=["$SYS/", "company/pt/"],
        tracked_machines=["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"],
    )

    assert router.map_topic("/SysCtrl") == "company/pt/SysCtrl"
    assert router.map_topic("/Event/Cnt") == "company/pt/Event/Cnt"
    assert router.map_topic("/Event/Handling") == "company/pt/Event/Handling"
    assert router.map_topic("/Event/Mchn_time") == "company/pt/Event/Mchn_time"
    assert router.map_topic("/Heatpress") == "company/pt/Heatpress"
    assert router.map_topic("SSE-03A/Heatpress") == "company/pt/SSE-03A/Heatpress"

    # Ignored internal / loop topics
    assert router.map_topic("$SYS/broker/clients/connected") is None
    assert router.map_topic("company/pt/SysCtrl") is None

    # Machine extraction from topic or JSON keys
    hint_topic = router.extract_machine_hint("wb013/Event/Cnt", b'{"cnt": 42}')
    assert hint_topic.machine_id == "WB013"
    assert hint_topic.metrics["count"] == 42.0

    for machine in ["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"]:
        hint = router.extract_machine_hint(
            "/Heatpress",
            f'{{"MCID": "{machine}", "temperature": 185.5, "STS": "ON"}}'.encode("utf-8"),
        )
        assert hint.machine_id == machine
        assert hint.metrics["temperature"] == 185.5
        assert hint.metrics["sts"] == 1.0


def test_sqlite_buffer_persistence_fifo_and_prune(tmp_path):
    db_file = tmp_path / "collector.db"
    buf = SQLiteBuffer(str(db_file), max_messages=3)

    buf.enqueue("company/pt/SysCtrl", b'{"seq":1}', qos=1)
    buf.enqueue("company/pt/Event/Cnt", b'{"seq":2}', qos=1)
    buf.enqueue("company/pt/Event/Handling", b'{"seq":3}', qos=1)
    buf.enqueue("company/pt/Heatpress", b'{"seq":4}', qos=1)  # prunes seq 1
    assert buf.count() == 3
    buf.close()

    # Reopen from disk and verify FIFO order of surviving messages
    reopened = SQLiteBuffer(str(db_file), max_messages=3)
    batch = reopened.peek_batch(limit=10)
    assert [m.payload for m in batch] == [b'{"seq":2}', b'{"seq":3}', b'{"seq":4}']
    reopened.delete_ids([batch[0].row_id])
    assert reopened.count() == 2
    reopened.close()


def test_collector_offline_buffer_flush_and_status_snapshots(tmp_path):
    cfg = CollectorConfig(
        buffer_db_path=str(tmp_path / "queue.db"),
        tracked_machines=["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"],
    )
    buf = SQLiteBuffer(cfg.buffer_db_path, max_messages=100)
    router = MessageRouter(
        prefix=cfg.topic_prefix,
        exclude_prefixes=cfg.exclude_prefixes,
        tracked_machines=cfg.tracked_machines,
    )
    dest = FakeDestination(connected=False)
    service = CollectorService(cfg, buffer=buf, router=router, destination=dest)
    service.set_source_connected(True)

    # Receive messages while Home link is down -> must queue in SQLite with intact raw payload
    raw1 = b'{"MCID":"SSE-03A","STS":"ON","cnt":10}'
    raw2 = b'{"MCID":"LHZ-033","mchn_time":4.2}'
    service.handle_source_message("/SysCtrl", raw1)
    service.handle_source_message("/Event/Mchn_time", raw2)
    service.handle_source_message("$SYS/broker/uptime", b"999")  # filtered out

    assert service.source_messages_total == 2
    assert service.filtered_messages_total == 1
    assert service.forwarded_messages_total == 0
    assert buf.count() == 2

    # Bring destination online and flush FIFO
    dest.connected = True
    flushed = service.flush_once()
    assert flushed == 2
    assert buf.count() == 0
    assert service.forwarded_messages_total == 2
    assert dest.published == [
        ("company/pt/SysCtrl", raw1, 1, False),
        ("company/pt/Event/Mchn_time", raw2, 1, False),
    ]

    # Verify status & machine telemetry snapshots + Prometheus text export
    snap = service.build_status_snapshot(now=time.time())
    assert snap["source_connected"] == 1
    assert snap["dest_connected"] == 1
    assert snap["active_machines_count"] == 2
    assert snap["pending_buffer_count"] == 0

    machines = service.build_machine_snapshots(now=time.time())
    assert set(machines.keys()) == {"SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"}
    assert machines["SSE-03A"]["online"] == 1
    assert machines["WB013"]["online"] == 0

    prom = service.render_prometheus_metrics()
    assert 'pt_machine_online{collector="pt-mqtt-collector",machine_id="AN-3015DP"} 0' in prom
    buf.close()


def test_load_topics_yaml_from_repo():
    topics_yaml = COLLECTOR_ROOT / "config" / "topics.yaml"
    cfg = load_config(topics_path=str(topics_yaml))
    assert cfg.topic_prefix == "company/pt"
    assert cfg.tracked_machines == ["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"]
    assert "/SysCtrl" in cfg.subscriptions
    assert "/Heatpress" in cfg.subscriptions
