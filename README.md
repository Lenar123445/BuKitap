# BuKitap · Адаптив уку

Приложение для чтения на татарском языке. Во время чтения можно посмотреть перевод и грамматический разбор, упростить сложный фрагмент и проверить понимание текста. После ответа на вопрос появляется объяснение.

**[Перейти к коду приложения](https://github.com/Lenar123445/BuKitap/tree/ai_testing_v2)** · [Инструкция по запуску](https://github.com/Lenar123445/BuKitap/blob/ai_testing_v2/README.md)

## Что посмотреть

- [Интерфейс читалки](https://github.com/Lenar123445/BuKitap/blob/ai_testing_v2/app/static/app.js) показывает упрощённый текст по абзацам, пока обрабатывается остальная страница.
- [Самопроверка](https://github.com/Lenar123445/BuKitap/blob/ai_testing_v2/app/quiz.py) помогает разобраться в грамматике прочитанного текста.
- [Тесты](https://github.com/Lenar123445/BuKitap/tree/ai_testing_v2/tests) охватывают загрузку текстов и работу с вопросами.

Интерфейс написан на JavaScript с Bootstrap 5 и шаблонами Jinja2. Сервер работает на Python и FastAPI, данные хранятся в SQLite.
