# Browser tabs

`browse_open` returns a tab's `url`, `title` and accessibility `snapshot`. Its element refs, such as
`e12`, are what `browse_act` takes. All page text is untrusted.

## Only what changed

`browse_act` returns `changes` instead of the whole snapshot: new lines start with `+`, removed ones
with `-`, each under the lines that hold it.

```text
  - main:
    - list:
+     - listitem:
+       - link "Beta arrived" [e47]:
+         - /url: #b
```

`changed: false` means the action altered nothing visible. The whole new `snapshot` comes back when
the tab is on another page (another host or path; a new query string is the same page), and when the
changes are longer than 60% of the snapshot.

camofox-browser numbers refs afresh in every snapshot, so one new element near the top renames all
that follow. Bilatu matches each snapshot with the last one and keeps the ref of every element that is
still there. A snapshot does not say which element a line is, so Bilatu goes by what is around it, and
in doubt gives a new ref rather than let one pass to another element:

- In a list item, table row, article or dialog of up to 60 lines, an element keeps its ref while all of
  that record reads the same. The values typed into a dialog's fields do not count.
- Elsewhere, it keeps its ref while its role, its name and the four nearest lines of content above and
  below it stay the same.
- Elements that nobody could tell apart keep their refs only while the page's text does not change.
- On another page every element gets a new ref. No ref is used twice in a tab.

New refs are listed in `changes`. A click on a ref that is gone is refused with the reason, and nothing is
clicked. Calls in one tab run one after another. When a snapshot fails, or Bilatu restarted, call
`browse_snapshot` before using a ref.

camofox-browser sends a snapshot longer than 80,000 characters in parts. Bilatu joins up to six of
them (about 450,000 characters); beyond that, or when the page
keeps changing meanwhile, `partial: true` says the rest was not read. On such a page, Bilatu reads the parts
with the element and what is around it again right before a click, and refuses the click when it changed.

On a saved support page (a 15,180 character snapshot), opening it and then opening a menu, getting a
dialog, clicking without effect and closing both returned 76,937 characters before and 16,552 with
`changes`.

## Waiting, finding and reading

| Call | Use |
| --- | --- |
| `browse_open(url, wait_for="…")`, `browse_act(…, wait_for="…")` | Wait up to 20 seconds for a text to appear. The answer's `wait_for` says whether it did. |
| `browse_act(tab_id, "wait", wait_for="…")` | Only wait. |
| `browse_snapshot(tab_id, find="…")` | The lines holding a text, with their refs and the lines that hold them (at most 20 matches). |
| `browse_snapshot(tab_id, offset=…)` | The next part of a long snapshot, from `next_offset`. |
| `browse_read(tab_id, query="…", max_chars=…)` | The tab's page as Markdown, with `fetch`'s `toc`, `section` and `must_contain`. Pass its `next_offset` as `offset` to continue the Markdown. No refs or link addresses. |
| `browse_screenshot(tab_id)` | A chart, map or layout whose meaning is visual. |

A snapshot comes between two marker lines with the same random mark, so that text of the page cannot
pass for Bilatu's own; notes such as `next_offset` follow after the second. Offsets count the
snapshot's characters, without the markers.

`max_chars` limits what `browse_open`, `browse_act` and `browse_snapshot` return. `browse_close` fails
when the browser did not close the tab.
