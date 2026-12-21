"""Recipe importer: turns a web page, photos (a cookbook page, a handwritten card) or pasted text into a draft
recipe with Claude, mirroring Cooking with the Lorax's kitchen/importer.py. Nothing is saved here: the draft
fills the recipe form (views.RecipeNew) so the person can check it before saving it with services.create_recipe.

Web pages are fetched here first, so Claude reads the page's own recipe data (most recipe sites embed
schema.org JSON-LD). If a site refuses our request, Claude fetches it with its web fetch tool instead.
"""
import base64
import io
import ipaddress
import json
import logging
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import anthropic
import requests
from django.conf import settings
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field

from meals.planner import Ingredient, MealType

logger = logging.getLogger(__name__)

MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_PAGE_CHARS = 120_000
MAX_TEXT_CHARS = 30_000
MAX_IMAGES = 6
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SIDE = 2000  # plenty to read a cookbook page; keeps each image well under the API's size limit
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/131.0 Safari/537.36')

SYSTEM_PROMPT = """You turn recipes into structured data for a household's meal planner.

Transcribe the recipe faithfully: keep the author's ingredients, amounts and method. Don't invent \
ingredients, amounts or steps that aren't there, and don't "improve" the recipe. Fix obvious OCR or \
typing errors only.

Ingredients, in the recipe's order:
- `name` is the ingredient as the recipe lists it, with its prep ("yellow onion, diced").
- `quantity` is what the recipe uses, as written ("2 lb", "1 1/2 cups", "1 can (15 oz)"), or "" when \
there is none ("salt to taste").
- `grocery_item` is the generic thing to buy at the store, singular and without prep words \
("boneless skinless chicken thighs", "yellow onion", "black beans"), so the same item can be merged \
across recipes on a grocery list.
- `pantry_staple` is true for things most kitchens already have (salt, pepper, cooking oil, common \
dried spices, flour, sugar).

`steps` are the method in order, one step per entry, without leading numbers. Where a step adds an \
ingredient without saying how much, put the amount from the ingredient list in the step ("Whisk in \
2 tbsp soy sauce"), so the cook never has to look back; otherwise keep the author's wording.
`summary` is one or two appetizing sentences. Use the recipe's own headnote if it has one; otherwise \
write one from the dish.
`cuisine` is one or two words ("Mexican", "Thai", "American"). `total_minutes` is the whole time from \
start to table, or null when the source doesn't say and you can't reasonably tell. `servings` is the \
number of people it serves (the low end of a range; estimate from the amounts if not stated).
`meal_types` are the meals it suits (breakfast, lunch, dinner): usually one, sometimes two.
`photo_query` is 2-4 words to find a stock photo of the finished dish ("peanut noodles").

If the input doesn't contain a recipe, set `found` to false and explain why in `problem`."""


class RecipeDraft(BaseModel):
    found: bool
    problem: str = Field(description='Why no recipe could be read, when found is false; otherwise "".')
    name: str
    summary: str
    cuisine: str
    total_minutes: int | None
    servings: int | None
    meal_types: list[MealType]
    ingredients: list[Ingredient]
    steps: list[str]
    photo_query: str

    @property
    def instructions(self) -> str:
        return '\n'.join(f'{i}. {" ".join(s.split())}' for i, s in enumerate(
            (s for s in self.steps if s.strip()), start=1))


class ImportFailed(Exception):
    """The import couldn't produce a recipe; the message is shown to the person."""


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic()


def _ask(content: list[dict], tools: list[dict] | None = None) -> RecipeDraft:
    messages = [{'role': 'user', 'content': content}]
    kwargs = {'tools': tools} if tools else {}
    try:
        for _ in range(4):  # a server tool (web fetch) can pause the turn; continue it a few times
            response = _client().beta.messages.parse(
                model=settings.CLAUDE_MODEL,
                max_tokens=16000,
                system=SYSTEM_PROMPT,
                messages=messages,
                output_format=RecipeDraft,
                output_config={'effort': 'medium'},
                # On a safety decline, let the API retry on a fallback model instead of failing the import.
                betas=['server-side-fallback-2026-07-01'],
                fallbacks='default',
                **kwargs,
            )
            if response.stop_reason != 'pause_turn':
                break
            messages = [*messages, {'role': 'assistant', 'content': response.content}]
    except anthropic.RateLimitError:
        raise ImportFailed('The recipe reader is busy right now. Try again in a minute.')
    except anthropic.APIConnectionError:
        raise ImportFailed('Couldn\'t reach the recipe reader. Check the connection and try again.')
    except anthropic.APIStatusError as e:
        logger.exception('Claude recipe import failed')
        raise ImportFailed(f'The recipe reader returned an error ({e.status_code}). Try again, or type it in.')

    logger.info('import usage: %s', response.usage)
    if response.stop_reason == 'refusal':
        raise ImportFailed('The recipe reader declined this one. Try a different source, or type it in.')
    if response.stop_reason == 'max_tokens' or response.parsed_output is None:
        raise ImportFailed('The recipe was too long to read in one go. Try pasting it in parts, or type it in.')
    draft = response.parsed_output
    if not draft.found:
        raise ImportFailed(draft.problem or 'No recipe found there.')
    if not draft.ingredients:
        raise ImportFailed('Found no ingredients there. Try another source, or type it in.')
    return draft


# --- web pages ----------------------------------------------------------------------------------------

def check_url(url: str) -> str:
    """Only public http(s) pages; never something on the home network."""
    url = (url or '').strip()
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ImportFailed('Enter a full web address starting with https://')
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parsed.hostname, None)}
    except socket.gaierror:
        raise ImportFailed(f'Couldn\'t find the site {parsed.hostname}. Check the address.')
    for address in addresses:
        if not ipaddress.ip_address(address.split('%')[0]).is_global:
            raise ImportFailed('That address isn\'t a public website.')
    return url


def _fetch_page(url: str) -> str | None:
    """The page's HTML, or None if the site won't serve it to us."""
    try:
        for _ in range(6):
            # Redirects are followed by hand so every hop is checked before it's requested: a public page
            # mustn't be able to bounce the server onto the home network.
            with requests.get(url, headers={'User-Agent': USER_AGENT, 'Accept': 'text/html,*/*'},
                              timeout=20, stream=True, allow_redirects=False) as response:
                if response.is_redirect:
                    url = check_url(urljoin(url, response.headers['Location']))
                    continue
                if not response.ok:
                    logger.info('Fetching %s returned HTTP %s', url, response.status_code)
                    return None
                body = response.raw.read(MAX_PAGE_BYTES, decode_content=True)
                return body.decode(response.encoding or 'utf-8', errors='replace')
        logger.info('Too many redirects fetching %s', url)
        return None
    except requests.RequestException as e:
        logger.info('Fetching %s failed: %s', url, e)
        return None


class _PageParser(HTMLParser):
    """Collects a page's title, its JSON-LD blocks and its readable text."""
    SKIP = {'script', 'style', 'noscript', 'svg', 'nav', 'footer', 'header', 'form', 'iframe', 'template'}
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.json_ld, self.text = '', [], []
        self._stack: list[str] = []
        self._ld: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        self._stack.append(tag)
        if tag == 'script' and (dict(attrs).get('type') or '').strip().lower() == 'application/ld+json':
            self._ld = []

    def handle_endtag(self, tag):
        if tag in self.VOID or tag not in self._stack:
            return
        while self._stack and self._stack.pop() != tag:
            pass
        if tag == 'script' and self._ld is not None:
            self.json_ld.append(''.join(self._ld))
            self._ld = None

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)
        elif self._stack and self._stack[-1] == 'title':
            self.title += data
        elif not self.SKIP.intersection(self._stack) and data.strip():
            self.text.append(data.strip())


def page_text(html: str) -> str:
    """The parts of a page that describe its recipe: schema.org Recipe data plus the readable text."""
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    structured = []
    for raw in parser.json_ld:
        if 'Recipe' in raw:
            try:
                structured.append(json.dumps(json.loads(raw), ensure_ascii=False))
            except ValueError:
                structured.append(raw.strip())
    parts = [f'Page title: {" ".join(parser.title.split())}']
    if structured:
        parts.append('Structured recipe data on the page:\n' + '\n'.join(structured))
    parts.append('Page text:\n' + '\n'.join(parser.text))
    return '\n\n'.join(parts)[:MAX_PAGE_CHARS]


def from_url(url: str) -> RecipeDraft:
    url = check_url(url)
    html = _fetch_page(url)
    if html:
        return _ask([{'type': 'text', 'text': f'Source: {url}\n\n<page>\n{page_text(html)}\n</page>\n\n'
                                              'Extract the recipe from this page.'}])
    # The site blocked us; let Claude fetch it.
    return _ask(
        [{'type': 'text', 'text': f'Fetch {url} and extract the recipe from it.'}],
        tools=[{'type': 'web_fetch_20260209', 'name': 'web_fetch', 'max_uses': 3}],
    )


# --- photos and text ----------------------------------------------------------------------------------

def _image_block(upload) -> dict:
    if upload.size > MAX_IMAGE_BYTES:
        raise ImportFailed(f'{upload.name} is too big (20 MB at most).')
    try:
        image = ImageOps.exif_transpose(Image.open(upload)).convert('RGB')
    except (UnidentifiedImageError, OSError):
        raise ImportFailed(f'{upload.name} isn\'t a photo we can read. Try a JPEG or PNG.')
    image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=88)
    return {'type': 'image',
            'source': {'type': 'base64', 'media_type': 'image/jpeg',
                       'data': base64.standard_b64encode(out.getvalue()).decode('ascii')}}


def from_photos(uploads) -> RecipeDraft:
    uploads = list(uploads)
    if not uploads:
        raise ImportFailed('Choose at least one photo.')
    if len(uploads) > MAX_IMAGES:
        raise ImportFailed(f'Up to {MAX_IMAGES} photos per recipe.')
    content = [_image_block(u) for u in uploads]
    content.append({'type': 'text', 'text': 'These photos show one recipe (in order, if there are several pages). '
                                            'Extract it.'})
    return _ask(content)


def from_text(text: str) -> RecipeDraft:
    text = (text or '').strip()
    if not text:
        raise ImportFailed('Paste the recipe text first.')
    if len(text) > MAX_TEXT_CHARS:
        raise ImportFailed('That\'s too much text for one recipe. Paste just the recipe.')
    return _ask([{'type': 'text', 'text': f'<recipe>\n{text}\n</recipe>\n\nExtract this recipe.'}])
