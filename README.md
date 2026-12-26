# Readwise Reader ↔ MarginNote 5

Send selected PDFs and EPUBs to MarginNote on a Mac. Copy new text highlights, initial comments and tags back to the original documents in Readwise Reader. Imports are manual. Once enabled, a per-user LaunchAgent checks for highlights every five minutes. No model or running agent is required.

**Experimental.** Tests use local HTTP servers and simulated macOS commands. The installed app's bridge credentials, file import behavior and Reader's PDF/EPUB matching need a live check on your Mac. Start with a disposable book and paper.

## Install

Use Python 3.10 or later and the same Mac that runs MarginNote 5. Keep the Python environment in a stable location that background jobs can access. From this repository's root, run

```sh
python3 -m venv "$HOME/.venvs/rwmn"
source "$HOME/.venvs/rwmn/bin/activate"
python -m pip install .
rwmn configure
rwmn doctor
```

- Get your [Readwise access token](https://readwise.io/access_token).
- In [MarginNote 5 → Settings → Lab → MarginNote CLI](https://www.marginnote.com/en/cli/), enable the local service and install its same-Mac helper. Use the local HTTP address and bearer token from the helper's connection configuration. Supply the actual port. The URL may include `/bridge/v1`. Enter the token alone, without the word Bearer.
- The external bridge address and token location depend on your installed helper. This tool assumes a loopback HTTP(S) bridge with bearer auth. It cannot pair a device, extract credentials or renew sessions. If your build does not expose this connection, stop before enabling the scheduler. A remote iPad connection is unsupported.
- Enter secrets at the local prompts only. Configure writes plaintext credentials with mode 0600 inside a private 0700 directory. For interactive use you can instead set `READWISE_TOKEN`, `MARGINNOTE_URL` and `MARGINNOTE_TOKEN`. The scheduler requires the saved configuration.
- Doctor checks Reader access and the local status and search routes. It does not modify your libraries.

## Send documents by hand

Tag documents in Reader, then preview and send them. You may also supply one or several Reader IDs directly.

```sh
rwmn list --tag to-marginnote
rwmn import --tag to-marginnote
# Or choose specific items
rwmn import --id READER_ID
rwmn status
```

The tool downloads the original file, checks its format, adds the Reader ID to the filename and asks macOS to open it with MarginNote 5. Accept any import dialog. A successful open alone leaves the document **pending**. A unique exact filename match in MarginNote search, followed by a successful excerpt lookup, links the document. Rerun the import after indexing or let the next normal sync check. A pending import is only opened again with `--reopen`. Linked documents are skipped.

If MarginNote uses an internal title, find the book by its title and link the pending import after verifying the correct edition. For a failed open, you can import the staged file from Finder before linking.

```sh
rwmn search "Exact title"
rwmn link READER_ID BOOKMD5
```

The second argument is the opaque MarginNote book ID from search. Do not compute it from the file. Linking enables processing of every available excerpt for that book, including existing excerpts and those in other study sets. There is no background download of newly tagged Reader documents.

## Restore a document removed from MarginNote

When MarginNote returns HTTP 404 with `DOCUMENT_NOT_FOUND` for a linked book's excerpts, the next normal sync marks it `missing`. Later syncs skip that document, including queued metadata, and continue with the other books. A dry run reports the missing book without changing its status. Empty excerpt lists, generic 404s and network failures do not mark a book missing. Removing a book from a study set alone may leave it available in the library.

Reader documents and highlights, local files and sync history are retained. A regular import, even by tag, skips missing books. To restore one explicitly, use the Reader ID shown by status.

```sh
rwmn status
rwmn reimport --id READER_ID
rwmn sync --dry-run --id READER_ID
```

Reimport checks the original link and searches for an exact filename match first. If needed it opens the cached original, downloading a validated replacement from Reader if the file is absent or invalid. Accept any import dialog. While indexing is pending, use `rwmn import --id READER_ID` to check again without reopening. For a renamed or ambiguous copy, verify the edition and use `rwmn link READER_ID BOOKMD5` to resume. Reimport restores the source file only. It cannot recover unsynced MarginNote annotations or copy Reader highlights back into MarginNote.

## Test one document, then enable automatic sync

Choose a distinctive sentence and add a comment and tag in MarginNote before the first run.

```sh
rwmn sync --dry-run --id READER_ID
rwmn sync --id READER_ID
rwmn sync --id READER_ID
rwmn status
rwmn enable
# Stop the LaunchAgent later without removing local history
rwmn disable
```

The dry run reads linked documents and counts candidate submissions. It does not write to Reader or change mappings. It cannot predict a duplicate response from Reader. The first normal sync can create real highlights. Confirm the result in Reader and repeat the test for each format before enabling. See [the smoke test](TESTING.md).

Enabling runs a connectivity check and loads `~/Library/LaunchAgents/local.rwmn.sync.plist`. It runs at load and every 300 seconds while logged in and awake. Keep MarginNote's local service available. If authorization expires, refresh it in MarginNote, repeat configure and doctor, then retry sync. Overlapping processes are locked out.

## What gets sent

1. Only registered Reader PDFs and EPUBs participate. Each MarginNote document excerpt ID is tracked separately from its mind-map card ID.
   Full text comes from the paginated excerpt list or the matching entry on the card. The document list preview is never submitted.
2. The matcher reads Reader HTML, ignores markup, normalizes spacing, common ligatures and line-end hyphenation, then requires a unique passage. It submits Reader's original text. Missing or repeated passages stay local. PDF coordinates are unavailable through this method. [Reader distinguishes PDF text and original views](https://docs.readwise.io/reader/docs/faqs/pdfs).
3. If several excerpt IDs match the same unique passage in one document, the tool sends it once and combines distinct initial comments and tags. It removes a standalone hashtag comment only when it matches a tag. Inline hashtags stay in the note. A local digest of the matched passage identifies later copies in that document.
4. The first Reader request contains only the parent ID and text. HTTP 200 means an existing highlight and leaves it untouched. For HTTP 201, the tool stores the new ID, checks its parent and current metadata, and attaches the initial comments and tags only if both fields are empty. Multiple text comments are separated by blank lines. Subsequent edits, removals, images, handwriting and equation screenshots are outside scope. Selectable equation characters may be treated as ordinary text.
5. Finished rows are never replayed. The local queue retries temporary failures during the next scheduled run. A metadata retry rechecks Reader before writing. There is no atomic compare-and-set in Reader, so avoid concurrently editing a newly created highlight during its first sync. If a create response is lost, a later duplicate is preserved and its comments may need manual recovery.

| Status | Meaning and action |
| --- | --- |
| missing | Sync is paused. Use `rwmn reimport --id READER_ID` to restore this document. |
| pending | Finish import or link the document manually. |
| synced / existing | Completed, already present in Reader, or linked to another copy of the same passage. |
| metadata | Initial comment/tag delivery is unfinished. Retry sync. |
| protected | Reader already had metadata during a delivery attempt. Verify the result in Reader. |
| unmatched / rejected | Local match failed or Reader returned HTTP 400. Inspect the excerpt, then run `rwmn sync --retry --id READER_ID`. |
| text_unavailable | A card lacked a unique, complete text entry for the excerpt. Nothing was sent for it. The next sync retries automatically. |
| truncated / card_unavailable | The bridge omitted excerpts or cards. Check the app and retry. Only returned excerpts can be processed. |

## Privacy and operating limits

State lives in `~/Library/Application Support/rwmn/`. It includes original files, credentials, SQLite mappings, pending metadata and scheduler errors. Keep this directory private. Use a single Reader account and MarginNote library per state directory. Disable the service before moving the Python environment or switching accounts. The CLI never deletes Reader or MarginNote data.

Reader must provide a distributable raw source, up to 512 MiB, and readable HTML for matching. Scans, protected books, equations and complex layouts may fail. The downloader rejects redirects. There is no website scraping, external OCR or AI processing. The bridge client uses the [published MarginNote API schema](https://github.com/temsys-shen/marginnote-extension-docs/blob/main/openapi/plugin-api.yaml) and the Reader client uses the [Reader v3 API](https://readwise.io/reader_api).

## Optional agent skill

Copy [the skill directory](skills/readwise-to-marginnote/SKILL.md) into your agent's skills folder. With Codex, run the following from the repository root, provided the destination does not already exist.

```sh
mkdir -p "$HOME/.agents/skills"
cp -R skills/readwise-to-marginnote "$HOME/.agents/skills/"
```

Start a new session and ask it to import the PDFs and EPUBs tagged `to-marginnote`. The skill uses the installed CLI. See [testing instructions](TESTING.md) for the offline suite.
