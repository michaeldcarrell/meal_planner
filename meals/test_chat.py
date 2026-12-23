"""The assistant chat (meals/chat.py) and the changes it proposes (meals/chat_actions.py). Claude is mocked."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from meals import chat, chat_actions, services
from meals.models import (
    ChatAction, ChatSession, HouseholdSettings, MealPlan, MealSwap, MemberPreferences, PlannedMeal, Rating, Recipe,
    week_start_for,
)
from meals.tests import fake_choose_week, make_household

ONION = {'name': 'yellow onion, diced', 'quantity': '1', 'grocery_item': 'yellow onion', 'pantry_staple': False}
SALT = {'name': 'salt', 'quantity': 'to taste', 'grocery_item': 'salt', 'pantry_staple': True}


def chat_settings(*household_ids):
    return override_settings(ANTHROPIC_API_KEY='test', CHAT_HOUSEHOLD_IDS=set(household_ids))


@mock.patch('meals.calendar_sync.sync_meal')
@mock.patch('meals.calendar_sync.delete_meal_event')
@mock.patch('meals.calendar_sync.move_meal_event')
class ChatActionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='mike', email='mike@example.com', first_name='Mike')
        self.home = make_household('Home', 'mike@example.com')
        self.other_home = make_household('Cabin', 'someone@example.com')
        self.settings = chat_settings(self.home.pk)
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.week = week_start_for(timezone.localdate())
        self.plan = MealPlan.objects.create(household=self.home, week_start=self.week)
        self.chili = Recipe.objects.create(household=self.home, name='Chili', servings=4, total_minutes=40,
                                           ingredients=[ONION, SALT], instructions='1. Cook 1 onion.\n2. Salt it.')
        self.tacos = Recipe.objects.create(household=self.home, name='Tacos', servings=4, ingredients=[ONION])
        self.monday = PlannedMeal.objects.create(plan=self.plan, date=self.week + timedelta(days=1),
                                                 meal_type='dinner', recipe=self.chili)
        self.tuesday = PlannedMeal.objects.create(plan=self.plan, date=self.week + timedelta(days=2),
                                                  meal_type='dinner', recipe=self.tacos)
        self.session = chat.active_session(self.user, self.home, create=True)
        self.tools = chat_actions.ActionTools(self.home, self.user, self.session)

    def confirm(self, action):
        self.client.force_login(self.user)
        return self.client.post(f'/chat/actions/{action.pk}/', {'decision': 'confirm'}, content_type='application/json')

    def undo(self, action):
        return self.client.post(f'/chat/actions/{action.pk}/', {'decision': 'undo'}, content_type='application/json')

    def test_edit_recipe_shows_the_changes_and_undo_puts_it_back(self, move, delete, sync):
        next_week = MealPlan.objects.create(household=self.home, week_start=self.week + timedelta(days=7))
        PlannedMeal.objects.create(plan=next_week, date=next_week.week_start, meal_type='dinner', recipe=self.chili)
        action = self.tools.propose('edit_recipe', {
            'recipe_id': self.chili.pk,
            'ingredients': [ONION, SALT, {'name': 'heavy cream', 'quantity': '1/2 cup', 'grocery_item': 'heavy cream',
                                          'pantry_staple': False}],
            'instructions': '1. Cook 1 onion.\n2. Stir in 1/2 cup heavy cream.\n3. Salt it.',
            'total_minutes': 45,
        })
        card = action.to_card()
        self.assertEqual(card['summary'], 'Edit “Chili”')
        self.assertIn('Minutes: 40 → 45', card['lines'])
        self.assertIn('Add ingredient: 1/2 cup heavy cream', card['lines'])
        self.assertIn('Step 2: Stir in 1/2 cup heavy cream.', card['lines'])
        self.chili.refresh_from_db()
        self.assertEqual(len(self.chili.ingredients), 2, 'nothing changes before the confirm')

        response = self.confirm(action)
        self.assertEqual(response.json()['action']['status'], 'done')
        self.chili.refresh_from_db()
        self.assertEqual(self.chili.total_minutes, 45)
        self.assertEqual(self.chili.ingredients[2]['grocery_item'], 'heavy cream')
        self.assertTrue(sync.called, "next week's meal's calendar event is updated")

        self.assertEqual(self.undo(action).json()['action']['status'], 'undone')
        self.chili.refresh_from_db()
        self.assertEqual((self.chili.total_minutes, self.chili.ingredients), (40, [ONION, SALT]))

    def test_add_recipe_and_undo_removes_it(self, *_):
        action = self.tools.propose('add_recipe', {
            'name': 'Grandma\'s pancakes', 'meal_types': ['breakfast'], 'servings': 4, 'total_minutes': 20,
            'ingredients': [{'name': 'flour', 'quantity': '2 cups', 'grocery_item': 'flour', 'pantry_staple': True}],
            'instructions': '1. Whisk 2 cups flour.\n2. Fry.',
        })
        card = action.to_card()
        self.assertEqual(card['summary'], 'Add “Grandma\'s pancakes” to the recipes')
        self.assertIn('Good for: breakfast', card['lines'])
        self.assertIn('+ 2 cups flour', card['lines'])
        self.assertFalse(Recipe.objects.filter(name='Grandma\'s pancakes').exists(), 'nothing before the confirm')

        self.assertEqual(self.confirm(action).json()['action']['status'], 'done')
        recipe = Recipe.objects.get(name='Grandma\'s pancakes')
        self.assertEqual((recipe.household, recipe.added_by, recipe.meal_types), (self.home, self.user, ['breakfast']))

        self.assertEqual(self.undo(action).json()['action']['status'], 'undone')
        self.assertFalse(Recipe.objects.filter(pk=recipe.pk).exists())

    def test_add_recipe_needs_ingredients(self, *_):
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('add_recipe', {'name': 'Air', 'meal_types': [], 'ingredients': [], 'instructions': ''})
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('add_recipe', {'name': 'Toast', 'meal_types': ['brunch'], 'instructions': '',
                                              'ingredients': [ONION]})

    def test_proposals_are_limited_to_the_household(self, *_):
        stranger = Recipe.objects.create(household=self.other_home, name='Secret soup')
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('edit_recipe', {'recipe_id': stranger.pk, 'name': 'Mine now'})
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('edit_recipe', {'recipe_id': self.chili.pk, 'servings': 0})
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('edit_recipe', {'recipe_id': self.chili.pk, 'name': 'Chili'})  # no change

    def test_only_the_person_who_asked_can_decide_and_only_once(self, *_):
        action = self.tools.propose('set_meal_locked', {'meal_id': self.monday.pk, 'locked': True})
        partner = User.objects.create(username='partner', email='partner@example.com')
        self.client.force_login(partner)
        response = self.client.post(f'/chat/actions/{action.pk}/', {'decision': 'confirm'},
                                    content_type='application/json')
        self.assertEqual(response.status_code, 403)  # not an allowed user at all
        self.assertEqual(self.confirm(action).json()['action']['status'], 'done')
        self.assertEqual(self.confirm(action).status_code, 409)
        self.monday.refresh_from_db()
        self.assertTrue(self.monday.locked)

    def test_a_new_chat_expires_waiting_changes(self, *_):
        action = self.tools.propose('set_meal_locked', {'meal_id': self.monday.pk, 'locked': True})
        chat.end_session(self.user, self.home)
        self.assertEqual(self.confirm(action).status_code, 409)
        action.refresh_from_db()
        self.assertEqual(action.status, ChatAction.EXPIRED)

    def test_chat_switched_off_for_the_household(self, *_):
        action = self.tools.propose('set_meal_locked', {'meal_id': self.monday.pk, 'locked': True})
        with chat_settings():
            self.assertEqual(self.confirm(action).status_code, 404)
            self.assertEqual(self.client.get('/chat/').status_code, 404)
            self.assertNotContains(self.client.get(f'/plan/{self.week}/'), 'chat-panel')
        self.assertContains(self.client.get(f'/plan/{self.week}/'), 'chat-panel')

    def test_tag_meal_and_undo(self, *_):
        action = self.tools.propose('set_meal_tags', {'meal_id': self.monday.pk, 'tags': ['Guests', ' guests ']})
        self.assertIn('none → Guests', action.to_card()['lines'][0])
        self.confirm(action)
        self.monday.refresh_from_db()
        self.assertEqual(self.monday.tags, ['Guests'])
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('set_meal_tags', {'meal_id': self.monday.pk, 'tags': ['Guests']})
        self.assertEqual(chat.HouseholdTools(self.home, self.user).get_week(self.week.isoformat())['meals'][0]['tags'],
                         ['Guests'])
        self.undo(action)
        self.monday.refresh_from_db()
        self.assertEqual(self.monday.tags, [])

    def test_removed_meal_comes_back_with_its_tags(self, *_):
        services.set_tags(self.monday, ['guests'])
        action = self.tools.propose('remove_meal', {'meal_id': self.monday.pk})
        self.confirm(action)
        self.undo(action)
        self.assertEqual(self.plan.meals.get(date=self.monday.date).tags, ['guests'])

    def test_remove_meal_and_undo(self, move, delete, sync):
        action = self.tools.propose('remove_meal', {'meal_id': self.monday.pk})
        self.confirm(action)
        self.assertFalse(PlannedMeal.objects.filter(pk=self.monday.pk).exists())
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.slot_overrides, {f'{self.monday.date}:dinner': False})
        self.undo(action)
        meal = self.plan.meals.get(date=self.monday.date)
        self.assertEqual(meal.recipe, self.chili)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.slot_overrides, {})

    def test_move_within_the_week_trades_and_undo_trades_back(self, *_):
        action = self.tools.propose('move_meal', {'meal_id': self.monday.pk, 'date': self.tuesday.date.isoformat()})
        self.assertIn('Trades places with “Tacos”', action.to_card()['lines'][0])
        self.confirm(action)
        self.assertEqual(self.plan.meals.get(date=self.tuesday.date).recipe, self.chili)
        self.assertEqual(self.plan.meals.get(date=self.monday.date).recipe, self.tacos)
        self.undo(action)
        self.assertEqual(self.plan.meals.get(date=self.monday.date).recipe, self.chili)
        self.assertEqual(self.plan.meals.get(date=self.tuesday.date).recipe, self.tacos)

    def test_add_meal_from_the_library_and_undo(self, *_):
        wednesday = self.week + timedelta(days=3)
        action = self.tools.propose('add_meal', {'date': wednesday.isoformat(), 'meal_type': 'lunch',
                                                 'recipe_id': self.tacos.pk})
        self.confirm(action)
        self.assertEqual(self.plan.meals.get(date=wednesday, meal_type='lunch').recipe, self.tacos)
        self.undo(action)
        self.assertFalse(self.plan.meals.filter(date=wednesday, meal_type='lunch').exists())
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.slot_overrides, {})

    def test_replace_meal_and_undo_forgets_the_swap(self, *_):
        action = self.tools.propose('replace_meal', {'meal_id': self.monday.pk, 'recipe_id': self.tacos.pk})
        self.confirm(action)
        self.monday.refresh_from_db()
        self.assertEqual(self.monday.recipe, self.tacos)
        self.assertTrue(MealSwap.objects.filter(recipe=self.chili).exists())
        self.undo(action)
        self.monday.refresh_from_db()
        self.assertEqual(self.monday.recipe, self.chili)
        self.assertFalse(MealSwap.objects.filter(recipe=self.chili).exists())

    def test_rating_servings_pantry_preferences_and_name_undo(self, *_):
        prefs = HouseholdSettings.load(self.home)
        before_pantry = (prefs.pantry_staples, prefs.not_pantry_items)
        actions = [
            self.tools.propose('rate_recipe', {'recipe_id': self.chili.pk, 'rating': 'like', 'comment': 'Great'}),
            self.tools.propose('set_meal_servings', {'meal_id': self.monday.pk, 'servings': 8}),
            self.tools.propose('set_pantry_items', {'grocery_items': ['Yellow onion'], 'in_pantry': True}),
            self.tools.propose('update_preferences', {
                'cooking_time_minutes': 30, 'proteins': {'pork': 'never'}, 'my_loves': 'tacos,  pho',
                'meal_schedule': {'lunch': ['Saturday']}}),
            self.tools.propose('rename_household', {'name': 'The Carrells'}),
        ]
        with self.assertRaises(chat.ToolInputError):
            self.tools.propose('rename_household', {'name': 'One too many'})
        for action in actions:
            self.assertEqual(self.confirm(action).json()['action']['status'], 'done', action.summary)
        self.assertEqual(Rating.objects.get(recipe=self.chili, user=self.user).comment, 'Great')
        self.monday.refresh_from_db()
        self.assertEqual(self.monday.servings, 8)
        prefs.refresh_from_db()
        self.assertIn('yellow onion', prefs.pantry_staple_set)
        self.assertEqual((prefs.max_weeknight_minutes, prefs.protein_preferences), (30, {'pork': 'never'}))
        self.assertEqual(prefs.schedule['lunch'], [5])
        self.assertEqual(MemberPreferences.objects.get(user=self.user).loves, 'tacos, pho')
        self.home.refresh_from_db()
        self.assertEqual(self.home.name, 'The Carrells')

        for action in actions:
            self.assertEqual(self.undo(action).json()['action']['status'], 'undone', action.summary)
        self.assertFalse(Rating.objects.filter(recipe=self.chili).exists())
        self.monday.refresh_from_db()
        self.assertIsNone(self.monday.servings)
        prefs.refresh_from_db()
        self.assertEqual((prefs.pantry_staples, prefs.not_pantry_items), before_pantry)
        self.assertEqual((prefs.max_weeknight_minutes, prefs.protein_preferences), (45, {}))
        self.assertEqual(prefs.schedule['lunch'], [])
        self.assertEqual(MemberPreferences.objects.get(user=self.user).loves, '')
        self.home.refresh_from_db()
        self.assertEqual(self.home.name, 'Home')

    @mock.patch('meals.planner.choose_week', side_effect=fake_choose_week)
    def test_plan_week_fills_the_empty_meals_and_cannot_be_undone(self, choose, *_):
        action = self.tools.propose('plan_week', {'week_start': self.week.isoformat()})
        self.assertTrue(action.to_card()['slow'])
        card = self.confirm(action).json()['action']
        self.assertEqual((card['status'], card['can_undo']), ('done', False))
        self.assertEqual(self.plan.meals.count(), 5)  # Mon-Fri dinners: Mon and Tue were already planned

    def test_a_change_that_fails_when_confirmed_changes_nothing(self, *_):
        action = self.tools.propose('remove_meal', {'meal_id': self.monday.pk})
        self.monday.delete()
        card = self.confirm(action).json()['action']
        self.assertEqual(card['status'], 'failed')
        self.assertIn('no longer planned', card['error'])


class ChatReadToolTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='mike', email='mike@example.com')
        self.home = make_household('Home', 'mike@example.com')
        self.week = week_start_for(timezone.localdate())
        plan = MealPlan.objects.create(household=self.home, week_start=self.week)
        self.chili = Recipe.objects.create(household=self.home, name='Chili', ingredients=[ONION, SALT], servings=4)
        Recipe.objects.create(household=self.home, name='Old soup', archived=True)
        self.meal = PlannedMeal.objects.create(plan=plan, date=self.week + timedelta(days=1), meal_type='dinner',
                                               recipe=self.chili, servings=8)
        self.tools = chat.HouseholdTools(self.home, self.user)

    def run_tool(self, name, **tool_input):
        return json.loads(self.tools.run(name, tool_input))

    def test_week_recipes_and_groceries(self):
        week = self.run_tool('get_week')
        self.assertEqual(week['meals'][0]['recipe_name'], 'Chili')
        self.assertEqual(len(week['empty_scheduled_meals']), 4)  # Tue-Fri dinners
        self.assertEqual([r['name'] for r in self.run_tool('search_recipes', text='onion')['recipes']], ['Chili'])
        self.assertEqual(len(self.run_tool('search_recipes', include_archived=True)['recipes']), 2)
        items = self.run_tool('get_grocery_list')['items']
        self.assertEqual(items[0]['uses'][0]['quantity'], '2')  # scaled to 8 servings
        self.assertEqual(self.run_tool('get_recipe', recipe_id=self.chili.pk)['ingredients'], [ONION, SALT])

    def test_other_households_are_invisible(self):
        stranger = Recipe.objects.create(household=make_household('Cabin'), name='Secret soup')
        with self.assertRaises(chat.ToolInputError):
            self.run_tool('get_recipe', recipe_id=stranger.pk)
        self.assertIsNone(chat.describe_page(self.home, {'path': f'/recipes/{stranger.pk}/'}))
        self.assertIn(f'meal_id {self.meal.pk}', chat.describe_page(self.home, {'path': f'/meals/{self.meal.pk}/'}))


def _block(**fields):
    return SimpleNamespace(**fields)


class FakeStream:
    """Stands in for client.beta.messages.stream(): yields text events, then returns `response`."""
    def __init__(self, text, response):
        self.text, self.response = text, response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter([SimpleNamespace(type='text', text=self.text)] if self.text else [])

    def get_final_message(self):
        return self.response


@chat_settings()
class ChatEndpointTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='mike', email='mike@example.com')
        self.home = make_household('Home', 'mike@example.com')
        self.chili = Recipe.objects.create(household=self.home, name='Chili', ingredients=[ONION])
        self.client.force_login(self.user)

    def fake_client(self, *responses):
        client = mock.Mock()
        client.beta.messages.stream.side_effect = [FakeStream(text, response) for text, response in responses]
        return client

    def test_a_question_reads_proposes_and_is_saved(self):
        tool_round = _block(stop_reason='tool_use', content=[
            _block(type='tool_use', id='t1', name='search_recipes', input={'text': 'chili'}),
            _block(type='tool_use', id='t2', name='set_recipe_archived',
                   input={'recipe_id': self.chili.pk, 'archived': True}),
        ])
        final = _block(stop_reason='end_turn', content=[_block(type='text', text='Proposed.')])
        client = self.fake_client(('Let me look. ', tool_round), ('Proposed.', final))
        with chat_settings(self.home.pk), mock.patch('meals.chat._client', return_value=client):
            response = self.client.post('/chat/', {'message': 'Archive the chili', 'page': {'path': '/recipes/'}},
                                        content_type='application/json')
            events = [json.loads(line) for line in b''.join(response.streaming_content).decode().splitlines()]
        self.assertEqual([e['type'] for e in events], ['text', 'status', 'status', 'action', 'text', 'done'])
        self.assertEqual(events[3]['action']['summary'], 'Archive “Chili”')

        first_request = client.beta.messages.stream.call_args_list[0].kwargs
        # (The loop keeps appending to the same list, so the question is still its first message.)
        self.assertIn('[The person is viewing the recipe library]', first_request['messages'][0]['content'])
        self.assertEqual(first_request['fallbacks'], 'default')
        second = client.beta.messages.stream.call_args_list[1].kwargs['messages'][-1]['content']
        self.assertIn('Chili', second[0]['content'])  # the search result went back to the model
        self.assertIn('waiting for the person to confirm', second[1]['content'])

        session = ChatSession.objects.get()
        answer = session.messages.get(role='assistant')
        self.assertEqual(answer.content, 'Let me look. \n\nProposed.')
        self.assertEqual(ChatAction.objects.get().message, answer)
        self.chili.refresh_from_db()
        self.assertFalse(self.chili.archived)

        # The next question carries the earlier turn, noting what became of its change.
        history = chat.context_messages(session)
        self.assertIn('still waiting for the person to confirm', history[1]['content'])
        with chat_settings(self.home.pk):
            transcript = self.client.get('/chat/').json()['messages']
        self.assertEqual(transcript[1]['actions'][0]['status'], 'pending')

    def test_real_sdk_request(self):
        """The real SDK's streaming request and parse, against a canned server-sent event stream."""
        import anthropic
        import httpx2

        seen = {}
        message = {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5', 'content': [],
                   'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 1, 'output_tokens': 1}}
        events = [
            ('message_start', {'type': 'message_start', 'message': message}),
            ('content_block_start', {'type': 'content_block_start', 'index': 0,
                                     'content_block': {'type': 'text', 'text': ''}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                     'delta': {'type': 'text_delta', 'text': 'Chili on Monday.'}}),
            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn', 'stop_sequence': None},
                               'usage': {'output_tokens': 5}}),
            ('message_stop', {'type': 'message_stop'}),
        ]
        body = ''.join(f'event: {name}\ndata: {json.dumps(data)}\n\n' for name, data in events)

        def handler(request):
            seen['body'] = json.loads(request.content)
            seen['beta'] = request.headers.get('anthropic-beta')
            return httpx2.Response(200, text=body, headers={'content-type': 'text/event-stream'})

        client = anthropic.Anthropic(api_key='test', http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
        session = chat.active_session(self.user, self.home, create=True)
        with mock.patch('meals.chat._client', return_value=client):
            out = list(chat.stream_chat(self.home, self.user, [{'role': 'user', 'content': 'Dinner Monday?'}],
                                        actions=chat_actions.ActionTools(self.home, self.user, session)))
        self.assertEqual(out, [{'type': 'text', 'text': 'Chili on Monday.'}, {'type': 'done'}])
        self.assertEqual(seen['body']['model'], 'claude-opus-5-5')
        self.assertTrue(all(t['eager_input_streaming'] for t in seen['body']['tools']))
        self.assertEqual(len(seen['body']['tools']), 22)
        self.assertIn('server-side-fallback-2026-07-01', seen['beta'])
