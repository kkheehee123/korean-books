# Build

`index.html` at the repo root is generated, not hand-edited. GitHub Pages serves
it at <https://kkheehee123.github.io/korean-books/>.

## How the monthly rebuild works

`.github/workflows/monthly-catalog-update.yml` runs on the 1st of every month
(14:00 UTC) and from the **Run workflow** button on the Actions tab. It:

1. crawls the whole FCPL Korean collection (`korean_book_finder.py --max 4200`),
2. rebuilds the page from the cache (`--rebuild --out ../index.html`),
3. refuses to publish a page that looks truncated,
4. commits `index.html` plus the refreshed `cache.json` / `catalog_state.json`.

## Why the cache is committed

`cache.json` holds the Aladin/YES24 lookup for every ISBN already seen (~4,100
books). It is committed so each run only looks up books that are genuinely new —
without it every run would redo all ~4,100 lookups. `catalog_state.json` records
the date and size of the last complete crawl, which is how `--rebuild` knows to
leave out books the library has withdrawn.

## Credentials

There are none. The FCPL catalog and the Aladin / YES24 product pages are public
and unauthenticated, and the workflow pushes with the automatic `GITHUB_TOKEN`.
**Add no secrets for this workflow.** This repository is public, so never commit
a `.env` file, key or token here — `.gitignore` is set up to catch the usual names.

Two optional, non-secret page extras can be set as repository **variables**
(Settings → Secrets and variables → Actions → Variables); both appear in the
published HTML, so neither belongs in Secrets:

| Variable | Effect |
| --- | --- |
| `KBF_FEEDBACK_URL` | adds a "의견 보내기 Feedback" link to the header and footer |
| `KBF_GOATCOUNTER_CODE` | adds the GoatCounter visit counter for `<code>.goatcounter.com` |

## Running it locally

```sh
cd build
python korean_book_finder.py --max 4200            # crawl, update cache.json
python korean_book_finder.py --rebuild --max 4200 --out ../index.html
```

Python 3.12, standard library only — nothing to install.
