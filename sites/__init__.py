
import click
import glob
import os
import random
import uuid
import datetime
import time
import logging
import re
import hashlib
import requests
from urllib import parse as urlparse
from attrs import define, field, Factory
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())
_sites = []


def _default_uuid_string(self):
    rd = random.Random(x=self.url)
    return str(uuid.UUID(int=rd.getrandbits(8*16), version=4))


@define
class Image:
    url: str

    def path(self):
        # This is deliberately not leaving an extension, because the
        # image-type isn't actually known here, and Amazon treats the
        # extension as important when converting files via send-to-kindle,
        # which messes with later format-conversion. The ebook adds the
        # extension after the download, when the format is known.
        return f"images/{hashlib.sha1(self.url.encode()).hexdigest()}"


@define
class Chapter:
    title: str
    contents: str
    date: datetime.datetime | None = None
    images: dict = Factory(dict)


@define
class Tag:
    name: str
    category: str = ''

    def __str__(self):
        return self.name


@define
class Section:
    title: str
    author: str
    url: str
    cover_url: str = ''
    id: str = Factory(_default_uuid_string, takes_self=True)
    contents: list = Factory(list)
    footnotes: list = Factory(list)
    tags: list = Factory(list)
    summary: str = ''

    def __iter__(self):
        return self.contents.__iter__()

    def __getitem__(self, index):
        return self.contents.__getitem__(index)

    def __setitem__(self, index, value):
        return self.contents.__setitem__(index, value)

    def __len__(self):
        return len(self.contents)

    def everychapter(self):
        for chapter in self.contents:
            if hasattr(chapter, '__iter__'):
                yield from chapter
            else:
                yield chapter

    def add(self, value, index=None):
        if index is not None:
            self.contents.insert(index, value)
        else:
            self.contents.append(value)

    def dates(self):
        for chapter in self.everychapter():
            if chapter.date:
                yield chapter.date


@define
class Site:
    """A Site handles checking whether a URL might represent a site, and then
    extracting the content of a story from said site.
    """
    session: requests.Session = field()
    footnotes: list = field(factory=list, init=False)
    options: dict = Factory(
        lambda site: site.get_default_options(),
        takes_self=True
    )

    @classmethod
    def site_key(cls):
        return getattr(cls, '_key', cls.__name__)

    @staticmethod
    def get_site_specific_option_defs():
        """Returns a list of click.option objects to add to CLI commands.

        It is best practice to ensure that these names are reasonably unique
        to ensure that they do not conflict with the core options, or other
        sites' options. It is OK for different site's options to have the
        same name, but pains should be taken to ensure they remain semantically
        similar in meaning.
        """
        return [
            SiteSpecificOption(
                'strip_colors',
                '--strip-colors/--no-strip-colors',
                default=True,
                help="If true, colors will be stripped from the text."
            ),
            SiteSpecificOption(
                'image_fetch',
                '--fetch-images/--no-fetch-images',
                default=True,
                help="If true, images embedded in the story will be downloaded"
            ),
            SiteSpecificOption(
                'site_cover',
                '--site-cover/--no-site-cover',
                default=True,
                help="If true, use the cover image from the site, if it has one."
            ),
            SiteSpecificOption(
                'spoilers',
                '--spoilers',
                choices=('include', 'inline', 'skip'),
                default='include',
                help="Whether to include spoilers"
            ),
            SiteSpecificOption(
                'parser',
                '--parser',
                help="Which HTML parser to use",
                choices=('lxml', 'html5lib', 'html.parser', 'lxml-xml'),
                default='lxml',
            ),
        ]

    @classmethod
    def get_default_options(cls):
        options = {}
        for option in cls.get_site_specific_option_defs():
            if option.exposed:
                options[option.name] = option.default
        return options

    @classmethod
    def interpret_site_specific_options(cls, **kwargs):
        """Returns options summarizing CLI flags provided.

        Only includes entries the user has explicitly provided as flags
        / will not contain default values. For that, use get_default_options().
        """
        options = {}
        for option in cls.get_site_specific_option_defs():
            option_value = kwargs.get(option.name)
            if option.exposed and option_value is not None:
                options[option.name] = option_value
        return options

    @classmethod
    def matches(cls, url):
        raise NotImplementedError()

    def extract(self, url):
        """Download a story from a given URL

        Args:
            url (string): A valid URL for this Site
        Returns:
            story (dict) containing keys:
                title (string)
                author (string)
                chapters (list): list of Chapters (namedtuple, defined above)
        """
        raise NotImplementedError()

    def login(self, login_details):
        raise NotImplementedError()

    def _soup(self, url, method=None, delay=0, retry=3, retry_delay=10, **kw) -> tuple[BeautifulSoup, str]:
        if not method:
            method = self.options.get('parser', 'lxml')
        if url.startswith(('http://', 'https://')):
            page = self.session.get(url, **kw)
            if not page:
                if page.headers.get('cf-mitigated') == 'challenge' or (
                    page.headers.get('Server') == 'cloudflare'
                    and ('captcha-bypass' in page.text or 'challenge-platform' in page.text)
                ):
                    raise CloudflareException("Couldn't fetch, probably because of Cloudflare protection; try --cf and --ua (see README)", url)
                if retry and retry > 0:
                    real_delay = retry_delay
                    if 'Retry-After' in page.headers:
                        real_delay = int(page.headers['Retry-After'])
                    logger.warning("Load failed: waiting %s to retry (%s: %s)", real_delay, page.status_code, page.url)
                    time.sleep(real_delay)
                    return self._soup(url, method=method, retry=retry - 1, retry_delay=retry_delay, **kw)
                raise SiteException("Couldn't fetch", url)
            # A plain requests.Session (--no-cache) gives no from_cache.
            from_cache = getattr(page, 'from_cache', False)
            if delay and delay > 0 and not from_cache:
                time.sleep(delay)
            logger.debug('Fetched %s, %s', url, from_cache and 'cached' or 'uncached')
            text = page.text
            fallback_base = url
        else:
            text = url
            fallback_base = ''
        soup = BeautifulSoup(text, method)
        return soup, str((soup.head and soup.head.base) and soup.head.base.get('href') or fallback_base)

    def _soup_contents(self, soup, prettify=True):
        if soup.body:
            soup = soup.body
        if prettify:
            # prettify includes the top-level tag, and stripping it is sort of
            # a pain; joining the prettified children should be enough.
            return ''.join(
                child.prettify() if hasattr(child, 'prettify') else str(child)
                for child in soup.children
            )
        return soup.decode_contents()

    def _form_in_soup(self, soup):
        if soup.name == 'form':
            return soup
        return soup.find('form')

    def _form_data(self, soup):
        data = {}
        form = self._form_in_soup(soup)
        if not form:
            return data, '', ''
        for tag in form.find_all('input'):
            itype = tag.attrs.get('type', 'text')
            name = tag.attrs.get('name')
            if not name:
                continue
            value = tag.attrs.get('value', '')
            if itype in ('checkbox', 'radio') and not tag.attrs.get('checked', False):
                continue
            data[name] = value
        for select in form.find_all('select'):
            # todo: multiple
            name = select.attrs.get('name')
            if not name:
                continue
            data[name] = ''
            for option in select.find_all('option'):
                value = option.attrs.get('value', '')
                if value and option.attrs.get('selected'):
                    data[name] = value
        for textarea in form.find_all('textarea'):
            name = textarea.attrs.get('name')
            if not name:
                continue
            data[name] = textarea.attrs.get('value', '')

        return data, form.attrs.get('action'), form.attrs.get('method', 'get').lower()

    def _new_tag(self, *args, **kw):
        if 'class_' in kw:
            # compatibility shim equalizing new_tag and find behaviors
            kw['class'] = kw['class_']
            del kw['class_']
        soup = BeautifulSoup("", self.options.get('parser'))
        return soup.new_tag(*args, **kw)

    def _join_url(self, *args, **kwargs):
        return urlparse.urljoin(*args, **kwargs)

    def _footnote(self, contents, chapterid):
        """Register a footnote and return a link to that footnote"""

        # TODO: This embeds knowledge of what the generated filenames will be. Work out a better way.

        idx = len(self.footnotes) + 1

        # epub spec footnotes are all about epub:type on the footnote and the link
        # http://www.idpf.org/accessibility/guidelines/content/semantics/epub-type.php
        contents.name = 'aside'
        # The note body must be an <aside>: a <div> here renders inline in
        # lenient readers but isn't guaranteed to survive send-to-kindle
        # conversion.
        # epub:type "footnote" has the most reliable Kindle popup
        # support (vs "rearnote").
        contents.attrs['id'] = f'footnote{idx}'
        contents.attrs['epub:type'] = 'footnote'

        # a backlink is essential for Kindle to think of this as a footnote
        # otherwise it doesn't get the inline-popup treatment
        # http://kindlegen.s3.amazonaws.com/AmazonKindlePublishingGuidelines.pdf
        # section 3.9.10
        backlink = self._new_tag('a', href=f'chapter{chapterid}.html#noteback{idx}')
        backlink.string = '^'
        contents.insert(0, backlink)

        # Keep the whole element via str(), not _soup_contents()
        self.footnotes.append(str(contents))

        # now build the link to the footnote to return, with appropriate
        # epub annotations.
        spoiler_link = self._new_tag('a')
        spoiler_link.attrs = {
            'id': f'noteback{idx}',
            'href': f'footnotes.html#footnote{idx}',
            'epub:type': 'noteref',
        }
        spoiler_link.string = str(idx)

        return spoiler_link

    def _clean(self, contents, base:str|None=None):
        """Clean up story content to be more ebook-friendly

        TODO: this expects a soup as its argument, so the couple of API-driven sites can't use it as-is
        """
        # Cloudflare is used on many sites, and mangles things that look like email addresses
        # e.g. Point_Me_@_The_Sky becomes
        # <a href="/cdn-cgi/l/email-protection" class="__cf_email__" data-cfemail="85d5eaecebf1dac8e0dac5">[email&#160;protected]</a>_The_Sky
        # or
        # <a href="/cdn-cgi/l/email-protection#85d5eaecebf1dac8e0dac5"><span class="__cf_email__" data-cfemail="85d5eaecebf1dac8e0dac5">[email&#160;protected]</span></a>_The_Sky
        for tag in contents.find_all(class_='__cf_email__'):
            # See: https://usamaejaz.com/cloudflare-email-decoding/
            enc = bytes.fromhex(tag['data-cfemail'])
            email = bytes([c ^ enc[0] for c in enc[1:]]).decode('utf8')
            if tag.parent.name == 'a' and 'href' in tag.parent and tag.parent['href'].startswith('/cdn-cgi/l/email-protection'):
                tag = tag.parent
            tag.insert_before(email)
            tag.decompose()
        # strip colors
        if self.options['strip_colors']:
            for tag in contents.find_all(style=re.compile(r'(?:color|background)\s*:')):
                tag['style'] = re.sub(r'(?:color|background)\s*:[^;]+;?', '', tag['style'])

        if base:
            for img in contents.find_all('img', src=True):
                # Later epub processing needs absolute image URLs
                # print("fixing img src", img['src'], self._join_url(base, img['src']))
                img['src'] = self._join_url(base, img['src'])
                del img['srcset']
                del img['sizes']

        return contents

    def _finalize(self, story):
        # Call this on a story after it's fully extracted to clean up things
        for chapter in story:
            if hasattr(chapter, '__iter__'):
                self._finalize(chapter)
            else:
                self._process_images(chapter)

        if self.footnotes:
            story.footnotes = Chapter('Footnotes', '\n\n'.join(self.footnotes))
            self.footnotes = []
            self._process_images(story.footnotes)

    def _process_images(self, chapter):
        soup, base = self._soup(chapter.contents)

        if self.options.get('image_fetch'):
            for count, img in enumerate(soup.find_all('img', src=True)):
                # logger.info(f"Image in {chapter.title}: {img['src']}")
                if img['src'] not in chapter.images:
                    chapter.images[img['src']] = Image(img['src'])

                img['src'] = chapter.images.get(img['src']).path()
        else:
            # Remove all images from the chapter so you don't get that annoying grey background.
            for img in soup.find_all('img'):
                # Note: alt="" will be completely removed here, which is consitent with the semantics
                replacement = img.get('alt', '🖼')
                src = img.get('src', '')
                # Link to the image, so that the reader can still open it.
                # Do not link data: URIs, because they can be very large.
                if replacement and src.startswith(('http://', 'https://')):
                    link = self._new_tag('a', href=src)
                    link.string = replacement
                    replacement = link
                if img.parent.name.lower() == "figure":
                    # TODO: figcaption?
                    img.parent.replace_with(replacement)
                else:
                    img.replace_with(replacement)

        chapter.contents = self._soup_contents(soup)


@define
class SiteSpecificOption:
    """Represents a site-specific option that can be configured.

    Will be added to the CLI as a click.option -- many of these
    fields correspond to click.option arguments."""
    name: str
    flag_pattern: str
    type: object = None
    default: object = False
    help: str|None = None
    choices: tuple|None = None
    exposed: bool = True
    click_kwargs: frozenset = field(converter=lambda kwargs: frozenset(kwargs.items()), default={})

    def __eq__(self, other):
        return self.name == other.name

    def __hash__(self):
        return hash(self.name)

    def as_click_option(self):
        return click.option(
            str(self.name),
            str(self.flag_pattern),
            type=self.choices and click.Choice(self.choices) or self.type,
            # Note: This default not matching self.default is intentional.
            # It ensures that we know if a flag was explicitly provided,
            # which keeps it from overriding options set in leech.json etc.
            # Instead, default is used in site_cls.get_default_options()
            default=None,
            help=self.help if self.help is not None else "",
            expose_value=self.exposed,
            **dict(self.click_kwargs)
        )


class SiteException(Exception):
    pass


class CloudflareException(SiteException):
    pass


def register(site_class):
    _sites.append(site_class)
    return site_class


def get(url):
    for site_class in _sites:
        match = site_class.matches(url)
        if match:
            logger.info("Handler: %s (%s)", site_class, match)
            return site_class, match
    raise NotImplementedError("Could not find a handler for " + url)


def list_site_specific_options():
    """Returns a list of all site's click options, which will be presented to the user."""

    # Ensures that duplicate options are not added twice.
    # Especially important for subclassed sites (e.g. Xenforo sites)
    options = set()

    for site_class in _sites:
        options.update(site_class.get_site_specific_option_defs())
    return [option.as_click_option() for option in options]


# And now, a particularly hacky take on a plugin system:
# Make an __all__ out of all the python files in this directory that don't start
# with __. Then import * them.

modules = glob.glob(os.path.join(os.path.dirname(__file__), "*.py"))
__all__ = [os.path.basename(f)[:-3] for f in modules if not f.startswith("__")]

from . import *
