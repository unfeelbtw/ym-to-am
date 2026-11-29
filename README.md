# Yandex Music to Apple Music transfer

Скрипт на Python для переноса лайкнутых треков («Мне нравится») и плейлистов из Яндекс Музыки в Apple Music.

Работает напрямую через токены веб-плеера `music.apple.com` — платный аккаунт Apple Developer ($99/год) или сторонние сервисы с лимитами на количество песен не нужны.

## Особенности реализации

- **Плейлист «Favourite Songs» на iPhone**: начиная с iOS 17.1, Apple разделила старые оценки (`/v1/me/ratings/songs`) и новый список избранного (`/v1/me/favorites`). Скрипт отправляет лайки через `/v1/me/favorites` в порядке от старых к новым, чтобы треки синхронизировались со стандартным плейлистом `Favourite Songs ★` на iPhone в том же порядке, что и в Яндексе.
- **Обход лимита `429 Too Many Requests`**: если при поиске в каталоге передавать `Media-User-Token`, сервер Apple быстро упирается в личный лимит (~120 поисковых запросов в час). Поэтому поиск идёт без пользовательского токена и чередует три разных пула (`amp-api-edge.music.apple.com`, `itunes.apple.com/search` и `amp-api.music.apple.com`), а `Media-User-Token` используется только при добавлении треков в медиатеку.
- **Матчинг и фильтрация**: сравнивает название, версию трека, исполнителей, длительность и год. Отсекает караоке, каверы, ремиксы и live-версии, если их не было в оригинале. Для зарубежных регионов Apple Music (`tr`, `us` и т.д.) учитывает транслитерацию русских артистов (`Кино` -> `Kino`, `Скриптонит` -> `Skryptonite`).
- **Локальный кэш (`migration_state.db`)**: весь прогресс пишется в SQLite. Если остановить скрипт (`Ctrl+C`) и запустить заново, уже найденные и добавленные треки повторно обрабатываться не будут.
- **CSV-отчёты**: по завершении в папке `reports/` сохраняются `migration_full_report.csv` и список ненайденных треков `unmatched_tracks.csv`.

## Установка

```powershell
git clone https://github.com/YOUR_USERNAME/yandexapple.git
cd yandexapple

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

На macOS / Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Где взять токены

Откройте `.env` и заполните три переменные:

1. **`YANDEX_MUSIC_TOKEN`**
   Проще всего вытащить через браузерное расширение [Yandex Music Token](https://chromewebstore.google.com/detail/yandex-music-token/lcbjeookjibfhjjopieifgjnhlegmkib) (токен начинается с `y0_...`).

2. **`APPLE_BEARER_TOKEN` и `APPLE_MEDIA_USER_TOKEN`**
   - Откройте в браузере [music.apple.com](https://music.apple.com) и войдите в аккаунт.
   - Нажмите `F12` -> вкладка **Network** -> фильтр **Fetch/XHR**.
   - Перейдите в любой раздел плеера и выберите любой запрос к `amp-api.music.apple.com` (или `amp-api-edge.music.apple.com`).
   - Из раздела **Request Headers** скопируйте:
     - `Authorization` (начинается с `Bearer eyJ...`) -> в `APPLE_BEARER_TOKEN`
     - `Media-User-Token` -> в `APPLE_MEDIA_USER_TOKEN`

## Запуск

Проверить, что токены рабочие:
```bash
python main.py --check-auth
```

Запустить перенос:
```bash
python main.py
```

### Флаги запуска

- `--mode all` / `--mode likes` / `--mode playlists` — выбрать, что именно переносить (всё, только лайки или только плейлисты).
- `--dry-run` — только найти треки в каталоге Apple Music и собрать CSV-отчёты без изменения медиатеки.
- `--no-likes-playlist` — добавлять лайки только в `Favourite Songs` и медиатеку, не создавая отдельный плейлист «Любимое из Яндекс Музыки».
- `--no-library` — создать только плейлист «Любимое из Яндекс Музыки», не добавляя треки в общую медиатеку.
- `--include-ambiguous` — добавлять также сомнительные совпадения (`AMBIGUOUS`, со скором 55–75).
- `--rematch` — повторно прогнать поиск для треков, которые в прошлый раз не нашлись.

## Лицензия

MIT
