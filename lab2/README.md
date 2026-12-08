# Лабораторная работа 2 — Брокеры и кеширование

---

## Цель

В этой лабе необходимо поднять два небольших сервиса, настроить асинхронное взаимодействие между ними через Kafka и проверить, как система ведёт себя при изменении нагрузки, остановке потребителей и работе с уже накопленными сообщениями. В конце нужно настроить мониторинг Kafka и выбрать метрики, по которым было бы полезно получать алерты.

В методичке работа называется Lab 3 (Lecture 3), а в моём репозитории это вторая лабораторная работа. Redis и другие брокеры в этой работе не использовал, так как практическая часть посвящена Kafka.

## Поднимаем Kafka и сервисы

В качестве окружения снова использовал Ubuntu и Docker Compose. Для примера решил сделать небольшой продуктовый магазин **Fresh Market**. С помощью ИИ подготовил два сервиса на Python + FastAPI: страницу магазина и страницу сборщика заказов. В данном случае интереснее не бизнес-логика магазина, а то, что происходит с заказом после нажатия кнопки.

```mermaid
flowchart LR
    U[Покупатель] --> US[user-service]
    US -->|order_created| K[Kafka: orders]
    K -->|poll| P1[picker-service]
    P1 -->|commit offset| K
    K --- UI[Kafka UI]
    K --> E[Kafka Exporter]
    PR[Prometheus] -->|scrape| E
    G[Grafana] -->|PromQL| PR
```

### User service

В [user-service/main.py](user-service/main.py) реализовал `POST /order`, принимающий список товаров. На главной странице можно выбрать продукты, нажать **Create order** и увидеть результат отправки. Пример тела HTTP-запроса:

```json
{"items": ["Apples", "Bread", "Milk"]}
```

В обработчике формируется событие с уникальным идентификатором заказа:

```python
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
```

Ключом сообщения является `order_id`, а значением — JSON с данными заказа. Kafka определяет партицию по ключу, поэтому разные заказы могут попасть в разные партиции. Номер партиции и offset получаю из callback библиотеки `confluent-kafka`, а не вычисляю самостоятельно:

```python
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
```

Таким образом, магазин возвращает успешный ответ только после подтверждения записи в Kafka, но не ждёт сборщика. `acks=all` требует подтверждения от всех необходимых синхронных реплик; у нас брокер один, поэтому это не обеспечивает защиту от его полной потери. Идемпотентность producer уменьшает риск дублирования при повторной отправке библиотекой, но не делает повторные HTTP-запросы идемпотентными.

### Picker service

В [picker-service/main.py](picker-service/main.py) потребитель работает в отдельном потоке, чтобы ожидание сообщений и имитация сборки не блокировали веб-страницу. Все экземпляры используют одну группу `pickers`. На странице отображаются hostname экземпляра, назначенные партиции, статус, счётчик и история последних 100 заказов.

Конфигурация потребителя:

```python
consumer = Consumer({
    "bootstrap.servers": BROKER,
    "group.id": GROUP,
    "client.id": INSTANCE,
    "auto.offset.reset": "earliest",
    "enable.auto.commit": False,
    "enable.auto.offset.store": False,
    "allow.auto.create.topics": False,
})
```

После получения сообщения сборщик ждёт три секунды, имитируя работу, и только потом сохраняет offset:

```python
update(status="assembling", current_order=record, error=None)
if stop.wait(DELAY):
    break  # interrupted: do not commit an unfinished order

committed = consumer.commit(message=message, asynchronous=False)
for partition in committed or []:
    if partition.error:
        raise RuntimeError(str(partition.error))
```

Если сборщик остановится до commit, после возобновления работы заказ может быть получен повторно. Это подход at-least-once, а не гарантия строго однократной обработки. В нашем случае повторная сборка — просто повторная пауза. В реальном приложении нужно было бы сделать саму обработку идемпотентной.

Параметры передаются через переменные окружения:

| Переменная | Назначение | Значение по умолчанию |
|---|---|---|
| `KAFKA_BOOTSTRAP_SERVERS` | Адрес Kafka | `kafka:9092` |
| `KAFKA_TOPIC` | Топик | `orders` |
| `KAFKA_GROUP_ID` | Группа сборщиков | `pickers` |
| `INSTANCE_NAME` | Имя экземпляра | hostname контейнера |
| `PROCESSING_SECONDS` | Время сборки | `3` |

У каждого приложения есть свой Dockerfile и requirements.txt. Например, [Dockerfile магазина](user-service/Dockerfile):

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py index.html ./
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

У [сборщика](picker-service/Dockerfile) практически такой же Dockerfile, только порт 8001. Сначала проверил сборку обоих образов:

```bash
docker build -t fresh-market-user:1.0 ./user-service
docker build -t fresh-market-picker:1.0 ./picker-service
```

### Kafka и KRaft

Для Kafka взял официальный образ `apache/kafka:3.9.1`. Все компоненты находятся в сети `kafka-network`. Брокер с контроллером работают в одном контейнере, ZooKeeper не нужен. Для учебного проекта достаточно одного узла, поэтому коэффициент репликации равен 1.

Основные параметры сервиса `kafka` в [docker-compose.yml](docker-compose.yml):

```yaml
kafka:
  image: apache/kafka:3.9.1
  container_name: lab2-kafka

  environment:
    CLUSTER_ID: "4L6g3nShT-eMCtK--X86sw"

    KAFKA_NODE_ID: 1
    KAFKA_PROCESS_ROLES: broker,controller

    KAFKA_LISTENERS: INTERNAL://:9092,CONTROLLER://:9093
    KAFKA_ADVERTISED_LISTENERS: INTERNAL://kafka:9092

    KAFKA_LISTENER_SECURITY_PROTOCOL_MAP: INTERNAL:PLAINTEXT,CONTROLLER:PLAINTEXT

    KAFKA_CONTROLLER_LISTENER_NAMES: CONTROLLER
    KAFKA_INTER_BROKER_LISTENER_NAME: INTERNAL
    KAFKA_CONTROLLER_QUORUM_VOTERS: 1@kafka:9093

    KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR: 1
    KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR: 1
    KAFKA_TRANSACTION_STATE_LOG_MIN_ISR: 1

    KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS: 0

    KAFKA_AUTO_CREATE_TOPICS_ENABLE: "false"

    KAFKA_LOG_DIRS: /var/lib/kafka/data

  volumes:
    - kafka-data:/var/lib/kafka/data

  networks:
    - kafka-network

  healthcheck:
    test:
      - CMD
      - /opt/kafka/bin/kafka-broker-api-versions.sh
      - --bootstrap-server
      - kafka:9092
    interval: 10s
    timeout: 10s
    retries: 10
    start_period: 30s

  restart: unless-stopped
```

`listeners` задаёт адреса, на которых брокер слушает соединения, а `advertised.listeners` — адрес, который он возвращает клиентам. Внутри Docker-сети приложения должны получить `kafka:9092`, а не localhost. Порт 9093 используется контроллером. Healthcheck проверяет доступность брокера перед запуском зависимых сервисов.

> [!NOTE]
> Первый запуск Kafka у меня закончился не особо удачно. Контейнер постоянно перезапускался, а в логах появлялось `AccessDeniedException` для `/tmp/kraft-combined-logs/bootstrap.checkpoint.tmp`. Оказалось, что Kafka работает от `appuser` (UID 1000), а каталог подключённого volume был недоступен для записи. Поменял путь на `/var/lib/kafka/data` и один раз исправил владельца существующего volume. Сам брокер от root запускать не стал.

Для исправления уже созданного хранилища использовал временный контейнер после изменения пути в Compose:

```bash
docker compose stop kafka
docker compose run --rm --no-deps --user 0:0 --entrypoint /bin/sh \
  kafka -c 'chown -R 1000:1000 /var/lib/kafka/data && chmod u+rwx /var/lib/kafka/data'
docker compose up -d --force-recreate kafka
```

После этого Kafka запустилась. В volume `kafka-data` сохраняются сообщения, метаданные кластера и offsets. Удалять этот volume при обычном перезапуске не нужно.

### Декларативное создание топика

В методичке есть важное ограничение: топик и его параметры должны задаваться через конфигурацию, а не ручными вызовами `kafka-topics.sh`. Поэтому отключил автоматическое создание топиков (`KAFKA_AUTO_CREATE_TOPICS_ENABLE: "false"`) и добавил отдельный одноразовый сервис `kafka-init`.

Так можно изменять параметры топика, не пересобирая и не перезапуская сам брокер. Сервис ждёт готовности Kafka, применяет настройки через Admin API и завершается. В первом запуске `TOPIC_PARTITIONS` был равен 1, retention — 7 дней:

```yaml
kafka-init:
  build: ./kafka-init
  image: fresh-market-kafka-init:1.0
  environment:
    KAFKA_BOOTSTRAP_SERVERS: kafka:9092
    KAFKA_TOPIC: orders
    TOPIC_PARTITIONS: "1"
    TOPIC_RETENTION_MS: "604800000"
    TOPIC_SEGMENT_MS: "60000"
  depends_on:
    kafka:
      condition: service_healthy
  networks:
    - kafka-network
  restart: "no"
```

Весь скрипт находится в [kafka-init/init.py](kafka-init/init.py). Он читает параметры из окружения и сравнивает их с текущим состоянием топика:

```python
import os

from confluent_kafka.admin import (
    AdminClient,
    NewTopic,
    NewPartitions,
    ConfigResource,
    ConfigEntry,
    AlterConfigOpType,
    ResourceType,
)

broker = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
topic = os.getenv("KAFKA_TOPIC", "orders")
partitions = int(os.getenv("TOPIC_PARTITIONS", "1"))

config = {
    "cleanup.policy": "delete",
    "retention.ms": os.getenv("TOPIC_RETENTION_MS", "604800000"),
    "segment.ms": os.getenv("TOPIC_SEGMENT_MS", "60000"),
}

admin = AdminClient({
    "bootstrap.servers": broker
})

metadata = admin.list_topics(timeout=20)

if topic not in metadata.topics:
    print(f"Creating topic {topic}")

    new_topic = NewTopic(
        topic,
        num_partitions=partitions,
        replication_factor=1,
        config=config
    )

    admin.create_topics([new_topic])[topic].result()

else:
    current = len(metadata.topics[topic].partitions)

    print(f"Current partitions: {current}")
    print(f"Desired partitions: {partitions}")

    if partitions > current:
        admin.create_partitions([
            NewPartitions(topic, partitions)
        ])[topic].result()

        print("Partition count increased")

    elif partitions < current:
        print("Cannot decrease partition count without recreating topic")

    resource = ConfigResource(ResourceType.TOPIC, topic)

    for name, value in config.items():
        resource.add_incremental_config(
            ConfigEntry(
                name,
                value,
                incremental_operation=AlterConfigOpType.SET
            )
        )

    admin.incremental_alter_configs([resource])[resource].result()

print("Topic configuration applied successfully")
```

Если топика ещё нет, вызывается `create_topics`. Если есть — при необходимости увеличивается количество партиций и обновляются настройки через `incremental_alter_configs`. Уменьшение числа партиций скрипт намеренно не выполняет, о чём выводит сообщение. При повторном запуске с той же конфигурацией топик не пересоздаётся.

Оба приложения зависят от успешного завершения `kafka-init`. Фрагменты итогового Compose для сервисов:

```yaml
user-service:
  build: ./user-service
  image: fresh-market-user:1.0
  container_name: lab2-user-service

  ports:
    - "8010:8000"

  environment:
    KAFKA_BOOTSTRAP_SERVERS: kafka:9092
    KAFKA_TOPIC: orders
    INSTANCE_NAME: user-service

  depends_on:
    kafka-init:
      condition: service_completed_successfully

  networks:
    - kafka-network

  restart: unless-stopped
```

```yaml
picker-service:
  build: ./picker-service
  image: fresh-market-picker:1.0

  scale: 1
  ports:
    - "8011-8019:8001"

  environment:
    KAFKA_BOOTSTRAP_SERVERS: kafka:9092
    KAFKA_TOPIC: orders
    KAFKA_GROUP_ID: pickers
    PROCESSING_SECONDS: "3"

  depends_on:
    kafka-init:
      condition: service_completed_successfully

  networks:
    - kafka-network

  restart: unless-stopped
```

Для сборщика не указал `container_name`, чтобы Compose мог создавать несколько экземпляров. Диапазон портов позволяет каждому иметь собственную страницу.

Запускаем:

```bash
docker compose config -q
docker compose up -d --build
docker compose ps -a
docker compose logs kafka-init
```

Kafka имеет статус healthy, `kafka-init` завершился с кодом 0 и сообщил о создании `orders`. Это нормальное состояние одноразового сервиса.

![Первый запуск Kafka и создание orders](screenshots/Screenshot%20From%202026-12-08%2023-06-15.png)

Проверил отправку заказа из магазина. На странице виден результат публикации, в частности partition 0 и offset 1.

![Магазин Fresh Market после отправки заказа](screenshots/Screenshot%20From%202026-12-08%2023-10-03.png)

А вот результат на странице сборщика: те же заказы уже обработаны, у них сохранены исходные номера партиции и offset.

![Первые обработанные заказы](screenshots/Screenshot%20From%202026-12-08%2023-10-13.png)

## Бизнес ситуации

### 1. Подготовка к распродаже и возвращение к меньшей конфигурации

Представим, что скоро распродажа и один сборщик не успевает. С одной партицией добавить второй экземпляр недостаточно: в одной consumer group одна партиция в конкретный момент назначается максимум одному потребителю.

Для начала увеличил число партиций с 1 до 2 в `kafka-init.environment`:

```yaml
TOPIC_PARTITIONS: "2"
```

Применил изменения через `docker compose up -d` и посмотрел логи `kafka-init`:

![Увеличение количества партиций с одной до двух](screenshots/Screenshot%20From%202026-12-08%2023-11-40.png)

Новые сообщения теперь могут попадать в обе партиции. Старые записи остаются в той партиции, в которую были записаны изначально; Kafka не перераспределяет их при увеличении числа партиций. Чтобы проверить параллельную обработку, понадобится второй сборщик (следующий сценарий).

### 2. Добавляем второго сборщика

В `picker-service` добавил `scale: 2` и снова применил Compose. Оба экземпляра входят в одну группу `pickers`, но имеют разные hostname. После ребалансировки каждый получает свою партицию.

![Два экземпляра picker-service в Docker Compose](screenshots/Screenshot%20From%202026-12-08%2023-25-41.png)

Сначала немного запутался: на странице одного сборщика видел только заказы из партиции 0 и подумал, что распределение не работает. Оказалось, каждый экземпляр показывает только собственную историю. Чтобы не смешивать результаты с предыдущим тестом, дождался обработки очереди, перезапустил сборщики и повторил эксперимент. История в памяти обнулилась, а offsets в Kafka остались прежними.

Тут же обнаружился ещё один нюанс: после перезапуска вместо портов 8011 и 8012 сервисы получили 8013 и 8014. Теперь перед открытием страниц смотрю `docker compose ps picker-service`.

Отправил 20 заказов:

```bash
for i in {1..20}; do
  curl -s -X POST http://localhost:8010/order \
    -H 'Content-Type: application/json' \
    -d '{"items":["Apples","Bread","Milk"]}'
  echo
done
```

Результат: первый из показанных сборщиков обработал 12 заказов из партиции 1, второй — 8 заказов из партиции 0.

![Сборщик с партицией 1 — 12 заказов](screenshots/Screenshot%20From%202026-12-08%2023-24-33.png)

![Сборщик с партицией 0 — 8 заказов](screenshots/Screenshot%20From%202026-12-08%2023-24-42.png)

Распределение не обязано быть ровно 10 на 10: ключи заказов разные, и выбор партиции зависит от ключа. В сумме получилось 20 обработанных заказов.

**А если сборщиков больше, чем партиций?**

Поменял `scale: 2` на `scale: 3` и применил Compose. Через HTTP endpoint `/state` посмотрел состояние всех трёх экземпляров:

![Три сборщика на две партиции](screenshots/Screenshot%20From%202026-12-08%2023-27-42.png)

У первых двух назначены партиции `[1]` и `[0]`, а у третьего — пустой список и 0 обработанных заказов. Добавление третьего экземпляра само по себе не увеличило параллелизм.

**Распродажа закончилась.** Возвращаю `scale: 1` и пробую поменять `TOPIC_PARTITIONS` обратно на `"1"`.

![Попытка уменьшить количество партиций](screenshots/Screenshot%20From%202026-12-08%2023-28-42.png)

Скрипт обнаружил, что в топике уже две партиции, и вывел `Cannot decrease partition count without recreating topic`. Строка об успешном применении конфигурации ниже не означает, что число партиций уменьшилось: скрипт обновил допустимые настройки и завершился. Kafka не поддерживает уменьшение числа партиций существующего топика. Пересоздание означало бы потерю истории без отдельной миграции, поэтому оставил `TOPIC_PARTITIONS: "2"` и `scale: 1`. Один сборщик теперь может читать обе партиции.

### 3. Сборщик упал во время деплоя

Изменил `scale` на 0 и применил конфигурацию. Kafka и магазин продолжают работать, сборщик отсутствует.

![Магазин и Kafka работают без picker-service](screenshots/Screenshot%20From%202026-12-08%2023-32-07.png)

Создал несколько заказов вручную и ещё пять через API, специально с другим набором продуктов:

```bash
for i in {1..5}; do
  curl -s -X POST http://localhost:8010/order \
    -H 'Content-Type: application/json' \
    -d '{"items":["Coffee","Milk","Bread"]}'
  echo
done
```

![Заказы успешно записываются при остановленном потребителе](screenshots/Screenshot%20From%202026-12-08%2023-33-38.png)

Для диагностики (не изменения конфигурации) посмотрел состояние consumer group:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh \
  --bootstrap-server kafka:9092 --describe --group pickers
```

![Неактивная группа и накопившийся lag](screenshots/Screenshot%20From%202026-12-08%2023-33-59.png)

В партиции 0 committed offset равен 23, конец журнала — 27; в партиции 1 — 19 и 23. Получается 4 + 4 = 8 ещё не обработанных сообщений. Группа не имеет активных участников.

Вернул `scale: 1`, применил Compose и открыл страницу нового экземпляра. Он получил обе партиции и обработал восемь накопившихся заказов.

![Сборщик обработал восемь заказов после возвращения](screenshots/Screenshot%20From%202026-12-08%2023-34-53.png)

![Lag после обработки равен нулю](screenshots/Screenshot%20From%202026-12-08%2023-35-23.png)

Теперь offsets равны концам журналов (27 и 23), lag в обеих партициях — 0. Магазину не нужно знать, доступен ли сборщик: Kafka хранит события независимо от него, а группа продолжает чтение с последней сохранённой позиции. Это работает, пока сообщения доступны по retention и само хранилище Kafka не потеряно.

## Kafka UI

Чтобы дальше не разбирать сообщения через терминал, добавил Kafka UI:

```yaml
kafka-ui:
  image: provectuslabs/kafka-ui:v0.7.2
  container_name: lab2-kafka-ui

  ports:
    - "8080:8080"

  environment:
    KAFKA_CLUSTERS_0_NAME: fresh-market
    KAFKA_CLUSTERS_0_BOOTSTRAPSERVERS: kafka:9092

  depends_on:
    kafka:
      condition: service_healthy

  networks:
    - kafka-network

  restart: unless-stopped
```

После `docker compose up -d` интерфейс доступен по адресу http://localhost:8080. На главной странице появился кластер `fresh-market`.

![Главная страница Kafka UI](screenshots/Screenshot%20From%202026-12-08%2023-38-06.png)

![Информация о брокере](screenshots/Screenshot%20From%202026-12-08%2023-38-54.png)

В Topics открываю `orders`. Видно две партиции, replication factor 1 и 50 сообщений: 27 в первой партиции и 23 во второй.

![Топик orders и его партиции](screenshots/Screenshot%20From%202026-12-08%2023-39-09.png)

![Сообщения в orders](screenshots/Screenshot%20From%202026-12-08%2023-39-36.png)

![Настройки топика](screenshots/Screenshot%20From%202026-12-08%2023-39-59.png)

В Consumers открываю группу `pickers`. Один активный участник, две назначенные партиции, общий lag 0.

![Группа pickers и offsets](screenshots/Screenshot%20From%202026-12-08%2023-42-34.png)

## Бизнес ситуации (Kafka UI)

### 4. Покупатель жалуется на конкретный заказ

Создал заказ со всеми четырьмя продуктами. В ответе магазина получил `ORD-6ea54fc9089b`, partition 0, offset 27.

![Заказ, который нужно найти](screenshots/Screenshot%20From%202026-12-08%2023-44-45.png)

В Kafka UI открыл `Topics → orders → Messages`, ввёл часть идентификатора `9089` в поиск и раскрыл найденное сообщение. В нём тот же ID, те же товары, партиция 0 и offset 27.

![Тот же заказ в Kafka UI](screenshots/Screenshot%20From%202026-12-08%2023-48-36.png)

![Конец журнала orders после нового заказа](screenshots/Screenshot%20From%202026-12-08%2023-51-45.png)

Решил ещё раз проделать эксперимент, но на этот раз зафиксировать не только само сообщение, но и offset потребителя именно в той партиции, куда оно попало. Создал заказ из яблок и макарон — `ORD-a59870e703f4`.

![Новый заказ с partition 1 и offset 50](screenshots/35-order-investigation-user.png)

Нашёл его по полному идентификатору в Kafka UI. Содержимое сообщения совпадает с тем, что показал магазин.

![Поиск конкретного заказа в Kafka UI](screenshots/36-order-investigation-message.png)

Дальше открыл `Consumers → pickers` и раскрыл строку топика `orders`, чтобы посмотреть offsets отдельно для каждой партиции.

![Сохранённые offsets группы pickers](screenshots/37-order-investigation-committed-offset.png)

| Параметр | Значение |
|---|---|
| Order ID | `ORD-a59870e703f4` |
| Partition | 1 |
| Offset заказа | 50 |
| Current Offset | 51 |
| End Offset | 51 |
| Consumer Lag | 0 |

Commit хранит позицию следующего сообщения, поэтому значение 51 означает, что сообщение с offset 50 уже подтверждено. В нашем сборщике commit выполняется после имитации сборки, так что можно сказать, что этот заказ был обработан. Заодно видно, что и у второй партиции lag равен нулю.

### 5. Повторно обрабатываем историю для аналитиков

Представим, что нужно повторно обработать все заказы. Обычная очередь, удаляющая сообщение сразу после подтверждения, обычно не позволяет это сделать без отдельного архива. В Kafka чтение и хранение разделены: подтверждение меняет позицию группы, а сами сообщения остаются до удаления по retention.

Сначала убедился, что общий lag равен 0.

![Группа pickers без отставания перед сбросом](screenshots/Screenshot%20From%202026-12-08%2023-53-47.png)

Чтобы сбросить offsets, остановил потребителя через `scale: 0` и `docker compose up -d`. В Kafka UI группа перешла в EMPTY.

![Группа без активных потребителей](screenshots/Screenshot%20From%202026-12-08%2023-54-35.png)

В Kafka UI выполнил Reset Offsets для группы `pickers`, топика `orders`, с позицией **Earliest**. В результате появилось сообщение об успешном сбросе, а lag стал 51 — столько сообщений тогда было в топике.

![Успешный сброс offsets, lag 51](screenshots/Screenshot%20From%202026-12-08%2023-56-32.png)

Затем вернул `scale: 1`. После запуска сборщика lag снизился до 40: часть старой истории уже была подтверждена заново.

![Повторная обработка: lag уменьшился до 40](screenshots/Screenshot%20From%202026-12-08%2023-58-04.png)

Для большей наглядности повторил эксперимент после проверки заказа из предыдущего пункта. После сброса offsets и запуска сборщика новых заказов не создавал, просто смотрел, как заполняется его история.

![Повторная сборка старых заказов](screenshots/38-picker-replaying-history.png)

На этом скриншоте сборщик уже обработал 40 записей и собирает тот самый заказ `ORD-a59870e703f4`. У него по-прежнему partition 1 и offset 50. Забавно, что можно буквально увидеть один и тот же заказ дважды, хотя в магазине я его повторно не оформлял.

![Повторная обработка завершена, lag равен нулю](screenshots/39-replay-completed.png)

После завершения группа снова находится в состоянии STABLE, а общий lag равен нулю. При сбросе offsets новые сообщения не создаются: потребитель повторно читает уже существующие записи. Earliest означает самое раннее ещё доступное сообщение, а не обязательно offset 0.

### 6. Диск заполняется старыми заказами

Изначально сообщения хранились семь дней (`604800000` мс). По бизнес-сценарию достаточно двух дней. Но ждать два дня ради скриншота не очень хотелось, поэтому для эксперимента временно уменьшил retention до 30 секунд.

Сначала посмотрел историю `orders` в Kafka UI:

![Сообщения orders до изменения retention](screenshots/Screenshot%20From%202026-12-09%2000-02-59.png)

Поменял конфигурацию `kafka-init`:

```yaml
TOPIC_RETENTION_MS: "30000"
TOPIC_SEGMENT_MS: "10000"
```

Применил `docker compose up -d` и проверил настройки через Kafka UI.

![retention.ms установлен в 30000](screenshots/Screenshot%20From%202026-12-09%2000-04-25.png)

Для ускорения проверки временно установил у брокера `KAFKA_LOG_RETENTION_CHECK_INTERVAL_MS: "5000"`. Создавал новые заказы, чтобы появлялись новые сегменты журнала, и проверял состояние топика после истечения срока хранения. Kafka удаляет целые подходящие под политику сегменты, а не каждое сообщение точно через 30 секунд; обработанность сообщения не определяет срок хранения.

С первой попытки умудрился сохранить скриншот вообще другого, служебного топика `__consumer_offsets`. Поэтому повторил эксперимент и на этот раз отдельно зафиксировал именно `orders` до и после очистки.

![Состояние orders до повторного эксперимента](screenshots/40-retention-before-overview.png)

![История заказов до очистки](screenshots/41-retention-before-messages.png)

До изменения retention в повторном эксперименте в топике находилась 41 запись: 15 в партиции 0 и 26 в партиции 1. Затем снова применил короткий retention и создал несколько серий заказов с интервалами между ними.

![Состояние orders после очистки](screenshots/42-retention-after-overview.png)

![Оставшиеся заказы после очистки](screenshots/43-retention-after-messages.png)

Для сравнения выписал значения из Kafka UI:

| Параметр | До очистки | После очистки |
|---|---:|---:|
| Message Count | 41 | 6 |
| Segment Size | 9 KB | 1 KB |
| First Offset, partition 0 | 30 | 52 |
| Next Offset, partition 0 | 45 | 55 |
| First Offset, partition 1 | 25 | 60 |
| Next Offset, partition 1 | 51 | 63 |

Хотя в процессе эксперимента я продолжал создавать заказы, в топике осталось всего 6 сообщений. Начальные offsets обеих партиций выросли, а конечные продолжили увеличиваться. Получается, старые записи действительно были удалены, но Kafka не перенумеровала оставшиеся сообщения. Например, заказ с offset 50 в партиции 1 теперь уже недоступен: её первый доступный offset равен 60.

После эксперимента вернул нормальную конфигурацию, но уже с retention в два дня:

```yaml
TOPIC_PARTITIONS: "2"
TOPIC_RETENTION_MS: "172800000"
TOPIC_SEGMENT_MS: "60000"
```

Временную настройку интервала проверки удалил. Эти значения соответствуют итоговому Compose. Увеличение retention обратно не возвращает удалённые записи.

## Метрики

Из прошлой лабораторной уже знаком с Prometheus и Grafana. Для Kafka добавил отдельный exporter, который читает информацию о брокере, топиках и группах и отдаёт её через HTTP в формате Prometheus.

Фрагмент итогового Compose:

```yaml
kafka-exporter:
  image: danielqsj/kafka-exporter:v1.9.0
  container_name: lab2-kafka-exporter

  command:
    - "--kafka.server=kafka:9092"
    - "--kafka.version=3.9.0"

  ports:
    - "9308:9308"

  depends_on:
    kafka:
      condition: service_healthy

  networks:
    - kafka-network

  restart: unless-stopped
```

```yaml
prometheus:
  image: prom/prometheus:latest
  container_name: lab2-prometheus

  ports:
    - "9091:9090"

  volumes:
    - ./prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro
    - prometheus-data:/prometheus

  networks:
    - kafka-network

  restart: unless-stopped
```

```yaml
grafana:
  image: grafana/grafana:latest
  container_name: lab2-grafana

  ports:
    - "3001:3000"

  volumes:
    - ./grafana/provisioning:/etc/grafana/provisioning:ro
    - ./grafana/dashboards:/etc/grafana/dashboards:ro
    - grafana-data:/var/lib/grafana

  networks:
    - kafka-network

  restart: unless-stopped
```

> [!NOTE]
> Exporter тоже не захотел запускаться с первого раза: указал `--offset.show-all=true` и получил `unexpected true, try --help`. Убрал лишний аргумент (показ offsets всех групп включён по умолчанию), пересоздал только exporter, и метрики стали доступны. Сами сервисы магазина при этом трогать не пришлось.

В [prometheus/prometheus.yml](prometheus/prometheus.yml) настроил сбор каждые пять секунд:

```yaml
global:
  scrape_interval: 5s
  evaluation_interval: 5s

scrape_configs:
  - job_name: prometheus
    static_configs:
      - targets: ["prometheus:9090"]

  - job_name: kafka
    static_configs:
      - targets: ["kafka-exporter:9308"]
```

Проверил страницу Targets: оба источника имеют состояние UP.

![Prometheus успешно опрашивает Kafka Exporter](screenshots/Screenshot%20From%202026-12-09%2000-21-28.png)

### Grafana и дашборд

После истории с потерянными графиками в первой лабе сразу подключил отдельный `grafana-data` и provisioning. Для Prometheus тоже выделил volume, чтобы сохранялась история метрик.

[grafana/provisioning/datasources/datasources.yml](grafana/provisioning/datasources/datasources.yml):

```yaml
apiVersion: 1

datasources:
  - name: Prometheus
    uid: kafka-prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true
    editable: true
```

[grafana/provisioning/dashboards/dashboards.yml](grafana/provisioning/dashboards/dashboards.yml):

```yaml
apiVersion: 1

providers:
  - name: Kafka Monitoring
    orgId: 1
    folder: ''
    type: file
    disableDeletion: false
    editable: true
    options:
      path: /etc/grafana/dashboards
```

Дашборд **Fresh Market Monitoring** экспортировал в [grafana/dashboards/kafka-monitoring.json](grafana/dashboards/kafka-monitoring.json). В нём восемь панелей. Вместо случайного UID источника данных везде используется `kafka-prometheus`.

Выбрал метрики, которые показывают как доступность инфраструктуры, так и состояние обработки заказов.

**Brokers Online** — Количество брокеров, известных exporter. В нашем кластере ожидается 1.

```promql
kafka_brokers
```

**Topic Partitions** — Количество партиций orders. После распродажи оставили 2.

```promql
kafka_topic_partitions{topic="orders"}
```

**Consumer Lag** — Число сообщений, на которое группа pickers отстаёт от конца журнала. При росте этого показателя заказы ждут обработки.

```promql
kafka_consumergroup_lag_sum{
  topic="orders",
  consumergroup="pickers"
}
```

**Incoming Orders Rate** — Приближённая скорость поступления заказов. Offset — gauge, поэтому использую deriv, а не rate счётчика; отрицательные оценки ограничиваю нулём.

```promql
sum(
  clamp_min(
    deriv(kafka_topic_partition_current_offset{topic="orders"}[1m]),
    0
  )
)
```

**Consumer Processing Rate** — Приближённая скорость продвижения подтверждённых offsets. Сброс offsets и пропуски позиций могут искажать оценку, это не точный счётчик обработанных заказов.

```promql
sum(
  clamp_min(
    deriv(
      kafka_consumergroup_current_offset{
        topic="orders",
        consumergroup="pickers"
      }[1m]
    ),
    0
  )
)
```

**Stored Orders** — Разность между концом и началом журналов всех партиций. Для обычного топика с последовательными заказами даёт оценку хранящихся записей, но не размера диска в байтах.

```promql
sum(kafka_topic_partition_current_offset{topic="orders"})
-
sum(kafka_topic_partition_oldest_offset{topic="orders"})
```

**Under-replicated Partitions** — Количество партиций, у которых меньше синхронных реплик, чем задано конфигурацией. При replication factor 1 нулевое значение не означает отказоустойчивость.

```promql
sum(
  kafka_topic_partition_under_replicated_partition{
    topic="orders"
  }
)
```

**Exporter Status** — Метрика up показывает успешность scrape Kafka Exporter, но сама по себе не гарантирует, что брокер исправен.

```promql
up{job="kafka"}
```

### Проверяем мониторинг на практике

Отправил 40 заказов через API:

```bash
for i in {1..40}; do
  curl -s -X POST http://localhost:8010/order \
    -H 'Content-Type: application/json' \
    -d '{"items":["Coffee","Apples","Bread"]}' > /dev/null
done
```

На дашборде видно, что число брокеров равно 1, партиций — 2, exporter доступен, недостаточно реплицированных партиций нет. При поступлении заказов растут Incoming Orders Rate, Stored Orders и Consumer Lag.

![Дашборд во время поступления заказов](screenshots/Screenshot%20From%202026-12-09%2000-36-27.png)

Сборщик обрабатывает один заказ примерно за три секунды. По мере подтверждения обработки lag постепенно уменьшается, а Stored Orders остаётся примерно на уровне 40: чтение не удаляет сообщения. На втором снимке lag вернулся примерно к нулю, а скорость поступления упала после завершения генерации.

![Дашборд после обработки нагрузки](screenshots/Screenshot%20From%202026-12-09%2000-38-12.png)

### Какие алерты я бы настроил

В этой лабе по ТЗ достаточно выбрать три метрики и обосновать условия, поэтому отдельно Alertmanager не разворачивал. Для небольшого магазина выбрал следующие варианты:

| Алерт | Условие | Что обнаруживает и чем это грозит |
|---|---|---|
| HighConsumerLag | lag > 20 в течение 2 минут | Сборщики не справляются или остановились; растёт время ожидания заказа, при длительной проблеме записи могут выйти за retention. |
| KafkaMonitoringUnavailable | up = 0 в течение 30 секунд | Prometheus не получает метрики exporter; мы теряем возможность заметить другие проблемы. |
| KafkaBrokerMissing | kafka_brokers < 1 либо метрика отсутствует 30 секунд | Нет ожидаемого брокера или информации о нём; магазин и сборщик могут потерять возможность писать и читать заказы. |

Запросы для будущих правил:

```promql
kafka_consumergroup_lag_sum{topic="orders",consumergroup="pickers"} > 20
```

```promql
up{job="kafka"} == 0
```

```promql
(kafka_brokers{job="kafka"} < 1) or absent(kafka_brokers{job="kafka"})
```

Третий алерт может сработать и при недоступности exporter, поэтому его следует интерпретировать вместе со вторым, а не считать однозначным доказательством отказа Kafka. Пороги выбрал для учебной нагрузки, в реальной системе их нужно подбирать по SLA и обычному поведению сервиса.

## Выводы

В этой лабе получилось собрать систему из двух приложений, которые не зависят напрямую от доступности друг друга. Самым наглядным моментом для меня стало масштабирование: с двумя партициями два сборщика действительно поделили между собой 20 заказов, а третий просто остался без работы. После остановки сборщика магазин продолжил принимать заказы, и при возвращении сборщика накопившийся lag исчез.

Ещё понравилась возможность вернуться к старым событиям через offsets. Это хорошо показывает отличие Kafka от очереди, которая удаляет обработанные сообщения. При этом историю нельзя считать бесконечной: есть retention и ограничение диска.

Ну и без небольших приключений с Docker снова не обошлось :) Сначала пришлось разбираться с правами на volume Kafka, потом искать новые порты сборщиков и исправлять аргумент запуска exporter. Зато в результате вся конфигурация находится в репозитории, включая настройки топика и дашборд, а изменение числа партиций и экземпляров выполняется через Docker Compose.

## Как запустить эту лабу

Из корня репозитория:

```bash
cd lab2
docker compose config -q
docker compose up -d --build
docker compose ps -a
```

Итоговая конфигурация: один брокер KRaft, топик orders с двумя партициями, replication factor 1, retention два дня и один сборщик. `kafka-init` должен завершиться с кодом 0, остальные сервисы продолжают работать.

| Компонент | Адрес |
|---|---|
| Магазин | http://localhost:8010 |
| Сборщик | http://localhost:8011–8019 (актуальный порт через `docker compose ps picker-service`) |
| Kafka UI | http://localhost:8080 |
| Kafka Exporter | http://localhost:9308/metrics |
| Prometheus | http://localhost:9091 |
| Grafana | http://localhost:3001 |

При первом входе в Grafana используются стандартные admin/admin. Источник данных и дашборд подключаются через provisioning. Для проверки можно создать заказ в магазине и посмотреть, как он появляется на странице сборщика и в Kafka UI.

Изменение топика: отредактировать параметры `kafka-init` в Compose, затем `docker compose up -d` и проверить `docker compose logs kafka-init`. Для масштабирования поменять `scale` у picker-service. Сброс offsets выполняется через Kafka UI при неактивной группе.

Остановка:

```bash
docker compose down
```

Не добавляю `-v`, если хочу сохранить заказы, offsets, метрики и данные Grafana. Образы Prometheus и Grafana в текущей конфигурации используют тег `latest`, поэтому в будущем версии могут отличаться. Конфигурация проверялась на локальном окружении; отдельный запуск с совершенно пустыми volumes не зафиксирован в материалах отчёта.
