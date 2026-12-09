import json
from datetime import datetime, timedelta, timezone

events = [
    ("INFO", "api-gateway", "Incoming HTTP request"),
    ("INFO", "auth-service", "User authenticated successfully"),
    ("INFO", "order-service", "Order created successfully"),
    ("WARN", "payment-service", "Payment response is slow"),
    ("ERROR", "payment-service", "Payment request timeout"),
    ("INFO", "api-gateway", "HTTP request completed"),
    ("WARN", "auth-service", "Invalid authentication token"),
    ("ERROR", "order-service", "Database connection timeout"),
    ("INFO", "payment-service", "Payment completed successfully"),
    ("INFO", "order-service", "Order status updated"),
]

logs = []
now = datetime.now(timezone.utc)

for i in range(30):
    level, service, message = events[i % len(events)]

    logs.append({
        "timestamp": (now - timedelta(minutes=29-i)).isoformat(),
        "level": level,
        "service": service,
        "message": message,
        "trace_id": f"trace-{i // 3 + 1:04d}"
    })

with open("logs.json", "w") as file:
    json.dump(logs, file, indent=2)

with open("logs.ndjson", "w") as file:
    for log in logs:
        file.write(json.dumps({"index": {}}) + "\n")
        file.write(json.dumps(log) + "\n")

print(f"Generated {len(logs)} log entries")
