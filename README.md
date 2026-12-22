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

## Как работает

1. **Подготовка.** `prepare` чистит XML, подставляет строки из BDD и `tm.sqlite` (если база есть), убирает дубли книг и одинаковых реплик, режет мод на куски и складывает проблемные `STATUS=80/98` в `status_issues.json`.
2. **Короткие глоссарии.** `slice-all` выдает каждому куску только реально встречающиеся в нем термины.
3. **Проверка и запись.** `audit` ищет пропуски, запрещенные символы, ошибки `cp1251`, пробелы перед `!`/`?`, расхождения HTML-тегов и форматов, «вы» в диалогах и род игрока. `apply` пишет перевод, сохраняет BOM и CRLF и ставит `STATUS=50` («На проверке»).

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
python eet_tool.py audit "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
python eet_tool.py apply "D:\Projects\ESP\MyMod.xml" --work "work\MyMod"
```

## BDD: форматы

`index-bdd` понимает `.xml`, `.xml.gz` и бинарный `.eet` (EET4). Для `.eet` можно сразу сохранить нормализованную XML-базу через `--dump-xml`.

## Тест на реальном моде

A/B-тест в двух отдельных пустых сессиях на **`More Legion Quests_C94093B7.xml`** (266 записей, без сабагентов). Одна и та же модель (`opencode/subq-savant-1.4-free`), цифры из `opencode.db`:

| Что мерили | Без скилла (A) | Со скиллом и `eet_tool.py` (B) | Разница |
|---|---:|---:|---:|
| Всего токенов | 4 139 495 | **3 124 129** | **-24,5%** |
| Cache read | 3 908 992 | **2 857 728** | **-26,9%** |
| Input (uncached) | 167 773 | 220 735 | +31,6% |
| Output | 14 171 | **11 632** | **-17,9%** |
| Reasoning | 48 559 | **34 034** | **-29,9%** |
| Output + Reasoning | 62 730 | **45 666** | **-27,2%** |
| Время | 13 мин 44 с | **7 мин 33 с** | **-45,0%** |
| Переведено (`STATUS=50`) | 200 | **228** | +28 строк |
| Старые `STATUS=52/98` | **снесены** (`0`) | **сохранены** (`2/1`) | — |

- **Экономия `prepare`:** `Auto-1C` — 37 записей, дубли — 11, `Auto-TM` — 0.
- **Качество и безопасность:** в B все нужные строки переведены и старые статусы нетронуты (`BOM`, `CRLF`, `0` одиночных LF, `0` мутаций, `0` ошибок `cp1251`). Единственное срабатывание `space_err` было ложным — `doOnce != 1` в коде `SCPT.SCTX`.

## Лицензия

[Apache 2.0](LICENSE)
