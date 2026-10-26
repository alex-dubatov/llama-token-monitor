# llama-token-monitor

Сбор и визуализация использования токенов и KV-кэша llama.cpp под управлением
llama-swap на этой машине.

- **Бэкенд** — Python (FastAPI + SQLite). Парсит `journalctl -u llama-swap`,
  извлекает метрики на уровне запроса (задачи llama.cpp), пишет в БД, отдаёт
  read-only API.
- **Фронтенд** — React (Vite), тёмный дашборд: карточки токенов, графики,
  разбивка по моделям, журнал жизненного цикла моделей.
- **Хранение** — всё собранные данные живут в собственной БД монитора
  `data/monitor.db` (не в БД gpuwatch) и **никогда не удаляются**: бэкилл при
  первом старте закрывает весь доступный журнал (`LTM_BACKFILL_HOURS=0`),
  дальше сборщик только дописывает. Поэтому в окне выбора можно смотреть
  10/14/21/28/31 день и «all time» (всё время).

## Что собирается (источник — логи llama.cpp в journald)

| Метрика | Откуда в логе |
|---|---|
| Входные токены, всего (`prompt_total_est`) | `prompt processing` прогресс-строки: `n_tokens / progress` |
| Входные токены, новые (`prompt_new_tokens`) | `prompt eval time = X ms / N tokens` → N = `n_prompt_processed` (хвост, пере-процессированный; при cache hit мало) |
| Из кэша (`prompt_cached` / `cache_hit_ratio`) | `selected slot by LCP similarity, f_sim_best = F` → доля запроса, уже присутствовавшая в KV-кэше слота; `LRU` = 0 |
| Выходные токены (`gen_tokens`) | финальная `eval time = X ms / N tokens` → N = `n_gen` (суммарно за задачу) |
| Скорость генерации (live) | живые сэмплы `tg = ... t/s` / `tg_3s` → таблица `gen_samples` |
| Скорость prefill | `prompt_new_tokens / prompt_ms` |
| Draft-модель | `draft: accepted ... / mean accepted length ...` |
| CUDA-графы | `graphs reused` (повторное использование графов — НЕ про prompt-кэш) |
| Жизненный цикл моделей | `Executing start command`, `model loaded`, TTL-выгрузка, exit-коды |
| KV-кэш события | `alloc: making room ... removing oldest entry`, `skipping` (превышение лимита) |
| Ошибки | `send_error: task id = N, error: ...`, exit-коды процессов |

Семантика полей сверена с исходниками этого билда
(`llama.cpp/tools/server/server-context.cpp`, `server-task.cpp`):
`prompt eval N` — только новый хвост; финальный `eval time N` — всего сгенерировано;
`f_sim_best = lcp_length / task_tokens` — реальный сигнал cache hit;
`graphs reused` — переиспользование CUDA-графов, не prompt-кэш.

## Запуск

### Постоянно (как развёрнуто на риге)

Две systemd **user**-службы (linger включён, работают после выlogina):

```bash
systemctl --user status llama-token-monitor.service            # API + дашборд, 0.0.0.0:8123
systemctl --user status llama-token-monitor-collector.service  # journalctl -> SQLite, live-follow
```

- Файлы юнитов: `~/.config/systemd/user/llama-token-monitor*.service`.
- `LTM_HOST=0.0.0.0` — чтобы дашборд был достижим с ноутбука через Caddy
  (см. ниже). API GET-only, секретов не отдаёт.
- Сборщик переживает смерть journalctl и «уехавший вперёд» курсор: если
  `last_ts` оказался новее последнего записи журнала (сдвиг часов),
  он перезацепляет `--since` к максимуму журнала, а duple-по-времени и
  upsert по (model, process_start_ts, task) не дают дублей.
- Живость (`/api/status` → `collector_alive`) меряется по `collector_heartbeat`
  в таблице `meta`: метка обновляется на каждом тике цикла (не чаще
  `LTM_HEARTBEAT_SEC` = 15 с) независимо от того, есть ли что записывать —
  иначе на тихом журнале (час без инференса) дашборд считал бы живого
  сборщика мёртвым.
- Сторож зависаний: если journalctl жив, но не отдаёт строк дольше
  `LTM_STALL_SEC` (300 с), при том что в журнале есть более свежие записи,
  сборщик считает journalctl зависшим и перезацепляет follow с курсора.

Доступ с ноутбука (Windows, Caddy на `C:\Users\Alexander\tools\caddy`):

```
http://127.0.0.1:18123        # -> http://192.168.0.110:8123 (Caddyfile.generated, site http://:18123)
```

### Вручную (dev / отладка)

```bash
cd /home/alexander/src/llama-token-monitor
VENV=/home/alexander/.hermes/installs/ceaeaf8cf8ab1ea1/environments/702e319eb0944d3a8beda75e6b2a2a3c/venv/bin/python

# 1. сборщик: бэкилл 24ч + live-follow (каждые 5с flush, переживает смерть journalctl)
$VENV backend/collector.py            # или --once (слив без follow), --no-backfill

# 2. API + фронтенд (сборка frontend/dist отдаётся с того же порта)
$VENV backend/server.py               # LTM_HOST (по умолч. 127.0.0.1), LTM_PORT=8123, LTM_DB, LTM_SWAP_KEY
```

Фронтенд отдельно (dev, с прокси `/api` → :8123):

```bash
cd frontend && npm run dev            # http://127.0.0.1:5173
npm run build                         # production → frontend/dist
```

## API (GET-only, CORS открыт)

| Эндпоинт | Что |
|---|---|
| `/api/health` | пинг |
| `/api/status` | живость сборщика (heartbeat), размеры БД |
| `/api/summary?hours=24[&model=]` | агрегаты: запросы, токены (весь/новый/кэш/выход), скорости, по моделям, cache hit rate. `hours=0` — всё время |
| `/api/timeseries?hours=24&interval=60` | бакеты: токены, запросы, prefill/gen t/s (итог + live `tg_3s`), draft. `hours=0` — всё время (бакеты от первого до последнего с данными) |
| `/api/tasks?hours=24&limit=200` | построчные задачи со всеми полями |
| `/api/model-events`, `/api/cache-events`, `/api/errors` | события |
| `/api/models-known`, `/api/live-models` | реестр моделей / текущий статус из llama-swap :8080 |

У всех оконных эндпоинтов `hours` принимает 0 (всё время) до 24×366.
Дашборд: селектор окна 1h/6h/1d/3d/7d/10d/14d/21d/28d/31d/all time;
размер бакета графиков масштабируется (60 с ≤ 1d, 300 с ≤ 7d, 3600 с выше),
у длинных окон ось X подписана датами.

## Проверки

```bash
$VENV backend/test_parser.py /tmp/llamaswap-sample.log   # парсер на реальном дамп-журнале
$VENV backend/test_api.py                                # smoke всех API-эндпоинтов (сервер должен быть запущен)
```

Проверено на 12ч реальном журнале: 360 задач, 94.4% строк распознано,
суммы prompt/gen/кэш заполнены, LCP-соотношения привязаны к задачам
(строки выбора слота идут с `task -1`, реальный id приходит на следующей
`launch_slot_` — парер держит pending на слот).

## Файлы

```
backend/llama_log_parser.py   парсер journalctl → структурированные метрики
backend/collector.py          journalctl -f → SQLite (бэкилл всего журнала + follow)
backend/server.py             FastAPI + отдача frontend/dist
backend/test_parser.py        проверка парсера по дамп-журналу
backend/test_api.py           smoke всех эндпоинтов
frontend/                     React-дашборд (Vite): src/App.jsx, Chart.jsx, api.js, format.js
data/monitor.db               SQLite (tasks, gen_samples, model/cache/swap events, errors) — собственная БД, данные не удаляются
```
