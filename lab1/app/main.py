import asyncio
import json
import logging
import os
import time

from contextlib import asynccontextmanager

import httpx

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor


# -----------------------------
# OpenTelemetry configuration
# -----------------------------

resource = Resource.create({
    "service.name": "monitoring-demo"
})

provider = TracerProvider(resource=resource)

otlp_exporter = OTLPSpanExporter(
    endpoint=os.getenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "http://jaeger:4317"
    ),
    insecure=True
)

provider.add_span_processor(
    BatchSpanProcessor(otlp_exporter)
)

trace.set_tracer_provider(provider)

tracer = trace.get_tracer(__name__)


# -----------------------------
# Prometheus metrics
# -----------------------------

REQUESTS = Counter(
    "http_requests",
    "Total number of HTTP requests",
    ["method", "endpoint", "status"]
)

ERRORS = Counter(
    "http_errors",
    "Total number of HTTP errors"
)

LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["endpoint"],
    buckets=(0.1, 0.3, 0.5, 1, 2, 3, 5, 10)
)


# -----------------------------
# Structured JSON logging
# -----------------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("monitoring-demo")


def log_event(level, message, **extra):
    span_context = trace.get_current_span().get_span_context()

    trace_id = (
        format(span_context.trace_id, "032x")
        if span_context.is_valid
        else None
    )

    event = {
        "timestamp": time.time(),
        "level": level,
        "message": message,
        "trace_id": trace_id,
        **extra
    }

    print(json.dumps(event), flush=True)


# -----------------------------
# FastAPI application
# -----------------------------

app = FastAPI(title="Monitoring Demo Service")


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    if request.url.path == "/metrics":
        return await call_next(request)

    start_time = time.perf_counter()
    status_code = 500

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response

    finally:
        duration = time.perf_counter() - start_time

        endpoint = request.url.path
        method = request.method

        REQUESTS.labels(
            method=method,
            endpoint=endpoint,
            status=str(status_code)
        ).inc()

        LATENCY.labels(endpoint=endpoint).observe(duration)

        if status_code >= 500:
            ERRORS.inc()


# -----------------------------
# Main page with buttons
# -----------------------------

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Monitoring Demo | Observability Lab</title>

        <style>
            * {
                box-sizing: border-box;
                margin: 0;
                padding: 0;
            }

            body {
                min-height: 100vh;
                font-family: Inter, -apple-system, BlinkMacSystemFont,
                             "Segoe UI", sans-serif;
                background: #0b1120;
                color: #e5e7eb;
                padding: 60px 24px;
            }

            .container {
                max-width: 1050px;
                margin: 0 auto;
            }

            .header {
                margin-bottom: 42px;
            }

            .badge {
                display: inline-block;
                padding: 7px 12px;
                margin-bottom: 20px;
                border: 1px solid #263653;
                border-radius: 20px;
                background: #14213a;
                color: #8db8ff;
                font-size: 12px;
                font-weight: 600;
                letter-spacing: 1px;
                text-transform: uppercase;
            }

            h1 {
                font-size: clamp(32px, 5vw, 46px);
                font-weight: 750;
                letter-spacing: -1.5px;
                margin-bottom: 14px;
                color: #f8fafc;
            }

            .subtitle {
                color: #94a3b8;
                font-size: 16px;
                line-height: 1.7;
                max-width: 650px;
            }

            .section-title {
                margin-bottom: 18px;
                color: #cbd5e1;
                font-size: 14px;
                font-weight: 600;
                letter-spacing: 0.5px;
            }

            .cards {
                display: grid;
                grid-template-columns: repeat(3, 1fr);
                gap: 18px;
            }

            .card {
                display: flex;
                flex-direction: column;
                min-height: 255px;
                padding: 25px;
                border: 1px solid #243149;
                border-radius: 14px;
                background: #111b2e;
                transition: transform 0.2s, border-color 0.2s;
            }

            .card:hover {
                transform: translateY(-4px);
                border-color: #405779;
            }

            .icon {
                display: flex;
                align-items: center;
                justify-content: center;
                width: 43px;
                height: 43px;
                margin-bottom: 22px;
                border-radius: 11px;
                font-size: 21px;
            }

            .error-icon {
                background: #3b1d2b;
                color: #fb7185;
            }

            .delay-icon {
                background: #3b301b;
                color: #fbbf24;
            }

            .load-icon {
                background: #18352e;
                color: #4ade80;
            }

            h2 {
                margin-bottom: 10px;
                color: #f1f5f9;
                font-size: 18px;
            }

            .description {
                flex-grow: 1;
                margin-bottom: 24px;
                color: #94a3b8;
                font-size: 14px;
                line-height: 1.6;
            }

            button {
                width: 100%;
                padding: 12px 16px;
                border: 1px solid transparent;
                border-radius: 8px;
                font-size: 14px;
                font-weight: 650;
                cursor: pointer;
                transition: opacity 0.2s, transform 0.2s;
            }

            button:hover:not(:disabled) {
                opacity: 0.85;
                transform: translateY(-1px);
            }

            button:disabled {
                opacity: 0.5;
                cursor: wait;
            }

            .error-button {
                background: #e34d68;
                color: white;
            }

            .delay-button {
                background: #d69a32;
                color: #17120a;
            }

            .load-button {
                background: #269b72;
                color: white;
            }

            .result {
                margin-top: 30px;
                padding: 22px 24px;
                border: 1px solid #243149;
                border-radius: 12px;
                background: #111b2e;
            }

            .result-header {
                display: flex;
                justify-content: space-between;
                align-items: center;
                margin-bottom: 12px;
            }

            .result-title {
                font-size: 14px;
                font-weight: 650;
                color: #e2e8f0;
            }

            .status {
                color: #64748b;
                font-size: 12px;
                font-weight: 650;
                text-transform: uppercase;
            }

            #result-text {
                color: #94a3b8;
                font-family: monospace;
                font-size: 13px;
                line-height: 1.7;
                overflow-wrap: anywhere;
            }

            .footer {
                margin-top: 35px;
                padding-top: 22px;
                border-top: 1px solid #1e293b;
                color: #64748b;
                font-size: 12px;
                text-align: center;
            }

            @media (max-width: 760px) {
                body {
                    padding: 35px 18px;
                }

                .cards {
                    grid-template-columns: 1fr;
                }

                .card {
                    min-height: 220px;
                }
            }
        </style>
    </head>

    <body>
        <main class="container">

            <header class="header">
                <div class="badge">ITMO University · DevOps Lab</div>

                <h1>Monitoring Demo</h1>

                <p class="subtitle">
                    Interactive testing environment for monitoring and
                    observability. Generate application errors, simulate
                    slow operations and create traffic to explore metrics,
                    logs and distributed traces.
                </p>
            </header>

            <section>
                <div class="section-title">TEST SCENARIOS</div>

                <div class="cards">

                    <article class="card">
                        <div class="icon error-icon">!</div>

                        <h2>Error Simulation</h2>

                        <p class="description">
                            Trigger an intentional HTTP 500 response.
                            Observe error metrics and inspect the
                            corresponding trace and application logs.
                        </p>

                        <button class="error-button"
                                onclick="runScenario('/cause-error', this)">
                            Cause Error
                        </button>
                    </article>

                    <article class="card">
                        <div class="icon delay-icon">◷</div>

                        <h2>Latency Simulation</h2>

                        <p class="description">
                            Execute a slow operation with a 3-second delay.
                            Inspect the slow-dependency span and observe
                            changes in response time metrics.
                        </p>

                        <button class="delay-button"
                                onclick="runScenario('/cause-delay', this)">
                            Cause Delay
                        </button>
                    </article>

                    <article class="card">
                        <div class="icon load-icon">↗</div>

                        <h2>Load Generation</h2>

                        <p class="description">
                            Generate 50 concurrent HTTP requests.
                            Monitor request rate, observe traffic spikes
                            and test Prometheus alerting rules.
                        </p>

                        <button class="load-button"
                                onclick="runScenario('/load', this)">
                            Generate Load
                        </button>
                    </article>

                </div>
            </section>

            <section class="result">
                <div class="result-header">
                    <div class="result-title">Execution Output</div>
                    <div class="status" id="status">Ready</div>
                </div>

                <div id="result-text">
                    Select a test scenario to generate monitoring events.
                </div>
            </section>

            <footer class="footer">
                Monitoring Demo Service · FastAPI · Prometheus · Grafana
                · Loki · Jaeger
            </footer>

        </main>

        <script>
            async function runScenario(endpoint, button) {
                const status = document.getElementById("status");
                const output = document.getElementById("result-text");

                button.disabled = true;
                status.textContent = "Running";
                output.textContent = "Sending request to " + endpoint + "...";

                try {
                    const response = await fetch(endpoint);
                    const data = await response.json();

                    status.textContent = response.ok ? "Success" : "Error";
                    output.textContent =
                        "HTTP " + response.status + " | " +
                        JSON.stringify(data);

                } catch (error) {
                    status.textContent = "Failed";
                    output.textContent = error.message;

                } finally {
                    button.disabled = false;
                }
            }
        </script>

    </body>
    </html>
    """

# -----------------------------
# Error endpoint
# -----------------------------

@app.get("/cause-error")
async def cause_error():
    span = trace.get_current_span()

    span.set_status(
        Status(StatusCode.ERROR, "Intentional test error")
    )

    log_event(
        "ERROR",
        "Intentional error triggered"
    )

    raise HTTPException(
        status_code=500,
        detail="Intentional test error"
    )


# -----------------------------
# Delay endpoint
# -----------------------------

@app.get("/cause-delay")
async def cause_delay():
    with tracer.start_as_current_span("slow-dependency"):
        log_event(
            "INFO",
            "Slow operation started"
        )

        await asyncio.sleep(3)

        log_event(
            "INFO",
            "Slow operation completed"
        )

    return {"message": "Delay completed", "delay": 3}


# -----------------------------
# Endpoint used for load testing
# -----------------------------

@app.get("/work")
async def work():
    return {"status": "ok"}


@app.get("/load")
async def generate_load():
    url = "http://127.0.0.1:8000/work"

    async with httpx.AsyncClient() as client:
        responses = await asyncio.gather(
            *[
                client.get(url)
                for _ in range(50)
            ]
        )

    log_event(
        "INFO",
        "Load test completed",
        requests_sent=len(responses)
    )

    return {
        "message": "Load generated",
        "requests_sent": len(responses)
    }


# -----------------------------
# Prometheus metrics endpoint
# -----------------------------

@app.get("/metrics")
async def metrics():
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST
    )


# Enable automatic HTTP instrumentation
FastAPIInstrumentor.instrument_app(app)
