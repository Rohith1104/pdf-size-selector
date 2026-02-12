# PDF Size Selector App

This app lets users:

- Upload one or more PDF input sheets.
- Auto-detect available sizes in each PDF.
- Select Cut Numbers and Sizes using chip-style filters.
- View only rows for selected filters.
- Download filtered data as Excel (`.xlsx`) or PDF (`.pdf`).

## Local Run

```bash
python -m venv .venv
.venv\\Scripts\\activate
pip install -r requirements.txt
streamlit run app.py
```

## Deploy As A Web App (for your friend in Jordan)

### Option 1: Streamlit Community Cloud (fastest)

1. Push this project to GitHub.
2. Go to https://share.streamlit.io and sign in.
3. Click `New app` and select your repo.
4. Set `Main file path` to `app.py`.
5. Deploy.

After deploy, you get a public HTTPS URL. Share that URL with your friend and he can use it from Jordan directly in browser.

### Option 2: Deploy with Docker (any cloud/VPS)

Build and run locally:

```bash
docker build -t pdf-size-selector .
docker run -p 8501:8501 pdf-size-selector
```

Then deploy the same image to any provider (Render, Railway, Azure, AWS, GCP, DigitalOcean).

## Production Notes

- Keep `requirements.txt` updated before redeploying.
- Uploaded PDFs are processed in memory and are not stored permanently by app logic.
- If your sheets use unusual size formats, update `SIZE_VALUE_PATTERN` in `app.py`.
