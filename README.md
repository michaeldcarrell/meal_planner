# Meal Planner

Plans the household's weeknight dinners (plus any breakfasts and lunches you add) with Claude,
learns from 👍/👎 ratings and swaps, puts each meal on a shared Google Calendar, emails the week's summary, and fills the
King Soopers cart through the Kroger API.

## How a week works

1. **Sunday 8am (Denver)** — Airflow's `meal_plan_weekly` DAG POSTs to
   `/internal/generate-week/`. The app asks Claude for the meals in the Preferences page's
   meal schedule (default: dinners Mon–Fri; any mix of breakfasts, lunches and dinners per day),
   mixing well-liked repeats with new recipes, avoiding recent meals,
   disliked/archived recipes and recent swap reasons. Each meal becomes a calendar event,
   and everyone on the allowed list with *receives plan email* gets the summary. The email
   also links to last week's meals so people can rate them.
2. **During the week** — anyone signed in can open the plan to:
   - 👍 or 👎 a recipe (with an optional comment). Ratings are per person, per recipe.
   - **Replace** a dinner. Either type a hint ("something quicker", "no pasta") and Claude
     suggests one, or pick any recipe in your library (favorites first, then your own). The calendar event updates, and the swapped-out
     dish plus the hint are remembered as a soft dislike.
   - **Lock** a dinner, so that *Regenerate unlocked* keeps it.
   - **Add** a meal to just this week (pick a day, breakfast/lunch/dinner, and any recipe from your library or a
     suggestion), **move** one to another day (it trades places if that day is taken, and its
     calendar event moves too, keeping its time), or **remove** one with its trash button. Removed meals aren't re-planned that week.
   - **Never suggest** a recipe again (archive it).
   - **Add your own recipes** (Recipes → *Add a recipe*): import one from a website, photos of a
     cookbook page or recipe card, or pasted text (Claude reads it into the form so you can check it
     over before saving), or type it in. Pick which meals it suits; the planner works recipes you've
     added into your weeks. Any recipe can be **edited** from its page (*Edit recipe*).
3. **Shopping** — the Groceries page merges every ingredient by grocery item and leaves
   pantry staples unchecked. *Add to King Soopers cart* matches each item to a product at your
   store and adds 1 of each for pickup. The chosen product is remembered per item; fix wrong
   matches in Admin → Grocery products. Checkout still happens in the King Soopers app,
   because the Kroger API can't place orders.
4. **Ask the assistant** — in households where it's switched on, the chat button (bottom right)
   answers questions about the plan, recipes, groceries and preferences, and can make the changes
   the app's pages can, including adding a recipe you describe and editing a recipe's ingredients
   and instructions ("add a sauce to this recipe"). Each change shows up as a card with **Confirm** and **Cancel**; nothing happens until
   it's confirmed, and most changes can be undone from the card. Admin → Chat actions keeps the record.

## Setup

1. **Database** — create a `meal_planner` database on the same Cloud SQL instance Simpli Budget
   uses (same `mdc_admin` login; this host is already an authorized network). Migrations run
   automatically when the container starts.
2. **Environment** — set these in the Portainer stack's *Environment variables* (Portainer writes
   them to `stack.env`; for a local `docker compose up`, put them in a `stack.env` here). Never commit either:
   - `SECRET_KEY`, `APP_BASE_URL` (e.g. `https://meals.carrell.us`)
   - `DB_HOST`, `DB_USER`, `DB_PASSWORD` — Simpli Budget's `CBA_POSTGRES_DB_HOST/USER/PASS`; `DB_NAME=meal_planner`
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` — OAuth client for Google sign-in. Add
     `<APP_BASE_URL>/accounts/google/login/callback/` as an authorized redirect URI.
   - `ANTHROPIC_API_KEY` (Simpli Budget's), and optionally `CLAUDE_MODEL` (default `claude-opus-5-5`)
   - `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` — Airflow's `SMTP_LOGIN` / `SMTP_PASSWORD` (Gmail app
     password); `DEFAULT_FROM_EMAIL` must be an address that account can send as (e.g. `budget@carrell.us`)
   - `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET` — from developer.kroger.com. Register the
     redirect URI `<APP_BASE_URL>/kroger/callback/`; the app needs the Cart, Products and
     Identity APIs.
   - `KROGER_API_BASE` — optional; set to `https://api-ce.kroger.com/v1` while the Kroger app is
     still in the certification environment (default is production, `https://api.kroger.com/v1`)
   - `INTERNAL_API_SECRET` — the same value as `MEAL_PLANNER_SECRET` in Airflow's `.env`
   - `CHAT_HOUSEHOLD_IDS` — optional, comma-separated household ids that get the assistant chat
     (empty: off everywhere); `CHAT_MODEL` defaults to `claude-opus-5-5`. Uses `ANTHROPIC_API_KEY`.
   - `PIXABAY_API_KEY` — optional, free with a Pixabay account (shown at pixabay.com/api/docs/). New recipes get a stock photo in the
     background; without it they have none until someone adds their own. To fill in recipes that
     existed before the key was set, run `docker exec meal_planner python manage.py fetch_recipe_photos`.
3. **Google Calendar** — put a service account JSON key at
   `/home/michael/apps/meal_planner/secrets/google_service_account.json` (mounted by absolute path).
   The existing gspread service account works if the Calendar API is enabled for its project.
   Share the target calendar with the service account's email ("Make changes to events").
4. **Start** — deploy the Portainer stack (git-backed, this repo). The app listens on host port 8006 and joins
   the `proxy` network as `meal_planner`. Add an NPM proxy host and a Pi-hole record for the
   public hostname.
5. **First run** — run `docker exec -it meal_planner python manage.py createsuperuser`. Then in
   `/admin/`:
   - Add everyone who may sign in under *Allowed users*, and group them under *Households*
     (each membership chooses whether that person gets the household's weekly email). Each
     household has its own plans, recipes, preferences, store, calendar and King Soopers
     account; someone in several switches between them from the menu beside the logo. An
     allowed user who isn't in any household gets one of their own on first sign-in.
   - Fill in each household's *Household settings*: servings, breakfast/lunch/dinner event times and lengths,
     and pantry staples. Which meals to plan is set on the Preferences page.
   - To find the store ID, run `docker exec meal_planner python manage.py kroger_locations <zip>`.
6. **Connect King Soopers** — open Groceries → *Connect your account* and sign in with the
   household's King Soopers login.

## Manual runs

```bash
docker exec meal_planner python manage.py generate_meal_plan [--household ID] [--week-start 2026-11-01] [--regenerate] [--email]
```

## Tests

```bash
SECRET_KEY=dev python manage.py test meals   # SQLite, no network; Claude/Calendar/Kroger are mocked
```
