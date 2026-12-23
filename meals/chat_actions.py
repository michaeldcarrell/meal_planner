"""
Changes the assistant can make on the person's behalf.

The model never changes anything itself. A write tool only *proposes* a change: its input is checked against the
chat's household, a summary is built from the database (never from the model's own text, so a recipe name that
reads like an instruction can't disguise what will happen), and a pending ChatAction is saved holding the one
operation it will run. The chat shows it as a card. Only the person's Confirm (decide) runs it, through the same
services the app's pages use, with every record looked up in the household again. As it runs it records the
operations that put things back, which is what Undo runs.
"""
import difflib
import json
import logging
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from meals import kroger, services
from meals.chat import (
    WEEKDAY_NAMES, HouseholdTools, ToolInputError, chat_allowed, meal_label, parse_date, parse_int, session_is_live,
)
from meals.models import (
    COOK_TIMES, CUISINES, MEAL_STYLES, MEAL_TYPES, PROTEIN_LEVELS, PROTEINS, ChatAction, Household,
    HouseholdSettings, MealPlan, MealSwap, MemberPreferences, PlannedMeal, Rating, Recipe, week_start_for,
)

logger = logging.getLogger(__name__)

# Cards per answer, so a confused model can't bury the person in proposals.
MAX_ACTIONS_PER_MESSAGE = 5
MAX_ITEMS = 40
MAX_HINT = 300
MEAL_TYPE_KEYS = [key for key, _ in MEAL_TYPES]
RECIPE_LABELS = {'name': 'Name', 'summary': 'Summary', 'cuisine': 'Cuisine', 'total_minutes': 'Minutes',
                 'servings': 'Servings'}

PROPOSED_NOTE = (
    'Proposed only: nothing has changed yet. The person now sees a card with Confirm and Cancel buttons for this '
    'change. Tell them briefly what you proposed and that it needs their confirmation. Don\'t say it is done, and '
    'don\'t propose it again.'
)


def _quoted(text: str) -> str:
    return f'“{text}”'


def _op(op_name: str, /, **args) -> dict:
    return {'op': op_name, 'args': args}


def _meal_types_text(meal_types: list[str]) -> str:
    labels = dict(MEAL_TYPES)
    return ', '.join(labels[t] for t in meal_types).lower() or 'dinner'


def _ingredient_text(i: dict) -> str:
    return ' '.join(p for p in (i.get('quantity', ''), i['name']) if p)


def _move_weeks_for(week_start: date) -> list[date]:
    """The other weeks a meal can move into: the week after its own, this week and next (as the Move sheet)."""
    this_week = week_start_for(timezone.localdate())
    return sorted({week_start + timedelta(days=7), this_week, this_week + timedelta(days=7)} - {week_start})


def _text(value, field: str, limit: int, required: bool = False) -> str:
    if value is None and not required:
        return ''
    if not isinstance(value, str):
        raise ToolInputError(f'{field} must be text')
    value = ' '.join(value.split())
    if required and not value:
        raise ToolInputError(f'{field} is required')
    if len(value) > limit:
        raise ToolInputError(f'{field} can be at most {limit} characters')
    return value


def _bool(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise ToolInputError(f'{field} must be true or false')
    return value


# --- proposing ---------------------------------------------------------------------------------------------

class ActionTools:
    """The write tools for one chat request: proposals only, scoped to an authorized household."""

    def __init__(self, household: Household, user, session):
        self.household = household
        self.user = user
        self.session = session
        self.lookup = HouseholdTools(household, user)
        self.proposed = 0

    @staticmethod
    def definitions() -> list[dict]:
        def tool(name, description, properties, required=()):
            return {
                'name': name,
                'description': description + ' The person must confirm before anything changes.',
                'eager_input_streaming': True,
                'input_schema': {'type': 'object', 'properties': properties, 'required': list(required),
                                 'additionalProperties': False},
            }

        ingredient = {
            'type': 'object',
            'properties': {
                'name': {'type': 'string', 'description': 'As the recipe lists it, e.g. "yellow onion, diced".'},
                'quantity': {'type': 'string', 'description': 'What the recipe uses, e.g. "2 lb", "1 can (15 oz)".'},
                'grocery_item': {'type': 'string', 'description': 'The generic thing to buy, singular, no prep words.'},
                'pantry_staple': {'type': 'boolean'},
            },
            'required': ['name', 'quantity', 'grocery_item', 'pantry_staple'],
            'additionalProperties': False,
        }
        day_list = {'type': 'array', 'items': {'type': 'string', 'enum': WEEKDAY_NAMES}}
        return [
            tool('edit_recipe',
                 'Propose editing a recipe in the library. Send only the fields that change. ingredients and '
                 'instructions replace the whole list or text, so send them complete. Every meal using the recipe '
                 'changes too.',
                 {
                     'recipe_id': {'type': 'integer'},
                     'name': {'type': 'string'},
                     'summary': {'type': 'string'},
                     'cuisine': {'type': 'string'},
                     'total_minutes': {'type': 'integer'},
                     'servings': {'type': 'integer'},
                     'ingredients': {'type': 'array', 'items': ingredient},
                     'instructions': {'type': 'string', 'description': 'Numbered steps, one per line.'},
                     'meal_types': {'type': 'array', 'items': {'type': 'string', 'enum': MEAL_TYPE_KEYS},
                                    'description': 'The meals it suits.'},
                 }, ['recipe_id']),
            tool('add_recipe',
                 'Propose adding a new recipe of the household\'s own to the library (one they describe or paste), '
                 'so the planner can suggest it. Write it out in full; each step gives the amount of every '
                 'ingredient it adds.',
                 {
                     'name': {'type': 'string'},
                     'summary': {'type': 'string', 'description': 'One or two sentences.'},
                     'cuisine': {'type': 'string'},
                     'total_minutes': {'type': 'integer'},
                     'servings': {'type': 'integer'},
                     'meal_types': {'type': 'array', 'items': {'type': 'string', 'enum': MEAL_TYPE_KEYS},
                                    'description': 'The meals it suits.'},
                     'ingredients': {'type': 'array', 'items': ingredient},
                     'instructions': {'type': 'string', 'description': 'Numbered steps, one per line.'},
                     'source_url': {'type': 'string', 'description': 'Where it came from, if they said.'},
                 }, ['name', 'ingredients', 'instructions', 'meal_types']),
            tool('set_recipe_archived',
                 'Propose archiving a recipe (never suggested again) or bringing an archived one back.',
                 {'recipe_id': {'type': 'integer'}, 'archived': {'type': 'boolean'}}, ['recipe_id', 'archived']),
            tool('rate_recipe',
                 'Propose setting the asking person\'s own rating of a recipe: like, dislike or none (clears it), '
                 'with an optional comment the planner reads.',
                 {'recipe_id': {'type': 'integer'}, 'rating': {'type': 'string', 'enum': ['like', 'dislike', 'none']},
                  'comment': {'type': 'string'}}, ['recipe_id', 'rating']),
            tool('add_meal',
                 'Propose adding a meal to a day of an already planned week (this week only, not the schedule): a '
                 'recipe from the library (recipe_id), or a new one the planner picks, guided by an optional idea.',
                 {'date': {'type': 'string', 'description': 'YYYY-MM-DD.'},
                  'meal_type': {'type': 'string', 'enum': MEAL_TYPE_KEYS},
                  'recipe_id': {'type': 'integer'},
                  'idea': {'type': 'string', 'description': 'What to make, when the planner picks, e.g. "soup".'}},
                 ['date', 'meal_type']),
            tool('remove_meal',
                 'Propose removing a planned meal from its week. It won\'t be re-planned that week.',
                 {'meal_id': {'type': 'integer'}}, ['meal_id']),
            tool('move_meal',
                 'Propose moving a meal to another day. Within its week, a meal of the same type on that day trades '
                 'places with it. It can also move to today or later in the week after its own, this week or next '
                 'week, where it replaces any meal of the same type on that day.',
                 {'meal_id': {'type': 'integer'}, 'date': {'type': 'string', 'description': 'YYYY-MM-DD.'}},
                 ['meal_id', 'date']),
            tool('replace_meal',
                 'Propose swapping a planned meal\'s recipe: for a recipe from the library (recipe_id), or for a '
                 'new one the planner picks, guided by an optional idea.',
                 {'meal_id': {'type': 'integer'}, 'recipe_id': {'type': 'integer'},
                  'idea': {'type': 'string', 'description': 'What they\'d like instead, when the planner picks.'}},
                 ['meal_id']),
            tool('set_meal_servings',
                 'Propose changing how many servings to cook for one planned meal (null: what the recipe makes). '
                 'Its ingredients and grocery quantities scale to match.',
                 {'meal_id': {'type': 'integer'}, 'servings': {'type': ['integer', 'null']}},
                 ['meal_id', 'servings']),
            tool('set_meal_locked',
                 'Propose locking a meal (kept when the week is re-planned) or unlocking it.',
                 {'meal_id': {'type': 'integer'}, 'locked': {'type': 'boolean'}}, ['meal_id', 'locked']),
            tool('set_meal_tags',
                 'Propose replacing one planned meal\'s tags (this week only; other weeks don\'t get them). Send the '
                 'whole new list: [] clears them.',
                 {'meal_id': {'type': 'integer'}, 'tags': {'type': 'array', 'items': {'type': 'string'}}},
                 ['meal_id', 'tags']),
            tool('plan_week',
                 'Propose planning a week: fill its empty scheduled meals, or with replan, re-pick every unlocked '
                 'meal (locked ones stay). Claude picks the meals; it takes a minute or two.',
                 {'week_start': {'type': 'string', 'description': 'Any date in the week, YYYY-MM-DD.'},
                  'replan': {'type': 'boolean', 'description': 'Default false.'}},
                 ['week_start']),
            tool('email_plan',
                 'Propose emailing a week\'s plan to the household members who get the weekly email.',
                 {'week_start': {'type': 'string', 'description': 'Any date in the week, YYYY-MM-DD.'}},
                 ['week_start']),
            tool('set_pantry_items',
                 'Propose marking grocery items as kept in the pantry (not bought) or not (always bought), for every '
                 'week\'s grocery list.',
                 {'grocery_items': {'type': 'array', 'items': {'type': 'string'}}, 'in_pantry': {'type': 'boolean'}},
                 ['grocery_items', 'in_pantry']),
            tool('add_to_cart',
                 'Propose adding grocery items from a week\'s grocery list (exact grocery_item names from '
                 'get_grocery_list) to the household\'s King Soopers cart, one of each.',
                 {'week_start': {'type': 'string', 'description': 'Any date in the week, YYYY-MM-DD.'},
                  'grocery_items': {'type': 'array', 'items': {'type': 'string'}}},
                 ['week_start', 'grocery_items']),
            tool('update_preferences',
                 'Propose changing the household\'s planning preferences and/or the asking person\'s own loves and '
                 'dislikes. Send only what changes. Lists (cuisines, styles, a meal type\'s days) replace the whole '
                 'list; proteins only change the keys given. Values must be from get_preferences\' options.',
                 {
                     'cooking_time_minutes': {'type': 'integer', 'enum': [m for m, *_ in COOK_TIMES]},
                     'proteins': {'type': 'object', 'description': 'protein key → "more", "some" or "never".',
                                  'additionalProperties': {'type': 'string', 'enum': ['more', 'some', 'never']}},
                     'favorite_cuisines': {'type': 'array', 'items': {'type': 'string', 'enum': CUISINES}},
                     'meal_styles': {'type': 'array', 'items': {'type': 'string', 'enum': MEAL_STYLES}},
                     'household_notes': {'type': 'string'},
                     'meal_schedule': {'type': 'object', 'description': 'Days each meal type is planned.',
                                       'properties': {key: day_list for key in MEAL_TYPE_KEYS},
                                       'additionalProperties': False},
                     'my_loves': {'type': 'string', 'description': 'Comma-separated, replaces the whole list.'},
                     'my_dislikes': {'type': 'string', 'description': 'Comma-separated, replaces the whole list.'},
                 }),
            tool('rename_household', 'Propose renaming the household.', {'name': {'type': 'string'}}, ['name']),
        ]

    NAMES = frozenset({
        'edit_recipe', 'add_recipe', 'set_recipe_archived', 'rate_recipe', 'add_meal', 'remove_meal', 'move_meal', 'replace_meal',
        'set_meal_servings', 'set_meal_locked', 'set_meal_tags', 'plan_week', 'email_plan', 'set_pantry_items', 'add_to_cart',
        'update_preferences', 'rename_household',
    })

    def handles(self, name: str) -> bool:
        return name in self.NAMES

    def propose(self, name: str, tool_input) -> ChatAction:
        """Check the proposal and save it as a pending ChatAction. Raises ToolInputError if it can't be made."""
        if not isinstance(tool_input, dict):
            raise ToolInputError('tool input must be a JSON object')
        if self.proposed >= MAX_ACTIONS_PER_MESSAGE:
            raise ToolInputError(f'at most {MAX_ACTIONS_PER_MESSAGE} changes can be proposed in one answer; let the '
                                 'person confirm these first')
        planner = getattr(self, f'_plan_{name}', None) if self.handles(name) else None
        if planner is None:
            raise ToolInputError(f'unknown tool {name}')
        try:
            plan = planner(**tool_input)
        except ValueError as e:  # the services' own checks (services.clean_recipe_fields)
            raise ToolInputError(str(e))
        action = ChatAction.objects.create(
            session=self.session, user=self.user, household=self.household, tool_name=name, tool_input=tool_input,
            summary=plan['summary'][:300],
            details={'lines': plan.get('lines', []), 'note': plan.get('note'), 'link': plan.get('link'),
                     'slow': plan.get('slow', False)},
            operation=plan['operation'],
        )
        self.proposed += 1
        return action

    @staticmethod
    def tool_result(action: ChatAction) -> str:
        return json.dumps({
            'change_id': action.pk,
            'status': 'waiting for the person to confirm',
            'summary': action.summary,
            'details': (action.details or {}).get('lines'),
            'note': PROPOSED_NOTE,
        })

    # --- lookups ------------------------------------------------------------------------------------------

    def _plan(self, week_start) -> MealPlan:
        start = self.lookup.week_start(week_start)
        plan = MealPlan.objects.filter(household=self.household, week_start=start).first()
        if plan is None or not plan.meals.exists():
            raise ToolInputError(f'nothing is planned for the week of {start.isoformat()} yet (see plan_week)')
        return plan

    def _library_recipe(self, recipe_id) -> Recipe:
        recipe = self.lookup.recipe(recipe_id)
        if recipe.archived:
            raise ToolInputError(f'{recipe.name} is archived; bring it back first (set_recipe_archived)')
        return recipe

    # --- planners: each returns {summary, lines, operation, note?, link?, slow?} ----------------------------

    def _plan_edit_recipe(self, recipe_id=None, **fields):
        recipe = self.lookup.recipe(recipe_id)
        cleaned = services.clean_recipe_fields(fields)
        changes = {k: v for k, v in cleaned.items() if getattr(recipe, k) != v}
        if not changes:
            raise ToolInputError('that matches the recipe as it is; nothing to change')
        lines = []
        for key in ('name', 'cuisine', 'total_minutes', 'servings', 'summary'):
            if key in changes:
                lines.append(f'{RECIPE_LABELS[key]}: {getattr(recipe, key) or "none"} → {changes[key] or "none"}')
        if 'ingredients' in changes:
            lines += _ingredient_changes(recipe.ingredients, changes['ingredients'])
        if 'instructions' in changes:
            lines += _step_changes(recipe, changes['instructions'])
        if 'meal_types' in changes:
            lines.append(f'Good for: {_meal_types_text(recipe.meal_types)} → {_meal_types_text(changes["meal_types"])}')
        uses = recipe.planned_meals.count()
        return {
            'summary': f'Edit {_quoted(recipe.name)}',
            'lines': lines,
            'note': f'Every meal using this recipe changes too ({uses} planned).' if uses > 1 else None,
            'link': {'href': f'/recipes/{recipe.pk}/', 'label': 'Open recipe'},
            'operation': _op('update_recipe', recipe_id=recipe.pk, fields=changes),
        }

    def _plan_add_recipe(self, **fields):
        if not fields.get('name') or not fields.get('ingredients'):
            raise ToolInputError('a recipe needs a name and at least one ingredient')
        cleaned = services.clean_recipe_fields(fields)
        facts = [f'{cleaned["total_minutes"]} min' if cleaned.get('total_minutes') else '',
                 f'serves {cleaned["servings"]}' if cleaned.get('servings') else '', cleaned.get('cuisine', '')]
        lines = [f'Good for: {_meal_types_text(cleaned.get("meal_types", []))}']
        if any(facts):
            lines.append(' · '.join(f for f in facts if f))
        lines += [f'+ {_ingredient_text(i)}' for i in cleaned['ingredients']]
        steps = Recipe(instructions=cleaned.get('instructions', '')).steps
        lines.append(f'{len(steps)} step{"s" if len(steps) != 1 else ""}')
        return {
            'summary': f'Add {_quoted(cleaned["name"])} to the recipes',
            'lines': lines,
            'operation': _op('create_recipe', fields=cleaned),
        }

    def _plan_set_recipe_archived(self, recipe_id=None, archived=None):
        recipe = self.lookup.recipe(recipe_id)
        archived = _bool(archived, 'archived')
        if recipe.archived == archived:
            raise ToolInputError(f'{recipe.name} is already {"archived" if archived else "not archived"}')
        return {
            'summary': f'{"Archive" if archived else "Bring back"} {_quoted(recipe.name)}',
            'lines': ['It won\'t be suggested again.' if archived else 'It can be suggested again.'],
            'link': {'href': f'/recipes/{recipe.pk}/', 'label': 'Open recipe'},
            'operation': _op('set_recipe_archived', recipe_id=recipe.pk, archived=archived),
        }

    def _plan_rate_recipe(self, recipe_id=None, rating=None, comment=None):
        recipe = self.lookup.recipe(recipe_id)
        value = {'like': Rating.LIKE, 'dislike': Rating.DISLIKE, 'none': 0}.get(rating)
        if value is None:
            raise ToolInputError('rating must be like, dislike or none')
        comment = _text(comment, 'comment', 500) if value else ''
        current = Rating.objects.filter(recipe=recipe, user=self.user).first()
        if (current.value if current else 0) == value and (current.comment if current else '') == comment:
            raise ToolInputError('that is already your rating')
        label = {1: 'Like', -1: 'Dislike', 0: 'Clear your rating of'}[value]
        return {
            'summary': f'{label} {_quoted(recipe.name)}',
            'lines': [f'Comment: {comment}'] if comment else [],
            'link': {'href': f'/recipes/{recipe.pk}/', 'label': 'Open recipe'},
            'operation': _op('rate_recipe', recipe_id=recipe.pk, value=value, comment=comment),
        }

    def _plan_add_meal(self, date=None, meal_type=None, recipe_id=None, idea=None):
        day = parse_date(date)
        if meal_type not in MEAL_TYPE_KEYS:
            raise ToolInputError(f'meal_type must be one of {", ".join(MEAL_TYPE_KEYS)}')
        plan = self._plan(day.isoformat())
        if plan.meals.filter(date=day, meal_type=meal_type).exists():
            raise ToolInputError(f'there is already a {meal_type} on {day:%A %b %-d}; use replace_meal')
        if plan.is_generating:
            raise ToolInputError('that week is being planned right now; try again when it\'s done')
        recipe = self._library_recipe(recipe_id) if recipe_id is not None else None
        hint = '' if recipe else _text(idea, 'idea', MAX_HINT)
        when = f'{day:%a %b %-d} {meal_type}'
        return {
            'summary': f'Add {_quoted(recipe.name)} for {when}' if recipe else f'Add a new {meal_type} for {when}',
            'lines': [] if recipe else [f'The planner picks it{f", guided by: {hint}" if hint else ""}.'],
            'note': 'Only this week changes, not the schedule.',
            'link': {'href': f'/plan/{plan.week_start.isoformat()}/', 'label': 'Open week'},
            'slow': recipe is None,
            'operation': _op('add_meal', plan_id=plan.pk, date=day.isoformat(), meal_type=meal_type,
                             recipe_id=recipe.pk if recipe else None, hint=hint),
        }

    def _plan_remove_meal(self, meal_id=None):
        meal = self.lookup.meal(meal_id)
        return {
            'summary': f'Remove {_quoted(meal.recipe.name)} from {meal_label(meal)}',
            'lines': ['It won\'t be re-planned that week. The recipe stays in the library.'],
            'link': {'href': f'/plan/{meal.plan.week_start.isoformat()}/', 'label': 'Open week'},
            'operation': _op('remove_meal', meal_id=meal.pk),
        }

    def _plan_move_meal(self, meal_id=None, date=None):
        meal = self.lookup.meal(meal_id)
        day = parse_date(date)
        if day == meal.date:
            raise ToolInputError('the meal is already on that day')
        own = meal.plan.week_start
        same_week = week_start_for(day) == own
        if not same_week:
            if week_start_for(day) not in _move_weeks_for(own) or day < timezone.localdate():
                raise ToolInputError('a meal can move within its week, or to today or later in the week after its '
                                     'own, this week or next week')
        there = (PlannedMeal.objects.select_related('recipe')
                 .filter(plan__household=self.household, date=day, meal_type=meal.meal_type).first())
        lines, note = [], None
        if there and same_week:
            lines.append(f'Trades places with {_quoted(there.recipe.name)}, which moves to {meal.date:%A}.')
        elif there:
            lines.append(f'Replaces {_quoted(there.recipe.name)} on {day:%a %b %-d}; it is removed from that week.')
        if not same_week:
            note = f'{meal.date:%A} won\'t be re-planned. Moves into another week can\'t be undone from the chat.'
        return {
            'summary': f'Move {_quoted(meal.recipe.name)} from {meal.date:%a %b %-d} to {day:%a %b %-d}',
            'lines': lines,
            'note': note,
            'link': {'href': f'/plan/{week_start_for(day).isoformat()}/', 'label': 'Open week'},
            'operation': _op('move_meal', meal_id=meal.pk, date=day.isoformat()),
        }

    def _plan_replace_meal(self, meal_id=None, recipe_id=None, idea=None):
        meal = self.lookup.meal(meal_id)
        recipe = self._library_recipe(recipe_id) if recipe_id is not None else None
        if recipe and recipe.pk == meal.recipe_id:
            raise ToolInputError('that meal already uses that recipe')
        hint = '' if recipe else _text(idea, 'idea', MAX_HINT)
        return {
            'summary': (f'Swap {_quoted(meal.recipe.name)} for {_quoted(recipe.name)} ({meal_label(meal)})' if recipe
                        else f'Swap {_quoted(meal.recipe.name)} for something new ({meal_label(meal)})'),
            'lines': [] if recipe else [f'The planner picks it{f", guided by: {hint}" if hint else ""}.'],
            'link': {'href': f'/meals/{meal.pk}/', 'label': 'Open meal'},
            'slow': recipe is None,
            'operation': _op('replace_meal', meal_id=meal.pk, recipe_id=recipe.pk if recipe else None, hint=hint),
        }

    def _plan_set_meal_servings(self, meal_id=None, servings=None):
        meal = self.lookup.meal(meal_id)
        if servings is not None:
            servings = parse_int(servings, 'servings')
            if not 1 <= servings <= PlannedMeal.MAX_SERVINGS:
                raise ToolInputError(f'servings must be between 1 and {PlannedMeal.MAX_SERVINGS}')
        new = servings or meal.recipe.servings
        if new == meal.serving_count:
            raise ToolInputError(f'that meal already makes {new} servings')
        return {
            'summary': f'Cook {new} servings of {_quoted(meal.recipe.name)} ({meal_label(meal)})',
            'lines': [f'Servings: {meal.serving_count or "as the recipe"} → {new or "as the recipe"}. Ingredients and '
                      'the grocery list scale to match.'],
            'link': {'href': f'/meals/{meal.pk}/', 'label': 'Open meal'},
            'operation': _op('set_servings', meal_id=meal.pk, servings=servings),
        }

    def _plan_set_meal_locked(self, meal_id=None, locked=None):
        meal = self.lookup.meal(meal_id)
        locked = _bool(locked, 'locked')
        if meal.locked == locked:
            raise ToolInputError(f'that meal is already {"locked" if locked else "unlocked"}')
        return {
            'summary': f'{"Lock" if locked else "Unlock"} {_quoted(meal.recipe.name)} ({meal_label(meal)})',
            'lines': ['It stays when the week is re-planned.' if locked else 'Re-planning the week can replace it.'],
            'link': {'href': f'/plan/{meal.plan.week_start.isoformat()}/', 'label': 'Open week'},
            'operation': _op('set_locked', meal_id=meal.pk, locked=locked),
        }

    def _plan_set_meal_tags(self, meal_id=None, tags=None):
        meal = self.lookup.meal(meal_id)
        if not isinstance(tags, list):
            raise ToolInputError('tags must be a list of strings')
        try:
            tags = services.clean_tags(tags)
        except ValueError as e:
            raise ToolInputError(str(e))
        if tags == meal.tags:
            raise ToolInputError('that meal already has those tags')
        return {
            'summary': (f'Tag {_quoted(meal.recipe.name)} ({meal_label(meal)})' if tags
                        else f'Clear the tags on {_quoted(meal.recipe.name)} ({meal_label(meal)})'),
            'lines': [f'Tags: {", ".join(meal.tags) or "none"} → {", ".join(tags) or "none"}. This week only.'],
            'link': {'href': f'/meals/{meal.pk}/', 'label': 'Open meal'},
            'operation': _op('set_tags', meal_id=meal.pk, tags=tags),
        }

    def _plan_plan_week(self, week_start=None, replan=False):
        start = self.lookup.week_start(week_start)
        replan = _bool(replan, 'replan')
        plan = MealPlan.objects.filter(household=self.household, week_start=start).first()
        if plan and plan.is_generating:
            raise ToolInputError('that week is being planned right now')
        meals = list(plan.meals.all()) if plan else []
        if replan:
            unlocked = [m for m in meals if not m.locked]
            if not unlocked:
                raise ToolInputError('that week has no unlocked meals to re-pick')
            lines = [f'Re-picks {len(unlocked)} unlocked meal{"s" if len(unlocked) != 1 else ""}; '
                     f'{len(meals) - len(unlocked)} locked stay.']
            note = 'Can\'t be undone: the meals it replaces are removed.'
        else:
            empty = self.lookup.get_week(start.isoformat())['empty_scheduled_meals']
            if not empty:
                raise ToolInputError('every scheduled meal that week is already planned; use replan to re-pick')
            lines = [f'Fills {len(empty)} empty meal{"s" if len(empty) != 1 else ""}; meals already planned stay.']
            note = None
        return {
            'summary': f'{"Re-plan" if replan else "Plan"} the week of {start:%b %-d}',
            'lines': lines + ['Claude picks the meals; it takes a minute or two.'],
            'note': note,
            'link': {'href': f'/plan/{start.isoformat()}/', 'label': 'Open week'},
            'slow': True,
            'operation': _op('generate_week', week_start=start.isoformat(), regenerate=replan),
        }

    def _plan_email_plan(self, week_start=None):
        plan = self._plan(week_start)
        recipients = list(self.household.memberships.filter(receives_plan_email=True)
                          .order_by('member__email').values_list('member__email', flat=True))
        if not recipients:
            raise ToolInputError('nobody in this household gets the plan email')
        return {
            'summary': f'Email the plan for the week of {plan.week_start:%b %-d}',
            'lines': [f'To {", ".join(recipients)}'],
            'note': f'Already emailed {timezone.localtime(plan.emailed_at):%a %b %-d}.' if plan.emailed_at else None,
            'operation': _op('send_plan_email', plan_id=plan.pk),
        }

    def _plan_set_pantry_items(self, grocery_items=None, in_pantry=None):
        in_pantry = _bool(in_pantry, 'in_pantry')
        if isinstance(grocery_items, str):
            grocery_items = [grocery_items]
        if not isinstance(grocery_items, list) or not grocery_items or len(grocery_items) > MAX_ITEMS:
            raise ToolInputError(f'grocery_items must be a list of 1 to {MAX_ITEMS} names')
        prefs = HouseholdSettings.load(self.household)
        current = prefs.pantry_staple_set if in_pantry else prefs.not_pantry_set
        items = []
        for raw in grocery_items:
            item = services._normalize(_text(raw, 'grocery item', 200, required=True).replace(',', ' '))
            if item not in current and item not in items:
                items.append(item)
        if not items:
            raise ToolInputError('those are already marked that way')
        return {
            'summary': (f'Mark {len(items)} items as {"in" if in_pantry else "not in"} your pantry' if len(items) > 1
                        else f'Mark {items[0]} as {"in" if in_pantry else "not in"} your pantry'),
            'lines': items if len(items) > 1 else [],
            'note': ('They stay off the shopping list every week.' if in_pantry
                     else 'They stay on the shopping list every week, even when the planner calls them staples.'),
            'operation': _op('set_pantry', items=items, in_pantry=in_pantry),
        }

    def _plan_add_to_cart(self, week_start=None, grocery_items=None):
        plan = self._plan(week_start)
        if isinstance(grocery_items, str):
            grocery_items = [grocery_items]
        if not isinstance(grocery_items, list) or not grocery_items or len(grocery_items) > MAX_ITEMS:
            raise ToolInputError(f'grocery_items must be a list of 1 to {MAX_ITEMS} names from get_grocery_list')
        if not kroger.is_connected(self.household):
            raise ToolInputError('King Soopers isn\'t connected; they can connect it on the Settings page')
        if not HouseholdSettings.load(self.household).kroger_location_id:
            raise ToolInputError('no King Soopers store is chosen; they can pick one on the Settings page')
        on_list = {i['grocery_item']: i for i in services.grocery_list(plan)}
        items = []
        for raw in grocery_items:
            item = services._normalize(_text(raw, 'grocery item', 200, required=True))
            if item not in on_list:
                raise ToolInputError(f'{item} isn\'t on that week\'s grocery list (use the exact grocery_item names)')
            if item not in items:
                items.append(item)
        already = [i for i in items if on_list[i]['ordered']]
        return {
            'summary': f'Add {len(items)} item{"s" if len(items) != 1 else ""} to the King Soopers cart',
            'lines': items,
            'note': (f'Already in the cart once: {", ".join(already)}. ' if already else '')
                    + 'One of each is added; change quantities in the cart.',
            'link': {'href': f'/plan/{plan.week_start.isoformat()}/groceries/', 'label': 'Open groceries'},
            'slow': True,
            'operation': _op('push_to_cart', plan_id=plan.pk, items=items),
        }

    def _plan_update_preferences(self, cooking_time_minutes=None, proteins=None, favorite_cuisines=None,
                                 meal_styles=None, household_notes=None, meal_schedule=None, my_loves=None,
                                 my_dislikes=None):
        prefs = HouseholdSettings.load(self.household)
        mine = MemberPreferences.objects.filter(user=self.user).first()
        household, member, lines = {}, {}, []
        if cooking_time_minutes is not None:
            minutes = parse_int(cooking_time_minutes, 'cooking_time_minutes')
            labels = {m: f'{label} ({detail})' for m, label, detail in COOK_TIMES}
            if minutes not in labels:
                raise ToolInputError(f'cooking_time_minutes must be one of {", ".join(map(str, labels))}')
            if minutes != prefs.max_weeknight_minutes:
                household['max_weeknight_minutes'] = minutes
                lines.append(f'Cooking time: {labels.get(prefs.max_weeknight_minutes, prefs.max_weeknight_minutes)} '
                             f'→ {labels[minutes]}')
        if proteins is not None:
            if not isinstance(proteins, dict):
                raise ToolInputError('proteins must map protein keys to more, some or never')
            names, levels = dict(PROTEINS), {key for key, _ in PROTEIN_LEVELS}
            current = dict(prefs.protein_preferences or {})
            updated = dict(current)
            for key, level in proteins.items():
                if key not in names or level not in levels:
                    raise ToolInputError(f'proteins keys are {", ".join(names)}; levels are more, some, never')
                if level == 'some':
                    updated.pop(key, None)
                else:
                    updated[key] = level
                if updated.get(key, 'some') != current.get(key, 'some'):
                    lines.append(f'{names[key]}: {current.get(key, "some")} → {level}')
            if updated != current:
                household['protein_preferences'] = updated
        for field, value, options, label in (('favorite_cuisines', favorite_cuisines, CUISINES, 'Cuisines'),
                                             ('meal_styles', meal_styles, MEAL_STYLES, 'Styles')):
            if value is None:
                continue
            if not isinstance(value, list) or any(v not in options for v in value):
                raise ToolInputError(f'{field} must be a list chosen from: {", ".join(options)}')
            value = [o for o in options if o in value]
            if value != getattr(prefs, field):
                household[field] = value
                lines.append(f'{label}: {", ".join(value) or "none"}')
        if household_notes is not None:
            notes = household_notes.strip() if isinstance(household_notes, str) else None
            if notes is None or len(notes) > 2000:
                raise ToolInputError('household_notes must be text of at most 2000 characters')
            if notes != prefs.dietary_notes:
                household['dietary_notes'] = notes
                lines.append(f'Household notes: {notes or "none"}')
        if meal_schedule is not None:
            if not isinstance(meal_schedule, dict) or set(meal_schedule) - set(MEAL_TYPE_KEYS):
                raise ToolInputError(f'meal_schedule keys are {", ".join(MEAL_TYPE_KEYS)}')
            schedule = dict(prefs.schedule)
            for meal_type, days in meal_schedule.items():
                if not isinstance(days, list) or any(d not in WEEKDAY_NAMES for d in days):
                    raise ToolInputError('each meal_schedule entry is a list of weekday names, e.g. "Monday"')
                schedule[meal_type] = sorted({WEEKDAY_NAMES.index(d) for d in days})
            if not any(schedule.values()):
                raise ToolInputError('the schedule needs at least one meal a week')
            if schedule != prefs.schedule:
                household['meal_schedule'] = schedule
                for meal_type, days in schedule.items():
                    if days != prefs.schedule[meal_type]:
                        names = [WEEKDAY_NAMES[d][:3] for d in sorted(days, key=lambda d: (d + 1) % 7)]
                        lines.append(f'{meal_type.title()}s: {", ".join(names) or "none"}')
        for field, value, label in (('loves', my_loves, 'You love'), ('dislikes', my_dislikes, 'You won\'t eat')):
            if value is None:
                continue
            if not isinstance(value, str) or len(value) > 1000:
                raise ToolInputError(f'my_{field} must be text of at most 1000 characters')
            value = ', '.join(MemberPreferences.split(value))
            if value != (getattr(mine, field) if mine else ''):
                member[field] = value
                lines.append(f'{label}: {value or "nothing listed"}')
        if not household and not member:
            raise ToolInputError('those preferences are already set that way')
        return {
            'summary': 'Update your preferences' if not household else 'Update the household\'s preferences',
            'lines': lines,
            'note': 'The next plan and any swaps use them.',
            'link': {'href': '/preferences/', 'label': 'Open preferences'},
            'operation': _op('update_preferences', household=household, member=member),
        }

    def _plan_rename_household(self, name=None):
        name = _text(name, 'name', Household._meta.get_field('name').max_length, required=True)
        if name == self.household.name:
            raise ToolInputError('the household already has that name')
        return {
            'summary': f'Rename {_quoted(self.household.name)} to {_quoted(name)}',
            'link': {'href': '/settings/', 'label': 'Open settings'},
            'operation': _op('rename_household', name=name),
        }


def _ingredient_changes(old: list[dict], new: list[dict]) -> list[str]:
    before = {i['name'].lower(): i for i in old if isinstance(i, dict) and i.get('name')}
    after = {i['name'].lower(): i for i in new}
    lines = [f'Remove ingredient: {_ingredient_text(i)}' for key, i in before.items() if key not in after]
    for key, i in after.items():
        was = before.get(key)
        if was is None:
            lines.append(f'Add ingredient: {_ingredient_text(i)}')
        elif _ingredient_text(was) != _ingredient_text(i):
            lines.append(f'Ingredient: {_ingredient_text(was)} → {_ingredient_text(i)}')
        elif (was.get('grocery_item'), bool(was.get('pantry_staple'))) != (i['grocery_item'], i['pantry_staple']):
            lines.append(f'Ingredient {i["name"]}: buy as {i["grocery_item"]}'
                         + (' (pantry staple)' if i['pantry_staple'] else ''))
    if not lines and [i['name'].lower() for i in new] != list(before):
        lines.append('Ingredients reordered')
    return lines


def _step_changes(recipe: Recipe, instructions: str) -> list[str]:
    old = recipe.steps
    new = Recipe(instructions=instructions).steps
    lines = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag in ('replace', 'insert'):
            lines += [f'Step {j + 1}: {new[j]}' for j in range(j1, j2)]
        if tag in ('replace', 'delete') and i2 - i1 > j2 - j1:
            lines.append(f'Removes {i2 - i1 - (j2 - j1)} step{"s" if i2 - i1 - (j2 - j1) != 1 else ""} '
                         f'(was step {i1 + 1}{f"-{i2}" if i2 - i1 > 1 else ""})')
    return lines or ['Instructions reworded']


# --- running a confirmed change ----------------------------------------------------------------------------

class ActionFailed(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class Operations:
    """What a confirmed change runs, and what its undo runs. Every record is looked up in the household again,
    since it may have changed since the proposal. Each returns {'message', 'undo'}: undo is a list of operations
    that put things back, or None when it can't be undone."""

    def __init__(self, household: Household, user):
        self.household = household
        self.user = user

    def run(self, operation: dict) -> dict:
        handler = getattr(self, f'op_{operation.get("op")}', None)
        if handler is None:
            raise ActionFailed('Unknown change.')
        return handler(**operation.get('args', {}))

    def _recipe(self, recipe_id) -> Recipe:
        recipe = Recipe.objects.filter(pk=recipe_id, household=self.household).first()
        if recipe is None:
            raise ActionFailed('That recipe is no longer in this household.')
        return recipe

    def _meal(self, meal_id) -> PlannedMeal:
        meal = PlannedMeal.objects.select_related('recipe', 'plan').filter(
            pk=meal_id, plan__household=self.household).first()
        if meal is None:
            raise ActionFailed('That meal is no longer planned.')
        return meal

    def _plan(self, plan_id) -> MealPlan:
        plan = MealPlan.objects.filter(pk=plan_id, household=self.household).first()
        if plan is None:
            raise ActionFailed('That week\'s plan no longer exists.')
        return plan

    # recipes

    def op_update_recipe(self, recipe_id, fields, validate=True):
        recipe = self._recipe(recipe_id)
        old = {key: getattr(recipe, key) for key in fields}
        if validate:
            services.update_recipe(recipe, **fields)
        else:  # an undo puts back exactly what was there
            for key, value in fields.items():
                setattr(recipe, key, value)
            recipe.save(update_fields=list(fields))
            services._sync_calendar(PlannedMeal.objects.filter(recipe=recipe, date__gte=timezone.localdate())
                                    .select_related('recipe'))
        return {'message': f'Saved {recipe.name}.',
                'undo': [_op('update_recipe', recipe_id=recipe.pk, fields=old, validate=False)]}

    def op_create_recipe(self, fields):
        recipe = services.create_recipe(self.household, self.user, **fields)
        return {'message': f'Added {recipe.name}.',
                'undo': [_op('delete_new_recipe', recipe_id=recipe.pk)]}

    def op_delete_new_recipe(self, recipe_id):
        """Undo of create_recipe: only while nothing uses it yet."""
        recipe = self._recipe(recipe_id)
        if recipe.planned_meals.exists():
            raise ActionFailed(f'{recipe.name} has been planned since; archive it instead.')
        name = recipe.name
        recipe.delete()
        return {'message': f'Removed {name}.', 'undo': None}

    def op_set_recipe_archived(self, recipe_id, archived):
        recipe = self._recipe(recipe_id)
        was = recipe.archived
        recipe.archived = archived
        recipe.save(update_fields=['archived'])
        return {'message': f'{recipe.name} {"archived" if archived else "can be suggested again"}.',
                'undo': [_op('set_recipe_archived', recipe_id=recipe.pk, archived=was)]}

    def op_rate_recipe(self, recipe_id, value, comment=''):
        recipe = self._recipe(recipe_id)
        current = Rating.objects.filter(recipe=recipe, user=self.user).first()
        undo = [_op('rate_recipe', recipe_id=recipe.pk, value=current.value if current else 0,
                    comment=current.comment if current else '')]
        if value == 0:
            Rating.objects.filter(recipe=recipe, user=self.user).delete()
        else:
            Rating.objects.update_or_create(recipe=recipe, user=self.user,
                                            defaults={'value': value, 'comment': comment[:500]})
        return {'message': 'Rating saved.' if value else 'Rating cleared.', 'undo': undo}

    # meals

    def op_add_meal(self, plan_id, date, meal_type, recipe_id=None, hint=''):
        plan = self._plan(plan_id)
        day = parse_date(date)
        recipe = self._recipe(recipe_id) if recipe_id else None
        override = (plan.slot_overrides or {}).get(plan.slot_key(day, meal_type))
        try:
            meal = services.add_meal(plan, day, meal_type, self.user, recipe=recipe, hint=hint)
        except ValueError as e:
            raise ActionFailed(str(e))
        return {'message': f'Added {meal.recipe.name} for {meal_label(meal)}.',
                'undo': [_op('unadd_meal', meal_id=meal.pk, override=override)]}

    def op_unadd_meal(self, meal_id, override):
        meal = self._meal(meal_id)
        plan = meal.plan
        services._remove_meal(meal)
        self._restore_override(plan, meal.date, meal.meal_type, override)
        return {'message': 'Meal removed.', 'undo': None}

    def op_remove_meal(self, meal_id):
        meal = self._meal(meal_id)
        plan = meal.plan
        restore = _op('restore_meal', plan_id=plan.pk, date=meal.date.isoformat(), meal_type=meal.meal_type,
                      recipe_id=meal.recipe_id, why=meal.why, locked=meal.locked, servings=meal.servings, tags=meal.tags,
                      override=(plan.slot_overrides or {}).get(plan.slot_key(meal.date, meal.meal_type)))
        services.remove_meal(meal)
        return {'message': f'Removed {meal.recipe.name} from {meal_label(meal)}.', 'undo': [restore]}

    def op_restore_meal(self, plan_id, date, meal_type, recipe_id, why, locked, servings, override, tags=()):
        plan = self._plan(plan_id)
        day = parse_date(date)
        if plan.meals.filter(date=day, meal_type=meal_type).exists():
            raise ActionFailed(f'Something else is planned for that {meal_type} now.')
        meal = PlannedMeal.objects.create(plan=plan, date=day, meal_type=meal_type, recipe=self._recipe(recipe_id),
                                          why=why, locked=locked, servings=servings, tags=list(tags))
        self._restore_override(plan, day, meal_type, override)
        services._sync_calendar([meal])
        return {'message': 'Meal put back.', 'undo': None}

    @staticmethod
    def _restore_override(plan: MealPlan, day: date, meal_type: str, override):
        plan.refresh_from_db(fields=['slot_overrides'])
        overrides = dict(plan.slot_overrides or {})
        key = plan.slot_key(day, meal_type)
        if override is None:
            overrides.pop(key, None)
        else:
            overrides[key] = override
        plan.slot_overrides = overrides
        plan.save(update_fields=['slot_overrides'])

    def op_move_meal(self, meal_id, date):
        meal = self._meal(meal_id)
        day = parse_date(date)
        old_date, old_plan = meal.date, meal.plan
        overrides = dict(old_plan.slot_overrides or {})
        same_week = day in old_plan.days
        try:
            moved = services.move_meal(meal, day)
        except (ValueError, services.PlanBusy) as e:
            raise ActionFailed(str(e))
        undo = [_op('move_meal_back', meal_id=moved.pk, date=old_date.isoformat(), plan_id=old_plan.pk,
                    overrides=overrides)] if same_week else None
        return {'message': f'Moved to {day:%a %b %-d}.', 'undo': undo}

    def op_move_meal_back(self, meal_id, date, plan_id, overrides):
        meal = self._meal(meal_id)
        if meal.plan_id != plan_id:
            raise ActionFailed('That meal has moved to another week since.')
        services.move_meal(meal, parse_date(date))
        plan = self._plan(plan_id)
        plan.slot_overrides = overrides
        plan.save(update_fields=['slot_overrides'])
        return {'message': 'Moved back.', 'undo': None}

    def op_replace_meal(self, meal_id, recipe_id=None, hint=''):
        meal = self._meal(meal_id)
        old_recipe, old_why = meal.recipe, meal.why
        if recipe_id:
            services.replace_with_recipe(meal, self._recipe(recipe_id), self.user)
        else:
            services.replace_with_suggestion(meal, self.user, hint)
        swap = MealSwap.objects.filter(recipe=old_recipe, user=self.user).order_by('-pk').first()
        return {'message': f'Swapped in {meal.recipe.name}.',
                'undo': [_op('restore_meal_recipe', meal_id=meal.pk, recipe_id=old_recipe.pk, why=old_why,
                             swap_id=swap.pk if swap else None)]}

    def op_restore_meal_recipe(self, meal_id, recipe_id, why, swap_id=None):
        meal = self._meal(meal_id)
        meal.recipe, meal.why = self._recipe(recipe_id), why
        meal.save(update_fields=['recipe', 'why'])
        if swap_id:  # it wasn't really swapped out, so the planner shouldn't hear it was
            MealSwap.objects.filter(pk=swap_id, recipe__household=self.household).delete()
        services._sync_calendar([meal])
        return {'message': f'{meal.recipe.name} is back.', 'undo': None}

    def op_set_servings(self, meal_id, servings):
        meal = self._meal(meal_id)
        was = meal.servings
        try:
            services.set_servings(meal, servings)
        except ValueError as e:
            raise ActionFailed(str(e))
        return {'message': f'Cooking {meal.serving_count} servings.',
                'undo': [_op('set_servings', meal_id=meal.pk, servings=was)]}

    def op_set_locked(self, meal_id, locked):
        meal = self._meal(meal_id)
        was = meal.locked
        meal.locked = locked
        meal.save(update_fields=['locked'])
        return {'message': 'Locked.' if locked else 'Unlocked.', 'undo': [_op('set_locked', meal_id=meal.pk,
                                                                              locked=was)]}

    def op_set_tags(self, meal_id, tags):
        meal = self._meal(meal_id)
        was = list(meal.tags)
        try:
            services.set_tags(meal, tags)
        except ValueError as e:
            raise ActionFailed(str(e))
        return {'message': f'Tags: {", ".join(meal.tags)}.' if meal.tags else 'Tags cleared.',
                'undo': [_op('set_tags', meal_id=meal.pk, tags=was)]}

    # weeks

    def op_generate_week(self, week_start, regenerate):
        try:
            plan = services.generate_week(self.household, parse_date(week_start), regenerate=regenerate)
        except services.PlanBusy as e:
            raise ActionFailed(str(e))
        return {'message': f'Planned {plan.meals.count()} meals.', 'undo': None}

    def op_send_plan_email(self, plan_id):
        sent_to = services.send_plan_email(self._plan(plan_id))
        if not sent_to:
            raise ActionFailed('Nobody in this household gets the plan email.')
        return {'message': f'Emailed {", ".join(sent_to)}.', 'undo': None}

    # groceries

    def op_set_pantry(self, items, in_pantry):
        prefs = HouseholdSettings.load(self.household)
        undo = [_op('restore_pantry_lists', pantry_staples=prefs.pantry_staples,
                    not_pantry_items=prefs.not_pantry_items)]
        for item in items:
            services.set_in_pantry(self.household, item, in_pantry)
        return {'message': 'Pantry updated.', 'undo': undo}

    def op_restore_pantry_lists(self, pantry_staples, not_pantry_items):
        prefs = HouseholdSettings.load(self.household)
        prefs.pantry_staples, prefs.not_pantry_items = pantry_staples, not_pantry_items
        prefs.save(update_fields=['pantry_staples', 'not_pantry_items'])
        return {'message': 'Pantry lists put back.', 'undo': None}

    def op_push_to_cart(self, plan_id, items):
        try:
            push = services.push_to_cart(self._plan(plan_id), items, self.user)
        except kroger.KrogerNotConnected:
            raise ActionFailed('King Soopers isn\'t connected; connect it on the Settings page.')
        except ValueError as e:
            raise ActionFailed(str(e))
        added = [r['grocery_item'] for r in push.results if r['status'] == 'added']
        missed = [r['grocery_item'] for r in push.results if r['status'] != 'added']
        return {'message': f'Added {len(added)} of {len(items)} to the cart.'
                           + (f' No match for {", ".join(missed)}.' if missed else ''),
                'undo': None}

    # preferences and household

    def op_update_preferences(self, household, member):
        prefs = HouseholdSettings.load(self.household)
        undo_household = {key: getattr(prefs, key) for key in household}
        if household:
            for key, value in household.items():
                setattr(prefs, key, value)
            prefs.preferences_updated_at = timezone.now()
            prefs.save()
        mine = MemberPreferences.objects.filter(user=self.user).first()
        undo_member = {key: getattr(mine, key) if mine else '' for key in member}
        if member:
            MemberPreferences.objects.update_or_create(user=self.user, defaults=member)
        return {'message': 'Preferences saved.',
                'undo': [_op('update_preferences', household=undo_household, member=undo_member)]}

    def op_rename_household(self, name):
        was = self.household.name
        self.household.name = name
        self.household.save(update_fields=['name'])
        return {'message': f'Renamed to {name}.', 'undo': [_op('rename_household', name=was)]}


# --- confirming, cancelling, undoing -----------------------------------------------------------------------

class ActionRefused(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _run(action: ChatAction, operations: list[dict]) -> dict:
    """Run operations in order and return the last one's outcome ({'message', 'undo'}). Raises ActionFailed."""
    runner = Operations(action.household, action.user)
    outcome = {}
    for operation in operations:
        try:
            outcome = runner.run(operation)
        except ActionFailed:
            raise
        except (ValueError, services.PlanBusy) as e:  # ToolInputError is a ValueError
            raise ActionFailed(str(e))
        except Exception:
            logger.exception('Chat action %s failed: %s', action.pk, operation.get('op'))
            raise ActionFailed('Something went wrong making this change.')
    return outcome


def _claim(user, chat_action_id: int, decision: str) -> ChatAction:
    """Lock the action, check the decision is allowed, and mark it running (or cancelled). Locked, so a double
    click can't run a change twice; the change itself then runs outside the lock, since planning a week calls
    Claude and other requests need to see that the week is being planned."""
    if decision not in ('confirm', 'cancel', 'undo'):
        raise ActionRefused('decision must be confirm, cancel or undo', 400)
    with transaction.atomic():
        action = (ChatAction.objects.select_for_update().select_related('session', 'household')
                  .filter(pk=chat_action_id, user=user).first())
        if action is None or not chat_allowed(user, action.household):
            raise ActionRefused('Not found', 404)
        if not session_is_live(action.session):
            if action.status == ChatAction.PENDING:
                action.status = ChatAction.EXPIRED
                action.save(update_fields=['status'])
            raise ActionRefused('This conversation has ended, so this change can\'t be made or undone from it. '
                                'Ask again in a new chat.', 409)
        if decision in ('confirm', 'cancel') and action.status != ChatAction.PENDING:
            raise ActionRefused('This change has already been decided.', 409)
        if decision == 'undo' and (action.status != ChatAction.DONE or not action.undo):
            raise ActionRefused('This change can\'t be undone.', 409)
        action.decided_at = action.decided_at or timezone.now()
        action.status = ChatAction.CANCELLED if decision == 'cancel' else ChatAction.RUNNING
        action.save(update_fields=['status', 'decided_at'])
        return action


def decide(user, chat_action_id: int, decision: str) -> ChatAction:
    """Confirm, cancel or undo the signed-in person's proposed change. Raises ActionRefused if it can't be."""
    action = _claim(user, chat_action_id, decision)
    if decision == 'cancel':
        return action

    if decision == 'confirm':
        try:
            outcome = _run(action, [action.operation])
        except ActionFailed as e:
            action.status, action.error = ChatAction.FAILED, f'{e.message} Nothing was changed.'
        else:
            action.status, action.result = ChatAction.DONE, {'message': outcome.get('message')}
            action.undo = outcome.get('undo')
        action.save(update_fields=['status', 'error', 'result', 'undo'])
        return action

    # undo
    try:
        _run(action, action.undo)
    except ActionFailed as e:
        action.status = ChatAction.DONE
        action.save(update_fields=['status'])
        raise ActionRefused(f'Couldn\'t undo: {e.message}', 409)
    action.status, action.undone_at = ChatAction.UNDONE, timezone.now()
    action.save(update_fields=['status', 'undone_at'])
    return action
