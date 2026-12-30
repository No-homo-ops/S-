"""Lightweight UI translations: t(key, lang) for Russian / English."""
from __future__ import annotations

DEFAULT_LANGUAGE = "ru"
SUPPORTED_LANGUAGES = ("ru", "en")

_current_language = DEFAULT_LANGUAGE

_TRANSLATIONS: dict[str, dict[str, str]] = {
    "ru": {
        "app.title": "Sквиртл",
        "nav.home": "Главная",
        "nav.vk_library": "Моя музыка",
        "nav.discover": "Обзор",
        "nav.playlists": "Плейлисты",
        "nav.settings": "Настройки",
        "layout.title": "Раскладка интерфейса",
        "layout.islands": "Островковый",
        "layout.meridius_classic": "Классический (сайдбар)",
        "classic.nav.home": "Главная",
        "classic.nav.music": "Музыка",
        "classic.nav.discover": "Обзор",
        "classic.now_playing": "Сейчас играет",
        "classic.source.default": "Моя музыка",
        "classic.source.search": "Результаты поиска: {q}",
        "classic.guest": "Гость",
        "classic.guest_handle": "Войдите в VK",
        "classic.back": "Назад",
        "classic.forward": "Вперёд",
        "classic.menu": "Настройки",
        "classic.close_settings": "Закрыть настройки",
        "classic.collected": "Собрано алгоритмами",
        "classic.your_playlists": "Ваши плейлисты",
        "classic.tile.for_you": "Для вас",
        "classic.tile.discoveries": "Открытия",
        "classic.tile.day1": "Плейлист дня 1",
        "classic.tile.day2": "Плейлист дня 2",
        "classic.tile.week": "Плейлист недели",
        "classic.tile.subtitle": "Подборка для вас",
        "settings.title": "Настройки",
        "settings.subtitle": "Общие параметры, аккаунт VK, внешний вид и фон окна",
        "settings.tab.general": "Общие",
        "settings.tab.auth": "Авторизация",
        "settings.tab.appearance": "Внешний вид",
        "settings.general.title": "Общие",
        "settings.language": "Язык / Language",
        "settings.language.hint": "Язык интерфейса применяется сразу и сохраняется после перезапуска.",
        "language.ru": "Русский",
        "language.en": "English",
        "settings.autostart": "Запускать вместе с Windows",
        "settings.autostart.tooltip": "Автозапуск для текущего пользователя (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run)",
        "settings.autostart.note_on": "Включено: приложение будет запускаться свёрнутым в системный трей.",
        "settings.autostart.note_off": "Приложение будет запускаться при входе в Windows свёрнутым в системный трей.",
        "settings.autostart.error": "Не удалось изменить автозапуск. Проверьте права текущего пользователя.",
        "settings.appearance.title": "Внешний вид",
        "settings.appearance.hint": "Цветовая схема применяется сразу и сохраняется после перезапуска приложения.",
        "theme.vk_blue": "Ночной синий",
        "theme.obsidian_violet": "Чёрный с фиолетовым",
        "theme.deep_emerald": "Графит и изумруд",
        "theme.crimson_noir": "Уголь и рубин",
        "theme.amber_slate": "Тёмный сланец и янтарь",
        "background.title": "Фон окна (видео или GIF)",
        "background.hint": "Видео или GIF отображается за содержимым окна. Звук фонового видео отключён.",
        "background.choose": "Выбрать файл…",
        "background.reset": "Сбросить фон",
        "background.none": "Не выбран",
        "background.dimming": "Затемнение",
        "background.autopause": "Пауза при сворачивании / неактивном окне",
        "background.dialog_title": "Выбрать фон окна",
        "background.filter": "Видео и GIF (*.gif *.mp4 *.webm *.mkv *.mov)",
        "account.title": "Аккаунт VK",
        "account.offline": "Вход не выполнен",
        "account.connected": "Подключено",
        "account.guest_title": "Вход не выполнен",
        "account.guest_hint": (
            "Без входа в VK недоступны «Моя музыка» из аккаунта, плейлисты VK, персональные рекомендации Микса "
            "и получение свежих ссылок на треки VK. Локальные файлы и уже скачанные в кэш треки продолжают играть. "
            "Войдите через сайт или по токену в карточке «Авторизация» ниже."
        ),
        "account.go_login": "Перейти к авторизации",
        "account.refresh_library": "Обновить библиотеку",
        "account.logout": "Выйти из аккаунта",
        "account.logout_confirm": "Точно выйти? ({n})",
        "account.loading_profile": "id{uid} · загружаем профиль…",
        "account.expired": "Сессия истекла — войдите заново",
        "account.refresh_failed": "Не удалось обновить профиль",
        "auth.title": "Авторизация",
        "auth.browser_login": "Войти через сайт",
        "auth.browser_tooltip": "Открыть временное окно Chrome/Edge для входа на vk.ru",
        "auth.browser_hint": (
            "Откроется одно временное окно Chrome/Edge с отдельным профилем. Войдите на vk.ru — "
            "после входа окно закроется автоматически, а приложение подключится к аккаунту."
        ),
        "auth.browser_waiting": "Открываем временное окно Chrome/Edge для входа на vk.ru…",
        "auth.browser_cancel": "Отмена",
        "auth.browser_cancel_tooltip": "Остановить ожидание входа через сайт",
        "auth.token_sub": "Вход по токену",
        "auth.token_mask": "Токен (маска): —",
        "auth.token_mask_active": "Токен активной сессии (маска): ",
        "auth.token_mask_input": "Вводимый токен (маска): ",
        "auth.token_hint": (
            "Запасной способ: вставьте access token (VK access token) или полную ссылку после входа VK — "
            "токен извлечётся автоматически. Токен хранится только в Windows Credential Manager (keyring); "
            "полное значение никогда не отображается и не попадает в логи."
        ),
        "auth.token_placeholder": "Вставьте access token (VK access token) или полную ссылку после входа VK",
        "auth.show": "Показать",
        "auth.hide": "Скрыть",
        "auth.login": "Сохранить и войти",
        "auth.status.default": "Статус входа появится здесь. Проверка токена выполняется в фоне и не блокирует окно и музыку.",
        "auth.captcha_loading": "Загрузка картинки капчи…",
        "auth.captcha_hint": "Введите символы с картинки ниже — вход продолжится с введённым кодом.",
        "auth.captcha_placeholder": "Текст с картинки",
        "auth.captcha_submit": "Отправить капчу",
        "auth.captcha_open": "Открыть проверку VK в браузере",
        "cache.title": "Кэш и хранилище",
        "cache.path": "Папка кэша:",
        "cache.open": "Открыть папку",
        "cache.size": "Занято:",
        "cache.calculating": "Рассчитываем размер…",
        "cache.clear": "Очистить кэш",
        "cache.confirm": "Подтвердить очистку",
        "cache.refresh": "Обновить сведения",
        "cache.status_default": "При очистке сейчас играющий трек не удаляется.",
        "cache.not_connected": "Кэш-сервис не подключён (размер недоступен)",
        "cache.counting": "Подсчитываем занятое место в фоне…",
        "cache.failed": "Не удалось подсчитать размер кэша",
        "cache.of": " из ",
        "cache.cached_tracks": " · закэшировано аудиотреков: {n}",
        "tray.show": "Показать",
        "tray.play_pause": "Play / Pause",
        "tray.prev": "Предыдущий",
        "tray.next": "Следующий",
        "tray.quit": "Выход",
        "tray.tooltip": "Sквиртл",
        "player.play_pause": "Воспроизвести / Пауза",
        "player.equalizer": "Эквалайзер",
        "eq.title": "Эквалайзер",
        "eq.enabled": "Включён",
        "eq.reset": "Сброс",
        "eq.preset": "Пресет",
        "eq.preset.flat": "По умолчанию",
        "eq.preset.bass": "Бас",
        "eq.preset.rock": "Рок",
        "eq.preset.pop": "Поп",
        "eq.preset.vocal": "Вокал",
        "eq.preset.electronic": "Электроника",
        "eq.preset.jazz": "Джаз",
        "eq.preset.classical": "Классика",
        "eq.preset.custom": "Пользовательский",
        "eq.chip.flat": "Ровно",
        "eq.chip.vocal": "Голос",
        "eq.hz": "Гц",
        "eq.save_preset": "Сохранить",
        "eq.save.name_placeholder": "Название пресета",
        "eq.save.default_name": "Мой пресет",
        "eq.cancel": "Отмена",
        "eq.preset.delete": "Удалить",
        "player.repeat.off": "Повтор: выкл",
        "player.repeat.all": "Повтор: список",
        "player.repeat.one": "Повтор: один трек",
        "player.nothing_playing": "Ничего не играет",
        "player.choose_track": "Выберите трек для воспроизведения",
        "main.search_placeholder": "Поиск по трекам и исполнителям",
        "main.search_clear": "Очистить поиск",
        "main.my_music": "Моя музыка",
        "main.explore": "Обзор",
    },
    "en": {
        "app.title": "Sквиртл",
        "nav.home": "Home",
        "nav.vk_library": "My Music",
        "nav.discover": "Explore",
        "nav.playlists": "Playlists",
        "nav.settings": "Settings",
        "layout.title": "Interface layout",
        "layout.islands": "Islands",
        "layout.meridius_classic": "Classic (sidebar)",
        "classic.nav.home": "Home",
        "classic.nav.music": "Music",
        "classic.nav.discover": "Explore",
        "classic.now_playing": "Now playing",
        "classic.source.default": "My Music",
        "classic.source.search": "Search results: {q}",
        "classic.guest": "Guest",
        "classic.guest_handle": "Sign in to VK",
        "classic.back": "Back",
        "classic.forward": "Forward",
        "classic.menu": "Settings",
        "classic.close_settings": "Close settings",
        "classic.collected": "Collected by algorithms",
        "classic.your_playlists": "Your playlists",
        "classic.tile.for_you": "For you",
        "classic.tile.discoveries": "Discoveries",
        "classic.tile.day1": "Playlist of the day 1",
        "classic.tile.day2": "Playlist of the day 2",
        "classic.tile.week": "Playlist of the week",
        "classic.tile.subtitle": "Picked for you",
        "settings.title": "Settings",
        "settings.subtitle": "General options, VK account, appearance and window background",
        "settings.tab.general": "General",
        "settings.tab.auth": "Authorization",
        "settings.tab.appearance": "Appearance",
        "settings.general.title": "General",
        "settings.language": "Язык / Language",
        "settings.language.hint": "Interface language applies immediately and is saved across restarts.",
        "language.ru": "Русский",
        "language.en": "English",
        "settings.autostart": "Launch with Windows",
        "settings.autostart.tooltip": "Autostart for the current user (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run)",
        "settings.autostart.note_on": "Enabled: the app will start minimized to the system tray.",
        "settings.autostart.note_off": "The app will start minimized to the system tray when you sign in to Windows.",
        "settings.autostart.error": "Could not change autostart. Check your current-user permissions.",
        "settings.appearance.title": "Appearance",
        "settings.appearance.hint": "The color scheme applies immediately and is saved across restarts.",
        "theme.vk_blue": "Night Blue",
        "theme.obsidian_violet": "Obsidian Violet",
        "theme.deep_emerald": "Graphite & Emerald",
        "theme.crimson_noir": "Charcoal & Ruby",
        "theme.amber_slate": "Dark Slate & Amber",
        "background.title": "Window background (video or GIF)",
        "background.hint": "Video or GIF plays behind the window content. Background video audio is muted.",
        "background.choose": "Choose file…",
        "background.reset": "Reset background",
        "background.none": "Not selected",
        "background.dimming": "Dimming",
        "background.autopause": "Pause when minimized / inactive",
        "background.dialog_title": "Choose window background",
        "background.filter": "Video and GIF (*.gif *.mp4 *.webm *.mkv *.mov)",
        "account.title": "VK Account",
        "account.offline": "Not signed in",
        "account.connected": "Connected",
        "account.guest_title": "Not signed in",
        "account.guest_hint": (
            "Without VK sign-in, account My Music, VK playlists, personalized Mix recommendations and fresh VK track "
            "links are unavailable. Local files and already cached tracks keep playing. "
            "Sign in via the website or with a token in the Authorization card below."
        ),
        "account.go_login": "Go to authorization",
        "account.refresh_library": "Refresh library",
        "account.logout": "Sign out",
        "account.logout_confirm": "Sign out? ({n})",
        "account.loading_profile": "id{uid} · loading profile…",
        "account.expired": "Session expired — sign in again",
        "account.refresh_failed": "Could not refresh profile",
        "auth.title": "Authorization",
        "auth.browser_login": "Sign in via website",
        "auth.browser_tooltip": "Open a temporary Chrome/Edge window to sign in to vk.ru",
        "auth.browser_hint": (
            "A single temporary Chrome/Edge window with a separate profile will open. Sign in to vk.ru — "
            "the window closes automatically after sign-in and the app connects to your account."
        ),
        "auth.browser_waiting": "Opening a temporary Chrome/Edge window for vk.ru sign-in…",
        "auth.browser_cancel": "Cancel",
        "auth.browser_cancel_tooltip": "Stop waiting for website sign-in",
        "auth.token_sub": "Token sign-in",
        "auth.token_mask": "Token (masked): —",
        "auth.token_mask_active": "Active session token (masked): ",
        "auth.token_mask_input": "Entered token (masked): ",
        "auth.token_hint": (
            "Fallback: paste an access token (VK access token) or the full URL after VK sign-in — "
            "the token is extracted automatically. It is stored only in Windows Credential Manager (keyring); "
            "the full value is never displayed or logged."
        ),
        "auth.token_placeholder": "Paste access token (VK access token) or the full URL after VK sign-in",
        "auth.show": "Show",
        "auth.hide": "Hide",
        "auth.login": "Save and sign in",
        "auth.status.default": "Sign-in status will appear here. Token validation runs in the background and does not block the UI or music.",
        "auth.captcha_loading": "Loading captcha image…",
        "auth.captcha_hint": "Enter the characters from the image below — sign-in will continue with the entered code.",
        "auth.captcha_placeholder": "Captcha text",
        "auth.captcha_submit": "Submit captcha",
        "auth.captcha_open": "Open VK verification in browser",
        "cache.title": "Cache & storage",
        "cache.path": "Cache folder:",
        "cache.open": "Open folder",
        "cache.size": "Used:",
        "cache.calculating": "Calculating size…",
        "cache.clear": "Clear cache",
        "cache.confirm": "Confirm clearing",
        "cache.refresh": "Refresh info",
        "cache.status_default": "The currently playing track is not deleted during clearing.",
        "cache.not_connected": "Cache service is not connected (size unavailable)",
        "cache.counting": "Calculating used space in the background…",
        "cache.failed": "Could not calculate cache size",
        "cache.of": " of ",
        "cache.cached_tracks": " · cached audio tracks: {n}",
        "tray.show": "Show",
        "tray.play_pause": "Play / Pause",
        "tray.prev": "Previous",
        "tray.next": "Next",
        "tray.quit": "Quit",
        "tray.tooltip": "Sквиртл",
        "player.play_pause": "Play / Pause",
        "player.equalizer": "Equalizer",
        "eq.title": "Equalizer",
        "eq.enabled": "Enabled",
        "eq.reset": "Reset",
        "eq.preset": "Preset",
        "eq.preset.flat": "Flat",
        "eq.preset.bass": "Bass Boost",
        "eq.preset.rock": "Rock",
        "eq.preset.pop": "Pop",
        "eq.preset.vocal": "Vocal",
        "eq.preset.electronic": "Electronic",
        "eq.preset.jazz": "Jazz",
        "eq.preset.classical": "Classical",
        "eq.preset.custom": "Custom",
        "eq.chip.flat": "Flat",
        "eq.chip.vocal": "Vocal",
        "eq.hz": "Hz",
        "eq.save_preset": "Save",
        "eq.save.name_placeholder": "Preset name",
        "eq.save.default_name": "My preset",
        "eq.cancel": "Cancel",
        "eq.preset.delete": "Delete",
        "player.repeat.off": "Repeat: off",
        "player.repeat.all": "Repeat: all",
        "player.repeat.one": "Repeat: one",
        "player.nothing_playing": "Nothing playing",
        "player.choose_track": "Choose a track to play",
        "main.search_placeholder": "Search tracks and artists",
        "main.search_clear": "Clear search",
        "main.my_music": "My Music",
        "main.explore": "Explore",
    },
}


def normalize_language(lang: str | None) -> str:
    raw = str(lang or "").strip().lower()
    if raw.startswith("en"):
        return "en"
    if raw.startswith("ru"):
        return "ru"
    return DEFAULT_LANGUAGE


def set_language(lang: str | None) -> str:
    global _current_language
    _current_language = normalize_language(lang)
    return _current_language


def get_language() -> str:
    return _current_language


def t(key: str, lang: str | None = None) -> str:
    """Translate key into lang (or the active language); fallback to key."""
    resolved = normalize_language(lang) if lang is not None else _current_language
    table = _TRANSLATIONS.get(resolved) or _TRANSLATIONS[DEFAULT_LANGUAGE]
    if key in table:
        return table[key]
    fallback = _TRANSLATIONS[DEFAULT_LANGUAGE].get(key)
    return fallback if fallback is not None else key


def apply_language(app, lang: str | None) -> str:
    """Set active language and refresh every widget that exposes refresh_language()."""
    resolved = set_language(lang)
    if app is not None:
        try:
            widgets = list(app.allWidgets())
        except Exception:
            widgets = []
        for w in widgets:
            fn = getattr(w, "refresh_language", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
    return resolved
