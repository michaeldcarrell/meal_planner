import hmac
import json
import logging
import secrets
from datetime import date, timedelta

import anthropic
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, Lower
from django.http import (
    Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse, StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from meals import calendar_sync, chat, chat_actions, importer, kroger, photos, services
from meals.models import (
    ChatAction, COOK_TIMES, CUISINES, MEAL_SCHEDULE_PRESETS, MEAL_STYLES, MEAL_TYPES, PLAN_WEEKDAYS, PROTEIN_LEVELS, PROTEINS,
    AllowedUser, Household, HouseholdSettings, KrogerAuth, MealPlan, MemberPreferences, PlannedMeal, Rating, Recipe,
    RecipePhoto, week_start_for,
)

logger = logging.getLogger(__name__)


class HouseholdMixin(LoginRequiredMixin):
    """Signed in, on the allowed list, and looking at one of their households.

    Sets `request.member` (their AllowedUser) and `request.household`; every page and action works on
    that household only. A `?household=<id>` (on links in the weekly email) switches to that household
    first, if they belong to it.
    """
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        member = AllowedUser.for_user(request.user)
        if member is None:
            return HttpResponseForbidden(render_to_string('forbidden.html', request=request))
        request.member = member
        wanted = request.GET.get('household', '')
        household = member.households.filter(pk=wanted).first() if wanted.isdigit() else None
        if household:
            member.switch_to(household)
        request.household = household or member.current_household()
        return super().dispatch(request, *args, **kwargs)


def _switch(request, household: Household):
    request.member.switch_to(household)
    request.household = household
    messages.info(request, f'Switched to {household.name}.')


def _meal_or_404(request, pk, follow=False) -> PlannedMeal:
    """A meal in the current household. With `follow` (pages people reach from a calendar event or email),
    a meal in another of their households switches them to it instead of a 404."""
    meals = PlannedMeal.objects.select_related('recipe', 'plan__household')
    meal = meals.filter(pk=pk, plan__household=request.household).first()
    if meal is None and follow:
        meal = meals.filter(pk=pk, plan__household__in=request.member.households.all()).first()
        if meal:
            _switch(request, meal.plan.household)
    if meal is None:
        raise Http404()
    return meal


def _recipe_or_404(request, pk, follow=False, **filters) -> Recipe:
    """A recipe in the current household's library (see _meal_or_404 for `follow`)."""
    recipe = Recipe.objects.filter(pk=pk, household=request.household, **filters).first()
    if recipe is None and follow:
        recipe = Recipe.objects.filter(pk=pk, household__in=request.member.households.all(), **filters).first()
        if recipe:
            _switch(request, recipe.household)
    if recipe is None:
        raise Http404()
    return recipe


def _plan_or_404(request, week_start: str) -> MealPlan:
    try:
        return get_object_or_404(MealPlan, household=request.household, week_start=date.fromisoformat(week_start))
    except ValueError:
        raise Http404()


def _library(household) -> list[Recipe]:
    """Every recipe that can go into a week (not archived), with its score as `total`."""
    return list(Recipe.objects.filter(household=household, archived=False).annotate(total=Sum('ratings__value'))
                .order_by(Lower('name')))


def _recipe_groups(library: list[Recipe], exclude_pk=None) -> list[tuple[str, list[Recipe]]]:
    """The library for a "pick a recipe" menu: favorites (liked overall), then the household's own recipes,
    then everything else. Empty groups are left out."""
    groups = {'Favorites': [], 'Your recipes': [], 'All recipes': []}
    for r in library:
        if r.pk == exclude_pk:
            continue
        key = 'Favorites' if (r.total or 0) > 0 else 'Your recipes' if r.added_by_id else 'All recipes'
        groups[key].append(r)
    return [(label, recipes) for label, recipes in groups.items() if recipes]


class Index(HouseholdMixin, View):
    def get(self, request):
        return redirect('plan', week_start_for(timezone.localdate()).isoformat())


class Logout(View):
    def get(self, request):
        logout(request)
        return redirect('/')


def _setup_steps(home: Household) -> list[dict] | None:
    """First-run checklist for the week page, or None once everything is done."""
    household = HouseholdSettings.load(home)
    steps = [
        {'label': 'Tell the planner what you like', 'done': household.preferences_updated_at is not None,
         'hint': 'Cooking time, proteins, cuisines, and foods anyone won\'t eat.', 'url': '/preferences/'},
        {'label': 'Connect your King Soopers account', 'done': kroger.is_connected(home),
         'hint': 'So the grocery list can fill your cart.', 'url': '/settings/#kroger'},
        {'label': 'Choose your King Soopers store', 'done': bool(household.kroger_location_id),
         'hint': 'Products and prices come from this store.', 'url': '/settings/#store'},
        {'label': 'Connect a Google Calendar', 'done': bool(household.calendar_id),
         'hint': 'Each meal shows up as an event with the recipe.', 'url': '/settings/#calendar'},
        {'label': 'Plan your first week', 'done': home.plans.filter(meals__isnull=False).exists(),
         'hint': 'Meals go on the calendar and the grocery list is built from them.', 'url': None},
    ]
    return None if all(step['done'] for step in steps) else steps


def _week_label(start: date, this_week: date) -> str:
    return {this_week: 'This week', this_week + timedelta(days=7): 'Next week',
            this_week - timedelta(days=7): 'Last week'}.get(start, f'Week of {start:%b %-d}')


def _move_weeks_for(week_start: date) -> list[date]:
    """The other weeks a meal from `week_start` can move into: the week after it, this week and next."""
    this_week = week_start_for(timezone.localdate())
    return sorted({week_start + timedelta(days=7), this_week, this_week + timedelta(days=7)} - {week_start})


def _meals_by_week(household, starts) -> dict[date, list[PlannedMeal]]:
    by_week = {start: [] for start in starts}
    for m in PlannedMeal.objects.filter(plan__household=household, plan__week_start__in=starts).select_related(
            'recipe', 'plan'):
        by_week[m.plan.week_start].append(m)
    return by_week


def _move_options(meal: PlannedMeal, by_week: dict[date, list[PlannedMeal]]) -> list[dict]:
    """Where `meal` can move, grouped by week: {label, same_week, days: [(day, meal already there or None)]}.

    Its own week offers every other day (a meal there trades places); other weeks (`by_week`, which
    includes its own) offer today onward (a meal there is replaced). A week that's already over is
    listed last, so a leftover meal from last week opens on this week.
    """
    today = timezone.localdate()
    this_week = week_start_for(today)
    own = meal.plan.week_start
    groups = []
    for start in sorted(by_week, key=lambda s: (s + timedelta(days=6) < today, s)):
        same_week = start == own
        days = [start + timedelta(days=i) for i in range(7)]
        days = [d for d in days if d != meal.date] if same_week else [d for d in days if d >= today]
        taken = {m.date: m for m in by_week[start] if m.meal_type == meal.meal_type}
        if days:
            groups.append({'label': _week_label(start, this_week), 'same_week': same_week,
                           'days': [(d, taken.get(d)) for d in days]})
    return groups


class PlanView(HouseholdMixin, View):
    def get(self, request, week_start):
        try:
            start = week_start_for(date.fromisoformat(week_start))
        except ValueError:
            raise Http404()
        plan = MealPlan.objects.filter(household=request.household, week_start=start).first()
        meals = list(plan.meals.select_related('recipe')) if plan else []
        for meal in meals:
            meal.my_rating = meal.recipe.rating_for(request.user)
            meal.votes = list(meal.recipe.ratings.select_related('user'))
        library = _library(request.household)
        by_week = {start: meals, **_meals_by_week(request.household, _move_weeks_for(start))}
        recent_tags = services.recent_tags(request.household)
        for meal in meals:
            meal.tag_options = _tag_options(meal, recent_tags)
            meal.swap_recipes = _recipe_groups(library, exclude_pk=meal.recipe_id)
            meal.move_options = _move_options(meal, by_week)
        ordered = services.ordered_meal_ids(services.grocery_list(plan)) if plan and plan.cart_pushes.exists() else set()
        for meal in meals:
            meal.ingredients_ordered = meal.pk in ordered
        minutes = [m.recipe.total_minutes for m in meals if m.recipe.total_minutes]
        return render(request, 'meals/plan.html', {
            'setup_steps': _setup_steps(request.household),
            'plan': plan,
            'generating': bool(plan and plan.is_generating),
            'week_start': start,
            'week_end': start + timedelta(days=6),
            'today': timezone.localdate(),
            'meals': meals,
            'recipe_groups': _recipe_groups(library),
            'meal_types': MEAL_TYPES,
            'meals_label': services.meals_label(meals),
            # Name each meal's type once the week has more than dinners in it.
            'show_meal_types': any(m.meal_type != 'dinner' for m in meals),
            'avg_minutes': round(sum(minutes) / len(minutes)) if minutes else None,
            'locked_count': sum(1 for m in meals if m.locked),
            'prev_week': (start - timedelta(days=7)).isoformat(),
            'next_week': (start + timedelta(days=7)).isoformat(),
        })


class GeneratePlan(HouseholdMixin, View):
    def post(self, request, week_start):
        start = date.fromisoformat(week_start)
        regenerate = request.POST.get('regenerate') == '1'
        try:
            services.generate_week(request.household, start, regenerate=regenerate)
            messages.success(request, 'Plan regenerated.' if regenerate else 'Plan created.')
        except services.PlanBusy:
            messages.info(request, 'This week is already being planned; it will show up here when it\'s done.')
        except Exception as e:
            logger.exception('generate_week failed')
            messages.error(request, f'Could not generate the plan: {e}')
        return redirect('plan', week_start)


class PlanStatus(HouseholdMixin, View):
    """Polled by the week page while a plan is being generated, so it can reload when it's ready."""
    def get(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        return JsonResponse({'generating': plan.is_generating})


class EmailPlan(HouseholdMixin, View):
    def post(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        sent_to = services.send_plan_email(plan)
        messages.success(request, f"Emailed {', '.join(sent_to)}." if sent_to else 'No email recipients configured.')
        return redirect('plan', week_start)


class MealDetail(HouseholdMixin, View):
    def get(self, request, pk):
        meal = _meal_or_404(request, pk, follow=True)
        own = meal.plan.week_start
        meal.move_options = _move_options(meal, _meals_by_week(request.household, [own, *_move_weeks_for(own)]))
        meal.tag_options = _tag_options(meal, services.recent_tags(request.household))
        return render(request, 'meals/meal_detail.html', {
            'meal': meal,
            'recipe': meal.recipe,
            'my_rating': meal.recipe.ratings.filter(user=request.user).first(),
            'votes': meal.recipe.ratings.select_related('user'),
            'swap_recipes': _recipe_groups(_library(request.household), exclude_pk=meal.recipe_id),
        })


def _tag_options(meal, recent: list[str]) -> list[tuple[str, bool]]:
    """(tag, on) pairs for the tag sheet: the meal's own tags, then recent ones it doesn't have."""
    mine = {t.casefold() for t in meal.tags}
    return [(t, True) for t in meal.tags] + [(t, False) for t in recent if t.casefold() not in mine]


def _back(request, fallback):
    target = request.POST.get('next', '')
    return redirect(target if target.startswith('/') and not target.startswith('//') else fallback)


class RateRecipe(HouseholdMixin, View):
    def post(self, request, pk):
        recipe = _recipe_or_404(request, pk)
        try:
            value = int(request.POST['value'])
        except (KeyError, ValueError):
            return HttpResponseBadRequest()
        if value == 0:
            Rating.objects.filter(recipe=recipe, user=request.user).delete()
        elif value in (Rating.LIKE, Rating.DISLIKE):
            Rating.objects.update_or_create(recipe=recipe, user=request.user, defaults={
                'value': value, 'comment': request.POST.get('comment', '')[:500],
            })
        else:
            return HttpResponseBadRequest()
        return _back(request, f'/recipes/{recipe.pk}/')


class ReplaceMeal(HouseholdMixin, View):
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        old_name = meal.recipe.name
        recipe_id = request.POST.get('recipe_id')
        try:
            if recipe_id:
                recipe = _recipe_or_404(request, recipe_id, archived=False)
                services.replace_with_recipe(meal, recipe, request.user)
            else:
                services.replace_with_suggestion(meal, request.user, request.POST.get('hint', '').strip())
            messages.success(request, f'Swapped {old_name} for {meal.recipe.name}.')
        except Exception as e:
            logger.exception('replace failed for meal %s', pk)
            messages.error(request, f'Could not replace {old_name}: {e}')
        return _back(request, f'/plan/{meal.plan.week_start.isoformat()}/')


class AddMeal(HouseholdMixin, View):
    """Add one meal to this week only, either a favorite or one Claude suggests."""
    def post(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        meal_type = request.POST.get('meal_type', '')
        try:
            day = date.fromisoformat(request.POST.get('date', ''))
        except ValueError:
            return HttpResponseBadRequest()
        if meal_type not in dict(MEAL_TYPES):
            return HttpResponseBadRequest()
        recipe_id = request.POST.get('recipe_id')
        recipe = _recipe_or_404(request, recipe_id, archived=False) if recipe_id else None
        try:
            meal = services.add_meal(plan, day, meal_type, request.user, recipe=recipe,
                                     hint=request.POST.get('hint', '').strip()[:300])
            messages.success(request, f'Added {meal.recipe.name} for {day:%A} {meal.get_meal_type_display().lower()}.')
            return redirect(f'/plan/{week_start}/#meal-{meal.pk}')
        except Exception as e:
            logger.exception('add_meal failed for %s %s', day, meal_type)
            messages.error(request, f'Could not add that meal: {e}')
        return redirect('plan', week_start)


class MoveMeal(HouseholdMixin, View):
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        try:
            day = date.fromisoformat(request.POST.get('date', ''))
        except ValueError:
            return HttpResponseBadRequest()
        name, from_day, from_week = meal.recipe.name, meal.date, meal.plan.week_start
        other_week = week_start_for(day) != from_week
        replaced = (PlannedMeal.objects.filter(plan__household=request.household, date=day, meal_type=meal.meal_type)
                    .select_related('recipe').first() if other_week else None)
        try:
            moved = services.move_meal(meal, day)
        except (ValueError, services.PlanBusy) as e:
            messages.error(request, str(e))
            return redirect('plan', from_week.isoformat())
        if other_week:
            note = f', replacing {replaced.recipe.name}' if replaced else ''
            messages.success(request, f'Moved {name} from {from_day:%a %b %-d} to {day:%a %b %-d}{note}.')
        else:
            messages.success(request, f'Moved {name} from {from_day:%A} to {day:%A}.')
        return redirect(f'/plan/{moved.plan.week_start.isoformat()}/#meal-{moved.pk}')


class SetServings(HouseholdMixin, View):
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        value = request.POST.get('servings', '').strip()
        try:
            services.set_servings(meal, int(value) if value else None)
        except ValueError:
            return HttpResponseBadRequest()
        return _back(request, f'/meals/{meal.pk}/')


class SetMealTags(HouseholdMixin, View):
    """Replace a meal's tags with the ticked ones (`tag`, repeated) plus any typed in `new_tags` (comma-separated)."""
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        tags = request.POST.getlist('tag') + request.POST.get('new_tags', '').split(',')
        try:
            services.set_tags(meal, tags)
        except ValueError as e:
            messages.error(request, str(e))
        return _back(request, f'/meals/{meal.pk}/')


class RemoveMeal(HouseholdMixin, View):
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        week_start = meal.plan.week_start.isoformat()
        services.remove_meal(meal)
        messages.success(request, f'Removed {meal.recipe.name} from {meal.date:%A}. It won\'t be re-planned this week.')
        return redirect('plan', week_start)


class ToggleLock(HouseholdMixin, View):
    def post(self, request, pk):
        meal = _meal_or_404(request, pk)
        meal.locked = not meal.locked
        meal.save(update_fields=['locked'])
        return _back(request, f'/plan/{meal.plan.week_start.isoformat()}/')


RECIPE_SORTS = [
    ('score', 'Best rated'),
    ('name', 'Name (A–Z)'),
    ('served', 'Most served'),
    ('recent', 'Recently served'),
    ('quickest', 'Quickest'),
    ('newest', 'Newest'),
]
RECIPE_RATINGS = [('', 'Any rating'), ('liked', 'Liked'), ('unrated', 'Not rated'), ('disliked', 'Disliked')]
RECIPE_TIMES = [(20, 'Up to 20 min'), (30, 'Up to 30 min'), (45, 'Up to 45 min'), (60, 'Up to an hour')]
RECIPE_STATUSES = [('', 'Active & archived'), ('active', 'Active only'), ('archived', 'Archived only')]


class RecipeList(HouseholdMixin, View):
    """The household's recipes, sorted and filtered by ?sort, ?cuisine, ?time, ?rating and ?status (all
    optional, so a filtered view can be bookmarked). The search box narrows what's shown in the browser."""
    def get(self, request):
        recipes_here = Recipe.objects.filter(household=request.household)
        # Times served comes from a subquery: counting it in the same join as the ratings would repeat
        # each rating once per serving (two likes, served twice, showed +4).
        meals = PlannedMeal.objects.filter(recipe=OuterRef('pk')).order_by().values('recipe')
        recipes = recipes_here.annotate(
            total=Sum('ratings__value'),
            times=Coalesce(Subquery(meals.annotate(n=Count('pk')).values('n')), 0),
            last_served=Subquery(meals.annotate(last=Max('date')).values('last')),
        )

        choice = {key: request.GET.get(key, '') for key in ('sort', 'cuisine', 'time', 'rating', 'status')}
        if choice['sort'] not in dict(RECIPE_SORTS):
            choice['sort'] = 'score'
        cuisines = sorted({c for c in recipes_here.values_list('cuisine', flat=True) if c}, key=str.lower)
        if choice['cuisine'] in cuisines:
            recipes = recipes.filter(cuisine=choice['cuisine'])
        else:
            choice['cuisine'] = ''
        if choice['time'] in {str(m) for m, _ in RECIPE_TIMES}:
            recipes = recipes.filter(total_minutes__lte=int(choice['time']))
        else:
            choice['time'] = ''
        rating_filters = {'liked': Q(total__gt=0), 'unrated': Q(total__isnull=True), 'disliked': Q(total__lt=0)}
        if choice['rating'] in rating_filters:
            recipes = recipes.filter(rating_filters[choice['rating']])
        else:
            choice['rating'] = ''
        if choice['status'] in ('active', 'archived'):
            recipes = recipes.filter(archived=choice['status'] == 'archived')
        else:
            choice['status'] = ''

        orders = {
            'score': [F('total').desc(nulls_last=True), 'name'],
            'name': [Lower('name')],
            'served': ['-times', 'name'],
            'recent': [F('last_served').desc(nulls_last=True), 'name'],
            'quickest': [F('total_minutes').asc(nulls_last=True), 'name'],
            'newest': ['-created_at', 'name'],
        }
        recipes = recipes.order_by('archived', *orders[choice['sort']])
        return render(request, 'meals/recipes.html', {
            'recipes': recipes,
            'any_recipes': recipes_here.exists(),
            'recipes_total': recipes_here.count(),
            'choice': choice,
            'filtered': any(choice[k] for k in ('cuisine', 'time', 'rating', 'status')),
            'sorts': RECIPE_SORTS,
            'cuisines': cuisines,
            'times': RECIPE_TIMES,
            'ratings': RECIPE_RATINGS,
            'statuses': RECIPE_STATUSES,
        })


class RecipeDetail(HouseholdMixin, View):
    def get(self, request, pk):
        recipe = _recipe_or_404(request, pk, follow=True)
        return render(request, 'meals/recipe_detail.html', {
            'recipe': recipe,
            'my_rating': recipe.ratings.filter(user=request.user).first(),
            'votes': recipe.ratings.select_related('user'),
            'history': recipe.planned_meals.order_by('-date')[:10],
        })


RECIPE_IMPORT_MODES = [('url', 'From a website'), ('photos', 'From photos'), ('text', 'Paste text'),
                       ('manual', 'Type it in')]


def _number(value: str, label: str, errors: list[str]) -> int | None:
    value = (value or '').strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        errors.append(f'{label} must be a whole number.')
        return None


def _recipe_from_post(post) -> tuple[dict, dict, list[str]]:
    """The recipe form's fields for services.create_recipe / update_recipe, the form as typed (to show it
    again), and what's wrong with it. Ingredient rows come as parallel lists; rows with no name are skipped."""
    errors: list[str] = []
    names, quantities = post.getlist('ing_name'), post.getlist('ing_quantity')
    items, pantry = post.getlist('ing_item'), post.getlist('ing_pantry')
    ingredients = []
    for i, name in enumerate(names):
        if not name.strip():
            continue
        ingredients.append({
            'name': name.strip(),
            'quantity': (quantities[i] if i < len(quantities) else '').strip(),
            'grocery_item': (items[i] if i < len(items) else '').strip(),
            'pantry_staple': (pantry[i] if i < len(pantry) else '') == '1',
        })
    steps = [' '.join(s.split()) for s in post.getlist('step') if s.strip()]
    form = {
        'name': post.get('name', '').strip(),
        'summary': post.get('summary', '').strip(),
        'cuisine': post.get('cuisine', '').strip(),
        'total_minutes': post.get('total_minutes', '').strip(),
        'servings': post.get('servings', '').strip(),
        'meal_types': [t for t in post.getlist('meal_types') if t in dict(MEAL_TYPES)],
        'source_url': post.get('source_url', '').strip(),
        'photo_query': post.get('photo_query', '').strip(),
        'ingredients': ingredients,
        'steps': steps,
    }
    if not form['name']:
        errors.append('Give the recipe a name.')
    if not ingredients:
        errors.append('Add at least one ingredient.')
    fields = {
        'name': form['name'], 'summary': form['summary'], 'cuisine': form['cuisine'],
        'total_minutes': _number(form['total_minutes'], 'Total time', errors),
        'servings': _number(form['servings'], 'Servings', errors),
        'meal_types': form['meal_types'], 'source_url': form['source_url'], 'ingredients': ingredients,
        'instructions': '\n'.join(f'{n}. {step}' for n, step in enumerate(steps, start=1)),
    }
    return fields, form, errors


def _draft_form(draft: importer.RecipeDraft, source_url: str = '') -> dict:
    """The recipe form filled from an import's draft."""
    return {
        'name': draft.name, 'summary': draft.summary, 'cuisine': draft.cuisine,
        'total_minutes': draft.total_minutes or '', 'servings': draft.servings or '',
        'meal_types': list(dict.fromkeys(draft.meal_types)), 'source_url': source_url,
        'photo_query': draft.photo_query, 'ingredients': [i.model_dump() for i in draft.ingredients],
        'steps': [' '.join(s.split()) for s in draft.steps if s.strip()],
    }


def _render_recipe_form(request, form: dict, recipe: Recipe | None = None, imported: bool = False):
    return render(request, 'meals/recipe_form.html', {
        'form': form, 'recipe': recipe, 'imported': imported, 'meal_types': MEAL_TYPES,
        'cuisines': sorted({*CUISINES, *(c for c in Recipe.objects.filter(household=request.household)
                                         .values_list('cuisine', flat=True) if c)}, key=str.lower),
    })


class RecipeNew(HouseholdMixin, View):
    """Add a recipe of the household's own: imported by Claude from a web page, photos or pasted text (the
    draft fills the form to check over), or typed in. Nothing is saved until the form is (mode=save)."""
    def get(self, request):
        mode = request.GET.get('mode', '')
        if mode == 'manual':
            return _render_recipe_form(request, {'meal_types': ['dinner'], 'ingredients': [], 'steps': []})
        return self._choose(request, mode)

    def _choose(self, request, mode, post=None):
        return render(request, 'meals/recipe_new.html', {
            'mode': mode if mode in dict(RECIPE_IMPORT_MODES) else 'url', 'modes': RECIPE_IMPORT_MODES,
            'post': post or {}, 'max_images': importer.MAX_IMAGES,
        })

    def post(self, request):
        mode = request.POST.get('mode', '')
        if mode == 'save':
            fields, form, errors = _recipe_from_post(request.POST)
            if not errors:
                try:
                    recipe = services.create_recipe(request.household, request.user,
                                                    photo_query=form['photo_query'], **fields)
                except ValueError as e:
                    errors.append(str(e))
                else:
                    messages.success(request, f'Added {recipe.name}. The planner can suggest it from now on.')
                    return redirect('recipe_detail', recipe.pk)
            for error in errors:
                messages.error(request, error)
            return _render_recipe_form(request, form)
        try:
            if mode == 'url':
                url = request.POST.get('url', '').strip()
                draft, source_url = importer.from_url(url), url
            elif mode == 'photos':
                draft, source_url = importer.from_photos(request.FILES.getlist('photos')), ''
            elif mode == 'text':
                draft, source_url = importer.from_text(request.POST.get('text', '')), ''
            else:
                return HttpResponseBadRequest()
        except importer.ImportFailed as e:
            messages.error(request, str(e))
            return self._choose(request, mode, request.POST)
        if len(source_url) > 1000:
            source_url = ''
        return _render_recipe_form(request, _draft_form(draft, source_url), imported=True)


class RecipeEdit(HouseholdMixin, View):
    """Edit a recipe in the library. Every meal using it changes too (services.update_recipe)."""
    def get(self, request, pk):
        recipe = _recipe_or_404(request, pk)
        return _render_recipe_form(request, {
            'name': recipe.name, 'summary': recipe.summary, 'cuisine': recipe.cuisine,
            'total_minutes': recipe.total_minutes or '', 'servings': recipe.servings or '',
            'meal_types': recipe.meal_types, 'source_url': recipe.source_url,
            'ingredients': recipe.ingredients, 'steps': recipe.steps,
        }, recipe=recipe)

    def post(self, request, pk):
        recipe = _recipe_or_404(request, pk)
        fields, form, errors = _recipe_from_post(request.POST)
        if not errors:
            try:
                services.update_recipe(recipe, **fields)
            except ValueError as e:
                errors.append(str(e))
            else:
                messages.success(request, f'Saved {recipe.name}.')
                return redirect('recipe_detail', recipe.pk)
        for error in errors:
            messages.error(request, error)
        return _render_recipe_form(request, form, recipe=recipe)


class RecipePhotoView(HouseholdMixin, View):
    """The photo itself. Its URL carries a version (Recipe.photo_url), so browsers can keep it."""
    def get(self, request, pk):
        # Any of their households: the URL is cached, so it mustn't depend on which one they're looking at.
        photo = get_object_or_404(RecipePhoto, recipe_id=pk, recipe__household__in=request.member.households.all())
        response = HttpResponse(bytes(photo.image), content_type=photo.content_type)
        response['Cache-Control'] = 'private, max-age=31536000, immutable'
        return response


class RecipePhotoUpload(HouseholdMixin, View):
    def post(self, request, pk):
        recipe = _recipe_or_404(request, pk)
        if request.POST.get('remove'):
            photos.remove_photo(recipe)
            messages.success(request, 'Photo removed.')
        elif upload := request.FILES.get('photo'):
            try:
                photos.save_upload(recipe, upload, request.user)
                messages.success(request, 'Photo added.')
            except photos.PhotoError as e:
                messages.error(request, str(e))
        else:
            messages.error(request, 'Choose a photo first.')
        return _back(request, f'/recipes/{recipe.pk}/')


class ToggleArchive(HouseholdMixin, View):
    def post(self, request, pk):
        recipe = _recipe_or_404(request, pk)
        recipe.archived = not recipe.archived
        recipe.save(update_fields=['archived'])
        messages.success(request, f"{recipe.name} {'will no longer be suggested' if recipe.archived else 'can be suggested again'}.")
        return redirect('recipe_detail', pk)


def _meal_filter(request, plan: MealPlan) -> PlannedMeal | None:
    """The meal picked with ?meal=<id> on the grocery list, if it's in this week."""
    wanted = request.GET.get('meal', '')
    return plan.meals.select_related('recipe').filter(pk=wanted).first() if wanted.isdigit() else None


class Groceries(HouseholdMixin, View):
    def get(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        selected = _meal_filter(request, plan)
        all_items = services.grocery_list(plan)
        ordered = services.ordered_meal_ids(all_items)
        meals = list(plan.meals.select_related('recipe'))
        for meal in meals:
            meal.ingredients_ordered = meal.pk in ordered
        items = [i for i in all_items if not selected or selected.pk in i['meal_ids']]
        return render(request, 'meals/groceries.html', {
            'plan': plan,
            'items': items,
            'to_buy': sum(1 for i in items if not i['pantry_staple'] and not i['ordered']),
            'meals': meals,
            'selected': selected,
            'show_meal_types': any(m.meal_type != 'dinner' for m in meals),
            'kroger_connected': kroger.is_connected(request.household),
            'kroger_cart_url': kroger.CART_URL,
            'store_set': bool(HouseholdSettings.load(request.household).kroger_location_id),
            'last_push': plan.cart_pushes.order_by('-created_at').first(),
        })

    def post(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        items = request.POST.getlist('item')
        selected = _meal_filter(request, plan)
        back = f"/plan/{week_start}/groceries/{f'?meal={selected.pk}' if selected else ''}"
        if not items:
            messages.error(request, 'Nothing selected.')
            return redirect(back)
        try:
            push = services.push_to_cart(plan, items, request.user)
            added = sum(1 for r in push.results if r['status'] == 'added')
            ordered = services.ordered_meal_ids(services.grocery_list(plan))
            done = [m.recipe.name for m in plan.meals.select_related('recipe') if m.pk in ordered]
            note = f" Ingredients ordered for {', '.join(done)}." if done else ''
            messages.success(request, f'Added {added} of {len(items)} items to your King Soopers cart.{note}')
        except kroger.KrogerNotConnected:
            messages.error(request, 'Connect your King Soopers account first.')
        except Exception as e:
            logger.exception('push_to_cart failed')
            messages.error(request, f'Could not fill the cart: {e}')
        return redirect(back)


class GroceryPantry(HouseholdMixin, View):
    """Mark a grocery item as kept in the pantry (or not), for every week. The grocery page calls it with
    fetch so the other rows keep their checks; without JavaScript it's a normal post and redirect."""
    def post(self, request, week_start):
        plan = _plan_or_404(request, week_start)
        # The row's button: add_to_pantry=<item> or remove_from_pantry=<item>.
        in_pantry = 'add_to_pantry' in request.POST
        name = request.POST.get('add_to_pantry') or request.POST.get('remove_from_pantry') or ''
        try:
            item = services.set_in_pantry(request.household, name, in_pantry)
        except ValueError as e:
            if request.headers.get('Accept') == 'application/json':
                return JsonResponse({'error': str(e)}, status=400)
            messages.error(request, str(e))
            item = None
        if request.headers.get('Accept') == 'application/json':
            return JsonResponse({'grocery_item': item, 'in_pantry': in_pantry})
        if item:
            messages.success(request, f"{item.capitalize()} {'marked as in your pantry' if in_pantry else 'marked as not in your pantry'}.")
        selected = _meal_filter(request, plan)
        return redirect(f"/plan/{week_start}/groceries/{f'?meal={selected.pk}' if selected else ''}")


class CurrentGroceries(HouseholdMixin, View):
    """The tab bar's Groceries link: this week's list, or the week page if nothing is planned yet."""
    def get(self, request):
        start = week_start_for(timezone.localdate())
        if not request.household.plans.filter(week_start=start, meals__isnull=False).exists():
            messages.error(request, 'Plan this week first; the grocery list comes from its meals.')
            return redirect('plan', start.isoformat())
        return redirect('groceries', start.isoformat())


class PreferencesView(HouseholdMixin, View):
    """What the household likes (shared) and what each member loves or won't eat (their own)."""
    def get(self, request):
        household = HouseholdSettings.load(request.household)
        mine = MemberPreferences.objects.filter(user=request.user).first()
        proteins = household.protein_preferences or {}
        schedule = household.schedule
        return render(request, 'meals/preferences.html', {
            'household': household,
            'schedule': [(key, label, schedule[key]) for key, label in MEAL_TYPES],
            'plan_weekdays': PLAN_WEEKDAYS,
            'schedule_presets': [label for label, _ in MEAL_SCHEDULE_PRESETS],
            'schedule_presets_data': [days for _, days in MEAL_SCHEDULE_PRESETS],
            'cook_times': COOK_TIMES,
            'proteins': [(key, label, proteins.get(key, 'some')) for key, label in PROTEINS],
            'protein_levels': PROTEIN_LEVELS,
            'cuisines': CUISINES,
            'styles': MEAL_STYLES,
            'mine': mine,
            'others': MemberPreferences.objects.filter(user__in=request.household.member_users())
                .exclude(user=request.user).select_related('user'),
        })

    def post(self, request):
        household = HouseholdSettings.load(request.household)
        schedule = {
            key: sorted({int(d) for d in request.POST.getlist(f'days_{key}') if d in '0123456' and len(d) == 1})
            for key, _ in MEAL_TYPES
        }
        if any(schedule.values()):
            household.meal_schedule = schedule
        else:
            messages.error(request, 'Pick at least one meal a week; kept your previous meal schedule.')
        try:
            minutes = int(request.POST.get('max_minutes', ''))
        except ValueError:
            minutes = household.max_weeknight_minutes
        if minutes in {m for m, *_ in COOK_TIMES}:
            household.max_weeknight_minutes = minutes
        levels = {key for key, _ in PROTEIN_LEVELS}
        household.protein_preferences = {
            key: request.POST.get(f'protein_{key}') for key, _ in PROTEINS
            if request.POST.get(f'protein_{key}') in levels - {'some'}
        }
        household.favorite_cuisines = [c for c in CUISINES if c in request.POST.getlist('cuisine')]
        household.meal_styles = [m for m in MEAL_STYLES if m in request.POST.getlist('style')]
        household.dietary_notes = request.POST.get('notes', '').strip()[:2000]
        household.preferences_updated_at = timezone.now()
        household.save()
        MemberPreferences.objects.update_or_create(user=request.user, defaults={
            'loves': request.POST.get('loves', '').strip()[:1000],
            'dislikes': request.POST.get('dislikes', '').strip()[:1000],
        })
        messages.success(request, 'Preferences saved. The next plan and any swaps will use them.')
        return redirect('preferences')


class SettingsView(HouseholdMixin, View):
    """King Soopers connection and store, reachable before any plan exists."""
    def get(self, request):
        household = HouseholdSettings.load(request.household)
        zip_code = request.GET.get('zip', '').strip()
        stores, store_error = [], ''
        if zip_code:
            if not (zip_code.isdigit() and len(zip_code) == 5):
                store_error = 'Enter a 5-digit ZIP code.'
            else:
                try:
                    stores = [_store_summary(loc) for loc in kroger.find_locations(zip_code)]
                except Exception as e:
                    logger.exception('Kroger location search failed')
                    store_error = f'Could not search stores: {e}'
                if not stores and not store_error:
                    store_error = f'No stores found near {zip_code}.'
        return render(request, 'meals/settings.html', {
            'household': household,
            'kroger_auth': KrogerAuth.objects.filter(household=request.household).first(),
            'calendar_bot': calendar_sync.service_account_email(),
            'current_plan': request.household.plans.filter(week_start=week_start_for(timezone.localdate()),
                                                           meals__isnull=False).first(),
            'members': request.household.memberships.select_related('member').order_by('member__email'),
            'zip': zip_code,
            'stores': stores,
            'store_error': store_error,
        })


def _store_summary(loc: dict) -> dict:
    address = loc.get('address', {})
    return {
        'id': loc['locationId'],
        'name': loc.get('name', ''),
        'chain': loc.get('chain', ''),
        'address': ', '.join(p for p in (address.get('addressLine1'), address.get('city')) if p),
    }


class ChooseStore(HouseholdMixin, View):
    def post(self, request):
        location_id = request.POST.get('location_id', '').strip()
        if not (location_id.isalnum() and len(location_id) <= 20):
            return HttpResponseBadRequest()
        household = HouseholdSettings.load(request.household)
        household.kroger_location_id = location_id
        household.kroger_location_name = request.POST.get('name', '').strip()[:200]
        household.save(update_fields=['kroger_location_id', 'kroger_location_name'])
        messages.success(request, f"Store set to {household.kroger_location_name or location_id}.")
        return redirect('/settings/#store')


class SetCalendar(HouseholdMixin, View):
    def post(self, request):
        household = HouseholdSettings.load(request.household)
        calendar_id = '' if request.POST.get('disconnect') else request.POST.get('calendar_id', '').strip()
        if calendar_id:
            if len(calendar_id) > 255:
                return HttpResponseBadRequest()
            problem = calendar_sync.check_access(calendar_id)
            if problem:
                messages.error(request, problem)
                return redirect('/settings/#calendar')
        household.calendar_id = calendar_id
        household.save(update_fields=['calendar_id'])
        if not calendar_id:
            messages.success(request, 'Calendar disconnected. Meals will no longer be added.')
            return redirect('/settings/#calendar')
        plan = request.household.plans.filter(week_start=week_start_for(timezone.localdate())).first()
        synced, failed = services.sync_plan_calendar(plan) if plan else (0, 0)
        messages.success(request, 'Calendar connected.' + (f' Added {synced} meals from this week.' if synced else ''))
        if failed:
            messages.error(request, f'{failed} meals could not be added; see the server log.')
        return redirect('/settings/#calendar')


class SyncCalendar(HouseholdMixin, View):
    def post(self, request):
        plan = request.household.plans.filter(week_start=week_start_for(timezone.localdate())).first()
        if not plan or not HouseholdSettings.load(request.household).calendar_id:
            return redirect('/settings/#calendar')
        synced, failed = services.sync_plan_calendar(plan)
        if failed:
            messages.error(request, f'Synced {synced} meals; {failed} failed. See the server log.')
        else:
            messages.success(request, f"Synced {synced} meals to the calendar.")
        return redirect('/settings/#calendar')


class KrogerConnect(HouseholdMixin, View):
    def get(self, request):
        state = secrets.token_urlsafe(24)
        request.session['kroger_state'] = state
        # The account is saved to the household they started from, even if they switch mid-way.
        request.session['kroger_household'] = request.household.pk
        request.session['kroger_next'] = request.GET.get('next', '/settings/')
        return redirect(kroger.authorize_url(state))


class KrogerCallback(HouseholdMixin, View):
    def get(self, request):
        expected = request.session.pop('kroger_state', None)
        if not expected or not hmac.compare_digest(expected, request.GET.get('state', '')):
            return HttpResponseForbidden('State mismatch; try connecting again.')
        if 'code' not in request.GET:
            messages.error(request, f"King Soopers connection cancelled: {request.GET.get('error', 'unknown')}")
        else:
            household = request.member.households.filter(pk=request.session.pop('kroger_household', None)).first()
            if household is None:
                return HttpResponseForbidden('Start connecting from the Settings page again.')
            kroger.exchange_code(household, request.GET['code'])
            messages.success(request, f'King Soopers account connected for {household.name}.')
        next_url = request.session.pop('kroger_next', '/')
        return redirect(next_url if next_url.startswith('/') and not next_url.startswith('//') else '/')


class SwitchHousehold(HouseholdMixin, View):
    """Show another of their households. Goes to its week page, since the page they were on (a meal or
    recipe) belongs to the household they're leaving."""
    def post(self, request):
        household = request.member.households.filter(pk=request.POST.get('household', '')).first()
        if household is None:
            return HttpResponseBadRequest()
        if household != request.household:
            _switch(request, household)
        return redirect('index')


class RenameHousehold(HouseholdMixin, View):
    """Any member can rename a household they're in (from the Settings page)."""
    def post(self, request, pk):
        household = get_object_or_404(request.member.households.all(), pk=pk)
        name = ' '.join(request.POST.get('name', '').split())
        if not name or len(name) > Household._meta.get_field('name').max_length:
            messages.error(request, 'Household names need 1 to 100 characters.')
        elif name != household.name:
            old = household.name
            household.name = name
            household.save(update_fields=['name'])
            messages.success(request, f'Renamed {old} to {name}.')
        return redirect('/settings/#household')


def _json_body(request) -> dict:
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class ChatView(HouseholdMixin, View):
    """
    The assistant (meals/chat.py). The conversation is kept in the database rather than the browser, so it follows
    the person from page to page: GET redraws it, POST asks the next question (the answer streams back as NDJSON
    events), DELETE starts over. Only for households in settings.CHAT_HOUSEHOLD_IDS.
    """
    def _allowed(self, request):
        return chat.chat_allowed(request.user, request.household)

    def get(self, request):
        if not self._allowed(request):
            raise Http404()
        return JsonResponse({'messages': chat.session_transcript(chat.active_session(request.user, request.household))})

    def delete(self, request):
        if not self._allowed(request):
            raise Http404()
        chat.end_session(request.user, request.household)
        return JsonResponse({'messages': []})

    def post(self, request):
        if not self._allowed(request):
            raise Http404()
        body = _json_body(request)
        try:
            question = chat.clean_question(body.get('message'))
        except chat.ToolInputError as e:
            return JsonResponse({'message': str(e)}, status=400)
        page = body.get('page') if isinstance(body.get('page'), dict) else None
        if chat.question_limit_reached(request.user):
            return JsonResponse({'message': 'That\'s a lot of questions for one hour. Please try again a little later.'},
                                status=429)

        household, user = request.household, request.user
        session = chat.active_session(user, household, create=True)
        messages_ = chat.context_messages(session) + [{'role': 'user', 'content': question}]
        session.messages.create(role='user', content=question, page=page)
        session.last_message_at = timezone.now()
        session.save(update_fields=['last_message_at'])

        def ndjson():
            # Mirrors how chat.js assembles the answer, so the saved copy reads the same as what was shown.
            answer, new_paragraph, tools_used, error, done = '', False, [], '', False
            try:
                for event in chat.stream_chat(household, user, messages_, page,
                                              chat_actions.ActionTools(household, user, session)):
                    if event['type'] == 'text':
                        if new_paragraph and answer:
                            answer += '\n\n'
                        new_paragraph = False
                        answer += event['text']
                    elif event['type'] == 'status':
                        new_paragraph = True
                        tools_used.append(event['tool'])
                    elif event['type'] == 'error':
                        error = event['text']
                    elif event['type'] == 'done':
                        done = True
                    yield json.dumps(event) + '\n'
            except anthropic.APIError:
                logger.exception('Chat request to Claude failed')
                error = 'The assistant is unavailable right now. Please try again.'
                yield json.dumps({'type': 'error', 'text': error}) + '\n'
            finally:
                # Also runs if the browser goes away mid-answer, so the record shows the answer was cut short.
                if not done and not error:
                    error = 'The answer was interrupted.'
                answer_message = session.messages.create(role='assistant', content=answer, tools_used=tools_used,
                                                         error=error)
                # The changes this answer proposed belong to it, so they're redrawn with it and noted when it's
                # sent back to the model.
                ChatAction.objects.filter(session=session, message__isnull=True).update(message=answer_message)
                session.last_message_at = timezone.now()
                session.save(update_fields=['last_message_at'])

        response = StreamingHttpResponse(ndjson(), content_type='application/x-ndjson')
        # Stop Nginx Proxy Manager from buffering the stream, so text shows up as it's written.
        response['X-Accel-Buffering'] = 'no'
        response['Cache-Control'] = 'no-cache'
        return response


class ChatActionView(HouseholdMixin, View):
    """The person's decision on a change the assistant proposed: POST {"decision": "confirm" | "cancel" | "undo"}.
    Returns the updated card. See meals/chat_actions.py."""
    def post(self, request, pk):
        try:
            action = chat_actions.decide(request.user, pk, _json_body(request).get('decision'))
        except chat_actions.ActionRefused as e:
            return JsonResponse({'message': e.message}, status=e.status_code)
        return JsonResponse({'action': action.to_card()})


@method_decorator(csrf_exempt, name='dispatch')
class InternalGenerateWeek(View):
    """Called by the Airflow DAG every Sunday: build this week's plan for every household and email it.

    Auth is the shared `X-Meal-Planner-Secret` header. `household` (an id) limits it to one. Safe to
    re-run: existing meals are kept and each plan's email only goes out once unless `force_email` is set.
    One household failing doesn't stop the rest; the response is then a 500 (so Airflow retries, which
    only redoes what's missing) listing what failed.
    """
    def post(self, request):
        secret = request.headers.get('X-Meal-Planner-Secret', '')
        if not settings.INTERNAL_API_SECRET or not hmac.compare_digest(secret, settings.INTERNAL_API_SECRET):
            return HttpResponseForbidden()
        body = json.loads(request.body or b'{}')
        start = date.fromisoformat(body['week_start']) if body.get('week_start') else None
        households = services.households_to_plan()
        if body.get('household'):
            households = households.filter(pk=body['household'])
        results, failed = [], False
        for household in households:
            result = {'household': household.name, 'household_id': household.pk}
            try:
                plan = services.generate_week(household, start)
                sent_to = []
                if plan.emailed_at is None or body.get('force_email'):
                    sent_to = services.send_plan_email(plan)
                result.update({
                    'week_start': plan.week_start.isoformat(),
                    'meals': [{'date': m.date.isoformat(), 'meal_type': m.meal_type, 'recipe': m.recipe.name}
                              for m in plan.meals.select_related('recipe')],
                    'emailed': sent_to,
                })
            except Exception as e:
                logger.exception('Weekly plan failed for household %s', household.pk)
                result['error'] = f'{type(e).__name__}: {e}'
                failed = True
            results.append(result)
        return JsonResponse({'households': results}, status=500 if failed else 200)
