import logging
import datetime
import html
import re
import urllib.parse
from attrs import define, field
from . import register, Site, SiteException, CloudflareException, Section, Chapter, SiteSpecificOption

logger = logging.getLogger(__name__)

# Some genres contain "/", which FFN also uses to join genres.
GENRE = re.compile(r'Adventure|Angst|Crime|Drama|Family|Fantasy|Friendship|General|Horror|Humor|Hurt/Comfort|Mystery|Parody|Poetry|Romance|Sci-Fi|Spiritual|Supernatural|Suspense|Tragedy|Western')
GENRES = re.compile(rf'(?:{GENRE.pattern})(?:/(?:{GENRE.pattern}))*')


@register
@define
class FanFictionNet(Site):
    """FFN: it has a lot of stuff"""
    _cloudflared: bool = field(init=False, default=False)

    @staticmethod
    def get_site_specific_option_defs():
        # Story images are 180x240 at most, and are frequently not about
        # the story, so use the generated cover by default.
        return [
            SiteSpecificOption(o.name, o.flag_pattern, default=False, help=o.help)
            if o.name == 'site_cover' else o
            for o in Site.get_site_specific_option_defs()
        ]

    @staticmethod
    def matches(url):
        # e.g. https://www.fanfiction.net/s/4109686/3/Taking-Sights
        match = re.match(r'^https?://(?:www|m)\.fanfiction\.net/s/(\d+)/?.*', url)
        if match:
            return 'https://www.fanfiction.net/s/' + match.group(1) + '/'

    def extract(self, url):
        soup, base = self._soup(url)

        content = soup.find(id="content_wrapper_inner")
        if not content:
            raise SiteException("No content")

        metadata = content.find(id='profile_top')
        if not metadata:
            raise SiteException(self._warning(content) or "No story metadata", url)

        summary = metadata.find('div', class_='xcontrast_txt')
        story = Section(
            title=str(metadata.find('b', class_="xcontrast_txt").string),
            author=str(metadata.find('a', class_="xcontrast_txt").string),
            url=url,
            cover_url=self._cover_url(soup, url),
            summary=summary.decode_contents().strip() if summary else '',
            tags=self._fandoms(soup) + self._tags(metadata),
        )

        dates = content.find_all('span', attrs={'data-xutime': True})
        published = None
        updated = None
        if len(dates) == 1:
            published = datetime.datetime.fromtimestamp(int(dates[0]['data-xutime']))
        elif len(dates) == 2:
            updated = datetime.datetime.fromtimestamp(int(dates[0]['data-xutime']))
            published = datetime.datetime.fromtimestamp(int(dates[1]['data-xutime']))

        chapter_select = content.find(id="chap_select")
        if chapter_select:
            base_url = re.search(r'(https?://[^/]+/s/\d+/?)', url)
            if not base_url:
                raise SiteException("Can't find base URL for chapters")
            base_url = base_url.group(0)

            suffix = re.search(r"'(/[^']+)';", chapter_select.attrs['onchange'])
            if not suffix:
                raise SiteException("Can't find URL suffix for chapters")
            suffix = suffix.group(1)

            # beautiful soup doesn't handle ffn's unclosed option tags at all well here
            options = re.findall(r'<option.+?value="?(\d+)"?[^>]*>([^<]+)', str(chapter_select))
            for number, title in options:
                # The regex reads HTML, so the title has entities.
                title = html.unescape(title)
                # FFN adds the number to the title, e.g. "1. Chapter 1".
                title = title.removeprefix(f'{number}. ') or title
                story.add(Chapter(title=title, contents=self._chapter(base_url + number + suffix), date=None))

            # fix up the dates
            story[-1].date = updated
            story[0].date = published
        else:
            story.add(Chapter(title=story.title, contents=self._chapter(url), date=published))

        self._finalize(story)

        return story

    def _warning(self, content):
        # e.g. "Story Not Found: Story is unavailable for reading. (A)"
        warning = content.find(class_='gui_warning')
        if warning:
            return ': '.join(warning.stripped_strings)
        return None

    def _cover_url(self, soup, url):
        # The large image is lazy-loaded, so its src is a placeholder.
        large = soup.select_one('#img_large img[data-original]')
        if large:
            return self._join_url(url, large['data-original'])
        small = soup.select_one('#profile_top img.cimage')
        if small:
            return self._join_url(url, small['src'])
        return ''

    def _fandoms(self, soup):
        links = soup.select('#pre_story_links a')
        if not links:
            return []
        # e.g. "Harry Potter" or "Harry Potter + Naruto Crossover"
        text = links[-1].get_text().strip()
        if text.endswith(' Crossover'):
            return text.removesuffix(' Crossover').split(' + ')
        return [text]

    def _tags(self, metadata):
        line = metadata.find('span', class_='xgray')
        if not line:
            return []
        # e.g. "Rated: Fiction T - English - Hurt/Comfort/Romance - [Harry P., Hermione G.] Ron W. - Chapters: 3 - ... - Status: Complete - id: 123"
        tags = []
        fields = [f.strip() for f in line.get_text(' ').split(' - ')]
        for i, f in enumerate(fields):
            key, sep, value = f.partition(':')
            if sep:
                if key == 'Rated':
                    tags.append('Rated ' + value.split()[-1])
                elif key == 'Status':
                    tags.append(value.strip())
            elif i == 1:
                tags.append(f)  # language
            elif GENRES.fullmatch(f):
                tags.extend(GENRE.findall(f))
            else:
                # Characters. Pairings are in brackets; names can contain "/".
                tags.extend(c.strip() for c in re.split(r'[\[\],]', f) if c.strip())
        return tags

    def _chapter(self, url):
        logger.info("Fetching chapter @ %s", url)
        soup, base = self._soup(url)

        content = soup.find(id="content_wrapper_inner")
        if not content:
            raise SiteException("No chapter content")

        text = content.find(id="storytext")
        if not text:
            raise SiteException(self._warning(content) or "No chapter content", url)

        # clean up some invalid xhtml attributes
        # TODO: be more selective about this somehow
        try:
            for tag in text.find_all(True):
                tag.attrs.clear()
        except Exception:
            logger.exception("Trouble cleaning attributes")

        self._clean(text, base)

        return self._soup_contents(text)

    def _soup(self, url, *args, **kwargs):
        if self._cloudflared:
            return self._archived_soup(url, *args, **kwargs)
        try:
            # FFN shows a Cloudflare challenge sooner to fast runs of requests.
            return super()._soup(url, *args, delay=kwargs.pop('delay', 1), **kwargs)
        except CloudflareException:
            logger.warning("Cloudflare blocked %s; using archive.org for the rest of the story, which can be out of date", url)
            self._cloudflared = True
            return self._archived_soup(url, *args, **kwargs)

    def _archived_soup(self, url, *args, **kwargs):
        kwargs.pop('delay', None)
        fallback = f"https://archive.org/wayback/available?url={urllib.parse.quote(url)}"
        message = "Couldn't fetch because of Cloudflare protection; try --cf and --ua (see README)"
        try:
            closest = self.session.get(fallback).json().get('archived_snapshots', {}).get('closest')
        except Exception as e:
            raise CloudflareException(f"{message}. Also, archive.org failed", url, fallback) from e
        # The snapshot can be an error page, or a Cloudflare challenge page.
        if not closest or not closest.get('available') or closest.get('status') != '200':
            # Do not keep this answer in the cache, so that a new run can find a new snapshot.
            if hasattr(self.session, 'cache'):
                self.session.cache.delete(urls=[fallback])
            raise CloudflareException(f"{message}. Also, archive.org has no usable copy", url, fallback)
        # id_ gives the original page, without the Wayback toolbar and rewritten links.
        archived = f"https://web.archive.org/web/{closest['timestamp']}id_/{url}"
        try:
            return super()._soup(archived, *args, delay=1, **kwargs)
        except SiteException as e:
            raise CloudflareException(f"{message}. Also, archive.org failed", url, archived) from e

@register
class FictionPress(FanFictionNet):
    @staticmethod
    def matches(url):
        # e.g. https://www.fictionpress.com/s/2961893/1/Mother-of-Learning
        match = re.match(r'^https?://(?:www|m)\.fictionpress\.com/s/(\d+)/?.*', url)
        if match:
            return 'https://www.fictionpress.com/s/' + match.group(1) + '/'
