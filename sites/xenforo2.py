import datetime
import logging

from . import register, Section, SiteException, Tag
from .xenforo import XenForo, XenForoIndex

logger = logging.getLogger(__name__)


class XenForo2(XenForo):
    def _base_story(self, soup):
        url = soup.find('meta', property='og:url').get('content')
        title = soup.select('h1.p-title-value')[0]
        # clean out informational bits from the title
        for tag in title.select('.labelLink,.label-append'):
            tag.decompose()
        tags = [self._tag(tag) for tag in soup.select('.tagList a.tagItem')]
        return Section(
            title=title.get_text().strip(),
            author=soup.find('div', class_='p-description').find('a', class_='username').get_text(),
            url=url,
            tags=tags
        )

    def _tag(self, tag):
        # Some forums (e.g. SpaceBattles) put a category icon in the tag.
        # The category is in the SVG <title>, so get_text() includes it.
        category = ''
        for icon in tag.find_all('i'):
            if not category and (title := icon.find('title')):
                category = title.get_text().strip()
            icon.decompose()
        name = ' '.join(tag.get_text().split())
        return Tag(name, category)

    def _posts_from_page(self, soup, postid=None):
        if postid:
            return soup.find('article', id='js-post-' + postid)
        return soup.select('article.message--post')

    def _threadmark_title(self, post):
        # Get the title, removing "<strong>Threadmark:</strong>" which precedes it
        return post.find('span', class_='threadmarkLabel').get_text()

    def _chapter_contents(self, post):
        return post.find('div', class_='message-userContent')

    def _clean_spoilers(self, post, chapterid):
        # spoilers don't work well, so turn them into epub footnotes
        for spoiler in post.find_all(class_='bbCodeSpoiler'):
            spoiler_title = spoiler.find(class_='bbCodeSpoiler-button-title')
            spoiler_contents = spoiler.find(class_='bbCodeBlock-content').extract()
            new_spoiler = self._new_tag('div', class_="leech-spoiler")
            if self.options['spoilers'] == 'skip':
                new_spoiler.append(spoiler_title and f'[SPOILER: {spoiler_title.get_text()}]' or '[SPOILER]')
            elif self.options['spoilers'] == 'inline':
                if spoiler_title:
                    new_spoiler.append(f"{spoiler_title.get_text()}: ")
                new_spoiler.append(spoiler_contents)
            else:
                link = self._footnote(spoiler_contents, chapterid)
                if spoiler_title:
                    link.string = spoiler_title.get_text()
                new_spoiler.append(link)
            spoiler.replace_with(new_spoiler)

    def _post_date(self, post):
        if post.find('time'):
            return datetime.datetime.fromisoformat(post.find('time').get('datetime'))
        raise SiteException("No date")


@register
class SpaceBattles(XenForo2):
    domain = 'forums.spacebattles.com'


@register
class SpaceBattlesIndex(SpaceBattles, XenForoIndex):
    _key = "SpaceBattles"


@register
class SufficientVelocity(XenForo2):
    domain = 'forums.sufficientvelocity.com'


@register
class TheSietch(XenForo2):
    domain = 'www.the-sietch.com'
    index_urls = True


@register
class QuestionableQuesting(XenForo2):
    domain = 'forum.questionablequesting.com'


@register
class QuestionableQuestingIndex(QuestionableQuesting, XenForoIndex):
    _key = "QuestionableQuesting"


@register
class AlternateHistory(XenForo2):
    domain = 'www.alternatehistory.com/forum'


@register
class AlternateHistoryIndex(AlternateHistory, XenForoIndex):
    _key = "AlternateHistory"
