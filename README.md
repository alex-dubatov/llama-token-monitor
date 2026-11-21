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
| Входные токены, всё (`prompt_total_est`) | `release: ... stop processing: n_tokens = L` минус n_gen: в момент release промпт слота = кэш-префикс + новые + сгенерированные, поэтому полный промпт = `L - n_gen` |
| Входные токены, новые (`prompt_new_tokens`) | `prompt eval time = X ms / N tokens` → N = `n_prompt_processed` (только новый хвост; при cache hit мало) |
| Из кэша (`cache_hit_tokens_est` / `cache_hit_ratio`) | `prompt_total_est - prompt_new_tokens` — та же семантика, что у `prompt_tokens_cached_total` в llama.cpp. Отдельно хранится `cache_hit_ratio` = `f_sim_best` (доля LCP из `selected slot by LCP similarity`), это независимый сигнал, а не источник цифры для карточки |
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

## Prompt total = prompt new + from cache

В llama.cpp это тождество выполняется по определению: `prompt_tokens_total`
(«Number of prompt tokens processed, excluding cached tokens») и
`prompt_tokens_cached_total` — две половины одного промпта, их сумма и есть
полный промпт запроса. В ответе это поля `timings.prompt_n` / `timings.cache_n`.

Дашборд раньше это тождество ломал, потому что «Prompt total» брался из
прогресс-строки как `n_tokens / progress`, а `progress` в llama.cpp считается
как `(n_past + processed) / task_tokens`, т.е. уже включает кэш-префикс.
Значит `n_tokens / progress` = `total * processed / (n_past + processed)` —
при cache hit это ~новые токены, а не весь промпт. Плюс прогресс-строки вообще
печатаются только когда prefill уже идёт > 3 с, и `progress` в них с двумя
знаками. В итоге «Prompt total» ≈ «Prompt new» (замер по БД: отношение 0.999),
а «From cache» = `f_sim_best * prompt_total_est`, т.е. доля, умноженная на
занижённый итог — цифры в трёх карточках были из разных оценок и не сходились.

Сейчас «Prompt total» берётся из строки release: `stop processing: n_tokens = L`
печатает `slot.prompt.n_tokens()`, а там кэш-префикс + новые + сгенерированные,
поэтому `prompt_total = L - n_gen`, `cached = prompt_total - new`. Перекрёстная
проверка по логу: `f_sim_best * (L - n_gen)` совпадает с `L - n_gen - new`
с точностью до процентов. Для задач без release-строки (процесс убили) —
фолбэк `new / (1 - f_sim_best)`.

Историчные строки чинятся одноразово: `backend/migrate_totals.py`
(`--dry-run` для проверки) — после неё «Prompt total» вырос с 126 M до 3.32 B
токенов, hit rate 96.3%.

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
| `/api/idle?hours=24&min_s=60` | окна, когда не работал ни один слот (пунктир на графиках), `{from,to,seconds,kind}` |
| `/api/strata/summary?window=1d\|7d\|all` | Strata: токены, средний decode, prefill, hit-rate, число запросов, занятость слотов |
| `/api/strata/series?window=…[&interval=]` | Strata: таймсерия (0/1/2 слота, tok/s, токены, запросы) |
| `/api/strata/idle?window=…&min_s=60` | Strata: окна простоя и «нет данных» |
| `/api/strata/status`, `/api/strata/live` | живость коллектора, доступность источника, live-снимок `/metrics` |

Все `/api/strata/*` принимают и `window=1h\|6h\|1d\|3d\|7d\|14d\|30d\|all`, и `hours=N`
(дашборд передаёт `hours`, чтобы окно было тем же, что у llama-swap).

У всех оконных эндпоинтов `hours` принимает 0 (всё время) до 24×366.
Дашборд: селектор окна 1h/6h/1d/3d/7d/10d/14d/21d/28d/31d/all time;
размер бакета графиков масштабируется (60 с ≤ 1d, 300 с ≤ 7d, 3600 с выше),
у длинных окон ось X подписана датами.

## Простои на оси X (пунктир)

Требование заказчика: на всех графиках времени окна, где работы не было,
рисуются **пунктиром по оси X** — не заливкой.

- Порог настраивается в шапке (`простой ≥ N с`, по умолчанию 60 с),
  значение хранится в `localStorage` (`ltm.idleMin`) и передаётся в API как `min_s`.
  Окна короче порога не показываются.
- У пунктира есть подпись в легенде («простой») и тултип с длительностью
  (`<title>` у SVG-линии: «простой 12 мин»).
- Ось X стала **временнóй**: домен расширяется до границ окон простоя.
  Раньше точки ставились по индексу бакета, и простой после последнего
  запроса (например, 4 суток) сжимался в точку нулевой ширины. При плотных
  данных (обычный случай) шаг точек тот же, что и раньше, — вид не меняется;
  меняется только растяжка разреженных участков, ради которых всё и делается.
- Окно на разрыве данных (`gap` в `events.jsonl`) рисуется другим цветом и
  подписано **«нет данных»** — это не простой: запросов там могли просто не
  записать.

## Второй источник: Strata

`llama-swap` (journald) остаётся как был; Strata собирается **параллельно**,
в отдельном потоке `collector.py` (своё SQLite-подключение, свой retry-цикл),
поэтому упавшая/выключенная Strata не может остановить сбор журнала.
Отключается `LTM_STRATA=0` (или `collector.py --no-strata`).

| Вход | Что берём |
|---|---|
| `~/.local/state/strata/events.jsonl` (user-сервис `strata-events`) | точные интервалы: `queued → admitted → reading → first_token → finished`; `type:"gap"` — потерянные записи |
| `GET http://127.0.0.1:8082/metrics` раз в 2 с | live-состояние, `totals`, токены последних 12 запросов (join по `request_id`) |
| `~/.local/state/strata/launch/*.engine.log` | **только сверка токенов**. В строках нет таймстампов, привязывать их ко времени нельзя — в API это поле `engine_log_reference` |

Коллектор:
- tail по `inode + offset`, курсор в `meta.strata_cursor`: перезапуск не
  теряет и не дублирует строки, при ротации файла переоткрывает с нуля;
  недописанная последняя строка не потребляется, пока не появится `\n`;
- при старте перечитывает хвост файла (256 КиБ) — чтобы запрос, начатый до
  перезапуска, не остался без `admitted`;
- запрос без `finished` **отбрасывается по таймауту** (`LTM_STRATA_REQ_TIMEOUT`,
  1800 с): нет длительности — нет строки, иначе убитый движок оставлял бы фантомы;
- при смене `instance_id` — новая строка в `strata_instances`; интервалы
  разных инстансов не склеиваются (счётчик `seq` начинается заново);
- если источник недоступен — ретраит, пишет `source unavailable` в
  `meta.strata_status`, **пустых запросов в БД не пишет**.

Таблицы (все миграции аддитивные, `CREATE ... IF NOT EXISTS` / `ADD COLUMN`):

| Таблица | Что |
|---|---|
| `strata_requests` | запрос: `request_id, instance_id, started_at, first_token_at, finished_at, duration_s, prompt_tokens, reused_tokens, gen_tokens, decode_tok_s, prefill_tok_s, hit_rate, outcome, complete` |
| `strata_instances` | старты движка: `instance_id`, первый/последний `seq`, `first_at/last_at` |
| `strata_gaps` | разрывы: `from_seq, to_seq, start_at, end_at` (NULL `start_at` = лог начался не с начала) |
| `strata_idle` | материализованные окна простоя (кэш для длинных окон; API считает свои, чтобы порог был точным) |
| `strata_metrics` | последний снимок `/metrics` |

Времена в БД — epoch **секунды** (как в `events.jsonl`), в API — миллисекунды
(как в остальном дашборде). Каждый ответ `/api/strata/{summary,series,idle}`
несёт `completeness` (`incomplete`, `gaps`, `coverage_from/to`, `note`):
если в окне были `gap`-события, данные помечены как неполные.

## Проверки

```bash
$VENV backend/test_parser.py /tmp/llamaswap-sample.log   # парсер на реальном дамп-журнале
$VENV backend/test_totals.py                             # инвариант new + cached == total на реальных строках
$VENV backend/test_api.py                                # smoke всех API-эндпоинтов (сервер должен быть запущен)

# pytest: парсер событий Strata, окна простоя, коллектор и API на фикстуре
$VENV -m pytest                    # backend/tests (нужны pytest + fastapi + httpx)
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
backend/test_totals.py        инвариант prompt total = new + cached
backend/migrate_totals.py     одноразовый пересчёт prompt_total_est в старой БД
backend/test_api.py           smoke всех эндпоинтов
backend/strata_core.py        чистая логика Strata: парсер событий, объединение интервалов, окна простоя
backend/strata_store.py       аддитивная схема + запросы (strata_requests/instances/gaps/idle/metrics)
backend/strata_collector.py   tail events.jsonl + опрос /metrics → SQLite (поток внутри collector.py)
backend/tests/                pytest: события, окна простоя, коллектор/API на фикстуре events.jsonl
frontend/                     React-дашборд (Vite): src/App.jsx, Chart.jsx, api.js, format.js
data/monitor.db               SQLite (tasks, gen_samples, model/cache/swap events, errors) — собственная БД, данные не удаляются
```
