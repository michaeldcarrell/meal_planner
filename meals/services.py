"""Plan lifecycle: generate a week, swap meals, build the grocery list, send the email, fill the cart.

Views, the management command and the Airflow-facing endpoint all go through here. Everything is per
household: a plan, its recipes and its settings all belong to one.
"""
import logging
import re
from collections import OrderedDict
from datetime import date, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from meals import calendar_sync, kroger, photos, planner
from meals.models import (
    MEAL_TYPES, CartPush, GroceryProduct, Household, HouseholdSettings, MealPlan, MealSwap, PlannedMeal, Recipe,
    week_start_for,
)

logger = logging.getLogger(__name__)


def plan_slots(plan: MealPlan) -> list[tuple[date, str]]:
    """The (date, meal_type) pairs to plan this week, in eating order: the household schedule plus the
    meals added to this week, minus the ones removed from it."""
    schedule = HouseholdSettings.load(plan.household).schedule
    overrides = plan.slot_overrides or {}
    return [
        (day, meal_type)
        for day in plan.days
        for meal_type, _ in MEAL_TYPES
        if overrides.get(plan.slot_key(day, meal_type), day.weekday() in schedule[meal_type])
    ]


def _set_override(plan: MealPlan, day: date, meal_type: str, planned: bool):
    plan.slot_overrides = {**(plan.slot_overrides or {}), plan.slot_key(day, meal_type): planned}
    plan.save(update_fields=['slot_overrides'])


def _sync_calendar(meals) -> int:
    """Calendar trouble shouldn't lose a plan; log it and carry on. Returns how many failed."""
    failed = 0
    for meal in meals:
        try:
            calendar_sync.sync_meal(meal)
        except Exception:
            failed += 1
            logger.exception('Calendar sync failed for meal %s', meal.pk)
    return failed


def sync_plan_calendar(plan: MealPlan) -> tuple[int, int]:
    """Push every meal in `plan` to the calendar (e.g. after it's first set). Returns (synced, failed)."""
    meals = list(plan.meals.select_related('recipe'))
    failed = _sync_calendar(meals)
    return len(meals) - failed, failed


def generate_week(household: Household, week_start: date | None = None, regenerate: bool = False) -> MealPlan:
    """Create `household`'s plan for the week starting `week_start` (a Sunday; default this week).

    With `regenerate`, every unlocked meal is re-picked; otherwise only empty meals in the schedule
    (as changed for this week by `add_meal` / `remove_meal`) are filled, so calling this twice is harmless.
    """
    week_start = week_start_for(week_start or timezone.localdate())
    plan, _ = MealPlan.objects.get_or_create(household=household, week_start=week_start)
    slots = plan_slots(plan)
    filled = {m.slot for m in plan.meals.all()}
    if not regenerate and all(slot in filled for slot in slots):
        return plan

    _claim_generation(plan)
    try:
        # A slot's tags are about that day (guests, eating out early), not the recipe, so a re-pick keeps them.
        kept_tags = {}
        if regenerate:
            for meal in plan.meals.filter(locked=False):
                if meal.tags:
                    kept_tags[meal.slot] = meal.tags
                _remove_meal(meal)
        existing = {m.slot: m for m in plan.meals.select_related('recipe')}
        locked = {slot: m.recipe for slot, m in existing.items()}
        if all(slot in existing for slot in slots):
            return plan

        choices = planner.choose_week(household, slots, locked)
        with transaction.atomic():
            new_meals = []
            for c in choices:
                day = date.fromisoformat(c.date)
                new_meals.append(PlannedMeal.objects.create(
                    plan=plan, date=day, meal_type=c.meal_type, recipe=planner.resolve_recipe(household, c),
                    why=c.why[:300], tags=kept_tags.get((day, c.meal_type), [])))
        _sync_calendar(new_meals)
        photos.fetch_missing_photos_soon()
        return plan
    finally:
        MealPlan.objects.filter(pk=plan.pk).update(generating_since=None)
        plan.generating_since = None


class PlanBusy(Exception):
    """This week is already being planned by another request or the weekly job."""


def _claim_generation(plan: MealPlan):
    """Mark `plan` as being generated, atomically, or raise PlanBusy if a live run already holds it."""
    now = timezone.now()
    free = Q(generating_since__isnull=True) | Q(generating_since__lt=now - MealPlan.GENERATING_STALE_AFTER)
    if not MealPlan.objects.filter(free, pk=plan.pk).update(generating_since=now):
        raise PlanBusy(f'The week of {plan.week_start:%b %-d} is already being planned.')
    plan.generating_since = now


def add_meal(plan: MealPlan, day: date, meal_type: str, user, recipe: Recipe | None = None,
             hint: str = '') -> PlannedMeal:
    """Add one meal to this week only: `recipe` if given, else one Claude picks (guided by `hint`)."""
    if day not in plan.days:
        raise ValueError(f'{day} is not in the week of {plan.week_start}.')
    if plan.meals.filter(date=day, meal_type=meal_type).exists():
        raise ValueError(f'There is already a {meal_type} on {day:%A}.')
    if recipe:
        if recipe.household_id != plan.household_id:
            raise ValueError(f'{recipe} is not in this household\'s recipes.')
        why = f'Added by {user.first_name or user.username}'
    else:
        locked = {m.slot: m.recipe for m in plan.meals.select_related('recipe')}
        choice = planner.choose_week(plan.household, [(day, meal_type)], locked, hint=hint)[0]
        recipe, why = planner.resolve_recipe(plan.household, choice), choice.why
    meal = PlannedMeal.objects.create(plan=plan, date=day, meal_type=meal_type, recipe=recipe, why=why[:300])
    _set_override(plan, day, meal_type, True)
    _sync_calendar([meal])
    photos.fetch_missing_photos_soon()
    return meal


def remove_meal(meal: PlannedMeal):
    """Take a meal out of its week; regenerating or re-running the weekly job won't bring it back."""
    _set_override(meal.plan, meal.date, meal.meal_type, False)
    _remove_meal(meal)


def move_meal(meal: PlannedMeal, day: date) -> PlannedMeal:
    """Move a meal to another day. Within its week, a meal already on that day trades places with it;
    into another week (e.g. one that didn't get cooked), it replaces whatever that day has. Calendar
    events move with them. Returns the row now on `day`."""
    plan = meal.plan
    if day not in plan.days:
        return _move_to_other_week(meal, day)
    days = (day - meal.date).days
    if not days:
        return meal
    other = plan.meals.filter(date=day, meal_type=meal.meal_type).first()
    if other:
        # Trade what's planned rather than the dates, so each row keeps its (date, meal_type) slot
        # and the unique constraint holds throughout.
        fields = ['recipe', 'why', 'locked', 'calendar_event_id', 'servings', 'tags']
        for field in fields:
            mine, theirs = getattr(meal, field), getattr(other, field)
            setattr(meal, field, theirs)
            setattr(other, field, mine)
        with transaction.atomic():
            meal.save(update_fields=fields)
            other.save(update_fields=fields)
        moves, moved = [(other, days), (meal, -days)], other
    else:
        old_date = meal.date
        meal.date = day
        meal.save(update_fields=['date'])
        _set_override(plan, old_date, meal.meal_type, False)
        _set_override(plan, day, meal.meal_type, True)
        moves, moved = [(meal, days)], meal
    for m, shift in moves:
        try:
            calendar_sync.move_meal_event(m, shift)
        except Exception:
            logger.exception('Calendar move failed for meal %s', m.pk)
    return moved


def _move_to_other_week(meal: PlannedMeal, day: date) -> PlannedMeal:
    """Move `meal` into the week containing `day` (today or later), replacing the meal of its type
    already there. The day it leaves isn't re-planned, and the replaced meal is just removed (its
    recipe stays in the library and isn't counted as a swap)."""
    if day < timezone.localdate():
        raise ValueError('Meals can only move to another week from today on.')
    old_plan, old_date = meal.plan, meal.date
    target, _ = MealPlan.objects.get_or_create(household=old_plan.household, week_start=week_start_for(day))
    if target.is_generating:
        raise PlanBusy(f'The week of {target.week_start:%b %-d} is being planned; try again when it\'s done.')
    replaced = target.meals.filter(date=day, meal_type=meal.meal_type).first()
    if replaced:
        _remove_meal(replaced)
    meal.plan, meal.date = target, day
    meal.save(update_fields=['plan', 'date'])
    _set_override(old_plan, old_date, meal.meal_type, False)
    _set_override(target, day, meal.meal_type, True)
    try:
        calendar_sync.move_meal_event(meal, (day - old_date).days)
    except Exception:
        logger.exception('Calendar move failed for meal %s', meal.pk)
    return meal


def set_servings(meal: PlannedMeal, servings: int | None) -> PlannedMeal:
    """Cook `servings` of this meal (None: what the recipe makes). Ingredients, the grocery list and the
    calendar event scale to match."""
    if servings is not None and not 1 <= servings <= PlannedMeal.MAX_SERVINGS:
        raise ValueError(f'Servings must be between 1 and {PlannedMeal.MAX_SERVINGS}.')
    meal.servings = None if servings == meal.recipe.servings else servings
    meal.save(update_fields=['servings'])
    _sync_calendar([meal])
    return meal


def clean_tags(tags) -> list[str]:
    """Tidy a list of tags: whitespace collapsed, blanks and repeats (ignoring case) dropped, each cut to
    MAX_TAG_LENGTH. Raises ValueError past MAX_TAGS."""
    cleaned, seen = [], set()
    for tag in tags or []:
        tag = ' '.join(str(tag).split())[:PlannedMeal.MAX_TAG_LENGTH].strip()
        if tag and tag.casefold() not in seen:
            seen.add(tag.casefold())
            cleaned.append(tag)
    if len(cleaned) > PlannedMeal.MAX_TAGS:
        raise ValueError(f'A meal can have at most {PlannedMeal.MAX_TAGS} tags.')
    return cleaned


def set_tags(meal: PlannedMeal, tags) -> PlannedMeal:
    """Replace this meal's tags. They belong to this week's meal only: other weeks, and the recipe, don't get them."""
    meal.tags = clean_tags(tags)
    meal.save(update_fields=['tags'])
    return meal


def recent_tags(household: Household, limit: int = 12) -> list[str]:
    """Tags the household has used lately, newest first, offered as quick picks (never applied by themselves)."""
    found, seen = [], set()
    rows = (PlannedMeal.objects.filter(plan__household=household).exclude(tags=[])
            .order_by('-date').values_list('tags', flat=True)[:200])
    for tags in rows:
        for tag in tags or []:
            if tag.casefold() not in seen:
                seen.add(tag.casefold())
                found.append(tag)
                if len(found) == limit:
                    return found
    return found


def _remove_meal(meal: PlannedMeal):
    try:
        calendar_sync.delete_meal_event(meal)
    except Exception:
        logger.exception('Calendar delete failed for meal %s', meal.pk)
    meal.delete()


def _swap(meal: PlannedMeal, recipe: Recipe, why: str, user, reason: str) -> PlannedMeal:
    MealSwap.objects.create(recipe=meal.recipe, user=user, reason=reason[:300])
    meal.recipe = recipe
    meal.why = why[:300]
    meal.save(update_fields=['recipe', 'why'])
    _sync_calendar([meal])
    return meal


def replace_with_suggestion(meal: PlannedMeal, user, hint: str = '') -> PlannedMeal:
    """Ask Claude for something else for this meal, guided by the user's hint."""
    choice = planner.choose_replacement(meal, hint)
    recipe = planner.resolve_recipe(meal.plan.household, choice)
    photos.fetch_missing_photos_soon()
    return _swap(meal, recipe, choice.why, user, hint)


def replace_with_recipe(meal: PlannedMeal, recipe: Recipe, user) -> PlannedMeal:
    if recipe.household_id != meal.plan.household_id:
        raise ValueError(f'{recipe} is not in this household\'s recipes.')
    return _swap(meal, recipe, f'Picked by {user.first_name or user.username}', user, 'picked a different recipe')


RECIPE_FIELDS = ('name', 'summary', 'cuisine', 'total_minutes', 'servings', 'ingredients', 'instructions', 'meal_types',
                 'source_url')
MAX_INGREDIENTS = 60


def _clean_ingredient(raw) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get('name'), str) or not raw['name'].strip():
        raise ValueError('Every ingredient needs a name.')
    name = ' '.join(raw['name'].split())[:200]
    quantity = raw.get('quantity') or ''
    grocery_item = raw.get('grocery_item') or ''
    if not isinstance(quantity, str) or not isinstance(grocery_item, str):
        raise ValueError(f'{name}: quantity and grocery_item must be text.')
    return {
        'name': name,
        'quantity': ' '.join(quantity.split())[:100],
        'grocery_item': ' '.join(grocery_item.split())[:200] or name,
        'pantry_staple': bool(raw.get('pantry_staple')),
    }


def clean_recipe_fields(fields: dict) -> dict:
    """Check and tidy edits to a recipe (any of RECIPE_FIELDS). Raises ValueError saying what's wrong."""
    unknown = set(fields) - set(RECIPE_FIELDS)
    if unknown:
        raise ValueError(f"Recipes have no {', '.join(sorted(unknown))}.")
    cleaned = {}
    for key, value in fields.items():
        if key in ('name', 'cuisine'):
            limit = Recipe._meta.get_field(key).max_length
            if not isinstance(value, str) or not value.strip() and key == 'name' or len(value.strip()) > limit:
                raise ValueError(f'The {key} must be text of at most {limit} characters' +
                                 (' and not empty.' if key == 'name' else '.'))
            cleaned[key] = ' '.join(value.split())
        elif key in ('summary', 'instructions'):
            if not isinstance(value, str) or len(value) > 10_000:
                raise ValueError(f'The {key} must be text of at most 10,000 characters.')
            cleaned[key] = value.strip()
        elif key in ('total_minutes', 'servings'):
            top = 1440 if key == 'total_minutes' else PlannedMeal.MAX_SERVINGS
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top):
                raise ValueError(f'{key} must be a whole number from 1 to {top}, or empty.')
            cleaned[key] = value
        elif key == 'ingredients':
            if not isinstance(value, list) or not value or len(value) > MAX_INGREDIENTS:
                raise ValueError(f'ingredients must be a list of 1 to {MAX_INGREDIENTS} ingredients.')
            cleaned[key] = [_clean_ingredient(i) for i in value]
        elif key == 'meal_types':
            order = [k for k, _ in MEAL_TYPES]
            if not isinstance(value, list) or any(v not in order for v in value):
                raise ValueError(f'meal_types must be a list of {", ".join(order)}.')
            cleaned[key] = sorted(set(value), key=order.index)
        elif key == 'source_url':
            value = (value or '').strip() if isinstance(value, str) or value is None else value
            if not isinstance(value, str) or len(value) > 1000 or value and not re.match(r'https?://\S+$', value):
                raise ValueError('The source link must be a web address starting with http:// or https://.')
            cleaned[key] = value
    return cleaned


def create_recipe(household: Household, user, photo_query: str = '', **fields) -> Recipe:
    """Add a recipe a member typed in or imported (recipes/new/) to `household`'s library. It needs a name and
    at least one ingredient; see clean_recipe_fields for the rest. A stock photo is looked up (by `photo_query`,
    then the name) after it's saved."""
    if not fields.get('name') or not fields.get('ingredients'):
        raise ValueError('A recipe needs a name and at least one ingredient.')
    recipe = Recipe(household=household, added_by=user, photo_query=' '.join(photo_query.split())[:100],
                    **clean_recipe_fields(fields))
    recipe.save()
    photos.fetch_missing_photos_soon()
    return recipe


def update_recipe(recipe: Recipe, **fields) -> Recipe:
    """Edit a recipe (see clean_recipe_fields). Every meal using it changes too, so the calendar events of
    its meals from today on are updated."""
    cleaned = clean_recipe_fields(fields)
    for key, value in cleaned.items():
        setattr(recipe, key, value)
    recipe.save(update_fields=list(cleaned))
    _sync_calendar(PlannedMeal.objects.filter(recipe=recipe, date__gte=timezone.localdate()).select_related('recipe'))
    return recipe


def _normalize(item: str) -> str:
    return re.sub(r'\s+', ' ', item.strip().lower())


def ordered_items(plan: MealPlan) -> set[str]:
    """Grocery items already added to the King Soopers cart for this week (by any cart fill)."""
    return {r['grocery_item'] for push in plan.cart_pushes.all() for r in push.results if r.get('status') == 'added'}


def grocery_list(plan: MealPlan, meal: PlannedMeal | None = None) -> list[dict]:
    """Ingredients for the week merged by grocery item: what to buy first, then what's already in the
    cart (`ordered`), then pantry staples. With `meal`, only the items that meal uses.

    Returns [{"grocery_item", "uses": [{"meal", "quantity", "name"}], "meal_ids", "pantry_staple", "ordered"}].
    `pantry_staple` is the household's call when it made one (on its pantry list, or on its not-in-pantry
    list), otherwise the planner's flag for things most kitchens have.
    """
    settings = HouseholdSettings.load(plan.household)
    staples, not_staples = settings.pantry_staple_set, settings.not_pantry_set
    ordered = ordered_items(plan)
    merged: OrderedDict[str, dict] = OrderedDict()
    for m in plan.meals.select_related('recipe'):
        for ing in m.ingredients:
            key = _normalize(ing.get('grocery_item') or ing['name'])
            entry = merged.setdefault(key, {'grocery_item': key, 'uses': [], 'meal_ids': set(),
                                            'pantry_staple': key in staples, 'ordered': key in ordered})
            entry['uses'].append({'meal': m, 'quantity': ing.get('quantity', ''), 'name': ing['name']})
            entry['meal_ids'].add(m.pk)
            if ing.get('pantry_staple') and key not in not_staples:
                entry['pantry_staple'] = True
    items = [e for e in merged.values() if meal is None or meal.pk in e['meal_ids']]
    return sorted(items, key=lambda e: (e['pantry_staple'], e['ordered'], e['grocery_item']))


def set_in_pantry(household: Household, grocery_item: str, in_pantry: bool) -> str:
    """Mark a grocery item as in the household's pantry or not, for every week's grocery list. It goes on
    one of two lists and off the other: `pantry_staples` keeps it unchecked and last, `not_pantry_items`
    keeps it on the shopping list even when the planner calls it a staple. Returns the item as stored."""
    item = _normalize(grocery_item.replace(',', ' '))  # the lists are comma-separated
    if not item:
        raise ValueError('No grocery item given.')
    settings = HouseholdSettings.load(household)

    def without(text: str) -> list[str]:
        return [s.strip() for s in text.split(',') if s.strip() and _normalize(s) != item]

    staples, not_staples = without(settings.pantry_staples), without(settings.not_pantry_items)
    (staples if in_pantry else not_staples).append(item)
    settings.pantry_staples, settings.not_pantry_items = ', '.join(staples), ', '.join(not_staples)
    settings.save(update_fields=['pantry_staples', 'not_pantry_items'])
    return item


def ordered_meal_ids(items: list[dict]) -> set[int]:
    """Meals whose ingredients are all in the cart (pantry staples aside), from a full `grocery_list`."""
    meal_ids = {mid for e in items for mid in e['meal_ids']}
    waiting = {mid for e in items if not e['pantry_staple'] and not e['ordered'] for mid in e['meal_ids']}
    buying = {mid for e in items if not e['pantry_staple'] for mid in e['meal_ids']}
    return (meal_ids & buying) - waiting


def push_to_cart(plan: MealPlan, grocery_items: list[str], user) -> CartPush:
    """Match each grocery item to a King Soopers product (remembered per item) and add them to the cart."""
    household = plan.household
    location_id = HouseholdSettings.load(household).kroger_location_id
    if not location_id:
        raise ValueError('Choose your King Soopers store on the Settings page first.')

    results, to_add = [], []
    for item in grocery_items:
        product = GroceryProduct.objects.filter(household=household, grocery_item=item).first()
        if not product:
            matches = kroger.search_products(item, location_id, limit=1)
            if not matches:
                results.append({'grocery_item': item, 'upc': '', 'description': '', 'status': 'no match'})
                continue
            product = GroceryProduct.objects.create(
                household=household, grocery_item=item, upc=matches[0]['upc'], description=matches[0].get('description', '')[:300])
        to_add.append({'upc': product.upc, 'quantity': 1})
        results.append({'grocery_item': item, 'upc': product.upc, 'description': product.description,
                        'status': 'added'})

    if to_add:
        kroger.add_to_cart(household, to_add)
    return CartPush.objects.create(plan=plan, user=user, results=results)


def households_to_plan():
    """Households the weekly job plans for: every one with at least one member."""
    return Household.objects.filter(memberships__isnull=False).distinct()


def meals_label(meals) -> str:
    """'Dinners' when every meal is a dinner (or there are none), else 'Meals'."""
    return 'Dinners' if all(m.meal_type == 'dinner' for m in meals) else 'Meals'


def plan_email_context(plan: MealPlan) -> dict:
    base = settings.APP_BASE_URL
    # Opening a link switches the reader to this plan's household (they may be looking at another one).
    pick = f'?household={plan.household_id}'
    meals = list(plan.meals.select_related('recipe'))
    minutes = [m.recipe.total_minutes for m in meals if m.recipe.total_minutes]
    previous = MealPlan.objects.filter(household=plan.household, week_start=plan.week_start - timedelta(days=7)).first()
    return {
        'plan': plan,
        'household': plan.household,
        'meals_label': meals_label(meals),
        'meals': [{'meal': m, 'url': base + reverse('meal_detail', args=[m.pk])} for m in meals],
        'avg_minutes': round(sum(minutes) / len(minutes)) if minutes else None,
        'favorites': sum(1 for m in meals if m.recipe.score > 0),
        'last_week': [
            {'meal': m, 'url': base + reverse('meal_detail', args=[m.pk])}
            for m in (previous.meals.select_related('recipe') if previous else [])
        ],
        'plan_url': base + reverse('plan', args=[plan.week_start.isoformat()]) + pick,
        'groceries_url': base + reverse('groceries', args=[plan.week_start.isoformat()]) + pick,
        'preferences_url': base + reverse('preferences') + pick,
        'base_url': base,
    }


def send_plan_email(plan: MealPlan) -> list[str]:
    recipients = list(plan.household.memberships.filter(receives_plan_email=True)
                      .order_by('member__email').values_list('member__email', flat=True))
    if not recipients:
        return []
    context = plan_email_context(plan)
    message = EmailMultiAlternatives(
        subject=f"{context['meals_label']} for the week of {plan.week_start:%b %-d}"
                + (f' · {plan.household.name}' if Household.objects.count() > 1 else ''),
        body=render_to_string('email/plan_summary.txt', context),
        to=recipients,
    )
    message.attach_alternative(render_to_string('email/plan_summary.html', context), 'text/html')
    message.send()
    plan.emailed_at = timezone.now()
    plan.save(update_fields=['emailed_at'])
    return recipients
