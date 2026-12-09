# Лабораторная работа 3 - Database Replication

## Цель

Развернуть базу данных с репликацией, подключить к ней небольшой веб-сервис и разделить операции чтения и записи. Затем посмотреть, как ведёт себя приложение при отставании реплики и отказе основной базы, и настроить мониторинг.

## Подготовка

Для этой лабы выбрал PostgreSQL 16. Как и в предыдущих лабах, использовал Docker Compose на Ubuntu локально.

В качестве приложения ИИшка написала небольшой сервис заметок - **Replica Notes**.


Все сервисы находятся в общей Docker-сети `database-network`. Приложение обращается к ним по именам `primary` и `standby`.

## Репликация PostgreSQL

Основная конфигурация находится в [`docker-compose.yml`](docker-compose.yml). Для Primary указал следующие параметры:

```yaml
command:
  - postgres
  - -c
  - wal_level=replica
  - -c
  - max_wal_senders=10
  - -c
  - hot_standby=on
```

Для каждой базы выделил собственный volume, чтобы состояние не зависело от времени жизни контейнера.

При первой инициализации Primary выполняется [`postgres/primary-init.sh`](postgres/primary-init.sh). Он создаёт пользователя для репликации, таблицу заметок и, в итоговой версии, отдельного пользователя для мониторинга:

```sql
CREATE ROLE replicator WITH REPLICATION LOGIN
    PASSWORD 'replication_lab';

CREATE TABLE records (
    id BIGSERIAL PRIMARY KEY,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE ROLE monitor WITH LOGIN PASSWORD 'monitor_password';
GRANT pg_monitor TO monitor;
```

В `pg_hba.conf` скрипт добавляет разрешение на подключение пользователя `replicator` для физической репликации с аутентификацией SCRAM-SHA-256.

Для Standby написал отдельный скрипт [`postgres/standby-init.sh`](postgres/standby-init.sh). При первом запуске он получает базовую копию основной базы:

```bash
gosu postgres pg_basebackup \
    -d "host=primary port=5432 user=replicator passfile=/tmp/replication.pgpass" \
    -D "$PGDATA" \
    -X stream \
    -R
```

Опция `-R` создаёт `standby.signal` и сохраняет параметры подключения к Primary. После создания копии реплика продолжает получать изменения через поток WAL. При повторном запуске скрипт не копирует базу заново, если в хранилище уже есть `PG_VERSION`.

В Compose также настроил healthcheck и зависимость Standby от готовности Primary.

Проверил роли узлов запросом `SELECT pg_is_in_recovery();`: на Primary получил `f`, на Standby - `t`.

```sql
SELECT client_addr, state, sync_state
FROM pg_stat_replication;
```

Результат первоначального запуска:

```text
 client_addr |   state   | sync_state
-------------+-----------+------------
 172.22.0.3  | streaming | async
```

![Состояние репликации](screenshots/Screenshot%20From%202026-12-09%2002-40-39.png)

Для проверки записал строку `Hello from primary` в основную базу и прочитал её с реплики. Запись появилась на Standby с ID 1. Попытка выполнить `INSERT` непосредственно на Standby закончилась ожидаемой ошибкой:

```text
ERROR: cannot execute INSERT in a read-only transaction
```

![Проверка записи и чтения](screenshots/Screenshot%20From%202026-12-09%2002-42-19.png)

## Приложение и разделение чтения и записи

С помощью чатджипипи астра супер ультра макс подготовил простой сервис на FastAPI и Psycopg. Исходный код находится в [`app/main.py`](app/main.py), интерфейс - в [`app/index.html`](app/index.html), для сборки используется отдельный [`Dockerfile`](app/Dockerfile).

В приложении есть три основные операции:

| Операция | Endpoint | База |
|---|---|---|
| Create record | `POST /records` | Primary |
| Records / Refresh records | `GET /records` | Standby |
| Pour in load | `POST /load` | Primary |

Адреса вынес в переменные окружения:

```yaml
DB_WRITE_HOST: primary
DB_READ_HOST: standby
DB_PORT: "5432"
DB_NAME: labdb
```

В Python они читаются отдельно:

```python
WRITE_HOST = os.getenv("DB_WRITE_HOST", "primary")
READ_HOST = os.getenv("DB_READ_HOST", "standby")
```

В обработчиках записи использую `connect(WRITE_HOST)`, а в обработчике чтения - `connect(READ_HOST)`. При пакетной вставке `generate_series` создаёт до 5000 строк одним SQL-запросом. Интерфейс показывает результат последней записи, количество доступных записей, последний видимый ID и список последних 30 заметок. Это позволяет сравнивать состояние двух баз без постоянного обращения к терминалу.

![Интерфейс Replica Notes](screenshots/Screenshot%20From%202026-12-09%2002-51-03.png)

## Replication Lag

Для проверки отставания использовал кнопку **Pour in load** и обновление списка записей. При первой попытке создал 5000 записей (ID 3–5002), но реплика уже успела их применить к моменту обновления страницы. На обоих узлах оказалось по 5002 записи.

![Первая попытка: реплика успела догнать Primary](screenshots/Screenshot%20From%202026-12-09%2002-52-49.png)

Поскольку оба контейнера находятся на моём компьютере, заметное отставание при обычной работе поймать практически невозможно. Поэтому для воспроизводимого эксперимента временно приостановил применение WAL на Standby:

```bash
docker compose exec standby psql -U lab_user -d labdb \
    -c "SELECT pg_wal_replay_pause();"
```

После этого снова создал 5000 записей (ID 5003–10002). Запись прошла успешно, но в списке Records по-прежнему было только 5002 записи, а последний видимый ID остался равен 5002. То есть новые 5000 строк ещё не были доступны для чтения.

![Записи на Primary ещё не видны на Standby](screenshots/Screenshot%20From%202026-12-09%2002-54-01.png)

Причина в асинхронном режиме: Primary подтверждает транзакцию, не ожидая применения соответствующих WAL-записей на Standby. Реплика может уже получить изменения, но ещё не воспроизвести их.

Для измерения отставания использовал разницу позиций WAL:

```sql
SELECT state, sync_state,
       pg_current_wal_lsn() AS primary_lsn,
       replay_lsn AS standby_lsn,
       pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS lag_bytes
FROM pg_stat_replication;
```

Это величина в байтах, запрос показал `827880` байт отставания. Сравним `COUNT(*)` и `MAX(id)` таблицы `records` на обоих узлах: 10002 на Primary против 5002 на Standby. При этом состояние репликации оставалось `streaming / async`.

![Измерение отставания реплики](screenshots/Screenshot%20From%202026-12-09%2002-54-43.png)

Возобновил применение WAL:

```bash
docker compose exec standby psql -U lab_user -d labdb \
    -c "SELECT pg_wal_replay_resume();"
```

После возобновления применения WAL в списке стало 10002 записи, последний видимый ID - 10002. Реплика догнала основную базу.

![Данные после возобновления репликации](screenshots/Screenshot%20From%202026-12-09%2002-55-33.png)

Для пользователя такая задержка означает, что сразу после успешного создания заметки он может не увидеть её в списке. В более серьёзной системе это может привести к повторной отправке запроса или принятию решений на устаревших данных. При аварийном переключении также существует риск потери подтверждённых записей, которые не успели попасть на реплику.

## CAP

В нашем примере при отставании реплики конфигурация склоняется в сторону **Availability (A)** за счёт **Consistency (C)**, условно основная база продолжает принимать записи, а реплика продолжает отвечать на чтение, хотя данные на ней могут быть неактуальными.

Но это и не полностью AP, т.к единственный Primary недоступен, запись тоже недоступна до ручного переключения. Эксперимент выше с паузой WAL как раз таки показывает компромисс между доступностью чтения и свежестью данных, но сам по себе не является настоящим сетевым разделением.

Для того, чтобы сместиться в сторону C, можно настроить обязательную синхронную репликацию. Тогда подтверждение записи будет ждать применения изменений синхронной репликой, что уменьшит дальнейшие проблемы для пользователей. Однако не забываем про дополнительные задержка записи, а при недоступности обязательной синхронной реплики подтверждение новых транзакций вообще может блокироваться.

## Failover

Перед экспериментом возобновил репликацию и проверил, что Standby догнала Primary. Затем остановил основную базу:

```bash
docker compose stop primary
```

Попытка создать заметку через приложение приводит к ошибке записи (HTTP 503). При этом все 10002 уже реплицированные записи по-прежнему можно читать со Standby.

![Отказ записи при остановленной Primary](screenshots/Screenshot%20From%202026-12-09%2002-57-59.png)

Для восстановления записи необходимо повысить реплику:

```bash
docker compose exec standby psql -U lab_user -d labdb \
    -c "SELECT pg_promote();" \
    -c "SELECT pg_is_in_recovery();"
```

После promotion реплика выходит из режима восстановления (`pg_is_in_recovery()` возвращает `false`) и становится доступной для записи. Название контейнера при этом не меняется.

![Повышение Standby до Primary](screenshots/Screenshot%20From%202026-12-09%2002-58-41.png)

Теперь переключаем приложение через конфигурацию Compose:

```yaml
DB_WRITE_HOST: standby
DB_READ_HOST: standby
```

```bash
docker compose up -d --no-deps --force-recreate app
```

Используем `--no-deps`, чтобы случайно не запустить старую Primary. После переключения удалось создать заметку `Successfully created after failover` с ID 10034. В списке уже 10003 записи, а узел `standby` отображается как `Primary / read-write`.


![Успешная запись после failover](screenshots/Screenshot%20From%202026-12-09%2003-00-04.png)

Если просто вернуть старую Primary, она не станет автоматически репликой нового узла. Могут возникнуть две независимые базы, принимающие запись, и расходящиеся истории изменений. Поэтому прежнюю Primary необходимо изолировать и заново присоединить к актуальному узлу, например через `pg_rewind` при выполнении его условий или новую базовую копию.

В production ручную процедуру можно автоматизировать с помощью Patroni, распределённого хранилища состояния и механизма маршрутизации клиентских подключений к текущему лидеру.

### Восстанавливаем пару баз

Перед мониторингом решил вернуть конфигурацию Primary + Standby, но при этом сохранить данные, созданные после failover. Остановил приложение, сделал `pg_dump --data-only` с повышенной реплики и создал новую пару volumes (`primary-data-recovered`, `standby-data-recovered`). Старые хранилища оставил нетронутыми.


После успешной инициализации импортировал резервную копию в новую Primary и запустил Standby, которая получила её актуальную базовую копию. Адреса приложения вернул к исходным `primary` и `standby`.

Итоговый Compose разворачивает обычную пару с асинхронной репликацией. Восстановление через dump использовал именно для сохранения данных учебного эксперимента, а не как универсальный способ production failback.

## Мониторинг

Для мониторинга поднял два экземпляра `postgres-exporter:v0.17.1`, по одному на каждую базу. Exporter подключается от отдельного пользователя `monitor` с ролью `pg_monitor`.

В [`prometheus/prometheus.yml`](prometheus/prometheus.yml) настроил сбор метрик каждые пять секунд:

```yaml
scrape_configs:
  - job_name: postgres
    static_configs:
      - targets: ["primary-exporter:9187"]
        labels:
          node: primary
      - targets: ["standby-exporter:9187"]
        labels:
          node: standby
```

Метка `node` позволяет различать два узла в Grafana. В Prometheus оба target находятся в состоянии UP.

![Два доступных PostgreSQL Exporter в Prometheus](screenshots/Screenshot%20From%202026-12-09%2003-17-03.png)

Источник данных и дашборд подключаются через provisioning. JSON дашборда находится в [`grafana/dashboards/Replica Notes_PostgreSQL_Monitoring.json`](grafana/dashboards/Replica%20Notes_PostgreSQL_Monitoring.json).

Выбрал шесть панелей:

| Панель | PromQL | Зачем нужна |
|---|---|---|
| Database Availability | `pg_up` | Проверить доступность каждой базы |
| Database Role | `pg_replication_is_replica` | Отличить Primary (0) от Standby (1) |
| Replication Lag - Bytes | `pg_stat_replication_pg_wal_lsn_diff{node="primary"}` | Оценить отставание по позиции WAL |
| Replication Lag - Seconds | `pg_replication_lag_seconds{node="standby"}` | Приблизительно оценить задержку воспроизведения |
| Active Connections | `pg_stat_database_numbackends{datname="labdb"}` | Наблюдать число подключений, включая неактивные |
| Inserted Records Rate | `rate(pg_stat_database_tup_inserted{datname="labdb",node="primary"}[1m])` | Оценить интенсивность вставок строк |

Для проверки дашборда повторил эксперимент с приостановкой применения WAL и пакетной вставкой. По графикам можно наблюдать нагрузку и накопление отставания, а после `pg_wal_replay_resume()` - восстановление репликации.

![Дашборд PostgreSQL во время replication lag](screenshots/Screenshot%20From%202026-12-09%2003-29-51.png)

![Дашборд после восстановления репликации](screenshots/Screenshot%20From%202026-12-09%2003-30-37.png)

На графиках виден рост отставания в байтах примерно до 800 КиБ, всплеск скорости вставок и возвращение отставания к нулю после возобновления WAL. Оба узла оставались доступными.

### Какие метрики я (вместе с джибити) бы использовали для алертов

| Алерт | Выражение PromQL | Условие | Почему важен |
|---|---|---|---|
| DatabaseUnavailable | `(pg_up == 0) or (up{job="postgres"} == 0)` | 30 секунд | База недоступна или перестали собираться её метрики. Возможна потеря чтения, записи либо наблюдаемости. |
| HighReplicationLag | `pg_stat_replication_pg_wal_lsn_diff{node="primary"} > 1048576` | 1 минута | Отставание более 1 МиБ: риск устаревших чтений и потери последних изменений при аварийном переключении. |
| ReplicationDisconnected | `absent(pg_stat_replication_pg_wal_lsn_diff{node="primary"})` | 30 секунд | Метрика подключённой реплики отсутствует. Возможен разрыв репликации или проблема сбора метрик; требуется проверить доступность узлов. |

## Вывод

В этой лабе получилось настроить PostgreSQL с асинхронной потоковой репликацией, разделить чтение и запись и проверить, что происходит при отставании реплики и отказе основной базы.

Интересно было поработать с failover, т.к. недостаточно просто запустить резервный контейнер, необходимо ещё переключить само приложение и не допустить возвращения двух независимых Primary. А мониторинг как всегда позволяет заметить проблемы с репликацией раньше, чем на них пожалуется пользователь. Кстати еще было интересно посмотреть Grafana во время отставания.

## Как запустить эту лабу

Из корня репозитория:

```bash
cd lab3
docker compose up -d --build
docker compose ps
```

| Компонент | Адрес |
|---|---|
| Replica Notes | http://localhost:8020 |
| Prometheus | http://localhost:9092 |
| Grafana | http://localhost:3002 |

При первом входе в Grafana стандартные данные - `admin` / `admin`. Источник данных и дашборд настроены через provisioning.

Для проверки репликации:

```bash
docker compose exec primary psql -U lab_user -d labdb \
    -c "SELECT state, sync_state FROM pg_stat_replication;"
```

Остановить инфраструктуру можно через `docker compose down`.

> [!WARNING]
> ChatGPT как всегда предупреждает: Не используйте `docker compose down -v`, если хотите сохранить данные. После ручного promotion нельзя просто запускать старую Primary - сначала нужно безопасно восстановить пару баз.
