Положите сюда бинарные зависимости (они исключены из git через .gitignore):
  - libmpv-2.dll  (mpv-dev x86_64) или mpv-2.dll;
  - ffmpeg.exe    (Windows x64).

Этот путь проверяют VKMusicPlayer.spec и build_release.ps1.
Для запуска из исходников файлы также можно положить в bin\ — app/paths.py
ищет оба каталога, файл рядом с EXE и PATH.
