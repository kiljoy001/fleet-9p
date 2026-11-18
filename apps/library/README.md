# Library

A 9vm data app for PDFs and ebooks.  The tablet sees it through the
existing fleet namespace:

```text
fleet/library.status
fleet/library/index
fleet/library/books/<id>/meta
fleet/library/books/<id>/book.pdf
fleet/library/books/<id>/cover.png
fleet/library/books/<id>/cid
```

The backend is deliberately ordinary files, so it needs no database and
no custom Dis server for the first version.  `apps/library.pod` exports
the data tree with `/dis/export.dis`.

## Build the catalog

```sh
cd /home/scott/Repo/fleet-9p
python3 apps/library/ingest.py
```

Default scan roots:

- `~/Dropbox`
- `~/Documents/books`

Default output:

- `/home/scott/Repo/library/data`

The tree is:

```text
data/
  library.status          tile subtitle + health path
  library/
    status
    index                 libtab catalog
    books/<id>/
      meta
      book.pdf
      cover.png
      cid                 empty until published to IPFS
```

Books are hardlinked into the tree when possible, otherwise copied.
The default shelf is **private**.  Nothing is uploaded to IPFS by the
ingest step.

Useful options:

```text
--shelf public            mark every ingested book public
--limit N                 ingest only the first N unique books
--copy                    copy instead of hardlink
--no-cover                skip cover rendering
--dry-run                 list what would be ingested
```

PDF metadata and covers come from `pdfinfo` and `mutool`; EPUB metadata
and covers come from the OPF package.  MOBI/AZW3/DJVU are indexed but
currently fall back to filename metadata.

## Run the pod

```sh
.venv/bin/fleetd --manifest apps/ --namespace-port 5658
```

Then:

```sh
9p -a 'tcp!127.0.0.1!5658' read /library.status
9p -a 'tcp!127.0.0.1!5658' read /library/index
```

The tablet's existing `fleet` mount reaches the same tree.

## Private and public shelves

Dropbox contains tax documents, IDs, business files and copyrighted
books.  Keep the default private.  A book becomes public only when it is
explicitly published:

```text
shelf=private   local reading, never announced to IPFS/Gemini
shelf=public    publishable; allowed in the Gemini catalog and IPFS pins
```

The future `publish` step should:

1. add the book to IPFS and pin it;
2. write the CID to `books/<id>/cid`;
3. set `shelf=public`;
4. update `index` and `library.status`.

Never publish a private book just because it is in the library.

## Readers

- **PDF** — render pages on the Linux side with `mutool draw` and serve
  `books/<id>/pages/<n>.png`; the Wada view displays images and page
  navigation.  Do not try to implement PDF parsing in Dis.
- **EPUB** — parse the EPUB package (zip + OPF + XHTML) in Dis and emit a
  page/document model for the Wada reader; text and images are already
  in the container.
- **MOBI/AZW3** — convert to EPUB/text on the Linux side first.  Treat
  native MOBI parsing as a later problem.

The Wada app should reuse the media-player listing shape: cover grid,
title/author, detail view, reader.  The backend stays a file tree.

## IPFS

`cid` is reserved per book.  The remote IPFS node on
`rentonsoftworks.coin` is the eventual publisher; until then the local
Kubo node can be used with a private shelf for testing.

Do not expose the Kubo API to the tablet.  The 9vm service/provider is
the only thing that talks to IPFS.
