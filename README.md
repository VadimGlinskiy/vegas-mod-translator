# Fallout: New Vegas Mod Translator

Скрипт `eet_tool.py` и скилл `SKILL.md`, чтобы переводить моды на Fallout: New Vegas на русский по канону 1С. Работает с XML из ESP-ESM Translator (EET4). Нужен только Python 3.10+.

Репозиторий только для New Vegas. Для Fallout 3 и Fallout 4 есть отдельные репозитории.

## Что лежит в репозитории

- `eet_tool.py` - инструмент на стандартной библиотеке Python.
- `SKILL.md` - правила перевода и порядок работы агента.
- `data/BDD_FalloutNV_Eng-Rus.xml.gz` - база перевода New Vegas: 97 802 записи, 7,0 МБ.

`data/bdd.sqlite` и `data/tm.sqlite` не коммитятся.

## BDD уже в репозитории

`data/BDD_FalloutNV_Eng-Rus.xml.gz` лежит в репозитории. При первом запуске он индексируется в `data/bdd.sqlite`. В базе 54 группы и 78 пар `GRUP.CHAMP`. Пересобрать индекс можно из XML.GZ или из исходного EET4:

```powershell
cd D:\Projects\vegas-mod-translator

# из готового XML.GZ
python eet_tool.py index-bdd --bdd "data\BDD_FalloutNV_Eng-Rus.xml.gz"

# из бинарного .eet (заодно перезапишет XML.GZ)
python eet_tool.py index-bdd --bdd "D:\Projects\ESP\BDD\BDD_FalloutNV_Eng-Rus.eet" --dump-xml "data\BDD_FalloutNV_Eng-Rus.xml.gz"
```

`index-bdd` понимает оба варианта заголовка EET4: с секцией `GAME` и без нее.

## Как работает (простыми словами)

1. **Выгрузка из игры.** Ты открываешь мод (`.esp`/`.esm`) в программе ESP-ESM Translator и сохраняешь его в `.xml`.
2. **Подготовка (делает скрипт за пару секунд).** Скрипт делает резервную копию оригинала, выкидывает служебный код и мусор, сам подставляет готовые переводы ванильных имён/предметов/книг из официальной базы (и из прошлых твоих модов через `tm.sqlite`), убирает дубли и делит оставшийся текст на аккуратные пронумерованные пачки.
3. **Словарь мода.** Сначала нейросеть переводит только короткую пачку с именами персонажей, названиями мест и предметов. Из этого скрипт собирает единый словарь мода, чтобы один и тот же персонаж или предмет везде назывался одинаково.
4. **Короткие шпаргалки на каждую пачку.** Для каждого куска текста скрипт вырезает только те термины из словаря и официальной базы, которые реально встречаются в этом куске — нейросеть не перечитывает всю базу заново.
5. **Перевод по кускам (можно прерываться).** Нейросеть переводит журнал квестов, пишет короткий пересказ сюжета, а затем переводит книги и диалоги. Каждый готовый кусок сразу сохраняется отдельным файлом в папке `work` — если сессия оборвётся, следующий запуск с тем же промптом сам пропустит готовое (`[DONE]`) и продолжит с места остановки (`[TODO]`).
6. **Проверка на ошибки.** Перед записью скрипт сам проверяет весь перевод: нет ли пропусков, не потерялись ли теги и плейсхолдеры, нет ли запрещённых символов шрифта, не пролезло ли «вы» вместо «ты» и не перепутан ли пол игрока.
7. **Безопасная сборка обратно.** Если ошибок нет, скрипт аккуратно подставляет все переводы по номерам во временный файл, перепроверяет целостность XML и только потом заменяет `.xml` (не трогая служебные поля, BOM и CRLF). Всем новым строчкам ставится статус `50` («На проверке», не зелёный `99`) — загружаешь `.xml` обратно в ESP-ESM Translator, пробегаешься глазами и собираешь готовый мод.

## Символы

Проверено по `bdd.sqlite`: официальная база реально использует `ё`, `«`, `»`, `—`, `…` и фигурные кавычки. Поэтому эти символы не запрещены. Обычный `cp1251`-контроль остается: если символ не помещается в кодировку, `audit` покажет ошибку `cp1251`.

## Группы New Vegas

Список групп и полей взят из `DEFGRUPS.txt`. Учитываются, например, `INFO.NAM1`/`RNAM`, `DIAL.FULL`, `QUST.NNAM`/`CNAM`, `NOTE.TNAM`, `TERM.DESC`/`ITXT`/`RNAM`, `MESG.DESC`/`ITXT`, `PERK`, а также специфичные `RCPE`, `CHIP`, `CSNO`, `REPU`, `CHAL`, `CMNY`.

## Как пользоваться

```powershell
cd D:\Projects\vegas-mod-translator

# подготовить мод
python eet_tool.py prepare "D:\Projects\ESP\MyVegasMod.xml" --work "work\MyVegasMod"

# после перевода сущностей
python eet_tool.py build-glossary --work "work\MyVegasMod"
python eet_tool.py slice-all --work "work\MyVegasMod"

# проверить и записать
python eet_tool.py apply "D:\Projects\ESP\MyVegasMod.xml" --work "work\MyVegasMod"
```

Скилл подключается копированием `SKILL.md` в `C:\Users\<имя>\.agents\skills\vegas-mod-translate\SKILL.md`. Если репозиторий лежит не в `D:\Projects\vegas-mod-translator`, поправь путь внутри скилла.

Готовый `.xml` заливается обратно в ESP-ESM Translator. Строки будут со статусом `50`.

## Команды вручную

```powershell
python eet_tool.py lookup "New Vegas" "Courier"
python eet_tool.py prepare "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
python eet_tool.py build-glossary --work "work\MyMod"
python eet_tool.py slice-glossary --work "work\MyMod" --chunk dial_01
python eet_tool.py slice-all --work "work\MyMod"
python eet_tool.py tm-import "D:\Projects\ESP\FinishedMod.xml"
python eet_tool.py extract-pronouns --work "work\MyMod" --mode vy  # выгрузить старые диалоги с "вы" (или --mode ty) в chunks\pronouns.txt
python eet_tool.py audit "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
python eet_tool.py apply "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
```

## BDD: форматы

`index-bdd` понимает `.xml`, `.xml.gz` и бинарный `.eet` (EET4). Для `.eet` можно сразу сохранить нормализованную XML-базу через `--dump-xml`.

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
- **Качество и безопасность:** `0` ошибок `audit` (`missing`, `glyph`, `cp1251`, `space`, `tag`, `unreviewed_80`, `gender suspects`), `BOM`, `CRLF`, `0` одиночных LF, `0` мутаций, `STATUS=99` нет. `apply` прошел чисто без `--force`.

## Другие игры

- [TES III: Morrowind](https://github.com/VadimGlinskiy/morrowind-mod-translator)
- [TES IV: Oblivion](https://github.com/VadimGlinskiy/oblivion-mod-translator)
- [TES V: Skyrim](https://github.com/VadimGlinskiy/skyrim-mod-translator)
- [Fallout 3](https://github.com/VadimGlinskiy/follaut3-mod-translator)
- **Fallout: New Vegas** (этот репозиторий)
- [Fallout 4](https://github.com/VadimGlinskiy/fallout4-mod-translator)

## Лицензия

[Apache 2.0](LICENSE)
