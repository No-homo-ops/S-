# Sквиртл (VKMusicDesktop)

Личный десктопный музыкальный плеер для VK под **Windows 10/11 (x64)**.
Написан на Python с **PySide6**, воспроизведение — через **python-mpv** (`libmpv`),
кэширование и скачивание аудио — через **ffmpeg**, данные — в **SQLite** (`sqlite3`).

> Проект неофициальный, не связан с VK и предназначен для личного использования.
> Используйте его со своим аккаунтом и соблюдайте правила VK и авторские права.

## Возможности

- Два пресета раскладки интерфейса:
  - **Островковый** (`islands`) — плавающие островки навигации и плеера;
  - **Meridus beta** (`meridius_classic`) — левый сайдбар и полноширинная нижняя панель.
- Пять тёмных цветовых схем: «Ночной синий», «Чёрный с фиолетовым», «Графит и изумруд», «Уголь и рубин», «Тёмный сланец и янтарь».
- Русский и английский интерфейс (переключение на лету).
- Фоновое видео (`mp4`, `webm`, `mkv`, `mov`) или `GIF` с регулировкой затемнения от `0%` до `100%` с шагом `5%`.
- Волнистый ползунок прогресса и ползунок громкости в стиле **Material 3 Expressive**; вертикальная пилюля-бегунок и скруглённая дорожка.
- 10-полосный эквалайзер (`31 Гц … 16 кГц`, диапазон `±12 дБ`) с пресетами, пользовательскими наборами и графиком АЧХ; фильтры применяются через `mpv` (`af`).
- Разделы **«Моя музыка»**, плейлисты и альбомы VK (включая модальную карточку с треками, кнопками Play/Shuffle и добавлением в очередь).
- **VK Микс** с настройками настроения, знакомости и языка.
- Офлайн-кэш аудио и обложек; кэширование треков открытых плейлистов/альбомов в SQLite.
- Системный трей, глобальные медиа-клавиши, Windows SMTC (при наличии `winsdk`/`winrt`) и автозапуск Windows.

## Требования

- Windows 10/11 x64;
- Python **3.11+**;
- два внешних файла (в репозиторий не входят):
  - `libmpv-2.dll` — сборка `mpv-dev` x86_64 (или `mpv-2.dll`);
  - `ffmpeg.exe` — статическая сборка ffmpeg для Windows x64.

## Установка и запуск из исходников

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Если PowerShell блокирует активацию окружения, выполните один раз для текущего окна:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
```

Положите `libmpv-2.dll` и `ffmpeg.exe` в `resources\bin\` (рекомендуется — этот путь
используют сборочные скрипты) или в `bin\`. Приложение из исходников ищет их в `bin\`,
`resources\bin\`, рядом с исполняемым файлом и в `PATH` (см. `app\paths.py` и `bin\README.txt`).

Запуск:

```powershell
python run.py
```

Сборка/запуск без `libmpv` возможен с упрощённым fallback-плеером, но для полноценного
звука, эквалайзера и фонового видео нужны оба бинарника.

## Авторизация и хранение данных

- Вход VK выполняется в **«Настройки» → «Авторизация»**:
  - **«Войти через сайт»** открывает временное окно Chrome/Edge с отдельным профилем,
    получает сессию `.vk.ru` и обменивает её на веб-токен; окно закрывается, временный
    профиль удаляется;
  - **ручной токен**: можно вставить access token VK или полную ссылку после входа.
- Access token сохраняется только в **Windows Credential Manager** через `keyring`
  (сервис `vk-music-player`, запись `default`). В `config.json` и SQLite токен не пишется.
  Cookies/`remixsid` в файлах пользователя не сохраняются; в интерфейсе и логах секреты маскируются.
- Пользовательские данные установленной/собранной версии находятся в
  `%LOCALAPPDATA%\VKMusicDesktop`:
  - `config.json` — настройки интерфейса, темы, фона, громкости, раскладки;
  - `library.db` — SQLite (библиотека, плейлисты, история, состояние плеера, кэш профиля);
  - `cache\` — кэш аудио и обложек;
  - `logs\` — `app.log` и `faulthandler.log`.
- **Portable-режим**: если рядом с `VKMusicDesktop.exe` создать пустой файл `portable.flag`,
  данные будут храниться в `userdata\` рядом с EXE.
- При запуске из исходников (`python run.py`) данные хранятся в `userdata\` в корне проекта.
- Команда `python run.py --cleanup-userdata` удаляет сохранённый VK-токен из Windows
  Credential Manager (используется деинсталлятором); файлы `userdata\` и
  `%LOCALAPPDATA%\VKMusicDesktop` удаляются вручную или деинсталлятором.

## Сборка релиза и установщика

Установите зависимости разработки и положите `libmpv-2.dll` (или `mpv-2.dll`) и
`ffmpeg.exe` в `resources\bin\`:

```powershell
pip install -r requirements-dev.txt
powershell -ExecutionPolicy Bypass -File build_release.ps1
```

Скрипт `build_release.ps1`:

1. читает версию из `app\version.py` (сейчас `0.0.1 Beta`);
2. запускает PyInstaller с `VKMusicPlayer.spec` (`--onedir`, `--windowed`, имя `VKMusicDesktop`)
   и публикует portable-сборку в `releases\win-unpacked\VKMusicDesktop.exe`;
3. если найден `ISCC.exe` (Inno Setup 6), компилирует `installer\setup.iss` в
   `releases\VKMusicDesktop-Setup-<версия>.exe`.

Готовый установщик бета-версии лежит в `releases\VKMusicDesktop-Setup-0.0.1 Beta.exe`.

Если Inno Setup 6 не установлен, остаётся готовая portable-сборка; установщик можно собрать
после установки Inno Setup (`winget install JRSoftware.InnoSetup`) или вручную:

```powershell
ISCC.exe /DMyAppVersion="0.0.1 Beta" installer\setup.iss
```

`scripts\build_windows.ps1` — отдельный legacy-скрипт сборки в `dist\VKMusicDesktop\`
(основной способ сборки релиза — `build_release.ps1`).

## Структура проекта

```text
github_release/
├─ app/
│  ├─ main.py                 # точка входа, запуск QApplication/MainWindow
│  ├─ config.py, paths.py     # конфиг, пути данных и поиск бинарников
│  ├─ equalizer.py            # 10-полосный эквалайзер и af-цепочка mpv
│  ├─ integrations/           # медиа-клавиши Windows и SMTC
│  ├─ player/                 # MpvPlayer, очередь, NullPlayer fallback
│  ├─ services/               # воспроизведение, библиотека, кэш, загрузки, витрина
│  ├─ storage/                # SQLite, миграции, репозитории
│  ├─ ui/
│  │  ├─ main_window.py       # главное окно и обработчики
│  │  ├─ theme.py             # палитра/применение QSS
│  │  ├─ ui_themes.py         # 5 тем, шаблоны QSS и пресеты раскладки
│  │  ├─ ui_i18n.py           # переводы ru/en
│  │  ├─ ui_sliders.py        # Material 3 Expressive ползунки
│  │  ├─ ui_icons.py          # SVG-иконки в памяти (QSvgRenderer)
│  │  ├─ widgets/             # карточки, плеер-бар, настройки, эквалайзер, диалоги
│  │  └─ styles/
│  │     ├─ theme.qss         # основной шаблон QSS с токенами тем
│  │     └─ dark.qss          # статический fallback-стиль
│  └─ vk_client/              # VK API, авторизация, keyring, web-сессия
├─ assets/
│  ├─ app_icon.ico
│  └─ app_icon.png
├─ bin/
│  └─ README.txt              # куда положить libmpv-2.dll и ffmpeg.exe
├─ resources/bin/
│  └─ README.txt
├─ installer/setup.iss        # Inno Setup 6
├─ scripts/build_windows.ps1  # legacy-сборка PyInstaller
├─ tests/test_smoke.py
├─ run.py                     # запуск: python run.py
├─ requirements.txt
├─ requirements-dev.txt
├─ VKMusicPlayer.spec         # PyInstaller onedir/windowed
├─ build_release.ps1          # сборка portable + установщика
├─ .env.example               # необязательные переменные окружения
└─ .gitignore
```

## Примечание

Проект неофициальный и распространяется для личного использования. VK и связанные
обозначения принадлежат их правообладателям; приложение не содержит ключей или токенов
и не сохраняет чужие учётные данные. Не публикуйте свои `config.json`, `library.db`,
`userdata\`, `%LOCALAPPDATA%\VKMusicDesktop` и файлы `.env` с реальными значениями.
