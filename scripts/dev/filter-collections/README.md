# Filters as collections: Legal and Marketing

Ingest documents into knowledge filters through the public API, add and remove
them afterwards, then search, chat and browse the UI scoped to each filter.
`demo.sh` runs it with `curl`;
`filter-collections.postman_collection.json` has the same calls for Postman.

## Setup

1. Start the stack with collection filters enabled:

   ```bash
   # .env
   OPENRAG_FILTER_COLLECTIONS_ENABLED=true
   ```

   Restart the backend after changing it. Under Compose, recreate the backend
   container (`docker compose up -d --force-recreate openrag-backend`).

2. Create an API key with `knowledge:upload`, `knowledge:read:own`,
   `kf:create`, `kf:read`, `kf:edit:own`, `search:use` and `chat:use`, plus
   document delete for cleanup.

3. Run it:

   ```bash
   export OPENRAG_URL=http://localhost:3000   # the frontend
   export OPENRAG_API_KEY=orag_...
   ./demo.sh            # every step, pausing at the UI step
   ./demo.sh cleanup    # remove the demo filters and documents
   ```

   `jq` is required. Set `DEMO_NO_PAUSE=1` to run straight through.

## Steps and what to expect

| Step | What happens | Expect |
| --- | --- | --- |
| 0. Preflight | Ingest into a filter that doesn't exist. | `OK`. A 400 means the flag is off; the script stops and says so. |
| 1. Documents | Show the four sample files. | Two legal (NDA, privacy policy), two marketing (campaign brief, brand voice). |
| 2. Filters | Create Legal and Marketing with no conditions. | Two filter IDs, saved to the state file for cleanup. |
| 3. Ingest | Upload each pair with `filter_ids`, wait for both tasks. | Both tasks `completed`. |
| 4. Membership | Read each filter back. | Each has `labels: ["collection:<its id>"]`. |
| 5. Search | One query with no filter, then Legal, then Marketing. | All four files, then the two legal, then the two marketing. |
| 6. Chat | Chat with `filter_id` = Legal. | Sources are the legal documents only. |
| 7. UI | Presenter shows the same filters in the browser. | Filter list reads "Collection". Selecting a filter scopes the Knowledge table and chat to its members. Saving the panel keeps membership. |
| 8. Guardrails | Ingest into an unknown filter, then into a PDFs-only filter, then add an existing document to the PDFs-only filter. | 404, then 400 with `scoped_by` twice. No task is created. |
| 9. Add | `POST /v1/knowledge-filters/{id}/documents` with `action: add`, for the NDA and a file that doesn't exist. Then send the same add again. | The NDA is under `updated` and the missing file under `not_found`. The NDA shows up in both Legal and Marketing searches. The repeat puts it under `unchanged`. |
| 10. Remove | The same endpoint with `action: remove` for the NDA on Marketing. | The NDA is under `updated`. Marketing searches no longer return it; Legal still does. |

Documents are named by filename or document ID, up to 100 per request. The
endpoint needs `kf:edit:own` and the same flag as ingest. MCP clients get it
as the tool `openrag_update_filter_documents`.

## Known limits

- The UI shows membership but can't edit it. Use the API or MCP.
- A filter that has other conditions (for example, PDFs only) can't take
  members; that is what step 8 shows. Removing from such a filter is allowed.
- Add and remove change only the caller's own chunks of a document.

## Troubleshooting

- **Step 0 says collection filters are off:** the backend didn't pick up the
  flag. Check `docker compose exec openrag-backend env | grep FILTER_COLLECTIONS`.
- **Step 0 gets 401 or 403:** the key is wrong or missing a scope.
- **A task fails:** check the backend logs; the ingest pipeline (Langflow,
  Docling) must be healthy.
- **Search returns nothing:** indexing can lag a second or two behind task
  completion. Rerun the search.
- **Leftovers from an earlier run:** `./demo.sh cleanup` reads the IDs from
  `$TMPDIR/filter-collections-demo.env`. If that file is gone, delete the
  filters in the UI and the documents from the Knowledge page.
