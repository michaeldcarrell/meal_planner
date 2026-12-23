import re
from datetime import date, timedelta
from fractions import Fraction

from django.conf import settings
from django.db import models
from django.db.models import Case, Sum, Value, When
from django.urls import reverse
from django.utils import timezone


class Household(models.Model):
    """A group of people who share one menu: its plans, recipes, settings, store and King Soopers account.
    Members are AllowedUsers (via Membership); someone can belong to several and switch between them."""
    name = models.CharField(max_length=100)
    members = models.ManyToManyField('AllowedUser', through='Membership', related_name='households')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name

    def member_users(self):
        """The Django users (people who have signed in) who belong to this household."""
        from django.contrib.auth import get_user_model
        query = models.Q()
        for email in self.members.values_list('email', flat=True):
            query |= models.Q(email__iexact=email)
        return get_user_model().objects.filter(query) if query else get_user_model().objects.none()


class AllowedUser(models.Model):
    """Who may sign in (Google login is checked against this list), and which household they're looking at."""
    email = models.EmailField(unique=True)
    name = models.CharField(max_length=100, blank=True)
    # The household the app shows them; switched from the account menu. Kept here (not in the session)
    # so it follows them across devices.
    active_household = models.ForeignKey(
        Household, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    def __str__(self):
        return self.name or self.email

    @classmethod
    def for_user(cls, user):
        if not getattr(user, 'email', ''):
            return None
        return cls.objects.filter(email__iexact=user.email).first()

    def current_household(self) -> Household:
        """The household they last switched to, else their first one. Someone in no household gets
        their own, so every allowed user can plan."""
        households = self.households.all()
        household = households.filter(pk=self.active_household_id).first() if self.active_household_id else None
        if household is None:
            household = households.first()
        if household is None:
            household = Household.objects.create(name=f"{self.name or self.email.split('@')[0]}'s household")
            Membership.objects.create(household=household, member=self)
        if household.pk != self.active_household_id:
            self.active_household = household
            self.save(update_fields=['active_household'])
        return household

    def switch_to(self, household: Household):
        if not self.households.filter(pk=household.pk).exists():
            raise ValueError(f'{self} is not in {household}.')
        self.active_household = household
        self.save(update_fields=['active_household'])


class Membership(models.Model):
    household = models.ForeignKey(Household, related_name='memberships', on_delete=models.CASCADE)
    member = models.ForeignKey(AllowedUser, related_name='memberships', on_delete=models.CASCADE)
    receives_plan_email = models.BooleanField(default=True, help_text="Gets this household's weekly plan email.")
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['household', 'member'], name='one_membership_per_household')]

    def __str__(self):
        return f'{self.member} in {self.household}'


# Meal types in the order they're eaten. The schedule and PlannedMeal store the key.
MEAL_TYPES = [('breakfast', 'Breakfast'), ('lunch', 'Lunch'), ('dinner', 'Dinner')]
# Days in plan order (weeks start on Sunday), as Python weekday numbers: Monday=0 ... Sunday=6.
PLAN_WEEKDAYS = [(6, 'Sun', 'S'), (0, 'Mon', 'M'), (1, 'Tue', 'T'), (2, 'Wed', 'W'), (3, 'Thu', 'T'),
                 (4, 'Fri', 'F'), (5, 'Sat', 'S')]


WEEKDAYS, WEEKEND, EVERY_DAY = [0, 1, 2, 3, 4], [5, 6], [0, 1, 2, 3, 4, 5, 6]
# Shortcuts on the Preferences page; each fills the day grid, which can then be adjusted.
MEAL_SCHEDULE_PRESETS = [
    ('Weeknight dinners', {'dinner': WEEKDAYS}),
    ('Dinner every night', {'dinner': EVERY_DAY}),
    ('+ Weekend breakfasts', {'breakfast': WEEKEND, 'dinner': WEEKDAYS}),
    ('+ Weekday lunches', {'lunch': WEEKDAYS, 'dinner': WEEKDAYS}),
    ('Every meal', {'breakfast': EVERY_DAY, 'lunch': EVERY_DAY, 'dinner': EVERY_DAY}),
]


def default_meal_schedule():
    return {'breakfast': [], 'lunch': [], 'dinner': list(WEEKDAYS)}


# Options on the Preferences page. Keys are stored; labels are shown and sent to the planner.
COOK_TIMES = [
    (20, 'Quick', '10–20 min'),
    (30, 'Easy', 'Up to 30 min'),
    (45, 'Standard', 'Up to 45 min'),
    (60, 'Unhurried', 'Up to an hour'),
]
PROTEINS = [
    ('chicken', 'Chicken'), ('beef', 'Beef'), ('pork', 'Pork'), ('turkey', 'Turkey'),
    ('fish', 'Fish'), ('shellfish', 'Shrimp & shellfish'), ('vegetarian', 'Vegetarian'),
]
PROTEIN_LEVELS = [('more', 'More'), ('some', 'Some'), ('never', 'Never')]
CUISINES = [
    'American', 'Mexican', 'Italian', 'Mediterranean', 'Greek', 'Middle Eastern', 'Indian', 'Thai',
    'Chinese', 'Japanese', 'Korean', 'Vietnamese', 'Cajun & Southern', 'BBQ',
]
MEAL_STYLES = [
    'One-pan & sheet-pan', 'Slow cooker & Instant Pot', 'Grilling', 'Kid-friendly', 'Lighter & healthy',
    'Comfort food', 'Spicy', 'Leftovers for lunch',
]


class HouseholdSettings(models.Model):
    """One household's planning knobs: the Preferences and Settings pages set most; the rest is in /admin/."""
    household = models.OneToOneField(Household, on_delete=models.CASCADE, related_name='planning')
    # Which days get which meals, set on the Preferences page: {"dinner": [0, 1, 2], ...}, Monday=0 ... Sunday=6.
    meal_schedule = models.JSONField(default=default_meal_schedule, blank=True)
    servings = models.PositiveSmallIntegerField(default=4)
    max_weeknight_minutes = models.PositiveSmallIntegerField(default=45)
    favorites_per_week = models.PositiveSmallIntegerField(
        default=2, help_text='How many dinners each week should be repeats of well-liked recipes.')
    dietary_notes = models.TextField(
        blank=True, help_text='Allergies, dislikes, kid preferences, equipment (e.g. "has an Instant Pot").')
    pantry_staples = models.TextField(
        blank=True, default='salt, black pepper, olive oil, vegetable oil, butter, all-purpose flour, sugar, garlic powder',
        help_text='Comma-separated items never added to the grocery cart.')
    not_pantry_items = models.TextField(
        blank=True, default='',
        help_text='Comma-separated items to buy even when the planner calls them pantry staples.')
    breakfast_time = models.TimeField(default='08:00')
    breakfast_minutes = models.PositiveSmallIntegerField(default=30)
    lunch_time = models.TimeField(default='12:00')
    lunch_minutes = models.PositiveSmallIntegerField(default=45)
    dinner_time = models.TimeField(default='17:30')
    dinner_minutes = models.PositiveSmallIntegerField(default=60)
    calendar_id = models.CharField(
        max_length=255, blank=True, help_text='Google Calendar ID, shared with the service account.')
    kroger_location_id = models.CharField(
        max_length=20, blank=True, help_text='King Soopers store id; pick it on the Settings page.')
    kroger_location_name = models.CharField(max_length=200, blank=True, help_text='Shown on the Settings page.')
    # Set on the Preferences page.
    protein_preferences = models.JSONField(default=dict, blank=True, help_text='{"chicken": "more", "pork": "never"}')
    favorite_cuisines = models.JSONField(default=list, blank=True)
    meal_styles = models.JSONField(default=list, blank=True)
    preferences_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = 'household settings'

    def __str__(self):
        return f'{self.household} settings'

    @classmethod
    def load(cls, household: Household):
        obj, created = cls.objects.get_or_create(household=household)
        if created:
            obj.refresh_from_db()  # field defaults like dinner_time='17:30' come back as real types
        return obj

    @property
    def schedule(self) -> dict[str, list[int]]:
        """Weekdays planned for each meal type, every type present (possibly empty)."""
        saved = self.meal_schedule or {}
        return {key: sorted({int(d) for d in saved.get(key, []) if 0 <= int(d) <= 6}) for key, _ in MEAL_TYPES}

    @property
    def meals_per_week(self) -> int:
        return sum(len(days) for days in self.schedule.values())

    def meal_window(self, meal_type: str) -> tuple:
        """(start time, minutes) of a meal's calendar event."""
        return getattr(self, f'{meal_type}_time'), getattr(self, f'{meal_type}_minutes')

    @property
    def pantry_staple_set(self) -> set[str]:
        return {s.strip().lower() for s in self.pantry_staples.split(',') if s.strip()}

    @property
    def not_pantry_set(self) -> set[str]:
        return {s.strip().lower() for s in self.not_pantry_items.split(',') if s.strip()}


class MemberPreferences(models.Model):
    """One household member's own tastes, which the planner applies to the whole household."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, related_name='food_preferences', on_delete=models.CASCADE)
    loves = models.TextField(blank=True, help_text='Comma-separated foods this person loves.')
    dislikes = models.TextField(blank=True, help_text="Comma-separated foods this person won't eat.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'member preferences'

    def __str__(self):
        return f'{self.user} preferences'

    @staticmethod
    def split(text: str) -> list[str]:
        return [item.strip() for item in text.replace('\n', ',').split(',') if item.strip()]

    @property
    def love_list(self) -> list[str]:
        return self.split(self.loves)

    @property
    def dislike_list(self) -> list[str]:
        return self.split(self.dislikes)


STEP_NUMBER = re.compile(r'^\s*(?:step\s*)?\d+\s*[.):-]\s*', re.IGNORECASE)


def _split_inline_steps(line: str) -> list[str]:
    """'1. Heat. 2. Stir. 3. Serve.' → one string per step. Only splits at the next number in sequence,
    so an amount like '12. min' inside a step is left alone."""
    first = re.match(r'\s*(?:step\s*)?(\d+)', line, re.IGNORECASE)
    parts, number = [], int(first.group(1)) + 1
    while match := re.search(rf'\s+(?=(?:step\s*)?{number}\s*[.):-]\s)', line, re.IGNORECASE):
        parts.append(line[:match.start()])
        line, number = line[match.end():], number + 1
    return parts + [line]


class Recipe(models.Model):
    """A dish in one household's library; its ratings, swaps and archive flag belong to that household too."""
    household = models.ForeignKey(Household, related_name='recipes', on_delete=models.CASCADE)
    name = models.CharField(max_length=200)
    summary = models.TextField(blank=True)
    cuisine = models.CharField(max_length=60, blank=True)
    total_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    servings = models.PositiveSmallIntegerField(null=True, blank=True)
    # [{"name", "quantity", "grocery_item", "pantry_staple"}]
    ingredients = models.JSONField(default=list)
    instructions = models.TextField(blank=True)
    # Which meals it suits ("breakfast", "lunch", "dinner"), for recipes a member added. The planner's own
    # recipes leave it empty: what they suit comes from the meals they were planned for (planner._household_context).
    meal_types = models.JSONField(default=list, blank=True)
    source_url = models.URLField(max_length=1000, blank=True)
    # Who added it by hand or imported it (recipes/new/); empty for the planner's own.
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, related_name='+',
                                 on_delete=models.SET_NULL)
    archived = models.BooleanField(default=False, help_text='Never suggest this recipe again.')
    created_at = models.DateTimeField(auto_now_add=True)
    # Photo: the image bytes live in RecipePhoto (so list queries never load them); what the pages need to
    # show one lives here. See meals/photos.py.
    photo_query = models.CharField(max_length=100, blank=True, help_text='Stock photo search words, from the planner.')
    photo_searched_at = models.DateTimeField(null=True, blank=True)
    photo_source = models.CharField(max_length=10, blank=True, choices=[('pixabay', 'Pixabay'), ('upload', 'Uploaded')])
    photo_credit = models.CharField(max_length=200, blank=True)
    photo_credit_url = models.URLField(max_length=500, blank=True)
    photo_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def photo_url(self) -> str:
        """The photo's URL (versioned so browsers can cache it), or '' if there is none."""
        if not self.photo_updated_at:
            return ''
        return f"{reverse('recipe_photo', args=[self.pk])}?v={int(self.photo_updated_at.timestamp())}"

    @property
    def score(self) -> int:
        return self.ratings.aggregate(total=Sum('value'))['total'] or 0

    @property
    def steps(self) -> list[str]:
        """The instructions as one string per step, without their numbers.

        Claude writes numbered steps, usually one per line but sometimes all on one line. When the steps
        are numbered, an unnumbered line continues the step before it; otherwise each line is a step.
        """
        lines = []
        for line in self.instructions.splitlines():
            line = line.strip()
            if STEP_NUMBER.match(line):
                lines += _split_inline_steps(line)
            elif line:
                lines.append(line)
        numbered = any(STEP_NUMBER.match(line) for line in lines)
        steps = []
        for line in lines:
            if numbered and steps and not STEP_NUMBER.match(line):
                steps[-1] += ' ' + line
            else:
                steps.append(STEP_NUMBER.sub('', line))
        return [step for step in steps if step]

    def rating_for(self, user):
        rating = self.ratings.filter(user=user).first()
        return rating.value if rating else 0


class Rating(models.Model):
    LIKE = 1
    DISLIKE = -1
    VALUE_CHOICES = [(LIKE, 'Liked'), (DISLIKE, 'Disliked')]

    recipe = models.ForeignKey(Recipe, related_name='ratings', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    value = models.SmallIntegerField(choices=VALUE_CHOICES)
    comment = models.CharField(max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['recipe', 'user'], name='one_rating_per_user')]


def week_start_for(day: date) -> date:
    """Plans run Sunday through Saturday; return the Sunday on or before `day`."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


class RecipePhoto(models.Model):
    """A recipe's photo, kept in the database: the container's filesystem doesn't survive a redeploy."""
    recipe = models.OneToOneField(Recipe, on_delete=models.CASCADE, related_name='photo')
    image = models.BinaryField()
    content_type = models.CharField(max_length=50, default='image/jpeg')
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)


class MealPlan(models.Model):
    household = models.ForeignKey(Household, related_name='plans', on_delete=models.CASCADE)
    week_start = models.DateField(help_text='The Sunday this plan starts on.')
    created_at = models.DateTimeField(auto_now_add=True)
    emailed_at = models.DateTimeField(null=True, blank=True)
    # This week's changes to the household schedule: {"2026-10-26:dinner": false, "2026-10-31:lunch": true}.
    # False is a meal someone removed (never re-planned), true one they added beyond the schedule.
    slot_overrides = models.JSONField(default=dict, blank=True)
    # Set while Claude is planning this week (by whichever request or job started it), so the week page
    # can show that and a second "Plan this week" doesn't start another run. See services.generate_week.
    generating_since = models.DateTimeField(null=True, blank=True)

    # Past this, a run is assumed dead (gunicorn kills a worker at 300s, so `finally` never ran).
    GENERATING_STALE_AFTER = timedelta(minutes=10)

    class Meta:
        ordering = ['-week_start']
        constraints = [models.UniqueConstraint(fields=['household', 'week_start'], name='one_plan_per_week')]

    def __str__(self):
        return f'Week of {self.week_start:%b %-d, %Y}'

    @property
    def week_end(self) -> date:
        return self.week_start + timedelta(days=6)

    @property
    def is_generating(self) -> bool:
        return bool(self.generating_since) and timezone.now() - self.generating_since < self.GENERATING_STALE_AFTER

    @property
    def days(self) -> list[date]:
        return [self.week_start + timedelta(days=i) for i in range(7)]

    @staticmethod
    def slot_key(day: date, meal_type: str) -> str:
        return f'{day.isoformat()}:{meal_type}'


class PlannedMeal(models.Model):
    plan = models.ForeignKey(MealPlan, related_name='meals', on_delete=models.CASCADE)
    date = models.DateField()
    meal_type = models.CharField(max_length=10, choices=MEAL_TYPES, default='dinner')
    recipe = models.ForeignKey(Recipe, related_name='planned_meals', on_delete=models.PROTECT)
    why = models.CharField(max_length=300, blank=True, help_text="Claude's one-line reason for the pick.")
    locked = models.BooleanField(default=False, help_text='Keep this meal when the week is regenerated.')
    calendar_event_id = models.CharField(max_length=255, blank=True)
    servings = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text='Servings to cook this time; blank means what the recipe makes.')
    tags = models.JSONField(
        default=list, blank=True,
        help_text="This week's labels for the meal (e.g. guests, leftovers). Not copied to other weeks.")

    MAX_SERVINGS = 24
    MAX_TAGS = 8
    MAX_TAG_LENGTH = 30

    class Meta:
        ordering = ['date', Case(*(When(meal_type=key, then=Value(i)) for i, (key, _) in enumerate(MEAL_TYPES)))]
        constraints = [models.UniqueConstraint(fields=['plan', 'date', 'meal_type'], name='one_meal_per_slot')]

    def __str__(self):
        return f'{self.date:%a %b %-d} {self.get_meal_type_display().lower()}: {self.recipe}'

    @property
    def slot(self) -> tuple:
        return self.date, self.meal_type

    @property
    def serving_count(self) -> int | None:
        return self.servings or self.recipe.servings

    @property
    def scale(self) -> Fraction:
        """How much of the recipe to make: servings asked for over servings it makes (1 if either is unknown)."""
        if self.servings and self.recipe.servings:
            return Fraction(self.servings, self.recipe.servings)
        return Fraction(1)

    @property
    def is_scaled(self) -> bool:
        return self.scale != 1

    @property
    def ingredients(self) -> list[dict]:
        """The recipe's ingredients with quantities scaled to this meal's servings."""
        from meals.quantities import scale_quantity
        scale = self.scale
        return [{**i, 'quantity': scale_quantity(i.get('quantity', ''), scale)} for i in self.recipe.ingredients]


class MealSwap(models.Model):
    """A recipe someone swapped out of a plan, and why — fed back to the planner as a soft dislike."""
    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    reason = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class KrogerAuth(models.Model):
    """A household's Kroger OAuth tokens (cart write access); whoever connected it is whose cart gets filled."""
    household = models.OneToOneField(Household, on_delete=models.CASCADE, related_name='kroger_auth')
    access_token = models.TextField()
    refresh_token = models.TextField()
    expires_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)


class GroceryProduct(models.Model):
    """Remembered Kroger product for a grocery item, so the same item maps to the same UPC every week."""
    household = models.ForeignKey(Household, related_name='grocery_products', on_delete=models.CASCADE)
    grocery_item = models.CharField(max_length=200)
    upc = models.CharField(max_length=20)
    description = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['household', 'grocery_item'], name='one_product_per_item')]

    def __str__(self):
        return f'{self.grocery_item} → {self.description or self.upc}'


class CartPush(models.Model):
    plan = models.ForeignKey(MealPlan, related_name='cart_pushes', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    # [{"grocery_item", "upc", "description", "status"}]
    results = models.JSONField(default=list)


class ChatSession(models.Model):
    """One assistant conversation for a person in a household (meals/chat.py). It ends when they start a new
    chat or after it has been idle for chat.CHAT_SESSION_IDLE."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='chat_sessions', on_delete=models.CASCADE)
    household = models.ForeignKey(Household, related_name='chat_sessions', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    last_message_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'Chat {self.pk} ({self.user}, {self.household})'


class ChatMessage(models.Model):
    """A question or an answer in a ChatSession. Answers with an error are never sent back to the model."""
    ROLES = [('user', 'User'), ('assistant', 'Assistant')]

    session = models.ForeignKey(ChatSession, related_name='messages', on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=ROLES)
    content = models.TextField(blank=True)
    # The page the question was asked from ({"path": ...}), so "this meal" / "this week" can be resolved.
    page = models.JSONField(null=True, blank=True)
    tools_used = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']


class ChatAction(models.Model):
    """A change the assistant proposed. Nothing happens until the person who asked confirms it
    (meals/chat_actions.py); then `operation` runs and `undo` holds what puts it back. Also the record of
    every change the assistant made."""
    PENDING, RUNNING, CANCELLED, EXPIRED, DONE, FAILED, UNDONE = (
        'pending', 'running', 'cancelled', 'expired', 'done', 'failed', 'undone')
    STATUSES = [(s, s.title()) for s in (PENDING, RUNNING, CANCELLED, EXPIRED, DONE, FAILED, UNDONE)]

    session = models.ForeignKey(ChatSession, related_name='actions', on_delete=models.CASCADE)
    # The answer that proposed it; set when that answer is saved, at the end of its stream.
    message = models.ForeignKey(ChatMessage, null=True, blank=True, related_name='actions', on_delete=models.SET_NULL)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    household = models.ForeignKey(Household, on_delete=models.CASCADE)
    tool_name = models.CharField(max_length=50)
    # What the model asked for, as it sent it.
    tool_input = models.JSONField()
    # What the person is shown: built from the database, never from the model's text.
    summary = models.CharField(max_length=300)
    details = models.JSONField(null=True, blank=True)
    # What a confirm runs: {"op": ..., "args": {...}}, checked again against the household when it runs.
    operation = models.JSONField()
    status = models.CharField(max_length=10, choices=STATUSES, default=PENDING)
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    # Operations that put things back, captured as the change ran; empty when it can't be undone.
    undo = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f'{self.summary} ({self.status})'

    def to_card(self) -> dict:
        """What the chat panel shows for this change. Everything here was built server-side, not by the model."""
        details = self.details or {}
        return {
            'id': self.pk,
            'summary': self.summary,
            'lines': details.get('lines') or [],
            'note': details.get('note'),
            'link': details.get('link'),
            'slow': bool(details.get('slow')),
            'status': self.status,
            'error': self.error or None,
            'result': (self.result or {}).get('message'),
            'can_undo': self.status == self.DONE and bool(self.undo),
        }
