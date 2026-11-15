# OpinionPulse — AI-Powered Multi-Source Feedback Intelligence System

OpinionPulse is a Flask and PostgreSQL web application for collecting product feedback, storing customer reviews, and presenting sentiment and product-aspect insights. In the current version, reviews can be collected through configured **Amazon India Apify Actors**, supplied through a direct Amazon product URL, or imported from a CSV file.

> **Project status:** This repository describes the code included in this release. Although the project name says “Multi-Source”, the current live scraper integration in `app.py` is Amazon-focused; CSV upload is also supported. Other marketplace integrations are not included in this version.

## Features in this version

- User registration and login with Werkzeug password hashing.
- Product discovery using a configured Apify product-search Actor.
- Review extraction from a selected Amazon product or a direct product URL using a configured Apify review Actor.
- CSV review import.
- PostgreSQL storage for users, categories, products, product features, review sources, reviews, analyses, analysis results, and per-review aspects.
- Overall sentiment classification using VADER when installed, with a lightweight lexicon fallback.
- Rule/dictionary-based aspect detection. One review may contribute to multiple aspects, and sentiment is scored on the clause containing the detected aspect.
- Feature-level sentiment counts, evidence snippets, and a saved analysis-history view.
- A simple rule-based suggestion that identifies the feature with the largest negative-mention count.
- A priority-ordering simulation with aging for review processing, included as an Operating Systems course concept.

## Technology stack

| Layer | Technologies |
|---|---|
| Frontend | HTML, CSS, Jinja templates, JavaScript, Chart.js (loaded by the result template) |
| Backend | Python, Flask |
| Database | PostgreSQL, psycopg2 |
| Review extraction | Apify Actors, Python Requests |
| Sentiment | VADER Sentiment (`vaderSentiment`) with fallback lexicon |
| Configuration | `python-dotenv` |

## Repository structure

```text
OpinionPulse/
├── app.py
├── requirements.txt
├── README.md
├── .gitignore
├── .env.example
├── static/
│   └── style.css
└── templates/
    ├── base.html
    ├── login.html
    ├── register.html
    ├── dashboard.html
    ├── analyser.html
    ├── analysis_result.html
    ├── products.html
    ├── reviews.html
    ├── history.html
    └── history_detail.html
```

## Requirements

- Python 3.10 or later (use a version supported by the packages in `requirements.txt`).
- PostgreSQL server.
- An Apify account and suitable Actor access if you want to use Amazon product search/review extraction.
- Internet access for Apify API calls and frontend libraries loaded by the page.

## Setup on Windows

### 1. Clone the repository

```powershell
git clone https://github.com/<YOUR-USERNAME>/<YOUR-REPOSITORY>.git
cd <YOUR-REPOSITORY>
```

Or download the repository ZIP and extract it.

### 2. Create and activate a virtual environment

```powershell
py -m venv venv
.env\Scripts\Activate.ps1
```

If PowerShell blocks activation, use Command Prompt instead:

```bat
venv\Scripts\activate.bat
```

### 3. Install Python dependencies

```powershell
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 4. Create the PostgreSQL database

In pgAdmin, create a database named `ai_analyser` (or choose another name and set `DB_NAME` in `.env`). The application creates its tables and indexes on startup through `init_db()`; it does not seed demonstration products or reviews.

### 5. Configure environment variables

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Open `.env` and set your own values:

- `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`
- `SECRET_KEY` — use a long random secret for local sessions.
- `APIFY_TOKEN` — your private Apify API token.
- Actor IDs, input JSON and output-field mappings if they differ from the example.

**Never commit `.env`.** It contains private credentials. `.gitignore` excludes it; `.env.example` contains placeholders and safe configuration examples only.

### 6. Run the application

```powershell
python app.py
```

Open <http://127.0.0.1:5000> in your browser and register an account.

## Apify configuration

The `.env.example` file contains the Actor IDs and input templates used by the project’s Amazon India configuration. Confirm that the Actor input schema and output field names still match the Actors available in your Apify account; Actor schemas, pricing and availability may change.

Important variables:

| Variable | Purpose |
|---|---|
| `APIFY_TOKEN` | Private API token used for Apify requests |
| `APIFY_PRODUCT_SEARCH_ACTOR_ID` | Actor used to search for products |
| `APIFY_PRODUCT_SEARCH_INPUT_JSON` | JSON input template; `{{query}}` is replaced with the search phrase |
| `APIFY_PRODUCT_TITLE_FIELD` / `APIFY_PRODUCT_URL_FIELD` | Product title and URL field paths in Actor output |
| `APIFY_REVIEW_ACTOR_ID` | Actor used to extract product reviews |
| `APIFY_REVIEW_INPUT_JSON` | JSON input template; `{{url}}` is replaced with the product URL |
| `APIFY_REVIEW_TEXT_FIELD` etc. | Output field paths used to map review text, reviewer, rating, date and ID |

The sample review input is capped at 10 reviews per product. Adjust the cap in your private `.env` only after checking the Actor’s limits and pricing.

## CSV upload format

The analyser accepts a CSV file and a product name. The importer recognises these column names:

| Data | Accepted column names |
|---|---|
| Review text (required) | `review_text`, `review`, `text` |
| Reviewer | `reviewer_name`, `reviewer` |
| Rating | `rating`, `stars` |
| Review date | `review_date`, `date` |
| External review ID | `review_id`, `id` |

Example:

```csv
reviewer_name,rating,review_text,review_date,review_id
Customer 1,5,"Camera is clear and battery lasts all day",2026-10-10,REV-001
Customer 2,2,"Battery drains quickly and the phone heats up",2026-10-11,REV-002
```

If you use a synthetic/demo dataset for a presentation, clearly identify it as fictional test data rather than genuine marketplace feedback.

## Database tables

The application creates or migrates the following tables in `init_db()`:

- `app_users` — registered users and password hashes.
- `categories` — product categories.
- `products` — products and source metadata.
- `product_features` — detected/product feature names.
- `review_sources` — source labels such as Amazon or CSV Upload.
- `reviews` — review text, rating, date, reviewer and external ID.
- `analyses` — saved analysis totals and the generated suggestion.
- `analysis_results` — aggregated positive/negative/neutral counts by feature.
- `review_aspects` — per-review aspect sentiment, confidence and evidence.

The database name defaults to `ai_analyser`, but it can be changed with `DB_NAME`.

## How analysis works

1. Reviews are read from PostgreSQL after extraction or CSV import.
2. The priority scheduler orders reviews with negative reviews assigned higher initial priority; an aging calculation adjusts waiting-task priority.
3. Overall sentiment is scored using VADER if available, otherwise a small fallback word lexicon is used.
4. The aspect detector searches a configurable alias dictionary in `ASPECT_ALIASES` in `app.py`.
5. Text is split into clauses around contrast words and punctuation. When an aspect is found, the clause containing it is scored.
6. Aspect-level results and evidence are saved in `review_aspects`; feature totals are saved in `analysis_results`.
7. The current recommendation logic selects the feature with the largest negative mention count and creates **one rule-based suggestion**.

## Important limitations

- The sentiment and aspect pipeline is a VADER/lexicon plus dictionary/rule-based approach. It is **not** a fine-tuned transformer model or a generative AI recommendation model.
- The current recommendation is a single rule-based suggestion based mainly on the highest negative aspect count; it does not yet produce a ranked, multi-feature action plan.
- Aspect dictionaries may miss implicit aspects, sarcasm, domain-specific phrases or synonyms not listed in `ASPECT_ALIASES`.
- The confidence value is a heuristic score from the current scoring function, not a statistically calibrated probability.
- Amazon extraction depends on the configured Apify Actors, account permissions, their current schemas, and any applicable platform/Actor terms and costs.
- The OS scheduling feature is a sequential priority-ordering simulation with aging. It does not implement actual multiprocessing, multithreading, locks, or producer-consumer synchronization.
- This is an academic/local-development project, not a production-hardened service. Add production security controls before deployment (for example, CSRF protection, rate limiting, secure cookie settings, robust secret management, and deployment-grade server configuration).

## Operating Systems and DBMS concepts demonstrated

**Operating Systems:** The review pipeline demonstrates priority scheduling and aging by calculating an order in which review tasks are processed. It is a simulation in application code, not a separate OS kernel scheduler.

**DBMS:** PostgreSQL relational tables, primary and foreign keys, unique constraints, indexes, joins, transactions, and cascading relationships support user, product, review and analysis data.

## Troubleshooting

- **Database connection error:** Confirm PostgreSQL is running and the `.env` database name, user, host, port and password are correct.
- **Apify HTTP 400:** Compare the JSON in `APIFY_PRODUCT_SEARCH_INPUT_JSON` or `APIFY_REVIEW_INPUT_JSON` with the current Actor input schema. Remove unsupported fields and verify the output field mappings.
- **No products shown:** Check the product Actor ID, search input template, title field and URL field.
- **Reviews not imported:** Check the review Actor ID, URL input template and review output field mappings. Confirm the Actor returned dataset items.
- **VADER import error:** Reinstall dependencies with `pip install -r requirements.txt`; the code also contains a basic fallback scorer.

## Contributing

For a class project, fork the repository or create a branch, make changes, test locally, and open a pull request. Do not include credentials, personal customer data, or private database exports in commits.

## License

No license is currently included. Add a license file if you intend to grant others permission to use, modify or distribute this project.
