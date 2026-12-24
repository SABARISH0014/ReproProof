# Package index fixtures

`docs-example-excerpt.json` is an excerpt of a documentation example. It is
not a live capture of an index response.

- Source: the example JSON response for `GET /simple/beautifulsoup4/` at
  <https://docs.pypi.org/api/index-api/>, read on 24 Dec 2026.
- Kept: the project fields and every file listed for versions 4.0.1, 4.12.3
  and 4.13.0b2. Each kept value was copied from that page by a script.
- Removed: version 4.0.2 and the "More files" and "More versions"
  placeholder strings.
- Corrected: the published example is not valid JSON. It has no comma after
  the `project-status` object, so one was added.

The excerpt lists only some of the project's releases, so it must not be used
as evidence about which versions exist. The parsing edge cases in
`tests/test_python_simple_index.py` are synthetic and use the invented name
`sample-widget`.
