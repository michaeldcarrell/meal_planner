"""Data only: add a Cajun cream pan sauce to "Cajun Chicken with Skillet Dirty-Style Rice" (Home household).

The recipe is matched by household, name and its current instructions, so this does nothing where the recipe
doesn't exist (tests, new installs) or has already been edited by hand. Reversing restores the old text.
"""

from django.db import migrations

HOUSEHOLD_ID = 1
NAME = 'Cajun Chicken with Skillet Dirty-Style Rice'


def _ingredient(name, quantity, grocery_item, pantry_staple=False):
    return {'name': name, 'quantity': quantity, 'grocery_item': grocery_item, 'pantry_staple': pantry_staple}


OLD = {
    'summary': (
        'Spicy seared chicken cutlets over a quick Cajun rice loaded with the holy trinity of peppers, onion and '
        'celery. Naturally gluten-free and on the table in 20 minutes.'
    ),
    'total_minutes': 20,
    'instructions': (
        '1. Season 1.5 lb thin-sliced chicken breast cutlets with 1.5 tbsp Cajun seasoning (of the 2 tbsp) and a '
        'pinch of salt.\n'
        '2. Heat 1 tbsp olive oil in a large skillet over medium-high; cook the chicken 3-4 min per side until '
        'cooked through. Transfer to a plate.\n'
        '3. Add the remaining 1 tbsp olive oil, 1 diced green bell pepper, 1 small diced yellow onion and 2 diced '
        'celery stalks; cook 4 min. Add 2 minced garlic cloves and the remaining 1/2 tbsp Cajun seasoning; cook '
        '30 sec.\n'
        '4. Stir in 2 pouches (8.8 oz each) microwave long-grain rice (heated or straight from the pouch, broken '
        'up) and 1/2 cup chicken broth; cook 2-3 min until hot and absorbed. Season with salt and black pepper to '
        'taste.\n'
        '5. Slice the chicken, serve over the rice and top with 2 sliced green onions.'
    ),
    'ingredients': [
        _ingredient('thin-sliced chicken breast cutlets', '1.5 lb', 'thin-sliced chicken breast'),
        _ingredient('Cajun seasoning', '2 tbsp', 'Cajun seasoning'),
        _ingredient('olive oil', '2 tbsp', 'olive oil', True),
        _ingredient('green bell pepper, diced', '1', 'green bell pepper'),
        _ingredient('yellow onion, diced', '1 small', 'yellow onion'),
        _ingredient('celery, diced', '2 stalks', 'celery'),
        _ingredient('garlic, minced', '2 cloves', 'garlic'),
        _ingredient('microwave long-grain rice', '2 pouches (8.8 oz each)', 'microwave rice'),
        _ingredient('chicken broth', '1/2 cup', 'chicken broth'),
        _ingredient('green onions, sliced', '2', 'green onion'),
        _ingredient('salt', 'to taste', 'salt', True),
        _ingredient('black pepper', 'to taste', 'black pepper', True),
    ],
}

NEW = {
    'summary': (
        'Spicy seared chicken cutlets in a Cajun cream pan sauce over a quick Cajun rice loaded with the holy '
        'trinity of peppers, onion and celery. Naturally gluten-free and on the table in 25 minutes.'
    ),
    'total_minutes': 25,
    'instructions': (
        '1. Season 1.5 lb thin-sliced chicken breast cutlets with 1.5 tbsp Cajun seasoning (of the 2.5 tbsp) and '
        'a pinch of salt.\n'
        '2. Heat 1 tbsp olive oil in a large skillet over medium-high; cook the chicken 3-4 min per side until '
        'cooked through. Transfer to a plate.\n'
        '3. Add the remaining 1 tbsp olive oil, 1 diced green bell pepper, 1 small diced yellow onion and 2 diced '
        'celery stalks; cook 4 min. Add 2 minced garlic cloves and 1/2 tbsp Cajun seasoning; cook 30 sec.\n'
        '4. Stir in 2 pouches (8.8 oz each) microwave long-grain rice (heated or straight from the pouch, broken '
        'up) and 1/2 cup chicken broth (of the 1 cup); cook 2-3 min until hot and absorbed. Season with salt and '
        'black pepper to taste, then transfer the rice to plates or a serving bowl.\n'
        '5. Make the sauce in the same skillet over medium: add the remaining 1/2 cup chicken broth, scraping up '
        'the browned bits, then 3/4 cup heavy cream and the remaining 1/2 tbsp Cajun seasoning. Simmer 3-4 min '
        'until it coats a spoon. Stir in the juice of 1/2 lemon and season with salt to taste.\n'
        '6. Slice the chicken, serve over the rice, spoon the sauce over the top and finish with 2 sliced green '
        'onions.'
    ),
    'ingredients': [
        _ingredient('thin-sliced chicken breast cutlets', '1.5 lb', 'thin-sliced chicken breast'),
        _ingredient('Cajun seasoning', '2.5 tbsp', 'Cajun seasoning'),
        _ingredient('olive oil', '2 tbsp', 'olive oil', True),
        _ingredient('green bell pepper, diced', '1', 'green bell pepper'),
        _ingredient('yellow onion, diced', '1 small', 'yellow onion'),
        _ingredient('celery, diced', '2 stalks', 'celery'),
        _ingredient('garlic, minced', '2 cloves', 'garlic'),
        _ingredient('microwave long-grain rice', '2 pouches (8.8 oz each)', 'microwave rice'),
        _ingredient('chicken broth', '1 cup', 'chicken broth'),
        _ingredient('heavy cream', '3/4 cup', 'heavy cream'),
        _ingredient('lemon', '1/2', 'lemon'),
        _ingredient('green onions, sliced', '2', 'green onion'),
        _ingredient('salt', 'to taste', 'salt', True),
        _ingredient('black pepper', 'to taste', 'black pepper', True),
    ],
}


def _replace(apps, old, new):
    Recipe = apps.get_model('meals', 'Recipe')
    Recipe.objects.filter(household_id=HOUSEHOLD_ID, name=NAME, instructions=old['instructions']).update(**new)


def add_sauce(apps, schema_editor):
    _replace(apps, OLD, NEW)


def remove_sauce(apps, schema_editor):
    _replace(apps, NEW, OLD)


class Migration(migrations.Migration):

    dependencies = [
        ('meals', '0012_household_not_pantry_items'),
    ]

    operations = [
        migrations.RunPython(add_sauce, remove_sauce),
    ]
