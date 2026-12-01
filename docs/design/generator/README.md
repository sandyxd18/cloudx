# CloudX console design generator

Builds `../cloudx-console.figcraft` (all dashboard pages, Cloudscape dark replica) from the React sources.

    python3 extract.py ../../../services/dashboard/frontend/src/pages   # writes pages.json
    OUT=/tmp/cloudx-console.figcraft python3 build.py

Open the output in FigCraft, then run the `text.refit` command once: text is written at 1x1 px and
refit measures it and lays out every auto-layout frame. Save it over `../cloudx-console.figcraft`.

- `fcb.py`: minimal writer for the `.figcraft` document format.
- `extract.py`: regex pass over each page (titles, h2 sections, columns, key-value labels, form fields, tabs, buttons).
- `build.py`: shell (top nav from `../cloudx-dashboard.figcraft`, side nav from `Layout.jsx`), generic renderer,
  sample data, special pages (Sign in, Topology, Console) and per-page overrides (`OVERRIDE`).
