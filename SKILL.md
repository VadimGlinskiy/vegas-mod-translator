---
name: vegas-mod-translate
description: "Translate Fallout: New Vegas mod XML files (ESP-ESM Translator) from English to literary 1C-canon Russian with the token-efficient `eet_tool.py` toolkit (SQLite BDD index when available, compact chunks, micro-glossaries, cp1251/gender/HTML QA, byte-preserving XML write). Use whenever the user asks to translate a New Vegas mod `.xml` file."
---

# Fallout: New Vegas Mod Translation (1C Canon + `eet_tool.py`)

Use `D:\Projects\vegas-mod-translator\eet_tool.py` for ALL mechanical steps: XML validation, BDD matching, deduplication, compact chunking, micro-glossary slicing, QA auditing and byte-preserving XML writing. Spend LLM tokens ONLY on literary translation.

## 1. Non-Negotiable Style & Technical Rules

1. **1C Lore Canon:** verify vanilla names, places, factions, companions, perks and items against `data\bdd.sqlite` via `eet_tool.py lookup <term>`. The bundled BDD has 97 802 записи. Real examples: `NCR -> НКР`, `Caesar's Legion -> Легион Цезаря`. Batch queries in one call.
2. **Glyph Safety (`cp1251`):** the New Vegas BDD really contains `ё`, `«`, `»`, `—`, `…` and curly quotes, so these typographic characters are allowed. `cp1251` is still checked. Zero spaces before `!` or `?`.
3. **Addressing the Player:** always **«ты»** in `DIAL.FULL`, `INFO.NAM1` and `INFO.RNAM`; «вы» only for genuine plural. Engine messages may use impersonal phrasing.
4. **Strictly Gender-Neutral Courier:** the player can be any sex. Never write masculine or feminine past-tense verbs or short adjectives about the player in `INFO.NAM1`, `INFO.RNAM`, `DIAL.FULL` or quest text. Shared multi-sex NPC lines stay neutral too.
5. **Literary Quality:** match each NPC's role, personality and `EmotionType`. Keep poems in meter, localize wordplay, and preserve every book HTML tag and `%s`/`%d` specifier 1-to-1.
6. **New Vegas Fields:** `INFO.NAM1`/`INFO.RNAM` = dialogue, `DIAL.FULL` = topic, `QUST.NNAM`/`CNAM` = quest text, `NOTE.TNAM`, `TERM.DESC`/`ITXT`/`RNAM`, `MESG.DESC`/`ITXT`, `PERK.*`, plus `RCPE`, `CHIP`, `CSNO`, `REPU`, `CHAL`, `CMNY`. Groups and fields come from `DEFGRUPS.txt`.

## 2. Tag & Format Safety

- Preserve `[pagebreak]`, book HTML (`<p>`, `<br>`, `<font>`, `<i>`, `<b>`, `<DIV>`) and `%s`/`%d`/`%.0f` exactly 1-to-1.
- `audit` reports losses as `tag_err`; `apply` refuses to write while `tag_err` exists.

## 3. Standard Pipeline

```powershell
$TOOL = "D:\Projects\vegas-mod-translator\eet_tool.py"
```

### Step A - Prepare & Validate
```powershell
python $TOOL prepare "<path_to_mod.xml>" --work "D:\Projects\vegas-mod-translator\work\<ModName>"
```
- If XML is truncated or malformed, stop and ask the user to re-export from ESP-ESM Translator.
- **Resuming:** progress persists in `work\<ModName>\out\*.json`. If `prepare` marks chunks `[DONE]`, skip them and translate only `[TODO]` chunks.
- Check `work\<ModName>\status_issues.json` (all `STATUS=80` plus broken `98/99`). Save reviewed fixes to `out\status_fixes.json`. Never auto-promote `98` to `99`.

### Step B - Translate Entities First, Lock Glossary
- Translate `chunks/ent_*.txt` -> `out/ent_*.json` as `{ "<idx>": "<Russian>" }`.
- Then:
```powershell
python $TOOL build-glossary --work "D:\Projects\vegas-mod-translator\work\<ModName>"
```

### Step C - Translate Scripts, Quests, Books and Dialogues
```powershell
python $TOOL slice-all --work "D:\Projects\vegas-mod-translator\work\<ModName>"
```
- Translate `scripts.txt`, `quests.txt` -> `out/quests.json`, `books_*.json`, `dial_*.txt`. For quests and dialogues write a short `PLOT_SUMMARY.md`.
- Small/medium mods (`<= ~1,000` entries): translate chunks directly in one session. Large mods (`> ~1,000` entries): use isolated contexts/subagents (verify `out/<chunk>.json` exists on disk after each!) to keep `Cache read` down. Keep player gender neutral on the **first pass**. For each chunk use only its `_glossary.md`, `PLOT_SUMMARY.md` when relevant, the chunk itself, optional `_1c_refs.json`, and Section 1 rules.
- Output `{ "<idx>": "<Russian>" }` to `out/<name>.json`. For dialogues translate ONLY non-`[CTX]` lines from `chunks/<name>.keys.json`.
- Keep each chunk lean: **1 read -> 1 JSON write -> 1 check**.

### Step D - Audit & Write
```powershell
python $TOOL apply "<path_to_mod.xml>" --work "D:\Projects\vegas-mod-translator\work\<ModName>"
```
- `apply` audits, backs up, writes byte-preservingly (BOM, CRLF, untouched tags) and sets `<STATUS>50</STATUS>` («На проверке», NEVER `99`). It re-parses the written XML before replacing the file.
- Fix every blocker: `missing`, `glyph_err`, `cp1251`, `space_err`, `tag_err`, `unreviewed_80`. `vy_err` and `ya_err` are heuristic warnings — do NOT spawn separate fix-workers for them; spot-fix only real issues in one pass.

## 4. Session Discipline
- Chain `build-glossary; slice-all` in one command.
- Do not re-read finished `out/*.json`.
- Call `apply` directly instead of a separate `audit` first.

## 5. BDD for New Vegas

`data\BDD_FalloutNV_Eng-Rus.xml.gz` is bundled: 97 802 записи, 7,0 МБ, 54 `GRUP` and 78 `GRUP.CHAMP` pairs. It auto-indexes into `data\bdd.sqlite` on first run. Rebuild it from the bundled XML.GZ or from the source EET4:

```powershell
# from the bundled XML.GZ
python $TOOL index-bdd --bdd "data\BDD_FalloutNV_Eng-Rus.xml.gz"

# or from the original EET4 (also writes the XML.GZ)
python $TOOL index-bdd --bdd "D:\Projects\ESP\BDD\BDD_FalloutNV_Eng-Rus.eet" --dump-xml "data\BDD_FalloutNV_Eng-Rus.xml.gz"
```

`index-bdd` accepts both EET4 header variants (with and without the `GAME` section). `data\bdd.sqlite` and `data\tm.sqlite` are gitignored.
