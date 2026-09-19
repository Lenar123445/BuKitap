# Apertium без sudo

На Linux x86_64 с Ubuntu 24.04 можно воспроизвести проверенную локальную
установку, не меняя системные пакеты:

```bash
python3 scripts/setup_apertium.py
python3 scripts/setup_apertium.py --check
```

Скрипт загружает три закреплённых `.deb`, проверяет SHA-256 и распаковывает
их через `dpkg-deb -x` в `.runtime/apertium`. При повторном запуске используются
уже проверенные архивы. Системная установка пакетов, запуск их установочных
скриптов и добавление apt-репозитория не выполняются.

| Пакет | Версия | Источник |
| --- | --- | --- |
| lttoolbox | 3.7.6-1build1, amd64 | [архив Ubuntu Noble](https://archive.ubuntu.com/ubuntu/pool/universe/l/lttoolbox/) |
| liblttoolbox3 | 3.7.6-1build1, amd64 | [архив Ubuntu Noble](https://archive.ubuntu.com/ubuntu/pool/universe/l/lttoolbox/) |
| apertium-tat | 0.1.0+g1451~18fe9e45-2~sid1, all | [репозиторий Apertium](https://apertium.projectjj.com/apt/nightly/pool/main/a/apertium-tat/) |

Полные URL и SHA-256 находятся в `scripts/setup_apertium.py`. Репозиторий
Apertium описан в [официальной инструкции](https://wiki.apertium.org/wiki/Install_Apertium_core_using_packaging).
Файлы лицензий сохраняются из пакетов в `.runtime/apertium/usr/share/doc/`.
Эта закреплённая версия нужна для воспроизводимости; скрипт не выбирает
новейший пакет автоматически.

Проверка действительно запускает `lt-proc` и проверяет разбор
`китапларыбызда → китап<n><pl><px1pl><loc>`. Установленная сборка требует
системные **glibc ≥ 2.38 и ICU 74**. На другой ОС используйте её штатный
Apertium и задайте `APERTIUM_BIN` с путём к `tat.automorf.bin`.

`app/morph.py` автоматически находит локальный анализатор. Путь к его
библиотеке передаётся только дочернему процессу; менять `PATH` и
`LD_LIBRARY_PATH` в пользовательской оболочке не требуется.

Если анализатор отсутствует или не запускается, приложение использует
явно перечисленные словоформы из `fixtures/morphology.json`. В интерфейсе
это обозначается как демо-словарь; остальные слова остаются неизвестными.
