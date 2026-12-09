# Лабораторная работа 5 — GitLab, SSO, nginx and CI/CD Runners

## Цель

Развернуть внутреннюю платформу разработки на основе GitLab CE, настроить единую авторизацию через Keycloak и ограничение доступа через nginx. На практике сравнить статический Docker Runner и динамический Kubernetes Runner, настроить сборку и публикацию Docker-образа, а также мониторинг nginx.

## Часть 1. GitLab, Keycloak и Grafana

### Развёртывание платформы

Работу выполнял на Ubuntu 26.04 с Docker Desktop и Minikube. Все основные сервисы описал в [`docker-compose.yml`](docker-compose.yml), Kubernetes Runner развернул отдельно через Helm. Для GitLab использовал версию `19.6.2-ce.0`, для Keycloak — `26.7.5`, для обоих Runner — `19.6.2`.

Перед запуском выделил Docker Desktop около 15,6 ГиБ оперативной памяти. Из-за недостатка свободного места перенёс его хранилище на отдельный раздел диска, сохранив существующие образы и volumes.

Сервисы объединил в сеть `platform-network` с подсетью `172.22.0.0/16`. nginx получил постоянный адрес `172.22.0.10`. Данные GitLab, Keycloak и Grafana сохраняются в Docker volumes.

В `/etc/hosts` добавил:

```text
127.0.0.1 gitlab.lab.test registry.lab.test keycloak.lab.test grafana.lab.test
```

| Сервис | Адрес для пользователя | Внутренний адрес |
| --- | --- | --- |
| GitLab | `https://gitlab.lab.test` | `gitlab:80` |
| Keycloak | `https://keycloak.lab.test` | `keycloak:8085` |
| Container Registry | `https://registry.lab.test` | `gitlab:5050` |
| Grafana | `http://grafana.lab.test:3004` | `grafana:3000` |

Порты nginx и Grafana привязал к `127.0.0.1`. GitLab и Keycloak напрямую на хосте не опубликованы. Grafana осталась на локальном HTTP, при этом обращается к Keycloak по HTTPS. Это учебный стенд, а не production-конфигурация.

### Настройка Keycloak

В [`keycloak/lab-realm.json`](keycloak/lab-realm.json) описал realm `lab` с названием Development Platform, двух OIDC-клиентов и тестового пользователя `developer`. Realm импортируется при первом запуске Keycloak с параметром `--import-realm`.

Realm — отдельная область пользователей, ролей и настроек авторизации. Client — приложение, которое доверяет Keycloak и использует его для входа пользователей.

| Client ID | Протокол | Redirect URI |
| --- | --- | --- |
| `gitlab` | OpenID Connect | `https://gitlab.lab.test/users/auth/openid_connect/callback` |
| `grafana` | OpenID Connect | `http://grafana.lab.test:3004/login/generic_oauth` |

Для обоих клиентов включил Standard Flow (Authorization Code Flow), отключил Direct Access Grants и настроил секреты через переменные окружения. Пароли пользователя, администратора и секреты клиентов находятся в локальном `.env`, в репозитории оставил только [пример](.env.example).

![Realm lab и клиенты GitLab и Grafana](screenshots/Screenshot%20From%202026-12-09%2006-40-39.png)

### Авторизация в GitLab и Grafana

Для GitLab использовал внешний OmniAuth-провайдер OpenID Connect. Основные параметры конфигурации:

```ruby
gitlab_rails['omniauth_enabled'] = true
gitlab_rails['omniauth_allow_single_sign_on'] = ['openid_connect']
gitlab_rails['omniauth_block_auto_created_users'] = false
```

В настройках провайдера указал issuer `https://keycloak.lab.test/realms/lab`, client ID `gitlab`, секрет, callback, scopes `openid`, `profile`, `email`, включил discovery и PKCE. Идентификатор пользователя берётся из `sub`.

Для Grafana включил Generic OAuth, указал client ID `grafana` и адреса `auth`, `token`, `userinfo` в realm `lab`. Для определения имени пользователя используется `preferred_username`. Пользователь получает роль Editor, которой достаточно для работы с дашбордами.

При входе происходит следующее:

1. Пользователь открывает GitLab и выбирает вход через Keycloak.
2. GitLab перенаправляет браузер на страницу авторизации Keycloak, передавая client ID и redirect URI.
3. Keycloak проверяет логин и пароль, создаёт собственную SSO-сессию и возвращает браузер в GitLab с кодом авторизации.
4. GitLab обменивает код на токены через серверный запрос к Keycloak, проверяет их и создаёт локальную сессию пользователя.
5. При входе в Grafana происходит аналогичный обмен. Если сессия Keycloak ещё активна, заново вводить пароль не требуется.

![Страница GitLab с вариантом входа Keycloak](screenshots/Screenshot%20From%202026-12-09%2007-21-52.png)

![Страница авторизации Keycloak при входе в GitLab](screenshots/Screenshot%20From%202026-12-09%2007-23-18.png)

![Вход в GitLab под пользователем Lab Developer](screenshots/Screenshot%20From%202026-12-09%2007-24-09.png)

![Страница авторизации Keycloak при входе в Grafana](screenshots/25-grafana-keycloak-login.png)


Для проверки SSO использовал приватное окно браузера. После входа в GitLab открыл Grafana и выбрал Keycloak: повторно вводить учётные данные не пришлось.

![GitLab и Grafana с одним пользователем](screenshots/Screenshot%20From%202026-12-09%2007-25-57.png)

Таким образом, пароли проверяются централизованно в Keycloak, но GitLab и Grafana создают собственные пользовательские сессии. Права внутри приложений остаются независимыми.

## Часть 2. nginx, TLS и контроль доступа

### Reverse proxy и сертификаты

Для TLS написал скрипт [`generate_tls.sh`](generate_tls.sh). Он создаёт самоподписанный локальный CA и подписанный им серверный сертификат с SAN для `gitlab.lab.test`, `keycloak.lab.test` и `registry.lab.test`.

Добавил CA в доверенные сертификаты браузера, GitLab, Grafana и Runner. Это позволило не отключать проверку сертификатов при HTTPS-соединениях.

В [`nginx/default.conf`](nginx/default.conf) настроил перенаправление HTTP на HTTPS:

```nginx
server {
    listen 80;
    server_name gitlab.lab.test keycloak.lab.test registry.lab.test;
    return 301 https://$host$request_uri;
}
```

На порту 443 внешний nginx завершает TLS и передаёт запросы во внутренние сервисы по HTTP. У GitLab настроен `external_url` с HTTPS, внутренний nginx GitLab принимает HTTP. Для Keycloak указал внешний HTTPS hostname и включил обработку `X-Forwarded-*` заголовков.

При первоначальной настройке возникли две проблемы:

- GitLab не смог выполнить изменение прав файла CA при монтировании с `:ro`. Для его каталога доверенных сертификатов использовал монтирование CA с `:rw`.
- При включённом VPN локальные домены иногда разрешались в неправильные адреса. Отключил VPN и добавил `extra_hosts` для обращений GitLab и Grafana к Keycloak через nginx. После этого HTTPS и OIDC заработали.

Также при изменении примонтированного файла nginx столкнулся с несовпадением содержимого на хосте и в контейнере. Перешёл на монтирование всей директории `nginx/` и пересоздание контейнера после изменений.

### Ограничение доступа к `/admin`

Первое правило — доступ к административной части GitLab только с разрешённых IP:

```nginx
location ~ ^/admin(/|$) {
    allow 172.22.0.1;
    allow 127.0.0.1;
    deny all;
    proxy_pass http://gitlab:80;
}
```

Проверил запросы с хоста и из временного Docker-контейнера, который находится в сети платформы, но не входит в allowlist. Для последнего использовал:

```bash
docker run --rm \
  --network lab5-development-platform_platform-network \
  -v "$PWD/tls/ca.crt:/ca.crt:ro" \
  curlimages/curl:latest \
  -i --noproxy '*' --cacert /ca.crt \
  --resolve gitlab.lab.test:443:172.22.0.10 \
  https://gitlab.lab.test/admin
```

Запрос к `/admin` из неразрешённого контейнера вернул `403 Forbidden`, а запрос к `/users/sign_in` — `200 OK`.

![Запрет доступа к admin и доступная страница входа](screenshots/Screenshot%20From%202026-12-09%2007-39-20.png)

С хоста страница `/users/sign_in` также вернула `200`, а `/admin` без авторизации — `404` от GitLab. Allowlist nginx не заменяет проверку прав в самом GitLab. В этом эксперименте «внешний» клиент — контейнер с IP вне allowlist, а не машина в интернете: порты платформы доступны только локально.

Такое ограничение уменьшает доступность административной поверхности для обычных клиентов. При реальном развёртывании вместо локального шлюза следовало бы использовать отдельную административную сеть или доверенные адреса.

### Rate Limiting

Второе правило — ограничение частоты запросов к странице входа:

```nginx
limit_req_zone $binary_remote_addr zone=gitlab_login:10m rate=2r/s;

# В server для GitLab
location ~ ^/users/sign_in/?$ {
    limit_req zone=gitlab_login burst=5 nodelay;
    limit_req_status 429;
    proxy_pass http://gitlab:80;
}
```

Установил среднюю допустимую частоту 2 запроса в секунду на IP и разрешил небольшой всплеск из 5 запросов без задержки. При превышении лимита nginx отвечает `429 Too Many Requests`.

Отправил параллельные запросы к странице входа и проверил логи:

```bash
docker compose logs --tail=100 nginx | grep 'limiting requests'
```

![Срабатывание ограничения частоты запросов](screenshots/Screenshot%20From%202026-12-09%2007-41-28.png)

Ограничение снижает нагрузку от слишком частых обращений к странице авторизации GitLab. Оно не является полной защитой от перебора паролей в Keycloak: для самого Identity Provider потребовались бы отдельные правила.

## Часть 3. Static и Dynamic Runner

### Статический Docker Runner

Создал приватный проект `developer/devops-demo-service` под пользователем, вошедшим через Keycloak. В Settings → CI/CD → Runners создал Project Runner `lab5-static-docker` с тегом `static`, выполнение задач без тегов отключил.

Runner работает в отдельном постоянном Docker-контейнере. Для создания контейнеров задач использует сокет Docker Desktop, а сетевые настройки задаются в [`runner-static/config.template.toml`](runner-static/config.template.toml).

При первой попытке регистрации возникла ошибка `mountpoint is outside of rootfs`: каталог конфигурации Runner и CA внутри этого каталога были примонтированы отдельно. Убрал вложенное монтирование и скопировал CA в `runner-static/certs/gitlab.lab.test.crt`.

После этого выполнил регистрацию с токеном проекта:

```bash
docker compose run --rm --no-deps runner-static register \
  --non-interactive \
  --url https://gitlab.lab.test \
  --token "$RUNNER_TOKEN" \
  --tls-ca-file /etc/gitlab-runner/certs/gitlab.lab.test.crt \
  --executor docker \
  --docker-image alpine:3.22 \
  --template-config /etc/gitlab-runner/config.template.toml

docker compose up -d runner-static
docker compose exec runner-static gitlab-runner verify
```

Сгенерированный `config.toml` содержит токен и исключён из Git. Первая задача `static-check` успешно выполнилась: Runner скачал образы, клонировал репозиторий по HTTPS и выполнил команды. Время задачи — 32 секунды, из них часть ушла на первоначальное скачивание образов; ожидание в очереди составило 2 секунды.

![Первая успешная задача на Docker Runner](screenshots/Screenshot%20From%202026-12-09%2008-06-14.png)

### Динамический Kubernetes Runner

Для Kubernetes создал отдельный профиль Minikube `lab5`. Старый профиль с KVM2 оставил нетронутым. Для нового кластера выделил 4 CPU и 4 ГБ памяти, использовал Docker driver и containerd.

При запуске в существующей сети Minikube попытался назначить узлу уже занятый IP. Удалил только неудачно созданный профиль `lab5` и повторил запуск с явным свободным адресом:

```bash
minikube start -p lab5 \
  --driver=docker \
  --container-runtime=containerd \
  --kubernetes-version=v1.37.0 \
  --cpus=4 --memory=4096 \
  --network=lab5-development-platform_platform-network \
  --static-ip=172.22.0.50
```

При втором запуске Minikube выдал предупреждение о поле `NetworkSettings.Gateway` в Docker API, но кластер успешно инициализировался.

Чтобы Pods могли разрешать локальные домены, добавил в CoreDNS зону из файла [`runner-dynamic/lab-dns.conf`](runner-dynamic/lab-dns.conf):

```text
lab.test:53 {
    errors
    hosts /dev/null {
        172.22.0.10 gitlab.lab.test registry.lab.test keycloak.lab.test
    }
}
```

Из тестового Pod выполнил запрос к `https://gitlab.lab.test/users/sign_in` с локальным CA. Домен разрешился в `172.22.0.10`, TLS-сертификат успешно прошёл проверку, GitLab вернул `200 OK`. Адрес тестового Pod был `10.244.0.4`.

Создал второй Project Runner `lab5-dynamic-kubernetes` с тегом `dynamic`. CA и токен передал через Kubernetes Secrets, а сам Runner развернул официальным Helm Chart. Конфигурация находится в [`runner-dynamic/values.yaml`](runner-dynamic/values.yaml).

```yaml
concurrent: 3
checkInterval: 3
certsSecretName: gitlab-ca
rbac:
  create: true
serviceAccount:
  create: true
```

В шаблоне Kubernetes executor установил `privileged = false`, запрос памяти 128 МиБ и лимит 512 МиБ для build-контейнера, CPU request 100m и лимит 1 CPU. `request_concurrency = 3` и `concurrent: 3` позволяют обрабатывать несколько задач одновременно.

![Оба Runner зарегистрированы и Online](screenshots/Screenshot%20From%202026-12-09%2008-26-24.png)

### Распределение задач между Runner

Перед реализацией основного CI/CD Pipeline решил распределить задачи следующим образом:

| Задача | Runner | Причина |
| --- | --- | --- |
| Проверка синтаксиса Python | Dynamic | Независимая проверка, не требует сохранения состояния |
| Модульные тесты | Dynamic | Можно выполнять параллельно с остальными проверками |
| Интеграционные тесты HTTP | Dynamic | Требуется отдельное чистое окружение для тестирования |
| Сборка Docker-образа | Static | Постоянный Builder позволяет сохранять слои и кэш |
| Публикация Docker-образа | Static | Использует образ, собранный на том же Builder |

Предположил, что параллельные независимые проверки удобно выполнять в временных Pods, а последовательные задачи сборки и публикации — на одном постоянно доступном Docker Builder.

Для предварительной проверки запустил Pipeline №2 с одной задачей `static-check` и тремя экземплярами `dynamic-check`. Все четыре задачи завершились успешно.

![Три временных Pod в состоянии Running](screenshots/Screenshot%20From%202026-12-09%2008-28-55.png)

![Результаты предварительного Pipeline на обоих Runner](screenshots/Screenshot%20From%202026-12-09%2008-29-51.png)

### Container Registry и Docker Builder

Включил встроенный GitLab Container Registry с внешним адресом `https://registry.lab.test`, внутренним HTTP-портом 5050 и проксированием через nginx. Для загрузки слоёв образов отключил ограничение размера тела запроса на виртуальном сервере Registry и увеличил тайм-ауты.

```bash
curl --cacert tls/ca.crt -sS -D - -o /dev/null \
  https://registry.lab.test/v2/
```

Получил `401 Unauthorized` и заголовки `Docker-Distribution-Api-Version: registry/2.0`, `WWW-Authenticate: Bearer realm="https://gitlab.lab.test/jwt/auth",service="container_registry"`. Это ожидаемый ответ работающего Registry без авторизации.

Для сборки образов добавил отдельный `docker-builder` на основе `docker:29-dind`. Он использует постоянный volume `builder-data`, доверяет локальному CA и предоставляет Unix Socket в общем volume `lab5-builder-socket`. Управляющий TCP-порт не публикуется. В конфигурацию статического Runner добавил этот volume, чтобы задачи сборки и публикации обращались к одному Docker daemon.

Проверил доступ к Builder из временного контейнера `docker:29-cli`: клиент и сервер вернули версию `29.10.1`.

Сам Builder работает в привилегированном режиме, а доступ к его сокету даёт контроль над его Docker daemon. Поэтому это решение предназначено для доверенных задач локального стенда. Рабочим контейнерам CI не передаётся сокет основного Docker Engine.

### Сервис и основной Pipeline

Реализовал небольшой HTTP-сервис на стандартной библиотеке Python:

| Файл | Назначение |
| --- | --- |
| [`app.py`](service/app.py) | HTTP API с `/`, `/health` и `/add?a=10&b=20` |
| [`test_unit.py`](service/test_unit.py) | Четыре модульных теста функции сложения |
| [`test_integration.py`](service/test_integration.py) | Четыре теста HTTP API, включая ошибки 400 и 404 |
| [`Dockerfile`](service/Dockerfile) | Образ на основе `python:3.12-slim`, порт 8080 |
| [`.gitlab-ci.yml`](service/.gitlab-ci.yml) | Конфигурация Pipeline с тегами Runner |

Для загрузки файлов в собственный GitLab использовал Personal Access Token с правом `write_repository`, поскольку пользователь авторизован через SSO. При клонировании указал локальный CA через `http.sslCAInfo`.

Pipeline состоит из трёх стадий:

```text
       check (dynamic)
  ┌────────┼──────────────┐
 lint   unit-tests   integration-tests
  └────────┼──────────────┘
           ▼
     build-image (static)
           ▼
     push-image (static)
           ▼
   GitLab Container Registry
```

Задача `lint` проверяет синтаксис через `py_compile` (это не полноценный линтер), остальные проверки используют `unittest`. В три динамические задачи добавил `sleep 20`, чтобы успеть наблюдать их параллельное выполнение.

Для сборки использовал тег `$CI_COMMIT_SHORT_SHA-$CI_PIPELINE_ID`, чтобы различать образы разных Pipeline. Авторизация в Registry выполняется через `CI_REGISTRY_USER` и `CI_REGISTRY_PASSWORD`, предоставляемые GitLab автоматически:

```bash
echo "$CI_REGISTRY_PASSWORD" | docker login "$CI_REGISTRY" \
  -u "$CI_REGISTRY_USER" --password-stdin
docker push "$CI_REGISTRY_IMAGE:$CI_COMMIT_SHORT_SHA-$CI_PIPELINE_ID"
docker logout "$CI_REGISTRY"
```

![Одновременное выполнение трёх проверок](screenshots/Screenshot%20From%202026-12-09%2009-29-11.png)

![Успешное завершение Pipeline №3](screenshots/Screenshot%20From%202026-12-09%2009-30-09.png)

![Все пять задач с тегами static и dynamic](screenshots/Screenshot%20From%202026-12-09%2009-30-35.png)

Pipeline №3 для коммита `5bd38da5` завершился со статусом Passed за 1 минуту 11 секунд, ожидание в очереди составило 5 секунд.

| Задача | Тег | Длительность | Результат |
| --- | --- | --- | --- |
| `lint` | dynamic | 44 с | Passed |
| `unit-tests` | dynamic | 41 с | Passed |
| `integration-tests` | dynamic | 44 с | Passed |
| `build-image` | static | 19 с | Passed |
| `push-image` | static | 6 с | Passed |

В Container Registry появился образ `registry.lab.test/developer/devops-demo-service:5bd38da5-3` для `linux/amd64`.

![Опубликованный образ в GitLab Container Registry](screenshots/Screenshot%20From%202026-12-09%2009-33-43.png)

### Сравнение Runner под нагрузкой

Во время выполнения Pipeline наблюдал за изменениями в Kubernetes:

```bash
kubectl --context lab5 -n gitlab-runner get pods -w
```

![Создание и завершение трёх временных Job Pods](screenshots/Screenshot%20From%202026-12-09%2009-30-52.png)

Для трёх проверок были созданы три отдельных Pod. Они перешли в `Running` примерно через 16–19 секунд, а через 40–44 секунды началось их удаление. При завершении контейнеров в watch также появились записи `Error`, но сами задачи в GitLab имеют статус Passed. После очистки остался только Runner Manager.

![Состояние обоих Runner после предварительного Pipeline](screenshots/Screenshot%20From%202026-12-09%2008-31-19.png)

| Характеристика | Static Docker Runner | Dynamic Kubernetes Runner |
| --- | --- | --- |
| Запуск задачи | Постоянный Manager создаёт Docker-контейнер; возможна задержка на скачивание образа | Дополнительно создаётся Pod и инициализируются контейнеры |
| Изоляция | Отдельный контейнер на задачу | Отдельный Pod на задачу |
| Состояние | Постоянный Builder и его кэш сохраняются | Job Pods удаляются, постоянное состояние не требуется |
| Ресурсы в простое | Manager и Builder продолжают работать | Job Pods отсутствуют, но Manager и сам кластер остаются |
| Масштабирование | Ограничено ресурсами и настройками Docker Runner | До трёх параллельных задач в моей конфигурации, возможно расширение кластера |

Выбранное распределение себя оправдало: три независимые проверки прошли одновременно, а сборка и публикация последовательно использовали один Builder. При этом не измерял ускорение от кэширования при повторной сборке или скорость двух executor на одинаковой задаче, поэтому напрямую сравнивать приведённые длительности нельзя. Статический Runner удобен для частых сборок с постоянным кэшем, Kubernetes Runner — для независимых проверок и параллельной нагрузки.

## Часть 4. Мониторинг nginx

### Prometheus и Exporter

Для мониторинга выбрал nginx, поскольку через него проходят запросы к GitLab, Keycloak и Container Registry.

Добавил внутренний сервер `stub_status` на порту 8080. Доступ разрешён только Exporter с адресом `172.22.0.60` и localhost:

```nginx
location = /stub_status {
    stub_status;
    access_log off;
    allow 172.22.0.60;
    allow 127.0.0.1;
    deny all;
}
```

Использовал `nginx/nginx-prometheus-exporter:1.5.1`, который преобразует статистику nginx в метрики Prometheus. В [`prometheus/prometheus.yml`](prometheus/prometheus.yml) настроил сбор каждые 5 секунд с `nginx-exporter:9113`. Порты Exporter и Prometheus наружу не публиковал.

### Grafana Dashboard

В существующую Grafana добавил Prometheus через [provisioning](grafana/provisioning/datasources/prometheus.yml), а собственный [Dashboard](grafana/dashboards/nginx.json) загружается автоматически через [provider](grafana/provisioning/dashboards/provider.yml).

| Панель | PromQL |
| --- | --- |
| Nginx Status | `nginx_up` |
| Exporter Status | `up{job="nginx"}` |
| HTTP Requests/sec | `rate(nginx_http_requests_total[1m])` |
| Active Connections | `nginx_connections_active` |
| Connection States | `nginx_connections_reading`, `nginx_connections_writing`, `nginx_connections_waiting` |
| Dropped Connections (5m) | `clamp_min(increase(nginx_connections_accepted[5m]) - increase(nginx_connections_handled[5m]), 0)` |

Для проверки отправил 300 запросов к GitLab небольшими группами по пять:

```bash
for i in $(seq 1 60); do
    for j in $(seq 1 5); do
        curl --cacert tls/ca.crt -s -o /dev/null \
          https://gitlab.lab.test/ &
    done
    wait
    sleep 1
done
```

![Собственный Dashboard nginx после нагрузки](screenshots/Screenshot%20From%202026-12-09%2009-38-11.png)

По графикам видно, что интенсивность запросов выросла примерно до 5,2 запроса/с, число активных соединений — с 3 до 8, а ожидающих соединений — с 2 до 7. После прекращения нагрузки количество соединений вернулось к исходному значению. Обе панели статуса показывали UP, разница между принятыми и обработанными соединениями оставалась нулевой. В статистику nginx также входят запросы мониторинга.

### Потенциальные алерты

Выбрал три метрики, на основе которых можно настроить оповещения:

| Метрика | Предлагаемое условие | Что обнаруживает и чем опасно |
| --- | --- | --- |
| `nginx_up` | `nginx_up == 0` в течение 30 с | Exporter не получает статистику nginx: возможна недоступность прокси или его endpoint мониторинга |
| `nginx_connections_active` | `> 50` в течение минуты | Необычно большое число активных соединений для локального стенда, возможная перегрузка и исчерпание ресурсов |
| Необработанные соединения (разница счётчиков `accepted` и `handled`) | `clamp_min(increase(nginx_connections_accepted[5m]) - increase(nginx_connections_handled[5m]), 0) > 0` | nginx принимает больше соединений, чем способен обработать; часть клиентов может не получить обслуживание |

Дополнительно при создании первого алерта следует учесть `up{job="nginx"} == 0`, чтобы обнаруживать недоступность самого Exporter. Порог 50 соединений — предварительный для моего стенда, его нужно уточнять по обычной нагрузке. Правила оповещений не разворачивал: по заданию необходимо обосновать выбор метрик.

Ограничение `stub_status`: он не показывает HTTP-коды ответов и время обработки запросов. Для мониторинга `429`, `403`, `502` или задержек нужно дополнительно анализировать access logs либо использовать другой источник метрик.

## Вывод

В ходе работы развернул GitLab CE и Grafana с единой авторизацией через Keycloak, настроил внешний nginx с TLS, ограничением административной зоны и rate limiting. Зарегистрировал постоянный Docker Runner и Kubernetes Runner с временными рабочими Pods, сравнил их поведение под нагрузкой. Реализовал HTTP-сервис, его тесты и Pipeline из пяти задач, который успешно собрал и опубликовал образ во встроенном Container Registry. Настроил мониторинг nginx через Prometheus и существующую Grafana и выбрал три метрики для потенциальных алертов.

Основные сложности возникли при настройке сети, доверия локальному CA и монтирования файлов в Docker Desktop. В результате удалось связать Docker Compose и Minikube, не отключая проверку TLS. Все практические эксперименты проводились на локальном стенде.

## Как запустить эту лабу

Ниже порядок развёртывания на чистом стенде. Понадобятся Docker Compose, Minikube, kubectl, Helm, Python 3 и OpenSSL. Команды выполняются из директории `lab5`.

### 1. Основные сервисы

Добавить локальные домены в `/etc/hosts` (см. часть 1), заполнить `.env` собственными случайными секретами вместо `change-me` и сгенерировать сертификаты:

```bash
cp .env.example .env
# заполнить .env перед запуском
bash generate_tls.sh
mkdir -p runner-static/certs
cp tls/ca.crt runner-static/certs/gitlab.lab.test.crt

docker compose config -q
docker compose up -d gitlab keycloak nginx grafana docker-builder nginx-exporter prometheus
```

Импортировать `tls/ca.crt` в доверенные CA браузера, дождаться готовности GitLab и войти через Keycloak под `developer`. Создать проект `devops-demo-service` и два Project Runner с тегами `static` и `dynamic`. Для нового стенда токены нужно получить заново. Если используются существующие volumes, не перегенерировать сертификаты и не менять секреты без соответствующей настройки сервисов.

### 2. Статический Runner

Ввести токен статического Runner без вывода на экран:

```bash
read -rsp 'Static runner token: ' RUNNER_TOKEN; echo

docker compose run --rm --no-deps runner-static register \
  --non-interactive --url https://gitlab.lab.test \
  --token "$RUNNER_TOKEN" \
  --tls-ca-file /etc/gitlab-runner/certs/gitlab.lab.test.crt \
  --executor docker --docker-image alpine:3.22 \
  --template-config /etc/gitlab-runner/config.template.toml
unset RUNNER_TOKEN

docker compose up -d runner-static
```

Проверить, что в локальном `runner-static/config.toml` сохранились `network_mode`, `extra_hosts` и оба volumes из шаблона, включая `lab5-builder-socket:/run/lab5-docker`.

### 3. Kubernetes Runner

Запустить профиль Minikube командой из части 3 (проверив, что адрес `172.22.0.50` свободен). Добавить зону из `runner-dynamic/lab-dns.conf` к существующему Corefile:

```bash
kubectl --context lab5 -n kube-system get configmap coredns -o json |
python3 -c '
import json, sys
from pathlib import Path
config = json.load(sys.stdin)
if "lab.test:53" not in config["data"]["Corefile"]:
    config["data"]["Corefile"] += "\n" + Path("runner-dynamic/lab-dns.conf").read_text()
print(json.dumps(config))
' | kubectl --context lab5 apply -f -

kubectl --context lab5 -n kube-system rollout restart deployment coredns
kubectl --context lab5 -n kube-system rollout status deployment coredns
kubectl --context lab5 create namespace gitlab-runner
kubectl --context lab5 -n gitlab-runner create secret generic gitlab-ca \
  --from-file=gitlab.lab.test.crt=tls/ca.crt

read -rsp 'Dynamic runner token: ' DYNAMIC_TOKEN; echo
printf '%s' "$DYNAMIC_TOKEN" | kubectl --context lab5 -n gitlab-runner \
  create secret generic dynamic-runner-token \
  --from-file=runner-token=/dev/stdin \
  --from-literal=runner-registration-token=
unset DYNAMIC_TOKEN

helm repo add gitlab https://charts.gitlab.io
helm repo update
CHART_VERSION=$(helm search repo gitlab/gitlab-runner --versions | \
  awk '$3 == "19.6.2" || $3 == "v19.6.2" {print $2; exit}')
test -n "$CHART_VERSION" && helm upgrade --install dynamic-runner gitlab/gitlab-runner \
  --kube-context lab5 --namespace gitlab-runner \
  --version "$CHART_VERSION" -f runner-dynamic/values.yaml
```

Проверить статус обоих Runner в GitLab. Загрузить содержимое `service/` (включая скрытые `.gitlab-ci.yml` и `.dockerignore`) в корень проекта GitLab и отправить коммит. Pipeline запустится автоматически. Мониторинг доступен в Grafana в папке Development Platform.

Для остановки стенда без удаления данных:

```bash
minikube stop -p lab5
docker compose stop
```
