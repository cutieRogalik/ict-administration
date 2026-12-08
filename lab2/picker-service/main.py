import json
import os
import socket
import threading
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from confluent_kafka import Consumer
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

BROKER = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
TOPIC = os.getenv("KAFKA_TOPIC", "orders")
GROUP = os.getenv("KAFKA_GROUP_ID", "pickers")
INSTANCE = os.getenv("INSTANCE_NAME", socket.gethostname())
DELAY = float(os.getenv("PROCESSING_SECONDS", "3"))

stop = threading.Event()
lock = threading.Lock()
history = deque(maxlen=100)
state = {"status": "starting", "partitions": [], "current_order": None, "processed_count": 0, "error": None}


def update(**values):
    with lock:
        state.update(values)


def on_assign(consumer, partitions):
    update(partitions=[p.partition for p in partitions], status="waiting", error=None)


def on_revoke(consumer, partitions):
    update(partitions=[], status="rebalancing")


def consume():
    consumer = None
    try:
        consumer = Consumer({
            "bootstrap.servers": BROKER,
            "group.id": GROUP,
            "client.id": INSTANCE,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "allow.auto.create.topics": False,
        })
        consumer.subscribe([TOPIC], on_assign=on_assign, on_revoke=on_revoke, on_lost=on_revoke)
        update(status="waiting for Kafka")
        while not stop.is_set():
            message = consumer.poll(1.0)
            if message is None:
                continue
            if message.error():
                update(error=str(message.error()))
                continue

            order = json.loads(message.value())
            record = {
                **order,
                "partition": message.partition(),
                "offset": message.offset(),
                "instance": INSTANCE,
            }
            update(status="assembling", current_order=record, error=None)
            if stop.wait(DELAY):
                break  # interrupted: do not commit an unfinished order

            # Confirm only after the simulated assembly has completed.
            committed = consumer.commit(message=message, asynchronous=False)
            for partition in committed or []:
                if partition.error:
                    raise RuntimeError(str(partition.error))

            record["processed_at"] = datetime.now(timezone.utc).isoformat()
            with lock:
                history.appendleft(record)
                state["processed_count"] += 1
                state.update(status="waiting", current_order=None)
            print(json.dumps(record), flush=True)
    except Exception as exc:
        update(status="error", error=str(exc))
        print(f"Consumer stopped: {exc}", flush=True)
    finally:
        if consumer is not None:
            consumer.close()


@asynccontextmanager
async def lifespan(app):
    stop.clear()
    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    yield
    stop.set()
    worker.join(timeout=10)


app = FastAPI(title="Picker Service", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
def home():
    return Path(__file__).with_name("index.html").read_text(encoding="utf-8")


@app.get("/health")
def health():
    return {"status": "ok", "instance": INSTANCE}


@app.get("/state")
def get_state():
    with lock:
        return {**state, "instance": INSTANCE, "group": GROUP, "topic": TOPIC, "history": list(history)}
