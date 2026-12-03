# menu-skidki

Раз в неделю собирает продуктовые акции Lidl, Kaufland и Billa (Словакия) в `data/discounts.json`.

- Lidl: понедельник, Billa: среда, Kaufland: четверг (см. `.github/workflows/discounts.yml`).
- Billa: текст из PDF-листовки. Lidl и Kaufland: картинки листовок с letakomat.sk, акции читает Gemini.
- Нужен секрет репозитория `GEMINI_API_KEY` (бесплатный ключ из aistudio.google.com) (Settings → Secrets and variables → Actions).
- Запустить вручную: вкладка Actions → «Обновить скидки» → Run workflow → выбрать магазин.
