# Jobwatch admin: design direction

The admin is a settings page for one person, opened on the home network from a laptop. New jobs and errors go to Telegram, so the admin has two jobs: list every job open now, and check when the next scan runs, how the last one went, and what is watched.

Reading this as: a single-owner admin panel in the shape of a modern SaaS console (the owner's reference: a light grey-blue page, a left sidebar, one white working panel, a clean table with a header row, one blue primary button). Desktop and light theme only, by the owner's call. Dials ENERGY 1 / RHYTHM 2 / MOTION 1.

## Palette

| Name | Hex | Use |
| --- | --- | --- |
| Mist | `#EDF0F7` | Page and sidebar background |
| Paper | `#FFFFFF` | The working panel, inputs, table |
| Ink | `#1E2433` | Text and headings (13.6:1 on Mist) |
| Slate | `#596079` | Hints, table headers, counts (6.2:1 on Paper, 5.5:1 on Mist) |
| Frame | `#8A91A8` | Input and button borders, the only borders that identify a control (3.1:1 on Paper) |
| Hairline | `#DADFEA` | Table row dividers and section rules; decoration, never the only boundary of a control |
| Blue | `#1F5BD8` | The one accent: the primary button, links, the selected day marks, the active nav item text (white on it 5.9:1; hover `#1848AE`) |
| Blue tint | `#E3EBFC` | The active nav item and the status banner (Ink 13:1, Blue 5:1 on it) |

Status colors pair with words, never color alone: error `#B3261E` (on `#FDECEA` tint 5.7:1), success `#1F7A47` (on `#E8F4EC` 4.7:1).

## Type

- One family: the system UI sans (SF Pro on the owner's Mac). The page runs on the LAN and loads no web fonts; the reference uses a plain geometric sans, and the system face is the closest match that costs nothing.
- Hierarchy comes from size and weight, not from a second face: page title 1.75rem/700, section titles 1.125rem/650, body 15px/1.5, table headers 14px/500 in Slate.
- Times and counts use `tabular-nums`. Sentence case everywhere, no uppercase labels.

## Layout

```
+-----------+-------------------------------------------------------+
| Jobwatch  |  Company sites      [Scan the sites] [Full scan]      |
| Sites     |  Matching  Settings                                   |
| HireHi    |  [i] Next scan: tomorrow 09:00. Last: today, 1 error  |
| Log       |  Keywords      [QA     x] [SDET   x] [+ Add keyword]  |
|           |                                                       |
|           |  Companies (12)                                       |
|           |  Find by name [      ]  Shown 3 of 12  [+ Add company]|
|           |  Name ^   | Jobs page URL          | Selector  |  del |
|           |  Linear   | https://jobs.ashby...  |           |  [x] |
|           |                                                       |
| New jobs  |  Schedule   [Mon][Tue]...[Sun]   times                |
| go to     |  Telegram   chat id                                   |
| Telegram  |  > Import YAML                                        |
|           |  [Save settings]  Unsaved changes  (sticky)           |
+-----------+-------------------------------------------------------+
```

- A fixed 15rem sidebar on Mist with three destinations: Company sites, HireHi, and System log. The active one sits on the Blue tint.
- One white panel with a 12px radius holds the page; sections inside it are separated by space and a Hairline rule, not by more cards.
- Content is left aligned, the panel at most 68rem wide so the company table has room for long URLs.

## Principles

- One focal point per page: the status banner at the top of a settings tab, the table everywhere else.
- Each source of jobs is one page with the same tabs, by the owner's call: matching jobs first, settings last. Each tab is a link to its own address; a 2px Blue underline and weight mark the current one. The system log covers all sources, so it stays in the sidebar.
- Each settings tab has two scan buttons in its header, this source alone and everything. Both are plain: the one Blue button on the page saves.
- A job opens in a new tab, so the owner keeps their place in the list.
- The sites' jobs are a plain table: title, company, first found. The newest come first, because the owner opens it to see what changed; the word "новая" marks the last scan's finds, in weight, not color.
- HireHi is a source with its own page, by the owner's call: three tabs, shown jobs, hidden jobs, and its settings. Hidden jobs name the rule that hid them, so the owner can judge the country table; the table itself counts what each row hides.
- The country table uses selects with the words show and hide, not switches: the word stays readable in a column of equal controls. A list opens under its field and never covers it.
- Tables, not repeated labels: every list the owner edits (companies) is one table with a header row; adding a company adds a row, deleting the row removes the company on save.
- The company table reads like a sheet, by the owner's call: cells look like text and become a field under the pointer (Frame border) or the keyboard (Blue focus ring), rows tint Mist on hover. Search by name and sort by name sit above it, the header stays pinned while scrolling, and a new row opens at the top.
- Identity motif: the week marks. Seven day marks, filled Blue when the scan runs that day, are the only filled controls besides the primary button.
- Flat: no shadows. Radius 12px on the panel, 8px on controls.
- Motion: none beyond hover and pressed states.
- Edits are local until saved, and the save bar says so as soon as something changes.
- Every state is written out: no companies yet, a scan in progress, a scan that failed, settings that did not validate and which field.
