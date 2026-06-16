# Полная инструкция по запуску ZI_RLM

Пошаговое руководство «с нуля до рабочего сайдкара в OpenWebUI». Если коротко:
поднять модели (эмбеддинги + генерация) → запустить сайдкар → импортировать
один Function-фильтр в OpenWebUI → загрузить документы → проверить. Концепцию
двух режимов (RAG и RLM) см. в [`RAG_vs_RLM.md`](RAG_vs_RLM.md).

---

## 0. Что понадобится

| Компонент | Зачем | Обязателен? |
| --- | --- | --- |
| **Python 3.10+** | сам сайдкар | да |
| **Модель эмбеддингов** | поиск (вектора). Рекомендуется `bge-m3` | да |
| **Генеративная модель** (chat) | ответы Deep/RLM/Compliance | да для `/deep`, `/srlm`, `/check` |
| **Ollama** *или* **OpenAI-совместимый эндпоинт** (llama.cpp, vLLM, и т.п.) | хостинг моделей | да (любой из) |
| **Docker** *или* **bubblewrap** (`bwrap`) | песочница для кода RLM (`/srlm`) | только для `/srlm` |
| **LibreOffice** (`soffice`) | извлечение `.doc/.rtf/.odt` | опционально |
| **Tesseract** / **EasyOCR+CUDA** | OCR для сканов-PDF | опционально |

> ⚠️ **Качество ответа упирается в генеративную модель.** Поиск (RAG) находит
> нужный фрагмент надёжно; ошибки в ответах на «можно ли X?» почти всегда — это
> слабая chat-модель, неверно прочитавшая найденный текст. Берите нормальную
> **instruct**-модель (официальный `-Instruct`/`-it` чекпоинт), а не
> roleplay/«uncensored» сборку. Подробно — в [`RAG_vs_RLM.md`](RAG_vs_RLM.md).

---

## 1. Запуск сайдкара

### Вариант A — скрипт `run_zi_rlm.sh` (рекомендуется)

Идемпотентный bootstrap: создаёт `.venv`, ставит зависимости, проверяет
окружение, спрашивает параметры (host/port, API-ключ, storage, эндпоинты LLM) и
запускает сервер. Повторный запуск безопасен — ответы сохраняются.

```bash
cd /путь/к/ZI_RLM
./run_zi_rlm.sh                 # первый запуск: задаст вопросы и поднимет сервер
```

Полезные флаги:

```bash
./run_zi_rlm.sh --check         # только проверить окружение, без запуска
./run_zi_rlm.sh --reconfigure   # заново задать все вопросы
./run_zi_rlm.sh --reinstall     # пересоздать .venv и переустановить зависимости
./run_zi_rlm.sh --yes           # без вопросов: сохранённые/дефолтные значения
./run_zi_rlm.sh --help
```

Параметры, заданные в скрипте, экспортируются как `ZI_RLM_*` и **имеют приоритет
над** `config.json`/админкой. Оставите поле пустым — этим параметром управляет
админка.

### Вариант B — вручную

```bash
cd /путь/к/ZI_RLM
python3 -m venv .venv && source .venv/bin/activate
pip install -r openwebui_zi_rlm_requirements.txt

# Запуск на 127.0.0.1:8766 (адрес/порт зашиты в точке входа):
python3 -m openwebui_zi_rlm
```

Чтобы выбрать **другой host/port** (например, доступ из Docker-контейнера
OpenWebUI), запускайте через uvicorn напрямую:

```bash
python3 -m uvicorn openwebui_zi_rlm.server:app --host 0.0.0.0 --port 8766
```

После старта:

- Админка: <http://127.0.0.1:8766/ui>
- Health: <http://127.0.0.1:8766/health>
- OpenAPI/Swagger: <http://127.0.0.1:8766/docs>

---

## 2. Настройка моделей

Сайдкару нужны **эмбеддинги** (для поиска) и **генерация** (для ответов). Каждый
блок независимо может указывать на Ollama или на OpenAI-совместимый `/v1`.

Настроить можно тремя способами (приоритет: env > `config.json` > `.env` >
дефолты):

1. **Админка** → `Настройки` (или Мастер): ввести провайдер/URL/модель, нажать
   `Обновить модели`, сохранить. Значения пишутся в `config.json`.
2. **Переменные окружения** `ZI_RLM_*` (перебивают `config.json`).
3. Скрипт `run_zi_rlm.sh` (он же экспортирует `ZI_RLM_*`).

### Пример 2a — всё на Ollama

```bash
ZI_RLM_OLLAMA_BASE_URL=http://127.0.0.1:11434
ZI_RLM_EMBEDDING_PROVIDER=ollama
ZI_RLM_EMBEDDING_MODEL=bge-m3
ZI_RLM_DEEP_GENERATION_PROVIDER=ollama
ZI_RLM_DEEP_GENERATION_MODEL=qwen2.5:14b-instruct
```

Не забудьте `ollama pull bge-m3` и `ollama pull qwen2.5:14b-instruct`.

### Пример 2b — OpenAI-совместимый (llama.cpp / vLLM)

```bash
# эмбеддинги
ZI_RLM_EMBEDDING_PROVIDER=openai
ZI_RLM_EMBEDDING_BASE_URL=http://127.0.0.1:8082/v1
ZI_RLM_EMBEDDING_MODEL=bge-m3
# генерация (Deep/RLM/Compliance)
ZI_RLM_DEEP_GENERATION_PROVIDER=openai
ZI_RLM_DEEP_GENERATION_BASE_URL=http://127.0.0.1:8081/v1
ZI_RLM_DEEP_GENERATION_MODEL=local-llama
# (опционально) отдельная модель именно для рекурсивного RLM:
# ZI_RLM_RLM_REPL_GENERATION_BASE_URL=http://127.0.0.1:8081/v1
# ZI_RLM_RLM_REPL_GENERATION_MODEL=local-llama
```

Если `rlm_repl_generation_*` не заданы, рекурсивный RLM (`/srlm`) использует
настройки `deep_generation_*`. То есть одной chat-модели хватает на все режимы.

Пример запуска модели в llama.cpp под OpenAI-совместимый сервер:

```bash
# генеративная chat-модель → порт 8081, alias local-llama
llama-server --model /models/Qwen2.5-14B-Instruct-Q5_K_M.gguf \
             --host 0.0.0.0 --port 8081 --alias local-llama \
             --ctx-size 16384 --gpu-layers all --flash-attn auto

# эмбеддинги bge-m3 → порт 8082, alias bge-m3
llama-server --model /models/bge-m3-Q8_0.gguf \
             --host 0.0.0.0 --port 8082 --alias bge-m3 \
             --embedding --pooling cls --gpu-layers all
```

---

## 3. Подключение фильтра в OpenWebUI

Интеграция — без патчей OpenWebUI, через одну Function.

1. **Admin Panel → Functions → Import**: загрузите
   `openwebui_functions/zi_rlm_filter.py` (или его JSON-двойник
   `zi_rlm_filter.openwebui.json`).
2. **Включите** функцию в списке Functions.
3. Сделайте видимой в чате: либо **Global** для `RLM Sidecar`, либо привяжите к
   нужным моделям (**Workspace → Models → <model> → Filters**).
4. Заполните **valves** (шестерёнка у функции):
   - `sidecar_url` — `http://127.0.0.1:8766` для нативной установки или
     `http://host.docker.internal:8766`, если OpenWebUI в Docker.
   - `api_key` — тот же ключ, что у сайдкара (нужен, если сайдкар доступен из
     Docker/сети). Должен совпадать с `ZI_RLM_API_KEY`/`api_key` сайдкара.
   - `sync_sidecar_admin_config` — оставьте включённым, чтобы поведение RAG
     управлялось из админки сайдкара.
5. **Отключите нативный OpenWebUI Knowledge** для этих моделей — иначе два слоя
   RAG складываются в одном промте (самая частая причола «модель игнорирует
   контекст»).

> В OpenWebUI 0.9.2 одного импорта мало: пункт меню в чате появляется, только
> если функция активна и либо Global, либо привязана к выбранной модели.

---

## 4. Загрузка данных

Три способа положить документы в индекс:

1. **Админка** (<http://127.0.0.1:8766/ui>) — перетащить файлы. Очередь
   (`В очередь`) или принудительный реиндекс (`Принудительно`). Статусы:
   `queued → extracting → vectorizing → indexed`.
2. **Локальные папки** — `Add path` в UI или
   `POST /indexes/{index_id}/documents/add-path`. Путь принимается, только если
   он внутри `allowed_source_roots` (иначе `403`). Задайте список в настройках
   или через `ZI_RLM_ALLOWED_SOURCE_ROOTS=/data/docs,/srv/contracts`.
3. **Вложения чата** — файлы, прикреплённые в чате OpenWebUI, фильтр сам шлёт в
   `/chat-attachments/index`. Они попадают в отдельный per-chat индекс
   `owui_chat_<chat_id>`, изолированный от основного корпуса.

Поддерживаются: `.txt .md .json .csv .log .htm .html .xml .doc .docx .odt .rtf
.pdf .msg .xls .xlsx .xlsm .xlsb`.

---

## 5. Проверка (smoke test)

```bash
# 1) сервер жив
curl -s http://127.0.0.1:8766/health | jq .

# 2) поиск (подставьте свой API-ключ и реальный запрос)
curl -s -H "X-API-Key: $ZI_RLM_API_KEY" -H "Content-Type: application/json" \
     -d '{"query":"что такое КСПД","top_k":5}' \
     http://127.0.0.1:8766/retrieve | jq '.results[0]'
```

Если `/health` отдаёт `status: ok`, а `/retrieve` возвращает осмысленный
`results[0]` — поиск работает. Дальше проверяйте генерацию из чата OpenWebUI.

---

## 6. Команды в чате OpenWebUI

| Команда | Что делает |
| --- | --- |
| (обычный вопрос) | Быстрый гибридный поиск, top-K кусков в промт. |
| `/deep <вопрос>` | Multi-pass Deep RAG (поиск → факты пачками → синтез). |
| `/srlm <вопрос>` | Рекурсивный RLM: модель пишет код в песочнице и опрашивает себя. |
| `/check <вопрос>` | Проверка вложений на соответствие НМД. |
| `/check index:IB <вопрос>` | То же, но с указанием индекса НМД `IB`. |

Для вопросов о допустимости/запрете («можно ли X?») **надёжнее `/deep` или
`/check`**, чем `/srlm` (см. [`RAG_vs_RLM.md`](RAG_vs_RLM.md)).

---

## 7. Песочница для RLM (`/srlm`)

Код, который пишет модель, исполняется **изолированно, без сети**:

- `rlm_repl_sandbox_backend = auto` (по умолчанию) — предпочитает Docker, при
  его недоступности падает на rootless **bubblewrap**.
- `docker` — один эфемерный контейнер `--network none` на итерацию. Нужен
  `docker pull python:3.12-slim` и пользователь в группе `docker`.
- `bwrap` — rootless-фолбэк, работает и из `.venv` (интерпретатор резолвится к
  системному python3 и бинд-монтируется в песочницу).

Если нет **ни** Docker, **ни** bwrap — `/srlm` вернёт `503`, остальной сайдкар
работает. Проверить окружение: `./run_zi_rlm.sh --check`.

---

## 8. Типичные проблемы

| Симптом | Причина | Решение |
| --- | --- | --- |
| `/retrieve` пуст при known-контенте | не задана модель эмбеддингов или несовпадение размерности | задать `embedding_model`; см. `/health/full` → `embedding_model_dimension.warnings`; принудительный реиндекс |
| 401/403 из фильтра OpenWebUI | `api_key` различается у фильтра и сайдкара | синхронизировать ключ, перезапустить функцию |
| `/analyze` или `/check` → 409 | генеративная модель не выбрана/отсутствует у провайдера | выбрать модель; для Ollama — `ollama pull`, для OpenAI-совм. — проверить `/v1/models` |
| `add-path` → 403 | путь вне `allowed_source_roots` | добавить родительскую папку в allowlist |
| Deep-job 410 после рестарта | async-джобы только в памяти | фильтр сам падает на синхронный `/analyze` |
| Двойной контекст в ответе | включён нативный Knowledge | отключить нативный Knowledge для этих моделей |
| `/srlm` → 503 | нет ни Docker, ни bwrap | установить `bubblewrap` или поднять Docker |
| Ответ на «можно ли X?» неверный | слабая chat-модель неверно читает найденный текст | поставить нормальную instruct-модель; использовать `/deep`/`/check` |
| Сканы-PDF дают пустой текст | `enable_ocr=false` | включить OCR, поставить Tesseract/EasyOCR, реиндекс |

---

## 9. Дальше

- Полная операционная документация: [`../OPENWEBUI_ZI_RLM.md`](../OPENWEBUI_ZI_RLM.md).
- Полный список ключей конфигурации: `openwebui_zi_rlm/config.py`.
- Чем RAG отличается от RLM и когда что выбирать: [`RAG_vs_RLM.md`](RAG_vs_RLM.md).
