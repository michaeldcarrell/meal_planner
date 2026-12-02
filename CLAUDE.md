# CLAUDE.md

Django 6 app (Google login via allauth, gated by the `AllowedUser` table) that plans weeknight dinners. See README.md for the user-facing flow and setup.

## Households

Everything is per `Household`: `HouseholdSettings` and `KrogerAuth` (one each, `HouseholdSettings.load(household)`), `MealPlan`, the `Recipe` library (so ratings, swaps, archive and photos too) and remembered `GroceryProduct` UPCs. People are `AllowedUser`s linked by `Membership` (which holds `receives_plan_email`); `MemberPreferences` (loves/dislikes) stay per person and the planner applies those of the household's members. `AllowedUser.active_household` is the one they're looking at, switched from the header (`SwitchHousehold`); `current_household()` falls back to their first, or creates one for someone in none. Any member can rename any household they're in from the Settings page (`RenameHousehold`); adding members is still /admin/ only.

- Every view uses `views.HouseholdMixin`, which sets `request.member` and `request.household`; look objects up through `_meal_or_404` / `_recipe_or_404` / `_plan_or_404`, never a bare `get_object_or_404`, so nobody reaches another household's data. With `follow=True` (meal and recipe pages, reached from calendar events) a meal in another of their households switches them to it; email links carry `?household=<id>` for the same reason.
- `services.generate_week(household, ...)`, `planner.choose_week(household, ...)` and `planner.resolve_recipe(household, ...)` take the household; the rest get it from the plan or meal.
- `/internal/generate-week/` plans every household with members (`services.households_to_plan`), one failing doesn't stop the rest, and any failure makes it a 500 so Airflow retries.
- Migration 0009 put the pre-household data (both users, all plans and recipes, settings pk=1, the Kroger link) into one household named "Home".

## Layout

- `meals/services.py` — the only entry point for plan changes: `generate_week`, `add_meal` / `move_meal` / `remove_meal`, `replace_with_suggestion` / `replace_with_recipe`, `grocery_list`, `push_to_cart`, `send_plan_email`, `households_to_plan`. Views, the `generate_meal_plan` command and `/internal/generate-week/` (which Airflow's `meal_plan_weekly` DAG calls) all go through it.
- `meals/planner.py` — the Claude call. It uses `beta.messages.parse` with Pydantic output models (`WeekChoices`), effort `medium`, and server-side refusal fallbacks. The household context (scored recipes, rating comments, the last 6 weeks of meals, swap reasons, archived recipes) is built in `_household_context`.
- `meals/calendar_sync.py` — Google Calendar through a service account. Failures are logged, not raised, so a calendar outage never loses a plan. The event time is set only on insert; later syncs `events.patch` just the title, description and link, so times (and guests, reminders, colours) people change in Google Calendar are never overwritten. The one exception is `move_meal_event`, used when a meal changes day: it shifts the event by whole days, keeping the event's current local time and length.
- `meals/kroger.py` — Kroger API: each household's user OAuth tokens are kept in its `KrogerAuth`, product and location search use a client-credentials token, and `PUT /cart/add` fills the cart. Remembered UPCs live in `GroceryProduct`.
- `meals/photos.py` — recipe photos. After `generate_week` / `add_meal` / `replace_with_suggestion` commit, `fetch_missing_photos_soon` searches Pixabay (food photos; downloaded, as Pixabay forbids lasting hotlinks) on a background thread (by the planner's `NewRecipe.photo_query`, then the short name), so planning never waits on it; each recipe is searched once (`photo_searched_at`, claimed atomically; un-claimed on network errors). Anyone can upload their own (re-encoded to a ≤1600px JPEG, EXIF stripped), which wins over the stock photo. Bytes live in `RecipePhoto` in the database, not on disk (the container filesystem is wiped on redeploy); `Recipe.photo_*` holds the credit and `photo_url` (versioned for caching), so list pages never load the bytes.
- UI: server-rendered Bootstrap 5 templates styled by `static/global/css/global.css` ("Cast Iron" tokens, `--mp-*`, mirroring Simpli Budget's mobile-first shell: phone tab bar, bottom sheets, mono titles). Dark is the default; the `theme` cookie (set by `static/global/js/global.js`) picks light, read by `meals.context_processors.ui`, which also sets `nav_section`. Use the tokens, not hard-coded colours.
- Preferences: `/preferences/` sets the household's meal schedule (`meal_schedule`: which weekdays get a breakfast, lunch and/or dinner, with `MEAL_SCHEDULE_PRESETS` quick picks), cooking time (`max_weeknight_minutes`, one of `COOK_TIMES`), `protein_preferences`, `favorite_cuisines`, `meal_styles` and `dietary_notes` on `HouseholdSettings`, plus each member's own loves/dislikes in `MemberPreferences`. Option lists live in `models.py`; `planner._preferences` turns them into the `preferences` block of the household context, and `SYSTEM_PROMPT` says how strictly to apply each.
- `/settings/` (any member of the current household) shows its members and connects King Soopers and picks the store (`kroger_location_id` / `_name`, via `kroger.find_locations`), and sets `calendar_id` (checked with `calendar_sync.check_access` before saving, then this week is synced); everything else in `HouseholdSettings` is edited in /admin/. Until preferences, Kroger, the store, a calendar and a first plan exist, the week page shows a setup checklist (`views._setup_steps`).

## Conventions

- Weeks run Sunday through Saturday (`week_start_for`). Plans are unique per (household, `week_start`), and meals are unique per (plan, date, `meal_type`); `services.plan_slots` turns the schedule, adjusted by that week's `MealPlan.slot_overrides`, into (date, meal_type) pairs, which is what `planner.choose_week` fills. `services.add_meal` / `move_meal` / `remove_meal` change one week only: they record an override (true = added, false = removed) so regenerating or re-running the weekly job keeps the change. Moving onto a day that already has that meal type trades the two rows' contents (recipe, why, lock, event id) rather than their dates, so the unique constraint is never violated. Moving into another week (today onward; the Move sheet offers the week after the meal's, this week and next) instead replaces that day's meal of the same type, which is removed like `remove_meal` minus the override (not recorded as a swap); the day it left is overridden to false. Each meal type has its own event time (`HouseholdSettings.meal_window`).
- Servings are per meal: `PlannedMeal.servings` (blank = what the recipe makes; `services.set_servings` stores the recipe's own count as blank). Use `meal.ingredients` (scaled by `meals/quantities.scale_quantity`, which scales the leading amount and total-weight parentheticals but not package sizes) wherever a planned meal's quantities are shown — meal page, grocery list, calendar event; `recipe.ingredients` is the unscaled recipe. A day trade carries servings with the meal.
- "Ordered" is derived, not stored: `services.ordered_items(plan)` is every grocery item a `CartPush` for that week added, and `ordered_meal_ids(grocery_list(plan))` the meals whose non-staple items are all among them (so a swapped-in recipe's new items show as still to buy). The grocery list leaves ordered items unchecked and after the rest; `?meal=<id>` filters it to one meal (server-side, so the cart button only sends those items). An item is a pantry staple if it's on `HouseholdSettings.pantry_staples`, or the planner flagged it and it isn't on `not_pantry_items`. Every row has an In pantry / Not in pantry button (`GroceryPantry`, `services.set_in_pantry`) that moves the item onto one of those two lists and off the other, so the household's call wins over the planner's every week; the page does it with fetch so other rows keep their checks.
- `generate_week` is idempotent: it only fills empty slots, unless `regenerate=True`, which re-picks unlocked meals.
- While Claude is planning, `generate_week` holds `MealPlan.generating_since` (claimed atomically, cleared in `finally`, ignored after `GENERATING_STALE_AFTER` in case the worker was killed). A second run for that week raises `PlanBusy`; the week page shows a "Planning this week…" banner and polls `/plan/<week>/status/` until it can reload.
- The recipe list (`RecipeList`) sorts and filters server-side from `?sort`, `?cuisine`, `?time`, `?rating`, `?status` (options in the `RECIPE_*` lists in `views.py`; unknown values are ignored), with archived recipes always last; the search box filters in the browser. Times served and last served are subqueries: counting planned meals in the same join as `Sum('ratings__value')` multiplies the score by times served.
- Tests (`SECRET_KEY=dev python manage.py test meals`) run on SQLite with Claude/Calendar/Kroger mocked. `PlannerRequestTests` goes through the real SDK request/parse path using an httpx2 MockTransport.
- Production must run on Postgres (`DB_HOST` set). With `DEBUG` off and no `DB_HOST`, settings raise `ImproperlyConfigured` rather than fall back to SQLite, because a SQLite file inside the container is wiped on every redeploy (that wiped `AllowedUser` and every plan twice). Tests and `DEBUG=1` still use SQLite.
- Never commit `.env*` or `secrets/`.

## Local development

Local dev runs against `meal_planner_dev` (a scrubbed copy of `meal_planner`), never production.
Process: `../DEV_ENVIRONMENT.md` and the `local-dev` skill. Schema changes are
**Django migrations**, applied to dev first, then prod.

```bash
~/apps/dev_tools/devrun meal_planner runserver        # http://127.0.0.1:8106  (user runs; uses .env.dev)
~/apps/dev_tools/devrun meal_planner migrate
~/apps/dev_tools/migration-status meal_planner        # files vs. applied on dev and prod (read-only)
~/apps/dev_tools/schema-diff meal_planner             # prod vs dev structure (read-only)
```

Production migrates on container start. In dev, `.env.dev` sends email to the
console and uses Kroger's sandbox, and the dev copy has the household's
calendar id, calendar event ids and Kroger tokens blanked
(`dev_tools/overrides/meal_planner.env`, `dev_tools/scrub/meal_planner.sql`). To
test calendar sync, set a throwaway calendar in the dev app's settings. Any new
outside call needs a matching dev override or scrub step.
