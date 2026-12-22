# Fallout: New Vegas Mod Translator

Скрипт `eet_tool.py` и скилл `SKILL.md`, чтобы переводить моды на Fallout: New Vegas на русский по канону 1С. Работает с XML из ESP-ESM Translator (EET4). Нужен только Python 3.10+.

Репозиторий только для New Vegas. Для Fallout 3 и Fallout 4 есть отдельные репозитории.

## Что лежит в репозитории

- `eet_tool.py` - инструмент на стандартной библиотеке Python.
- `SKILL.md` - правила перевода и порядок работы агента.
- `data/.gitkeep` - заглушка. Готовой базы BDD для New Vegas здесь пока нет.

`data/bdd.sqlite` и `data/tm.sqlite` не коммитятся.

## База BDD: куда положить

Готового файла BDD в репозитории нет, и выдумывать его нельзя. Возьми базу перевода New Vegas (English-Russian) в формате `.eet` от ESP-ESM Translator или уже выгруженный `.xml`/`.xml.gz` и положи в `data/`. Потом собери индекс:

```powershell
cd D:\Projects\vegas-mod-translator

# если у тебя бинарный .eet
python eet_tool.py index-bdd --bdd "data\BDD_FalloutNV_EN-RU.eet" --dump-xml "data\BDD_FalloutNV_EN-RU.xml.gz"

# если уже есть XML или XML.GZ
python eet_tool.py index-bdd --bdd "data\BDD_FalloutNV_EN-RU.xml.gz"
```

После этого `lookup` и автоподстановка в `prepare` заработают. Без базы инструмент запускается, но `lookup` честно скажет, что `bdd.sqlite` нет.

## Как работает

1. **Подготовка.** `prepare` чистит XML, подставляет строки из BDD и `tm.sqlite` (если база есть), убирает дубли книг и одинаковых реплик, режет мод на куски и складывает проблемные `STATUS=80/98` в `status_issues.json`.
2. **Короткие глоссарии.** `slice-all` выдает каждому куску только реально встречающиеся в нем термины.
3. **Проверка и запись.** `audit` ищет пропуски, запрещенные символы, ошибки `cp1251`, пробелы перед `!`/`?`, расхождения HTML-тегов и форматов, «вы» в диалогах и род игрока. `apply` пишет перевод, сохраняет BOM и CRLF и ставит `STATUS=50` («На проверке»).

## Символы

Без проверенной BDD используется безопасный набор `cp1251`:

- запрещены `ё`, `Ё`, `«`, `»`, `—`, `–`, `…`, фигурные кавычки;
- пиши `е`, `Е`, `"`, `-`, `...`.

Если позже появится BDD, набор можно уточнить по фактическим данным.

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

## Лицензия

[Apache 2.0](LICENSE)
