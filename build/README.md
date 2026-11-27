# Build

`index.html` at the repo root is generated, not hand-edited. GitHub Pages serves
it at <https://kkheehee123.github.io/korean-books/>.

## How the monthly rebuild works

`.github/workflows/monthly-catalog-update.yml` runs at **9 AM Eastern on the 1st
of every month**, and from the **Run workflow** button on the Actions tab. It:

1. crawls the whole FCPL Korean collection (`korean_book_finder.py --max 4200`),
2. rebuilds the page from the cache (`--rebuild --out ../index.html`),
3. refuses to publish a page that looks truncated,
4. commits `index.html` plus the refreshed `cache.json` / `catalog_state.json`.

GitHub cron is UTC and has no concept of DST, so 9 AM Eastern is two different
UTC times: 13:00 in summer (EDT) and 14:00 in winter (EST). The workflow is
scheduled at **both**, and a small `gate` job asks the tz database which one is
really 9 AM in New York and skips the other — so exactly one run happens per
month, and the skipped firing shows as "skipped" rather than failing. Manual
runs bypass the gate and always proceed.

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
