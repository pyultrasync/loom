# tests/fixtures — provenance

`plane_list_page_nonfinal.json` and `plane_list_page_final.json` are DERIVED from
the 2026-08-02 single-page live Plane CE v1.4.0 capture
`tests/fakes/recorded/states-list.json`. The real envelope and the five state
records are reused verbatim; the only synthesized deltas are `next_page_results`
(true on the non-final page) and the split of the five records across two pages.
The real `next_cursor` value `1000:1:0` is reused as the page cursor.

FOLLOW-UP: re-capture a natural >1-page live probe once a
>100-item workspace exists and swap the derived pages in — a real mid-sequence
page may carry different cursor semantics.
