# 04. Архитектура, контракты и технические решения

## 1. Стек и принципы

Модульный монолит Django (поддерживаемая версия), DRF, Django Templates/HTMX, Tailwind CSS, PostgreSQL, pgvector после появления векторного поиска, Three.js для 3D. Redis/Celery и S3-совместимое приватное хранилище — когда нужны фоновые задачи и файлы. Python, OpenCV, PaddleOCR или совместимый OCR, CLIP/SigLIP после проверки лицензии и производительности, Open3D/Trimesh для геометрии. Nginx/HTTPS на сервере; Docker Compose для разработки. Ruff, pytest/pytest-django, Playwright. Не требовать GPU для базового сайта. Версии выбирать на этапе E0 по совместимости и фиксировать lock-файлом. Frontend на React допустим только при согласованном решении команды.

```mermaid
flowchart TD
    U[Браузер / мобильный] --> W[Django / DRF]
    W --> D[(PostgreSQL / pgvector)]
    W --> S[(Приватные файлы)]
    W --> Q[Очередь Redis]
    Q --> A[Worker: OCR / embeddings / 3D]
    A --> D
    A --> S
    W --> P[Платёжный провайдер]
    P --> H[Webhook / сверка]
    H --> W
```

Серверный HTML для MVP; публичный каталог индексируется поисковиками. Поиск по фото и геометрии — асинхронные задачи. Использовать формы, CSRF, сессии для веба; токены API только если реально нужны внешние клиенты. Приватные и публичные файлы разделены. Не передавать приватный CAD во внешний AI без прав и согласия.

## 2. Предлагаемая структура репозитория

```text
agrodetail3d/
  AGENTS.md
  README.md
  PROJECT_STATUS.md
  docs/
  manage.py
  pyproject.toml
  .env.example
  .gitignore
  compose.yaml
  Dockerfile
  config/
    settings/{base,dev,test,prod}.py
    urls.py
    celery.py
  apps/
    accounts/      # users, organizations, memberships
    catalog/       # machine, part, attributes, compatibility
    marketplace/   # seller, workshop, equipment, offers, import
    files/         # private assets, validation, signed access
    search/        # tasks, OCR, embedding and ranking adapters
    cad/           # model versions, license, reviews
    rfq/           # requests, assignments, quotes, messages
    orders/        # snapshots, status machine, quality, disputes
    payments/      # provider adapter, webhook, ledger, refunds
    optimizer/     # feasibility and cost calculation
    audit/         # audit events, operational metrics
  templates/
  static/
  tests/{integration,e2e}/
  scripts/
```

Не создавать пустые приложения заранее: добавлять по этапам. Внутри модуля `models`, `services`, `selectors`, `views`, `serializers`, `permissions`, `tests`, `migrations` по мере необходимости. Доменные операции не помещать в шаблоны. Межмодульные действия — через сервисы и транзакции; не размазывать их по сигналам. ADR (architecture decision records) в `docs/adr/` для значимых решений.

## 3. Модель данных (логическая)

Все ключевые сущности имеют ID, timestamps; UUID для внешних приватных объектов, FK и индексы по запросам. Soft delete/archive для связанных с заказом данных; финансовые записи неизменяемы, корректировка отдельной записью. Схема уточняется миграциями, не создавать все таблицы одним PR.

| Сущность | Поля / ограничения |
|---|---|
| User | email unique, password hash, is_active, verified_at |
| Organization | legal_name, INN, type, region, status, public contacts; чувствительные реквизиты отдельно |
| Membership | user_id, organization_id, role, status; unique membership+role |
| Consent | user, policy version, purpose, timestamp |
| Category | parent_id, slug, name; запрет циклов |
| Manufacturer, MachineModel | normalized names; machine type; уникальность в пределах производителя |
| MachineInstance | customer/organization, machine_model, optional serial (private) |
| Part | manufacturer, part_no, normalized_no, category, name, risk_level, publication_state, source |
| PartAlias | part, text/alternate part number, kind, source; не смешивать аналог и синоним |
| AttributeDefinition | category, key, datatype, canonical unit, validation rules |
| PartAttribute | part, definition, numeric/text value, original unit/source; индекс по numeric_value |
| Compatibility | part, machine_model, serial range, status, evidence, reviewer; VERIFIED/UNKNOWN/INCOMPATIBLE |
| PartRelation | source_part, target_part, relation (analogue/supersedes), verification, evidence |
| FileAsset | owner, object_key, content_type, size, hash, visibility, scan status, purpose |
| PartImage | part, asset, rights/source, view label |
| SearchJob, SearchCandidate | owner, input refs, status, algorithm version, normalized signals, evidence, rank, duration, confirmed_part |
| Embedding | asset/part, model version, vector; отдельная размерность или индекс для каждой версии |
| Scan | asset, source (phone/professional), units, scale known, dimensions, descriptor status |
| CADModel, CADVersion | part, owner, description; version, file refs, license template, review state, hash, public preview |
| EngineeringReview | CADVersion or request, engineer, decision, evidence, scope, timestamp |
| QualityReport | order/sample, test conditions, measurements, pass/fail, engineer, file |
| Workshop, Equipment, Capability | organization, location, verified capabilities; technology, material, envelope, achievable tolerances, proof |
| ProductOffer | organization, part, seller_sku, price_minor, currency, stock, lead_time, updated_at, active; unique(org,sku) |
| ServiceOffer | workshop, technology, material, base/rate rules, constraints; price indicative until quote |
| ImportBatch, ImportRowError | uploader, hash, dry-run status, counts, row/column/code/message |
| Request | customer, machine, optional part, description, quantity, deadline, region, risk, status |
| RequestAttachment, Assignment | request, asset or invited organization/engineer, scope, assignment status |
| Quote, QuoteVersion | request, workshop, version, scope, amount, currency, lead_time, material, technology, shipping, acceptance, expires_at |
| Message | request/order, author, body, created_at, access scope |
| Order, OrderItem | customer, seller, origin (product/quote/license), state, delivery, total_minor, commission_minor, frozen snapshot; accepted quote unique |
| Reservation | order, offer, quantity, expires_at, state |
| Payment, PaymentEvent | order, provider, unique provider_id, idempotency key, amount, currency, state; event hash/ID, processed_at |
| LedgerEntry, Refund | payment, amount, type, currency, external reference, status; append-only |
| License | customer, order, CADVersion, terms snapshot, state; activated by confirmed payment |
| Dispute, Review | order, creator, reason, status; review only after completed order |
| AuditEvent | actor, action, object, timestamp, safe metadata (no secrets) |

### Constraints and integrity

- Part manufacturer+normalized article unique only where source/meaning confirms identity; preserve original spelling and identifiers. Use canonical units for dimensional filtering; unknown ≠ zero.
- Non-negative stock and amount; quantity >0; timestamps coherent; only published/verified offers visible; price stored as integer kopecks with RUB explicitly. `select_for_update` or atomic updates protect stock, quote acceptance and payment transitions.
- Licenses reference immutable CAD versions; refunds and revoked access handled by policy, without claiming copies already downloaded can be removed.
- Store source and license provenance for catalog/images/model; separate public preview and private manufacturing file.

## 4. State machines

| Object | Allowed transitions (simplified) |
|---|---|
| Request | DRAFT → SUBMITTED → TRIAGE → QUOTING → ACCEPTED → CLOSED; CANCELLED/EXPIRED with explicit reason before acceptance |
| QuoteVersion | DRAFT → SENT → ACCEPTED / REJECTED / EXPIRED / WITHDRAWN; accepted immutable |
| Order fulfillment | CREATED → WAIT_PAYMENT → PAID → ACCEPTED → IN_PROGRESS → QUALITY_CHECK (if required) → READY/SHIPPED → RECEIVED → COMPLETED; CANCELLED / DISPUTED according to policy |
| Payment | CREATED → PENDING → SUCCEEDED / FAILED / CANCELLED; SUCCEEDED → REFUND_PENDING → REFUNDED (full MVP) |
| FileAsset | UPLOADED → QUARANTINED → VALIDATED → READY or REJECTED; no public access before validation |
| CADVersion | DRAFT → IN_REVIEW → VERIFIED / REJECTED; ARCHIVED; separately physical test NOT_TESTED/PASSED/FAILED |
| SearchJob | QUEUED → RUNNING → SUCCEEDED / FAILED / EXPIRED; timeout and retry policy |

Each transition has allowed actor, preconditions, audit record, transaction. Payment/fulfillment states are separate; failed payment cannot start manufacturing. Dispute does not silently rewrite payment. Use explicit domain exceptions and HTTP 409 on conflicting transitions. Stock reservation expiry must not race with successful payment; reconcile and refund/manual handling if stock cannot be allocated. Avoid automatic release while provider reports a pending payment without defined policy.

## 5. API contracts

Prefix `/api/v1/`. Standard pagination `{count,next,previous,results}`; error `{code,message,field_errors,request_id}`. HTTP 400 validation, 401 auth, 403 or 404 inaccessible object, 409 conflict, 429 rate-limit, 503 temporary dependency failure. Server controls permissions and amounts. Document with OpenAPI. Examples below are specifications, not existing endpoints.

| Method/path | Action / permissions |
|---|---|
| POST `/auth/register`, `/auth/login` | Account flows; CSRF for browser session |
| GET `/parts?query=&machine=&category=&page=` | Public published catalog |
| GET `/parts/{id}/`, `/parts/{id}/offers/` | Part and active offers |
| POST `/search/text/` | Text+context; returns candidates or async job |
| POST `/search/image/`, `/search/geometry/` | File IDs, machine/context; 202 with job ID |
| GET `/search/jobs/{id}/` | Owner only; status and candidate results |
| POST `/search/jobs/{id}/confirm/` | Confirm selected candidate; not certification |
| POST `/files/` | Upload with purpose, validation, owner |
| GET `/files/{id}/download/` | Authorized or public derivative; not raw object key |
| GET `/workshops/` | Public verified profiles |
| POST `/seller/imports/` | Import dry-run, owned organization |
| POST `/seller/imports/{id}/commit/` | Confirm batch; idempotent |
| POST `/requests/`, GET `/requests/{id}/` | Create and view authorized requests |
| POST `/requests/{id}/submit/` | Validate required inputs, submit |
| POST `/requests/{id}/assignments/` | Moderator/service routing |
| GET/POST `/requests/{id}/quotes/` | Visible offers / assigned workshop quote |
| POST `/quotes/{id}/accept/` | Owner, active version; atomic order creation |
| POST `/requests/{id}/messages/` | Authorized participants |
| POST `/orders/` | Product or license checkout; backend snapshots price |
| GET `/orders/{id}/` | Client/seller with object-level permissions |
| POST `/orders/{id}/transition/` | Allowed action with role and state validation |
| POST `/orders/{id}/payments/` | Customer; idempotent creation |
| POST `/payments/webhook/{provider}/` | Provider-specific validation and server-side verification |
| POST `/payments/{id}/refund/` | Authorized staff; full refund MVP |
| GET `/licenses/{id}/download/` | Owner, active license; file version fixed |

Example search job result:

```json
{
  "job_id": "uuid",
  "status": "SUCCEEDED",
  "algorithm_version": "hybrid-v1",
  "decision": "NEEDS_CONFIRMATION",
  "candidates": [
    {"part_id": "uuid", "score": 0.82, "compatibility": "UNKNOWN", "reasons": ["Похожая форма"], "missing_fields": ["Диаметр"]}
  ]
}
```

Score — показатель сходства, не вероятность, пока не выполнена калибровка. Пример создания платежа: POST order endpoint с `Idempotency-Key`, сервер читает фиксированную сумму заказа, возвращает payment_id, status и redirect_url провайдера. Клиент не передаёт доверенную сумму. При конфликте ключа и тела — 409.

## 6. AI и геометрия

### Текст / OCR / фото

1. Нормализовать артикулы (регистр, пробелы, дефисы), искать точное совпадение с производителем/контекстом. Индексы для exact match; PostgreSQL FTS/pg_trgm для текста.
2. При наличии фото проверить качество, ориентацию, EXIF удалить, получить OCR-кандидаты и embedding; по нескольким ракурсам объединить результаты (начать с max/mean после эксперимента). Не полагаться на название, придуманные языковой моделью.
3. Извлечь Top-N кандидатов из разных каналов; объединить ID, оценить сигналы на сопоставимой шкале (или reciprocal rank fusion до калибровки). Отфильтровать доказанную несовместимость и несовпадение известных критичных размеров.
4. Начальные веса: фото 0,35; текст/OCR 0,30; геометрия 0,20; контекст 0,15. При отсутствующем канале нормировать по доступным сигналам: S_i = sum(w_j*s_ij)/sum(w_j). Не повышать достоверность из-за отсутствия данных. Отсутствие сигнала кандидата ≠ доказанное совпадение; учитывать coverage и отдельно помечать unknown. Пороги и weights на validation set.
5. Выдать максимум 5 кандидатов с причинами, различиями и нужными замерами. Отказ при низком score/малой разнице лидеров/неизвестной совместимости. Утверждение точной детали — только по надёжным данным и подтверждению.
6. Сохранить версию индекса/модели/алгоритма и решение пользователя. Кешировать embeddings каталога, CPU baseline; отдельная очередь тяжёлых задач. Не отправлять фото за пределы согласованной инфраструктуры.

### 3D

- Поддержка STL/OBJ/PLY; STEP/PDF хранятся, STEP-preview генерировать из доверенного конвертера при наличии. OBJ/MTL не должны разрешать чтение внешних путей или сетевые загрузки.
- Проверить размер, конечность координат, количество элементов, единицы; STL без единиц — запросить масштаб; bounding box и физические размеры только при известной единице.
- Привести сетку/облако к умеренному числу точек, оценить форму через дескрипторы (например, глобальная статистика/FPFH aggregation или multiview renders), отдельно сравнить размеры и ориентацию. Для первых 20 CAD допускается линейный поиск. Регистрация/ICP — опциональная проверка shortlist, не универсальное совпадение.
- Изображение/скан повреждённой детали не является точной номинальной моделью. Инженер восстанавливает недостающую геометрию по замерам, сопряжениям и документации; фиксирует допуски/материал и проверку.

## 7. Оптимизатор и маршрутизация

Для каждого пути (готовый оригинал, аналог, лицензия + изготовление, ремонт, изготовление с проектированием) собрать полную цену и срок: C = P + D + M + L*T, где P — изделие и требуемые услуги проектирования/лицензии, D — доставка, M — установка, L — потери за час, T — часы до возобновления работы. Не дублировать стоимость или этапы; учитывать последовательно необходимые шаги. Если поля неизвестны, показать неполную оценку/диапазон, не подставлять нули незаметно. Сортировка по цене, сроку и полной стоимости. Рекомендация только если feasibility=ELIGIBLE; REVIEW/UNKNOWN требуют инженерного подтверждения; BLOCKED исключён. Не обещать срок без предложения или актуального остатка.

Мастерская: фильтрация по технологии, материалу, габаритам, допускам, региону, квалификации и возможности выполнить к сроку. Затем сортировка по сроку, цене, расстоянию (если достоверно), качеству. Первые назначения допускается вручную с записью причины; не рассылать приватные файлы всем поставщикам. Логировать версии правил для эксперимента.

## 8. Платёжная архитектура

Интерфейс `PaymentProvider`: create_payment(order, key), get_payment(provider_id), refund(payment, key), parse_notification(payload, headers), reconciliation. FakeProvider только dev/test/demo. Реальный адаптер после проверки текущей документации и договора (например, ЮKassa для платформ). Создавать payment pending до запроса, повторять с прежним ключом при неопределённом исходе; не создавать новый платёж вслепую. Webhook: validate according to provider, fetch status from trusted API if needed, verify order/amount/currency, event deduplication, atomic state update, audit. Redirect страницы показывает pending до подтверждения. Проверять итоговую сверку. Продавцам — payout/сплит по договору; не хранить деньги на собственном «кошельке». Чеки и возвраты соответствуют согласованной агентской модели и применимым нормам. Боевой режим по умолчанию выключен.

## 9. Защита и эксплуатация

Threat model: доступ к чужим заявкам, IDOR, подмена суммы, повтор webhook, malicious upload, SSRF, XSS, CSRF, SQL injection, brute force, утечка ключей/CAD, DoS тяжёлыми файлами. Контрмеры: server-side auth, scoped querysets, CSRF, rate limit, HTTPS, secure cookies, host/redirect allowlist, escaping, ORM, secrets env, validation MIME+signature, quarantine and resource/time limits, private object storage, audit and backups. Запрет загрузки/исполнения произвольного кода из файлов. Удалять ненужные EXIF, ограничить сроки хранения и права доступа; согласие на обучение отдельно. Поставить мониторинг ошибок, health/readiness, журнал платежей и тревоги по очередям, месту на диске, failed jobs. Ежедневное резервирование и проверка восстановления. Хостинг/локализация персональных данных — РФ для российского пилота после юридической проверки. Согласовать 152-ФЗ, 54-ФЗ, применимость закона 289-ФЗ и технических регламентов. Не считать этот документ юридическим заключением.
