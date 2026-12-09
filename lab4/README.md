# Лабораторная работа 4 - Search and Logging

## Цель

Необходимо развернуть Elasticsearch и Kibana, научиться загружать, искать и агрегировать логи, разобраться с состояниями шардов. Настроить автоматический rollover индексов и мониторинг.

## Часть 1. Elasticsearch и Kibana

Использовал Docker Compose на Ubuntu.

В [`docker-compose.yml`](docker-compose.yml) использовал Elasticsearch и Kibana версии `8.19.26`. Основные настройки Elasticsearch:

```yaml
environment:
  node.name: es01
  cluster.name: lab4-cluster
  discovery.type: single-node
  xpack.security.enabled: "false"
  node.store.allow_mmap: "false"
  ES_JAVA_OPTS: "-Xms1g -Xmx1g"
mem_limit: 3g
```

Выделил 1 ГБ Heap и ограничил контейнер 3 ГБ памяти. Аутентификацию отключим только для локального эксперимента, порты привязал к `127.0.0.1`. Данные сохраняются в volume `elasticsearch-data`.

Запустил сервисы:

```bash
docker compose up -d elasticsearch kibana
docker compose ps
```

Открыл Kibana на `http://localhost:5601` и перешёл в Dev Tools.

### Cluster Health

Создал тестовый индекс с одним основным шардом и одной репликой:

```http
PUT lab-health-demo
{
  "settings": {
    "number_of_shards": 1,
    "number_of_replicas": 1
  }
}

GET _cluster/health
GET _cat/shards/lab-health-demo?v
```

![Состояние кластера Yellow](screenshots/Screenshot%20From%202026-12-09%2004-25-34.png)

Получил `yellow`: один узел, 37 активных основных шардов и один нераспределённый шард. У тестового индекса primary находится в состоянии `STARTED`, а replica - `UNASSIGNED`. Elasticsearch не размещает обе копии одного шарда на одном узле, иначе при его отказе будут потеряны обе копии.

Отключил репликацию тестового индекса:

```http
PUT lab-health-demo/_settings
{
  "index": {"number_of_replicas": 0}
}

GET _cluster/health/lab-health-demo
GET _cat/shards/lab-health-demo?v
```

![Тестовый индекс после отключения реплики](screenshots/Screenshot%20From%202026-12-09%2004-23-20.png)

У тестового индекса статус стал Green.

| Статус | Значение |
| --- | --- |
| Green | Все основные шарды и настроенные реплики распределены |
| Yellow | Основные шарды доступны, но не все реплики распределены |
| Red | Хотя бы один основной шард недоступен |

Для Green всего кластера должны быть распределены шарды всех индексов.

## Часть 2. Индексация и поиск логов

### Подготовка данных

Написан небольшой скрипт [`generate_logs.py`](generate_logs.py), который генерирует 30 логов от четырёх условных микросервисов: `api-gateway`, `auth-service`, `order-service` и `payment-service`.

Время вычисляется относительно запуска скрипта, каждые три записи имеют одинаковый `trace_id`.

```bash
python3 generate_logs.py
```

Получил [`logs.json`](logs.json) и [`logs.ndjson`](logs.ndjson) для Bulk API. Пример записи:

```json
{
  "timestamp": "2026-12-09T00:57:51.395994+00:00",
  "level": "INFO",
  "service": "api-gateway",
  "message": "Incoming HTTP request",
  "trace_id": "trace-0001"
}
```

### Mapping и загрузка

Создал индекс `logs-demo`:

```http
PUT logs-demo
{
  "settings": {
    "number_of_shards": 1,
    "number_of_replicas": 0
  },
  "mappings": {
    "properties": {
      "timestamp": {"type": "date"},
      "level": {"type": "keyword"},
      "service": {"type": "keyword"},
      "message": {"type": "text"},
      "trace_id": {"type": "keyword"}
    }
  }
}

GET logs-demo/_mapping
```

![Mapping индекса logs-demo](screenshots/Screenshot%20From%202026-12-09%2004-28-16.png)

`text` нужен для полнотекстового поиска, `keyword` - для точного совпадения, `date` - для фильтрации и сортировки по времени.

Все записи отправил одним запросом Bulk API:

```bash
curl -s -X POST \
  "http://localhost:9200/logs-demo/_bulk?refresh=true" \
  -H "Content-Type: application/x-ndjson" \
  --data-binary @logs.ndjson
```

`refresh=true` делает записи сразу доступными для поиска.

```http
GET logs-demo/_count
GET _cat/indices/logs-demo?v
```

![Проверка загруженных документов](screenshots/Screenshot%20From%202026-12-09%2004-29-44.png)

Получил 30 документов, индекс находится в состоянии Green.

### Поиск

**1. Полнотекстовый поиск по message.**

```http
GET logs-demo/_search
{
  "query": {
    "match": {"message": "timeout"}
  }
}
```

![Результат поиска timeout](screenshots/Screenshot%20From%202026-12-09%2004-31-02.png)

Найдено 6 документов с сообщениями `Payment request timeout` и `Database connection timeout`. Поиск здесь работает по отдельному слову.

**2. Фильтрация ERROR.**

```http
GET logs-demo/_search
{
  "query": {
    "bool": {
      "filter": [
        {"term": {"level": "ERROR"}},
        {"range": {"timestamp": {"gte": "now-24h", "lte": "now"}}}
      ]
    }
  },
  "sort": [{"timestamp": "desc"}]
}
```

![Фильтрация ошибок по времени](screenshots/Screenshot%20From%202026-12-09%2004-31-24.png)

Получил 6 ошибок, отсортированных от новых к старым. Здесь `filter` используется для проверки условий без оценки релевантности.

**3. Поиск конкретного trace_id.**

```http
GET logs-demo/_search
{
  "query": {
    "term": {"trace_id": "trace-0001"}
  }
}
```

![Поиск связанных событий trace-0001](screenshots/Screenshot%20From%202026-12-09%2004-31-43.png)

Найдено три записи: входящий HTTP-запрос, аутентификация и создание заказа. Так можно связать события разных сервисов.

### Агрегация и визуализация

Подсчитал количество записей по уровням:

```http
GET logs-demo/_search
{
  "size": 0,
  "aggs": {
    "logs_by_level": {
      "terms": {"field": "level", "size": 10}
    }
  }
}
```

![Результат агрегации по level](screenshots/Screenshot%20From%202026-12-09%2004-31-58.png)

| Level | Count |
| --- | ---: |
| INFO | 18 |
| WARN | 6 |
| ERROR | 6 |

`size: 0` на верхнем уровне запроса оставляет только результаты агрегации, без отдельных документов.

В Kibana создал Data View `Application Logs` с индексом `logs-demo` и временным полем `timestamp`. В Discover выбрал Last 1 hour, увидел все 30 записей.

![Документы в Discover](screenshots/Screenshot%20From%202026-12-09%2004-34-24.png)

В Lens построил вертикальную столбчатую диаграмму: по горизонтали `Top values of level`, по вертикали `Count of records`.

![Визуализация логов по уровням](screenshots/Screenshot%20From%202026-12-09%2004-37-57.png)

На диаграмме получилось то же распределение, что и при выполнении запроса через Dev Tools.

## Часть 3. ILM и rollover

Для демонстрации автоматической ротации решил использовать порог по количеству документов, чтобы не генерировать гигабайты логов.

### ILM policy

```http
PUT _ilm/policy/app-logs-policy
{
  "policy": {
    "phases": {
      "hot": {
        "actions": {
          "rollover": {
            "max_docs": 20,
            "max_age": "1d"
          }
        }
      },
      "delete": {
        "min_age": "2d",
        "actions": {
          "delete": {}
        }
      }
    }
  }
}

GET _ilm/policy/app-logs-policy
```

![Политика ILM](screenshots/Screenshot%20From%202026-12-09%2004-40-59.png)

Rollover происходит при достижении 20 документов или возраста одного дня (для непустого индекса). Старый индекс остаётся доступен для чтения, а через два дня после rollover политика предусматривает его удаление. Самого удаления не ждал.

### Index Template и alias

Создал шаблон для наследования mapping и ILM:

```http
PUT _index_template/app-logs-template
{
  "index_patterns": ["app-logs-*"],
  "priority": 200,
  "template": {
    "settings": {
      "number_of_shards": 1,
      "number_of_replicas": 0,
      "index.lifecycle.name": "app-logs-policy",
      "index.lifecycle.rollover_alias": "app-logs"
    },
    "mappings": {
      "properties": {
        "timestamp": {"type": "date"},
        "level": {"type": "keyword"},
        "service": {"type": "keyword"},
        "message": {"type": "text"},
        "trace_id": {"type": "keyword"}
      }
    }
  }
}

GET _index_template/app-logs-template
```

![Настройки Index Template](screenshots/Screenshot%20From%202026-12-09%2004-41-34.png)

Создал первый индекс с alias:

```http
PUT app-logs-000001
{
  "aliases": {
    "app-logs": {"is_write_index": true}
  }
}
```

Теперь запись идёт через `app-logs`, а после ротации Elasticsearch самостоятельно меняет write index.

### Проверка автоматического rollover

Временно уменьшил интервал проверки ILM с 10 минут до 5 секунд:

```http
PUT _cluster/settings
{
  "persistent": {
    "indices.lifecycle.poll_interval": "5s"
  }
}

GET _ilm/status
```

Загрузил 30 записей через alias:

```bash
curl -s -X POST \
  "http://localhost:9200/app-logs/_bulk?refresh=true&require_alias=true" \
  -H "Content-Type: application/x-ndjson" \
  --data-binary @logs.ndjson
```

Проверил результат через несколько циклов ILM:

```http
GET _cat/indices/app-logs-*?v
GET _alias/app-logs
```

![Автоматический rollover и переключение alias](screenshots/Screenshot%20From%202026-12-09%2004-43-10.png)

Появился новый индекс `app-logs-000002` без ручного вызова `_rollover`.

| Индекс | Документов | is_write_index |
| --- | ---: | --- |
| app-logs-000001 | 30 | false |
| app-logs-000002 | 0 | true |

Порог 20 не является строгим лимитом: отправил 30 документов одним Bulk-запросом, ILM проверяет условия периодически.

Для проверки отправил ещё одну запись через прежний alias:

```http
POST app-logs/_doc?refresh=true&require_alias=true
{
  "timestamp": "2026-12-09T01:40:00Z",
  "level": "INFO",
  "service": "api-gateway",
  "message": "First log after automatic rollover",
  "trace_id": "trace-rollover-0001"
}

GET _cat/indices/app-logs-*?v
GET app-logs/_count
```

![Запись после rollover](screenshots/Screenshot%20From%202026-12-09%2004-43-58.png)

Теперь в первом индексе 30 документов, во втором - 1. Через общий alias доступны все 31 запись.


## Часть 4. Мониторинг

Используем привычные Prometheus и Grafana. Для получения метрик Elasticsearch добавил `elasticsearch-exporter:v1.9.0`.

Exporter подключается к `http://elasticsearch:9200`, Prometheus собирает с него метрики каждые пять секунд.

[`prometheus/prometheus.yml`](prometheus/prometheus.yml):

```yaml
global:
  scrape_interval: 5s
  evaluation_interval: 5s

scrape_configs:
  - job_name: elasticsearch
    static_configs:
      - targets: ["elasticsearch-exporter:9114"]
```

Замечу, что по адресу `localhost:9093` открывался Alertmanager из первой лабы. Надо было поменять внешний порт Prometheus например на `9094`.

![Состояние target в Prometheus](screenshots/Screenshot%20From%202026-12-09%2004-51-02.png)

Target `elasticsearch` успешно перешёл в UP.

### Grafana

Через [`datasources.yml`](grafana/provisioning/datasources/datasources.yml) подключил Prometheus с UID `elasticsearch-prometheus`. Выделил Grafana отдельный volume и добавил provisioning дашборда.

Создал дашборд **Elasticsearch Monitoring** с четырьмя панелями.

**Cluster Health** - состояние всего кластера:

```promql
sum(elasticsearch_cluster_health_status{color="green"})
+
2 * sum(elasticsearch_cluster_health_status{color="yellow"})
+
3 * sum(elasticsearch_cluster_health_status{color="red"})
```

В Stat настроил Value mappings: 1 - GREEN, 2 - YELLOW, 3 - RED.

**JVM Heap Usage** - доля используемой JVM Heap в процентах:

```promql
100 *
elasticsearch_jvm_memory_used_bytes{area="heap"}
/
elasticsearch_jvm_memory_max_bytes{area="heap"}
```

**Index Storage Size** - суммарный размер индексов в байтах:

```promql
sum(elasticsearch_indices_store_size_bytes)
```

**Search Operations Rate** - скорость поисковых операций на уровне шардов:

```promql
sum(rate(elasticsearch_indices_search_query_total[1m]))
```

Для проверки последнего графика отправил 300 запросов с паузой 0,1 секунды:

```bash
for i in {1..300}; do
  curl -s -X POST \
    "http://localhost:9200/logs-demo/_search" \
    -H "Content-Type: application/json" \
    -d '{"query":{"match":{"message":"timeout"}}}' \
    > /dev/null
  sleep 0.1
done
```

![Дашборд Elasticsearch Monitoring до устранения Yellow](screenshots/Screenshot%20From%202026-12-09%2005-02-45.png)

На дашборде видно, что скорость поиска выросла примерно с 1 до 6,5 ops/s. Использование Heap поднялось до 64%, затем снизилось до 12%. Размер индексов колебался примерно от 2,8 до 2,93 МиБ, включая внутренние индексы.

### Диагностика статуса Yellow

На дашборде кластер оставался в состоянии Yellow, хотя рабочие индексы `logs-demo` и `app-logs-*` были Green. Решил выяснить причину через Dev Tools:

```http
GET _cluster/health
GET _cat/shards?v&h=index,shard,prirep,state,node,unassigned.reason&s=state:desc
GET _cluster/allocation/explain
```

Получил 41 активный основной шард, один нераспределённый шард и 97,62% активных шардов. Оказалось, что в кластере остался тестовый индекс `lab-health-demo` с репликой в состоянии `UNASSIGNED`. В полном ответе Allocation Explain указано ограничение `same_shard` с решением `NO`: основной шард уже размещён на единственном узле `es01`, поэтому разместить там его реплику нельзя. Системные индексы причиной не являлись.

![Диагностика нераспределённой реплики](screenshots/16-allocation-diagnosis.png)

Удалил ненужный тестовый индекс, не затрагивая рабочие данные:

```http
DELETE lab-health-demo
```

После обновления метрик панель Cluster Health стала зелёной. На графике Heap также виден циклический рост использования памяти примерно до 68–69% и резкое снижение до 11–15%, характерное для работы Garbage Collection.

![Дашборд после устранения причины Yellow](screenshots/17-dashboard-green.png)

Таким образом, удалось пройти весь путь от обнаружения проблемы в Grafana до её диагностики через API и подтверждения восстановления. Green в данном случае означает, что все настроенные шарды распределены.

Экспортировал [`Elasticsearch_Monitoring.json`](grafana/dashboards/Elasticsearch_Monitoring.json). Для его загрузки предусмотрен [`dashboards.yml`](grafana/provisioning/dashboards/dashboards.yml).


### Потенциальные алерты

| Алерт | Условие | Что обнаруживает и чем это грозит |
| --- | --- | --- |
| ClusterRed | Red | Недоступность primary shard, ошибки чтения или записи части данных |
| HighHeapUsage | Heap > 85% в течение 5 минут | Частый GC, рост задержек, риск OOM |
| UnassignedShards | Нераспределённых шардов > 0 в течение 2 минут | Потерю реплик или проблемы размещения шардов, снижение отказоустойчивости |

Для этих алертов можно использовать выражения:

```promql
elasticsearch_cluster_health_status{color="red"} == 1
```

```promql
100 *
elasticsearch_jvm_memory_used_bytes{area="heap"}
/
elasticsearch_jvm_memory_max_bytes{area="heap"} > 85
```

```promql
elasticsearch_cluster_health_unassigned_shards > 0
```

Последний алерт для одноузлового кластера нужно интерпретировать с учётом ожидаемых нераспределённых реплик.

## Вывод

Разобрался с mapping, поиском, агрегациями и влиянием реплик на состояние индекса. Особенно интересным получился ILM: новый индекс создаётся автоматически, а адрес записи для клиента не меняется.

## Как запустить эту лабу

Из директории `lab4`:

```bash
docker compose config -q
docker compose up -d
docker compose ps
```

| Компонент | Адрес |
| --- | --- |
| Elasticsearch | http://localhost:9200 |
| Kibana | http://localhost:5601 |
| Elasticsearch Exporter | http://localhost:9114/metrics |
| Prometheus | http://localhost:9094 |
| Grafana | http://localhost:3003 |

При запуске на чистых volumes нужно дождаться готовности Elasticsearch и Kibana, выполнить `python3 generate_logs.py` для получения актуальных логов, затем повторить запросы из частей 2 и 3. Data View и визуализацию Kibana можно создать по инструкции из части 2. Повторно загружать логи в уже заполненный индекс не нужно: появятся дубликаты.

Остановить контейнеры с сохранением данных:

```bash
docker compose down
```

