# What the intake pipeline hands the parser

Intake (unpacking archives, type sniffing, dedup, families, custody, malware scan, encryption,
rendering to PDF) belongs to the fact platform. The parser only parses what intake hands over.

## Layout: one folder per item

```
<intake>/<any folder name>/item.json          required
                           render.pdf         required: the item rendered to pages (LibreOffice etc.)
                           native.txt         optional: the item's own text, UTF-8
                           original/<file>    optional: the original file
```

`item.json` is your `item` row. The parser reads these fields and carries the whole row into the
output untouched (custody, family, uploader: whatever you put there):

| field | required | meaning |
|---|---|---|
| `item_id` | yes | letters, digits, `.`, `_`, `-`; at most 128 characters. Output is keyed to it |
| `sha256` | yes | hash of the original. An item whose hash is unchanged is not parsed again |
| `original_name` | no | shown as the file name in the output |
| `mime` | no | your sniffed type, used as the output's `file.mime` |
| `render`, `native_text`, `original` | no | file paths relative to the item folder, if not the defaults above |

Containers (ZIP, PST, mbox) are not items to parse: send their members as items, linked by your
family fields.

## What is read from the original

| original | read into `metadata` |
|---|---|
| `.xlsx` `.xlsm` `.xls` `.csv` | `spreadsheet`: every non-empty cell with its reference, value as written, formula, number format (`.xls`: values only) |
| `.eml` `.msg` | `email`: from, to, cc, date, subject, body, exactly as the message has them |
| `.pptx` | `slides`: each slide's text and speaker notes |
| `.docx` | `docx`: the file's stored properties (author, dates, title) |
| WhatsApp export `.txt` | `chat`: one record per message with date and time as written, sender, text, attachment name |

Every page is still parsed from `render.pdf`, so every item has page images and boxes.

## Output

- `<out>/facts/<item_id>/<item_id>.json`: the facts file, with `item` (your row), `file.sha256` (yours)
  and `file.render_sha256` (the render's), `native_text`, and `ingest_warnings`.
- `<out>/items.json`: every item's status, `parsed` or `failed`, with the reason.

Failure reasons: `bad_item_id`, `sha256_missing`, `render_missing`, `render_unreadable`,
`render_encrypted`, `render_empty`, `too_many_pages` (over `--max-pages`, default 5000), `parse_failed`.
An unreadable original is not a failure: the render is still parsed and the warning says what was lost.

## Command

```
python -m docintel items <intake> --out <out> [--max-pages N] [any `docintel run` option]
```
