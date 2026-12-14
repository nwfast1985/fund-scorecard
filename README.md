# Fidelity Fund Scorecard

A self-updating scorecard for 206 Fidelity funds. Every weeknight a free GitHub job pulls fresh prices, recalculates returns, risk and the signal, and republishes the page.

## Setup (about 10 minutes, one time)

1. **Make a free GitHub account** at github.com if you don't have one.
2. **Create a repository.** Click **New**, name it `fund-scorecard`, set it to **Public** (free hosting needs public), and click **Create repository**.
3. **Upload the files.** On the new repo page click **uploading an existing file**, then drag in everything from this folder: `index.html`, `data.json`, `funds.csv`, `requirements.txt`, `README.md` and the `scripts` folder. Click **Commit changes**.
4. **Add the workflow file.** GitHub's uploader skips hidden folders, so add this one by hand: click **Add file → Create new file**, type `.github/workflows/update.yml` as the name, paste in the contents of that file from this folder, and commit.
5. **Let the job save its results.** Go to **Settings → Actions → General → Workflow permissions**, choose **Read and write permissions**, and save.
6. **Turn on the website.** Go to **Settings → Pages**. Under **Source** pick **Deploy from a branch**, branch **main**, folder **/ (root)**, and save. After a minute the page shows your link, like `https://yourname.github.io/fund-scorecard/`.
7. **Run the first update now.** Go to the **Actions** tab, click **Nightly fund update**, then **Run workflow**. In 2 to 3 minutes the starter data is replaced with live prices.

Bookmark the link on your dad's phone (Share → Add to Home Screen makes it feel like an app).

## Optional: backup data source

Yahoo data occasionally misses a fund. A free Tiingo key fills the gaps:
sign up at tiingo.com, copy your API token, then in the repo go to **Settings → Secrets and variables → Actions → New repository secret**, name it `TIINGO_KEY`, and paste the token.

## How it runs

- **Nightly**, Tuesday through Saturday at 9:15 pm Eastern (covering Monday to Friday closes).
- **Monthly**, in the first days of each month, fund assets are refreshed too.
- **Month-end snapshots** are kept in `snapshots/`. The signal column shows an arrow when a fund moved up or down a tier since last month.
- If a fund can't be fetched, its last good numbers stay and it's listed at the bottom of the page.

## Changing the fund list

Edit `funds.csv` on GitHub (pencil icon). Add a row with ticker, name and one of these categories:
LARGE CAP GROWTH, LARGE CAP BLEND, LARGE CAP VALUE, MID-CAP GROWTH, MID-CAP BLEND, MID-CAP VALUE, SMALL CAP GROWTH, SMALL CAP BLEND, SMALL CAP VALUE, INTERNATIONAL, SELECT PORTFOLIOS, SECTOR ETFs, SPECIALTY, REAL ESTATE, ASSET ALLOCATION, TAXABLE BOND, HIGH-YIELD BOND, MUNICIPAL BOND.

## The signal

Funds are ranked within their category on 1, 3 and 5 year returns (30/40/30), with 15% of the score given to lower volatility. Top quarter is Leader, then Strong, Fair, Lagging. Weights live at the top of `scripts/scorecard.py` if you want to tune them. It's a screen of past performance, not investment advice.

## Notes

- Bond yields and durations come from the starter data and aren't refreshed automatically yet.
- Annuity (VIP) funds and money markets aren't included; public data for VIP funds is thin.
