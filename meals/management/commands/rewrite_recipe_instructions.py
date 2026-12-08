from django.core.management.base import BaseCommand
from django.utils import timezone

from meals import calendar_sync, planner
from meals.models import PlannedMeal, Recipe


class Command(BaseCommand):
    help = ("Rewrite saved recipes' instructions so each step states the amount of every ingredient it uses "
            "(new recipes are written that way already), then refresh upcoming calendar events for them.")

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Print the rewrites without saving them.')
        parser.add_argument('--recipe', type=int, action='append', dest='recipe_ids', metavar='ID',
                            help='Only this recipe (repeatable).')
        parser.add_argument('--household', type=int, help='Only recipes in this household.')
        parser.add_argument('--limit', type=int, help='Stop after this many recipes.')
        parser.add_argument('--include-archived', action='store_true')

    def handle(self, dry_run, recipe_ids, household, limit, include_archived, **options):
        recipes = Recipe.objects.exclude(instructions='').exclude(ingredients=[]).order_by('pk')
        if recipe_ids:
            recipes = recipes.filter(pk__in=recipe_ids)
        if household:
            recipes = recipes.filter(household_id=household)
        if not include_archived:
            recipes = recipes.filter(archived=False)
        if limit:
            recipes = recipes[:limit]

        done = failed = 0
        for recipe in recipes:
            try:
                new = planner.rewrite_instructions(recipe)
            except Exception as e:  # one bad recipe shouldn't stop the rest
                failed += 1
                self.stderr.write(f'#{recipe.pk} {recipe.name}: {e}')
                continue
            if dry_run:
                self.stdout.write(f'\n=== #{recipe.pk} {recipe.name} ===\n--- before\n{recipe.instructions}\n'
                                  f'--- after\n{new}')
            else:
                recipe.instructions = new
                recipe.save(update_fields=['instructions'])
                self._resync_upcoming(recipe)
                self.stdout.write(f'#{recipe.pk} {recipe.name}: rewritten')
            done += 1
        verb = 'previewed' if dry_run else 'rewrote'
        self.stdout.write(f'\n{verb} {done} recipe(s); {failed} failed.')

    def _resync_upcoming(self, recipe):
        """Calendar events copy the instructions, so refresh the ones from today on."""
        meals = PlannedMeal.objects.filter(recipe=recipe, date__gte=timezone.localdate()).exclude(calendar_event_id='')
        for meal in meals.select_related('plan__household', 'recipe'):
            try:
                calendar_sync.sync_meal(meal)
            except Exception as e:
                self.stderr.write(f'  calendar update failed for meal #{meal.pk}: {e}')
