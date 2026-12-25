# Verification

## Offline suite

Run from the checkout on Python 3.10+.

```sh
python3 -W error -m unittest discover -v
```

Tests use a loopback HTTP server, ephemeral credentials, synthetic file fixtures, a real SQLite file and simulated macOS processes. They verify HTTP routes, request bodies, pagination, manual transfers, asynchronous indexing, title ambiguity safeguards, duplicate and metadata handling, retries, format validation, Unicode matching, file permissions, process locking and LaunchAgent generation. The PDF and EPUB fixtures test file signatures and container handling only. They are not rendering tests. The suite requires no live subscriptions or Reader writes.

## Live smoke test on a Mac

Use a disposable PDF with selectable text and a DRM-free EPUB with unique sample sentences. This test writes to your library. Keep the scheduler disabled until step 6.

1. Follow the README setup. Run `rwmn doctor`. If local authentication fails, check the helper's actual URL and bearer token. Confirm the app supports search, document excerpts and batch card reads.
2. Give just these two documents a unique Reader tag. Check the list, then import that tag. Confirm both appear and open correctly in MarginNote. Check `status`, resolve pending links and repeat the import. Expect no extra files or books.
3. On each document highlight a unique sentence, add a comment and a tag. Also highlight a repeated phrase, then add a drawing or image excerpt. Create a separate highlight with a note in Reader and highlight the same text in MarginNote.
4. Run `rwmn sync --dry-run`. Verify no change in Reader. Sync a single ID. Inspect Reader's notebook and text view for the selected document, checking passage, comment and tag. Verify the existing Reader note remains untouched. The other document should be unchanged.
5. Run a full sync twice. Check for duplicates, unexpected media and the repeated phrase queue. Edit and delete a successfully synced excerpt in MarginNote and verify Reader retains its first copy.
6. Enable the service. Add one new highlight, wait for a polling interval and check its arrival. Test sleep/wake and restart MarginNote. Inspect `~/Library/Application Support/rwmn/errors.log` for connectivity failures. Check again after a session renewal interval.
7. Disable the agent and verify `launchctl print "gui/$(id -u)/local.rwmn.sync"` no longer finds it. Remove test data manually if desired.

Record the Mac, app and Python versions, counts and any failed step. Do not include tokens, signed links, excerpts or personal book data in issue reports.
