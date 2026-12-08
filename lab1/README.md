# Лабораторная работа 1 - Monitoring and Observability

---

## Цель

Развернуть небольшой HTTP-сервис и настроить для него полноценный мониторинг: метрики, логи и трейсы. Заодно разобраться с тем, как эти три вещи дополняют друг друга, и настроить уведомления на случай, если с приложением что-то пойдёт не так.

## Подготовка

В качестве окружения для этой лабы я использовал Ubuntu и Docker Compose. Поднимать отдельный Kubernetes-кластер для одного небольшого сервиса не стал: хотелось сначала разобраться непосредственно с мониторингом и взаимодействием его компонентов.

В итоге получилась такая схема:

```mermaid
flowchart LR
    U[Пользователь] --> API[FastAPI]
    P[Prometheus] -->|GET /metrics| API
    G[Grafana] -->|PromQL| P
    API -->|stdout| D[Docker logs]
    D --> PT[Promtail]
    PT -->|push| L[Loki]
    G -->|LogQL| L
    API -->|OTLP gRPC| J[Jaeger]
    P -->|alerts| A[Alertmanager]
    A -->|SMTP| M[Mailpit]
```

Все контейнеры находятся в одной bridge-сети `monitoring`, благодаря чему могут обращаться друг к другу по имени сервиса из `docker-compose.yml`. Например, для Grafana адрес Prometheus - `http://prometheus:9090`, а не `localhost:9090` (внутри контейнера `localhost` указывает на сам контейнер).

## Сервис

Для тестирования инфраструктуры написал небольшой сервис на Python + FastAPI. Поскольку смысл лабы заключается не в разработке самого приложения, решил не усложнять его бизнес-логикой. С помощью ИИ подготовил код и интерфейс, а дальше уже разбирался с тем, какие данные приложение должно отдавать системе мониторинга.

На главной странице находятся три кнопки: **Cause Error**, **Cause Delay** и **Generate Load**. Сделал для них отдельные карточки и небольшую область вывода результата запроса, чтобы не приходилось каждый раз обращаться к API через терминал.

![Интерфейс приложения FastAPI](screenshots/fastapi-dashboard.png)


Эндпоинты сервиса:

| Endpoint | Что делает |
|---|---|
| `/` | Главная страница с кнопками |
| `/cause-error` | Возвращает HTTP 500 |
| `/cause-delay` | Задерживает ответ на 3 секунды |
| `/load` | Отправляет 50 параллельных запросов к самому себе |
| `/work` | Вспомогательный endpoint для генерации нагрузки |
| `/metrics` | Возвращает метрики в формате Prometheus |

Исходный код находится в [`app/main.py`](app/main.py).

Для сбора метрик использовал `prometheus-client`. Объявил два счётчика и гистограмму:

```python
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
```

Счётчик запросов имеет метки `method`, `endpoint` и `status`, поэтому при необходимости можно посмотреть статистику для конкретного маршрута или HTTP-статуса. Гистограмма разбивает запросы по интервалам времени выполнения, из которых впоследствии можно вычислить перцентиль.

Чтобы не вставлять обновление метрик в каждый обработчик, вынес это в middleware:

```python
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
```

Отдельно исключил `/metrics` из подсчёта запросов. Иначе Prometheus сам создавал бы постоянную нагрузку на графике, даже когда я вообще не трогаю приложение. Блок `finally` нужен, чтобы измерение времени и обновление счётчиков выполнялись и при возникновении исключения.

Для генерации нагрузки используется `httpx.AsyncClient`:

```python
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
```

Здесь `asyncio.gather` позволяет выполнять запросы конкурентно, а не последовательно. Поскольку запросы отправляются в `/work`, рекурсивного вызова `/load` не происходит.

Для контейнеризации написал простой [`Dockerfile`](Dockerfile):

```dockerfile
FROM python:3.12-slim

WORKDIR /app

COPY app/requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY app/ .

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

В Compose сервис описан следующим образом:

```yaml
app:
  build:
    context: .
    dockerfile: Dockerfile
  image: monitoring-demo:1.0
  container_name: monitoring-app
  ports:
    - "8000:8000"
  environment:
    OTEL_EXPORTER_OTLP_ENDPOINT: http://jaeger:4317
    OTEL_EXPORTER_OTLP_PROTOCOL: grpc
  networks:
    - monitoring
  restart: unless-stopped
```

> [!NOTE]
> Тут я немного запутался с Docker. Уже после обновления внешнего вида приложения перезапустил Compose с `--build`, но в браузере всё ещё была старая страница. Оказалось, что изначально в конфигурации был только `image`, без `build`. Docker просто запускал старый готовый образ. Добавил контекст сборки и пересобрал приложение, после чего наконец увидел новую страницу. Теперь отдельная ручная сборка образа не требуется.

## Метрики (Prometheus + Grafana)

Начнём с первого столпа observability - метрик. По ним можно быстро понять, сколько запросов получает сервис, сколько из них заканчиваются ошибкой и насколько долго пользователь ждёт ответ.

### Prometheus

Для Prometheus использовал готовый образ `prom/prometheus:latest`. Конфигурацию и правила алертов подключил в контейнер через bind mounts в режиме `ro`.

[`prometheus/prometheus.yml`](prometheus/prometheus.yml):

```yaml
global:
  scrape_interval: 5s
  evaluation_interval: 5s

rule_files:
  - /etc/prometheus/alert-rules.yml

alerting:
  alertmanagers:
    - static_configs:
        - targets:
            - alertmanager:9093

scrape_configs:
  - job_name: prometheus
    static_configs:
      - targets: ["prometheus:9090"]

  - job_name: fastapi
    metrics_path: /metrics
    static_configs:
      - targets: ["app:8000"]
```

Prometheus сам опрашивает приложение каждые 5 секунд (pull-модель). Правила алертов тоже вычисляются каждые 5 секунд. Для лабы специально взял небольшие интервалы, чтобы не ждать несколько минут после нажатия кнопок.

Проверить наличие метрик можно напрямую:

```bash
curl -s http://localhost:8000/metrics
```

В ответе среди прочего будут `http_requests_total`, `http_errors_total` и `http_request_duration_seconds_bucket`. Prometheus автоматически добавляет суффикс `_total` к счётчикам, а для гистограммы появляются серии `_bucket`, `_sum` и `_count`.

В интерфейсе Prometheus на странице `http://localhost:9090/targets` можно проверить, что нужный target доступен.

### Grafana

Теперь подключим Prometheus к Grafana. Для этого создал файл [`grafana/provisioning/datasources/datasources.yml`](grafana/provisioning/datasources/datasources.yml). В итоговом варианте там сразу два источника данных:

```yaml
apiVersion: 1

datasources:
  - name: Prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true
    editable: true

  - name: Loki
    type: loki
    access: proxy
    url: http://loki:3100
    editable: true
```

Таким образом, после запуска Grafana не нужно каждый раз вручную вводить адреса сервисов.

Создал дашборд `API Monitoring`. Для него использовал подход RED (Rate, Errors, Duration).

**Request Rate** - среднее количество запросов в секунду за последнюю минуту:

```promql
sum(rate(http_requests_total[1m]))
```

`rate` вычисляет скорость роста счётчика, а `sum` складывает значения для разных комбинаций меток. Просто вывести `http_requests_total` было бы недостаточно: накопленный счётчик растёт со временем и не показывает текущую интенсивность нагрузки.

**Error Rate** - процент запросов, завершившихся ошибкой 5xx:

```promql
100 * sum(rate(http_errors_total[1m])) / sum(rate(http_requests_total[1m]))
```

Умножаем отношение на 100, чтобы получить проценты. При отсутствии запросов знаменатель равен нулю, поэтому в эти моменты на графике может не быть значения.

**P95 Latency** - 95-й перцентиль времени ответа:

```promql
histogram_quantile(
  0.95,
  sum by (le) (
    rate(http_request_duration_seconds_bucket[1m])
  )
)
```

В отличие от среднего времени ответа, p95 позволяет заметить проблемы у более медленных запросов. Примерно 95% запросов укладываются в полученное время, остальные 5% выполняются дольше. Значение приближённое, поскольку вычисляется по интервалам гистограммы. `le` - верхняя граница интервала, её важно сохранить при суммировании.

Пробуем генерировать нагрузку и наблюдаем, как меняются графики. На итоговом дашборде (к этому моменту уже подключены и логи) видно, что в моменты тестирования растёт Request Rate.

![Дашборд API Monitoring после нагрузки](screenshots/Screenshot%20From%202026-12-08%2019-37-13.png)

Затем вызываем ошибку и задержку. Доля ошибок увеличивается, а p95 поднимается с небольших значений до нескольких секунд.

![RED-метрики и логи после тестовых ошибок и задержек](screenshots/Screenshot%20From%202026-12-08%2019-38-47.png)

Первоначально мне было немного непривычно, что p95 при задержке в 3 секунды иногда показывал почти 5 секунд. Но это не обязательно означает, что приложение реально выполняло запрос 5 секунд. Prometheus оценивает перцентиль по границам бакетов, а запрос с небольшими накладными расходами может попасть уже в бакет с границей 5 секунд. Поэтому для точного времени конкретного запроса лучше посмотреть его трейс.

### Небольшое приключение с дашбордом

> [!NOTE]
> Здесь я по неосторожности потерял все графики, которые до этого вручную настроил в Grafana. Решил перезапустить инфраструктуру, пересоздал контейнеры, захожу в Grafana - а дашборда нет 😭. Самое неприятное, что к этому моменту графики уже нормально работали.

Оказалось, я забыл подключить постоянный volume для Grafana. Дашборд хранился в её внутренней базе данных, а при пересоздании контейнера старые данные не сохранились.

Пришлось заново создать панели (хорошо, что сами запросы остались). После этого добавил `grafana-data` и решил, что одним volume ограничиваться не буду. Экспортировал дашборд в JSON, чтобы его можно было восстановить прямо из репозитория.

В итоге в Compose у Grafana три подключения:

```yaml
volumes:
  - ./grafana/provisioning:/etc/grafana/provisioning:ro
  - ./grafana/dashboards:/var/lib/grafana/dashboards:ro
  - grafana-data:/var/lib/grafana
```

А в конце файла объявлены именованные volumes:

```yaml
volumes:
  loki-data:
  grafana-data:
```

Настроил также [`grafana/provisioning/dashboards/dashboards.yml`](grafana/provisioning/dashboards/dashboards.yml):

```yaml
apiVersion: 1

providers:
  - name: 'API Monitoring'
    orgId: 1
    folder: ''
    type: file
    disableDeletion: false
    editable: true
    options:
      path: /var/lib/grafana/dashboards
```

Сам дашборд находится в [`grafana/dashboards/api-monitoring.json`](grafana/dashboards/api-monitoring.json).

Теперь после пересоздания контейнера Grafana сохраняет базу в volume, а при развёртывании с нуля может загрузить готовый дашборд из файла. В итоге случайное удаление графиков даже оказалось полезным: стало гораздо понятнее, зачем нужен provisioning и чем он отличается от постоянного хранения данных.

## Логи (Loki + Promtail → Grafana)

Метрики дают общую картину, но если Error Rate вдруг вырос, из одного графика непонятно, какая именно ошибка произошла. Для этого нужны логи.

В моём случае Promtail собирает stdout/stderr Docker-контейнеров, передаёт записи в Loki, а Grafana позволяет их смотреть и фильтровать.

В приложении сделал функцию для структурированного логирования:

```python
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
```

Вместо произвольного текста пишем JSON с уровнем события, сообщением, временем и идентификатором трейса. `flush=True` позволяет сразу отправить запись в stdout, не дожидаясь заполнения буфера. Обычные access-логи Uvicorn при этом продолжают выводиться в своём формате.

### Loki

Для Loki взял образ `grafana/loki:3.5.0`. Поскольку это локальная лаба, достаточно одного экземпляра с хранением данных в файловой системе.

[`loki/loki-config.yml`](loki/loki-config.yml):

```yaml
auth_enabled: false

server:
  http_listen_port: 3100

common:
  path_prefix: /loki
  storage:
    filesystem:
      chunks_directory: /loki/chunks
      rules_directory: /loki/rules
  replication_factor: 1
  ring:
    kvstore:
      store: inmemory

schema_config:
  configs:
    - from: 2024-01-01
      store: tsdb
      object_store: filesystem
      schema: v13
      index:
        prefix: index_
        period: 24h
```

Для `/loki` подключил отдельный volume `loki-data`, чтобы не терять уже собранные логи при пересоздании контейнера.

### Promtail

Настроим сбор логов. Promtail получает информацию о контейнерах через Docker socket, который вместе с директорией логов монтируется в контейнер:

```yaml
volumes:
  - ./promtail/promtail-config.yml:/etc/promtail/promtail-config.yml:ro
  - /var/run/docker.sock:/var/run/docker.sock:ro
  - /var/lib/docker/containers:/var/lib/docker/containers:ro
```

Основная часть [`promtail/promtail-config.yml`](promtail/promtail-config.yml):

```yaml
clients:
  - url: http://loki:3100/loki/api/v1/push

scrape_configs:
  - job_name: docker
    docker_sd_configs:
      - host: unix:///var/run/docker.sock
        refresh_interval: 5s

    relabel_configs:
      - source_labels: [__meta_docker_container_name]
        regex: '/(.*)'
        target_label: container

      - source_labels: [__meta_docker_container_log_path]
        target_label: __path__

    pipeline_stages:
      - docker: {}
```

Здесь `docker_sd_configs` отвечает за обнаружение контейнеров, а `relabel_configs` создаёт метку `container`, по которой удобно выбирать логи нужного приложения. Стадия `docker` разбирает стандартную Docker-обёртку логов. В отличие от Prometheus, который забирает метрики сам, здесь Promtail отправляет логи в Loki (push-модель).

> [!NOTE]
> Доступ к Docker socket - чувствительная вещь даже при монтировании с `ro`. Для локальной учебной инфраструктуры это удобный способ сбора логов, но переносить такую конфигурацию в production без дополнительной защиты я бы не стал.

В Grafana добавил четвёртую панель `Application Logs` с типом Logs и запросом:

```logql
{container="monitoring-app"}
```

При первой попытке найти конкретное сообщение через Explore немного ошибся с синтаксисом LogQL в Builder. Вместо фильтра по содержимому строки получился некорректный фильтр по метке:

![Первая попытка фильтрации LogQL](screenshots/Screenshot%20From%202026-12-08%2018-41-04.png)

Для поиска текста нужно использовать оператор `|=`:

```logql
{container="monitoring-app"} |= "Intentional error triggered"
```

А если нужны именно структурированные записи с уровнем ERROR, можно использовать JSON-парсер:

```logql
{container="monitoring-app"} | json | level="ERROR"
```

После исправления запроса получилось отфильтровать записи по уровню ERROR.
Теперь вместо всех сообщений приложения видны только интересующие нас ошибки.

![Фильтрация ошибок и trace_id в Grafana](screenshots/loki-error-logs.png)

Если раскрыть одну из записей, можно увидеть поле `trace_id`.
Запомним его, оно нам ещё пригодится при работе с Jaeger.

## Трейсы (OpenTelemetry → Jaeger)

Осталось настроить третий столп observability - трассировки. Трейс описывает выполнение одного запроса, а span - отдельную операцию внутри этого запроса.

Для отправки трейсов в Jaeger используется OpenTelemetry SDK. В начале `app/main.py` создал `TracerProvider` и OTLP-экспортёр:

```python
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
```

`service.name` нужен, чтобы Jaeger мог сгруппировать трейсы нашего приложения. `BatchSpanProcessor` отправляет завершённые span'ы пачками, а OTLP-экспортёр передаёт их по gRPC.

В конце файла включил автоматическую инструментацию FastAPI:

```python
FastAPIInstrumentor.instrument_app(app)
```

Теперь для входящих HTTP-запросов автоматически создаются span'ы.

Jaeger поднял через готовый all-in-one образ:

```yaml
jaeger:
  image: jaegertracing/all-in-one:latest
  container_name: monitoring-jaeger
  environment:
    COLLECTOR_OTLP_ENABLED: "true"
  ports:
    - "16686:16686"
    - "4317:4317"
    - "4318:4318"
  networks:
    - monitoring
  restart: unless-stopped
```

Порт 16686 - веб-интерфейс, 4317 и 4318 - приём OTLP по gRPC и HTTP соответственно. В нашем приложении используется именно gRPC.

### Проверяем задержку

В обработчике `/cause-delay` создал вложенный span `slow-dependency`:

```python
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
```

Вызываем задержку, открываем Jaeger (`http://localhost:16686`), выбираем сервис `monitoring-demo` и операцию `GET /cause-delay`.

![Waterfall задержки в Jaeger](screenshots/Screenshot%20From%202026-12-08%2018-35-58.png)

На waterfall видно, что практически всё время обработки запроса (3 секунды) занимает именно дочерний span `slow-dependency`. Остальные операции занимают значительно меньше времени. В этом и заключается польза трейсов: вместо общей информации о том, что запрос медленный, мы можем посмотреть, где конкретно потрачено время.

### Проверяем ошибку

Аналогично для `/cause-error` явно пометил текущий span как ошибочный:

```python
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
```

Вызываем ошибку и ищем соответствующую операцию в Jaeger:

![Трейс HTTP 500 в Jaeger](screenshots/Screenshot%20From%202026-12-08%2018-38-45.png)

В деталях span видны HTTP-статус 500 и сообщение об ошибке. При этом middleware увеличивает счётчик ошибок, а JSON-лог попадает в Loki.

### Связываем логи и трейсы

Вот тут нам и пригодился `trace_id`, который мы получили при фильтрации
ошибок в Grafana. Скопировал идентификатор из предыдущего скриншота
и вставил его в поле **Lookup by Trace ID** в Jaeger.

![Поиск соответствующего трейса по trace_id](screenshots/jaeger-trace-id-lookup.png)

Получилось найти трейс именно того запроса, сообщение об ошибке
которого мы до этого видели в Grafana. Для вложенных span'ов
одного запроса идентификатор трейса остаётся одинаковым.

Получается, что мы можем начать расследование с графика в Grafana, найти сообщение об ошибке в логах, а затем открыть соответствующий трейс и посмотреть детали выполнения запроса.

## Alertmanager

Все три компонента мониторинга готовы, но сидеть постоянно перед графиками было бы довольно странно. Поэтому настроим автоматические алерты.

Prometheus отвечает за вычисление условий, Alertmanager - за группировку и доставку уведомлений. В `prometheus.yml` уже указан адрес `alertmanager:9093` и подключён файл с правилами.

### Правила алертов

В [`prometheus/alert-rules.yml`](prometheus/alert-rules.yml) добавил три правила на основе RED-метрик:

```yaml
groups:
  - name: application-alerts
    rules:
      - alert: HighErrorRate
        expr: rate(http_errors_total[1m]) > 0
        labels:
          severity: warning
        annotations:
          summary: "Application is returning errors"
          description: "The application has started generating HTTP errors."

      - alert: HighRequestRate
        expr: sum(rate(http_requests_total[1m])) > 5
        labels:
          severity: warning
        annotations:
          summary: "High request rate"
          description: "The application is receiving too many requests."

      - alert: HighP95Latency
        expr: histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket[2m]))) > 1
        for: 15s
        labels:
          severity: warning
        annotations:
          summary: "High response latency"
          description: "95th percentile of response time is above 1 second."
```

**HighErrorRate** - срабатывает, когда скорость появления ошибок за последнюю минуту становится больше нуля. Для небольшого учебного сервиса даже единичная ошибка является поводом посмотреть логи. Здесь проверяется не доля ошибок, как на графике Error Rate, а скорость роста счётчика ошибок. В реальной системе такой порог, скорее всего, был бы слишком чувствительным.

**HighRequestRate** - срабатывает при средней скорости более 5 запросов в секунду за последнюю минуту. Резкое увеличение нагрузки может привести к исчерпанию ресурсов сервиса и росту задержек.

**HighP95Latency** - срабатывает, если 95-й перцентиль за последние две минуты превышает секунду и условие держится не менее 15 секунд. Даже если приложение продолжает отвечать кодом 200, слишком большая задержка ухудшает его доступность для пользователя.

### Проверяем срабатывание

Начнём с ошибок. Несколько раз вызываем `/cause-error`. Это можно сделать кнопкой или из терминала:

```bash
for i in {1..10}; do
  curl -s http://localhost:8000/cause-error > /dev/null
done
```

В Prometheus на странице Alerts видим, что `HighErrorRate` перешёл в состояние Firing.

![HighErrorRate в Prometheus](screenshots/Screenshot%20From%202026-12-08%2018-56-24.png)

Далее несколько раз вызываем `/load`. Одно нажатие генерирует только 50 запросов, а поскольку `rate` берётся за минуту, для превышения порога в 5 RPS может понадобиться несколько запусков подряд.

```bash
for i in {1..10}; do
  curl -s http://localhost:8000/load > /dev/null
done
```

![HighRequestRate в Prometheus](screenshots/Screenshot%20From%202026-12-08%2019-03-03.png)

`HighRequestRate` тоже срабатывает. Осталось проверить задержку. Для этого вызываем несколько медленных запросов одновременно:

```bash
for i in {1..20}; do
  curl -s http://localhost:8000/cause-delay > /dev/null &
done
wait
```

![HighP95Latency в Prometheus - первоначальная версия правила](screenshots/Screenshot%20From%202026-12-08%2019-04-16.png)

На скриншоте ещё первоначальная версия правила с окном в одну минуту. В итоговой конфигурации увеличил окно до двух минут и добавил `for: 15s`, чтобы короткие изменения метрики не приводили к мгновенному срабатыванию.

![Состояния Firing и Pending](screenshots/Screenshot%20From%202026-12-08%2019-15-19.png)

Здесь видно два состояния сразу: `Firing` у ошибок и нагрузки и `Pending` у задержки. `Pending` означает, что условие уже истинно, но ещё не выдержан интервал `for`. Если условие останется истинным, алерт перейдёт в Firing. Если перестанет выполняться раньше, он вернётся в Inactive.

### Получатель уведомлений

В интерфейсе Alertmanager на порту 9093 можно увидеть пришедшие из Prometheus активные алерты:

![Активные алерты в Alertmanager](screenshots/Screenshot%20From%202026-12-08%2019-07-24.png)

Решил также попробовать добиться одновременного срабатывания всех
трёх алертов. Пришлось немного поиграться с количеством запросов,
поскольку у правил разные условия и окна вычисления метрик.

В итоге получилось:

![Все три активных алерта в Alertmanager](screenshots/alertmanager-all-alerts.png)

Теперь видно, что все три правила успешно сработали и уведомления
о них дошли до Alertmanager.


Сначала в конфигурации у меня стоял `localhost:25` как адрес SMTP-сервера. Алерты в интерфейсе отображались, но по факту отправлять письма было некуда. Поэтому решил поднять ещё один небольшой контейнер - Mailpit. Он принимает письма по SMTP и позволяет просматривать их в браузере. Для лабы это гораздо удобнее, чем подключать реальную почту и возиться с паролями.

В `docker-compose.yml` добавил:

```yaml
mailpit:
  image: axllent/mailpit:latest
  container_name: monitoring-mailpit
  ports:
    - "127.0.0.1:8025:8025"
  networks:
    - monitoring
  restart: unless-stopped
```

SMTP-порт 1025 доступен Alertmanager внутри Docker-сети, а веб-интерфейс Mailpit доступен локально на порту 8025.

[`alertmanager/alertmanager.yml`](alertmanager/alertmanager.yml):

```yaml
global:
  resolve_timeout: 1m
  smtp_smarthost: 'mailpit:1025'
  smtp_from: 'alertmanager@example.com'
  smtp_require_tls: false

route:
  receiver: 'lab-email'
  group_by: ['alertname']
  group_wait: 5s
  group_interval: 10s
  repeat_interval: 1h

receivers:
  - name: 'lab-email'
    email_configs:
      - to: 'alerts@example.com'
        send_resolved: true
```

Уведомления группируются по названию алерта, а `send_resolved: true` позволяет получить письмо и после устранения проблемы. TLS отключён только для тестового SMTP внутри локальной сети Docker, настоящие почтовые аккаунты здесь не используются.

Снова вызываем ошибку и открываем Mailpit. На этот раз письмо действительно пришло:

![Уведомление Firing в Mailpit](screenshots/Screenshot%20From%202026-12-08%2020-48-04.png)

Затем перестаём генерировать ошибки. Когда они выходят за пределы окна вычисления метрики, условие больше не выполняется и приходит уведомление Resolved:

![Уведомление Resolved в Mailpit](screenshots/Screenshot%20From%202026-12-08%2020-48-50.png)

Класс, теперь можно не только увидеть алерт на дашборде, но и убедиться, что уведомление о проблеме реально было доставлено и что после её исчезновения система об этом тоже сообщила.

## Вывод

Изначально думал, что основная часть лабы будет заключаться в том, чтобы просто поднять несколько контейнеров и прописать адреса друг друга. На практике больше времени ушло именно на понимание того, что отображают графики, почему некоторые из них не сразу реагируют на запросы и как связать данные разных сервисов.

Особенно полезным оказался момент с p95. До этой лабы я бы скорее смотрел на среднее время ответа, но теперь понимаю, почему оно может скрывать проблемы с медленными запросами. Также стало понятно, что метрики, логи и трейсы не заменяют друг друга: метрика показывает наличие проблемы, лог помогает понять, что произошло, а трейс - где именно и сколько времени это заняло.

Ну и Grafana с исчезнувшими графиками отлично напомнила, что контейнер - не место для хранения единственной копии важных настроек :). Зато теперь дашборд находится в репозитории и поднимается вместе со всей инфраструктурой.

В итоге настроил полный стек наблюдаемости небольшого приложения, попрактиковался с Docker Compose, PromQL, LogQL, OpenTelemetry и научился настраивать правила алертов и получать по ним уведомления.

---

## Как запустить эту лабу

Понадобятся Docker и Docker Compose. Из корня репозитория:

```bash
cd lab1
docker compose up -d --build
docker compose ps
```

Дополнительная ручная настройка SMTP не нужна: используется локальный Mailpit. Источники данных и дашборд Grafana загружаются через provisioning.

Куда заходить:

| Компонент | Адрес |
|---|---|
| FastAPI | <http://localhost:8000> |
| Prometheus | <http://localhost:9090> |
| Grafana | <http://localhost:3000> (при первом запуске стандартные логин/пароль `admin` / `admin`) |
| Alertmanager | <http://localhost:9093> |
| Jaeger | <http://localhost:16686> |
| Loki API | <http://localhost:3100> |
| Mailpit | <http://localhost:8025> |

Для проверки достаточно вызвать три сценария в FastAPI и открыть дашборд `API Monitoring` в Grafana. Для срабатывания алертов нагрузки и задержки может понадобиться повторить сценарии несколько раз.

Проверка конфигураций:

```bash
docker compose config -q
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker compose exec prometheus promtool check rules /etc/prometheus/alert-rules.yml
docker compose exec alertmanager amtool check-config /etc/alertmanager/alertmanager.yml
```

Остановить инфраструктуру можно командой `docker compose down`.

> [!WARNING]
> Не добавляйте `-v`, если хотите сохранить данные Grafana и Loki. При обычном `down` именованные volumes остаются. Сама конфигурация дашборда в любом случае хранится в репозитории.
