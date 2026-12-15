# Developer scripts

Scripts for trying out a feature by hand against a running OpenRAG stack: demos,
PR test walkthroughs and repro scripts. They are not part of the product, CI or
the published docs.

Each script gets its own folder:

```
scripts/dev/<feature>/
  README.md     what it shows, setup, and what to expect at each step
  demo.sh       the runnable script (any name is fine)
  documents/    sample files it ingests, if any
  *.postman_collection.json   optional, the same calls for Postman
```

Conventions:

- Talk to the stack over HTTP only (`curl`, the SDK or Postman), so a script
  works against any deployment, not just a local checkout.
- Read `OPENRAG_URL` (default `http://localhost:3000`) and `OPENRAG_API_KEY`
  from the environment. Never commit a real key.
- List the feature flags and API key scopes it needs, and check the flags
  before changing anything.
- Provide a `cleanup` command that removes everything the script created.

| Folder | What it shows |
| --- | --- |
| [`filter-collections/`](filter-collections/) | Ingest into Legal and Marketing filters, add and remove documents, then search, chat and browse the UI scoped to each. |
