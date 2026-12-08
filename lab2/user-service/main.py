import json
import os
import socket
import uuid
from datetime import datetime, timezone
from pathlib import Path

from confluent_kafka import Producer
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="User Service")
BROKER = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
TOPIC = os.getenv("KAFKA_TOPIC", "orders")
INSTANCE = os.getenv("INSTANCE_NAME", socket.gethostname())


class Order(BaseModel):
    items: list[str] = Field(min_length=1, max_length=20)


@app.get("/", response_class=HTMLResponse)
def home():
    return Path(__file__).with_name("index.html").read_text(encoding="utf-8")


@app.get("/health")
def health():
    return {"status": "ok", "instance": INSTANCE}


@app.post("/order")
def create_order(order: Order):
    event = {
        "event": "order_created",
        "order_id": "ORD-" + uuid.uuid4().hex[:12],
        "items": order.items,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    producer = Producer({
        "bootstrap.servers": BROKER,
        "client.id": INSTANCE,
        "acks": "all",
        "enable.idempotence": True,
        "message.timeout.ms": 8000,
    })
    result = {}

    def delivered(error, message):
        if error is not None:
            result["error"] = str(error)
        else:
            result.update(topic=message.topic(), partition=message.partition(), offset=message.offset())

    try:
        producer.produce(TOPIC, key=event["order_id"], value=json.dumps(event), callback=delivered)
        remaining = producer.flush(10)
    except Exception as exc:
        raise HTTPException(503, f"Kafka: {exc}") from exc

    if remaining or "partition" not in result:
        raise HTTPException(503, result.get("error", "Kafka delivery not confirmed"))

    response = {**event, **result}
    print(json.dumps(response), flush=True)
    return response
