# Fallout: New Vegas Mod Translator

Скрипт (`eet_tool.py`) и скилл для нейросетей (`SKILL.md`), чтобы переводить моды на Fallout: New Vegas на русский (по канону 1С). Работает с XML из ESP-ESM Translator (EET4). Нужен только Python 3.10+, ничего доустанавливать не надо.

## Зачем это вообще

Если просто кинуть нейросети XML мода и сказать «переведи», она кучу токенов и времени сжигает зря:
- каждый раз перечитывает базу 1С на мегабайты;
- тащит весь глоссарий в каждом запросе;
- переводит одинаковые записки, терминалы и реплики по два раза;
- ошибается в каноне 1С, кодировке `cp1251` или затирает старые статусы мода.

`eet_tool.py` берет эту рутину на себя. Нейросеть занимается только самим переводом.

## Как работает

1. **Выгрузка из игры.** Ты открываешь мод (`.esp`/`.esm`) в программе ESP-ESM Translator и сохраняешь его в `.xml`.
2. **Подготовка (делает скрипт за пару секунд).** Скрипт делает резервную копию оригинала, выкидывает служебный код и мусор, сам подставляет готовые переводы ванильных имён/предметов/записок из официальной базы (и из прошлых твоих модов через `tm.sqlite`), убирает дубли и делит оставшийся текст на аккуратные пронумерованные пачки.
3. **Словарь мода.** Сначала нейросеть переводит только короткую пачку с именами персонажей, названиями мест и предметов. Из этого скрипт собирает единый словарь мода, чтобы один и тот же персонаж или предмет везде назывался одинаково.
4. **Короткие шпаргалки на каждую пачку.** Для каждого куска текста скрипт вырезает только те термины из словаря и официальной базы, которые реально встречаются в этом куске — нейросеть не перечитывает всю базу заново.
5. **Перевод пачками без лишних вызовов (можно прерываться).** Скрипт собирает компактные пачки по типу текста, упаковывает мелкие темы диалогов целыми сценами (`--pack-scenes`), не дублирует описания говорящих, прячет теги и подстановки (`%s`, `%d`, `%.0f`) за маркеры и отдаёт следующую задачу сразу при сдаче предыдущей (`submit-task --next --inline auto`, с резервным файлом на диске). Ответы привязаны к `task_id`, так что случайно сдать старый файл не выйдет; лишние пробелы перед `!`/`?` вне тегов и скриптов чинятся автоматически, при этом `ё`, `«»`, `—`, `…` в New Vegas сохраняются. После журнала скрипт сам собирает пересказ сюжета `PLOT_SUMMARY.md`. Если сессия оборвётся, следующий запуск продолжит с того же места и переделает только строки с ошибками.
6. **Проверка на ошибки.** Скрипт проверяет, что ни один тег, маркер или `%s`/`%d` не потерялись и не выдуманы лишние, нет битой кодировки вроде `??????` из PowerShell, пропусков, ошибок `cp1251`, пробелов перед `!`/`?`, непроверенных строк со статусом `80`, лишнего «вы» и перепутанного пола Курьера. Предупреждения по «вы» и роду сразу показываются в ответе `submit-task`.
7. **Безопасная сборка обратно.** Если ошибок нет, скрипт аккуратно подставляет все переводы по номерам через временный файл, перепроверяет целостность XML, BOM и CRLF и только потом сохраняет результат. С флагом `--output` создаётся отдельный файл, а исходник вообще не трогается. Всем новым строчкам ставится статус `50` («На проверке», никогда не зелёный `99`).

## Как пользоваться

### 1. Скачать

```powershell
git clone https://github.com/VadimGlinskiy/vegas-mod-translator.git D:\Projects\vegas-mod-translator
```

База 1С (`data/BDD_FalloutNV_Eng-Rus.xml.gz`, 97 802 записи, 7,0 МБ) уже лежит в репозитории и сама проиндексируется в `data/bdd.sqlite` при первом запуске. Если нужно пересобрать индекс из другой базы (`.xml`, `.xml.gz` или бинарного `.eet` из EET4), укажи путь к ней:

```powershell
python D:\Projects\vegas-mod-translator\eet_tool.py index-bdd --bdd "ПУТЬ_К_BDD.eet" --dump-xml "data\BDD_FalloutNV_Eng-Rus.xml.gz"
```

### 2. Подключить скилл

Скопируй [SKILL.md](SKILL.md) в папку скиллов твоего агента (OpenCode, Claude Code, Antigravity и т. п.):

```text
C:\Users\ТВОЕ_ИМЯ\.agents\skills\vegas-mod-translate\SKILL.md
```

Если репа лежит не в `D:\Projects\vegas-mod-translator`, поменяй путь внутри `SKILL.md`.

### 3. Перевести мод

Есть два способа — **через агента** (по умолчанию) или **через свою локальную модель** (например, в LM Studio, вообще без интернета):

- **Через агента:** выгрузи `.esp` из ESP-ESM Translator в `.xml` и напиши агенту:

```text
Переведи мод для Fallout: New Vegas по скиллу vegas-mod-translate:
Файл: D:\Projects\ESP\MyMod.xml
Описание мода: [описание с Nexus или путь к README]
```

Агент не читает весь мод целиком — скрипт выдаёт ему по одной короткой пачке (`next-task` → `submit-task --next --inline auto`) и сам следит за прогрессом.

- **Через локальную модель (LM Studio / `llama-server`):** запусти модель на `http://127.0.0.1:1234/v1` и выполни:

```powershell
python eet_tool.py translate "D:\Projects\ESP\MyMod.xml" --work "work\MyMod" --mode local --config "config.example.json" --output "D:\Projects\ESP\MyMod_ru.xml"
```

Скрипт сам подгоняет размер пачек под окно модели (работает даже от **4096 токенов**), сам дробит длинные записки и терминалы и может продолжить с места обрыва по флагу `--resume`.

Потом залей готовый `.xml` обратно в ESP-ESM Translator. Переведённые строки будут висеть со статусом `50` («На проверке») — можно спокойно пробежаться глазами и собрать `.esp`.

## Команды вручную

```powershell
# Найти термин в базе 1С
python eet_tool.py lookup "New Vegas" "NCR" "Caesar's Legion"

# Проверить XML, подставить ваниль 1С, убрать дубли и порезать на куски
python eet_tool.py prepare "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"

# Посчитать объём и прогноз токенов до запуска (без сети и без создания папки work)
python eet_tool.py estimate "D:\Projects\ESP\MyMod.xml" --config config.example.json --report "estimate.json"

# Перевести через локальный сервер (или продолжить после обрыва с --resume)
python eet_tool.py translate "D:\Projects\ESP\MyMod.xml" --work "work\MyMod" --mode local --config config.example.json --output "D:\Projects\ESP\MyMod_ru.xml"
python eet_tool.py translate "D:\Projects\ESP\MyMod.xml" --work "work\MyMod" --mode local --config config.example.json --resume --output "D:\Projects\ESP\MyMod_ru.xml"

# Очередь заданий для агента (упаковка целых сцен, сдача + сразу следующая пачка в один вызов)
python eet_tool.py next-task --work "work\MyMod" --pack-scenes --inline auto
python eet_tool.py submit-task --work "work\MyMod" --task-id "<ID>" --response "work\MyMod\state\answers\<ID>.json" --next --inline auto

# Посмотреть прогресс, остаток и расходы (обычно, в JSON или по одной пачке)
python eet_tool.py progress --work "work\MyMod"
python eet_tool.py progress --work "work\MyMod" --json
python eet_tool.py progress --work "work\MyMod" --chunk dial_01

# Выгрузить спорные строки на ручную правку и загрузить обратно
python eet_tool.py export-review --work "work\MyMod" --output "work\MyMod\reports\review_edit.jsonl"
python eet_tool.py import-review --work "work\MyMod" --input "work\MyMod\reports\review_edit.jsonl" --author "editor"

# Собрать общий глоссарий мода (после перевода out/ent_*.json)
python eet_tool.py build-glossary --work "work\MyMod"

# Сделать короткие глоссарии сразу для всех кусков (кроме ent_*)
python eet_tool.py slice-all --work "work\MyMod"

# Или под один кусок
python eet_tool.py slice-glossary --work "work\MyMod" --chunk dial_01

# Пополнить общую память переводов из готового мода (prepare подхватит её сам)
python eet_tool.py tm-import "D:\Projects\ESP\FinishedMod.xml"

# Выгрузить из старого перевода только диалоги с "вы" (или "ты") в chunks\pronouns.txt для точечной правки
python eet_tool.py extract-pronouns --work "work\MyMod" --mode vy

# Проверить перевод и сохранить отчёт аудита
python eet_tool.py audit "D:\Projects\ESP\MyMod.xml" --work "work\MyMod" --report "work\MyMod\audit_report.json"

# Собрать перевод в новый XML (исходник не меняется, --force запрещён)
python eet_tool.py apply "D:\Projects\ESP\MyMod.xml" --work "work\MyMod" --output "D:\Projects\ESP\MyMod_ru.xml"

# Старый вариант: записать прямо поверх исходного XML
python eet_tool.py apply "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
```

**Ещё из полезного:**
- **Облако и лимит денег:** `translate` поддерживает `--mode cloud` и `--mode hybrid` (книги/записки/терминалы в облако, остальное локально), но только если явно включено `allow_cloud: true` в [config.example.json](config.example.json), ключ лежит в переменной окружения, указаны тарифы и задан лимит (`--max-cost-usd`). Перед каждым платным запросом скрипт резервирует его максимальную цену — перерасхода не будет.
- **Переключатель режима:** можно не писать `--mode` каждый раз, а задать переменную окружения прямо в окне PowerShell перед запуском:
  ```powershell
  $env:EET_TRANSLATOR_MODE = "local"     # переводить через LM Studio
  Remove-Item Env:EET_TRANSLATOR_MODE    # вернуть режим агента (по умолчанию)
  ```
  Чтобы задать навсегда — через «Переменные среды» Windows (имя `EET_TRANSLATOR_MODE`, значение `local`). Явный флаг `--mode` в команде всегда главнее переменной.
- **Коды выхода:** `0` — готово (обычные предупреждения не мешают); `2` — ошибка в параметрах или конфиге; `3` — перевод не закончен или есть строки на вычитку; `4` — сервер недоступен; `5` — упёрлись в бюджет; `6` — папка `work` от другого файла или уже занята.
- **Откат и тесты:** при сборке с `--output` исходный XML и `orig_backup.xml` остаются нетронутыми — чтобы откатиться, достаточно удалить новый файл. Автотесты без GPU и сети: `python -m unittest discover -s tests -v`.

## Тест на реальном моде

A/B-тест в двух отдельных пустых сессиях на **`More Legion Quests_C94093B7.xml`** (266 записей, без сабагентов). Одна и та же модель (`opencode/subq-savant-1.4-free`), цифры из `opencode.db`:

| Что мерили | Без скилла (A) | Со скиллом и `eet_tool.py` (B) | Разница |
|---|---:|---:|---:|
| Всего токенов | 3 126 411 | **2 858 591** | **-8,6%** |
| Cache read | 2 900 352 | **2 698 368** | **-7,0%** |
| Input (uncached) | 160 294 | **120 317** | **-24,9%** |
| Output | 13 228 | **11 673** | **-11,8%** |
| Reasoning | 52 537 | **28 233** | **-46,3%** |
| Макс. контекст | 149 276 | **121 513** | **-18,6%** |
| Время | 13 мин 24 с | **10 мин 16 с** | **-23,4%** |
| Переведено (`STATUS=50`) | 198 | **228** | +30 строк |
| Старые `STATUS=52/98` | — | **сохранены** (`2/1`) | — |

- **Экономия `prepare`:** `Auto-1C` — 37 записей, дубли — 11, `Auto-TM` — 0. Сумма `*_glossary.md` — `3 063` Б.
- **Качество и безопасность:** `0` ошибок `audit` (`missing`, `glyph`, `cp1251`, `space`, `tag`, `unreviewed_80`, `gender suspects`), `BOM`, `CRLF`, `0` одиночных LF, `0` мутаций, `STATUS=99` нет. `apply` прошёл чисто без `--force`.

## Правила перевода в скилле

- Ваниль только по канону 1С из `bdd.sqlite` («Мохаве», «Нью-Вегас», «НКР», «Легион Цезаря», «Курьер», «Пип-Бой», «крышки»).
- `ё`, `«»`, `—`, `…` есть в базе 1С New Vegas и не запрещены; текст проверяется на совместимость с `cp1251`.
- Подстановки (`%s`, `%d`, `%.0f`) и разметка записок/терминалов сохраняются 1-в-1.
- В диалогах к игроку на «ты» («вы» только если людей несколько).
- Про игрока не пишем в мужском или женском роде — держим нейтрально.

## Другие игры

- [TES III: Morrowind](https://github.com/VadimGlinskiy/morrowind-mod-translator)
- [TES IV: Oblivion](https://github.com/VadimGlinskiy/oblivion-mod-translator)
- [TES V: Skyrim](https://github.com/VadimGlinskiy/skyrim-mod-translator)
- [Fallout 3](https://github.com/VadimGlinskiy/fallout3-mod-translator)
- **Fallout: New Vegas** (этот репозиторий)
- [Fallout 4](https://github.com/VadimGlinskiy/fallout4-mod-translator)

## Лицензия

[Apache 2.0](LICENSE)
