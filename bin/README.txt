Бинарные зависимости в репозиторий не входят.

Перед запуском из исходников положите сюда:
  - libmpv-2.dll  — mpv-dev x86_64 (нужен python-mpv);
  - ffmpeg.exe    — статическая сборка ffmpeg для Windows x64.

Приложение ищет их в bin\ и resources\bin\ рядом с проектом/EXE, а также в PATH.
Для сборки через build_release.ps1 и PyInstaller (VKMusicPlayer.spec) файлы
нужно положить в resources\bin\ (см. resources\bin\README.txt).
