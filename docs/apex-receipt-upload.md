# Attaching large receipts to Apex expenses

`apex_upload_expense_receipt` takes the file as `base64Content` or a `file_ref`. An agent
cannot type a large file's base64 into a tool argument, so for anything over ~100 KB (max
10 MB; PDF, JPEG, PNG, WebP, HEIC) use the two-step flow. The upload URL is on the
gateway's own origin (`BASE_URL`), the same host as the MCP endpoint.

1. `apex_create_receipt_upload` with `workspace_id`, `expense_id`, `fileName`,
   `contentMimeType`, `size_bytes` and `sha256`. Returns `upload_id`, `upload_url`,
   `method: "PUT"`, `headers` and `expires_at` (15 minutes).
2. PUT the raw bytes to `upload_url`:

   ```bash
   F=receipt.pdf
   curl -sS -X PUT -H 'Content-Type: application/pdf' --data-binary @"$F" '<upload_url>'
   # sha256 and size for step 1: sha256sum "$F"; stat -c %s "$F"
   ```

3. `apex_complete_receipt_upload` with the `upload_id`. It attaches the file exactly like
   `apex_upload_expense_receipt` (AI scan, duplicate detection) and returns the same result.

Rules: the URL is signed and bound to the upload id, expense, workspace, size and hash; it
works once. A wrong `Content-Type` is refused (415) and can be retried; a wrong size or
hash (400/413) spends the upload, so create a new one. Reusing a URL is 409; an expired
or forged one is 403/404. Bytes are streamed, held encrypted in Postgres
(`receipt_uploads`, deleted on completion or expiry) and never logged or audited. The
workspace is checked when the upload is created; Apex confirms the expense belongs to it
when the file is attached. `base64Content` and `file_ref` keep working.
