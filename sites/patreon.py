import logging
import datetime
import html
import json
import re
from urllib.parse import urlsplit, parse_qs
from . import register, Site, Section, Chapter

logger = logging.getLogger(__name__)

# Post bodies are TipTap (ProseMirror) JSON documents.
NODE_TAGS = {
    'paragraph': 'p',
    'blockquote': 'blockquote',
    'bulletList': 'ul',
    'orderedList': 'ol',
    'listItem': 'li',
    'codeBlock': 'pre',
}
MARK_TAGS = {
    'bold': 'strong',
    'italic': 'em',
    'underline': 'u',
    'strike': 's',
    'code': 'code',
}


def render_tiptap(node):
    node_type = node.get('type')
    attrs = node.get('attrs') or {}
    children = ''.join(render_tiptap(child) for child in node.get('content') or [])

    if node_type == 'text':
        text = html.escape(node.get('text', ''))
        for mark in node.get('marks') or []:
            if mark.get('type') == 'link':
                href = html.escape((mark.get('attrs') or {}).get('href') or '')
                text = f'<a href="{href}">{text}</a>'
            elif tag := MARK_TAGS.get(mark.get('type')):
                text = f'<{tag}>{text}</{tag}>'
        return text
    if node_type == 'doc':
        return children
    if node_type == 'heading':
        level = attrs.get('level') or 2
        return f'<h{level}>{children}</h{level}>'
    if node_type == 'hardBreak':
        return '<br>'
    if node_type == 'horizontalRule':
        return '<hr>'
    if node_type == 'image':
        if not attrs.get('src'):
            return ''
        alt = html.escape(attrs.get('alt') or '')
        return f'<img src="{html.escape(attrs["src"])}" alt="{alt}">'
    if tag := NODE_TAGS.get(node_type):
        return f'<{tag}>{children}</{tag}>'
    logger.warning("Unknown post content node type: %s", node_type)
    return children


def render_teaser(attributes):
    # Locked posts can have an empty JSON teaser and a null plain-text teaser.
    json_teaser = attributes.get('teaser_text_json_string')
    if json_teaser and (teaser := render_tiptap(json.loads(json_teaser))):
        return teaser
    if attributes.get('teaser_text'):
        return f'<p>{attributes["teaser_text"]}</p>'
    return ''


@register
class Patreon(Site):
    @staticmethod
    def matches(url):
        # e.g. https://www.patreon.com/RavensDagger
        # e.g. https://www.patreon.com/c/RavensDagger/posts?filters[tag]=Save+Scumming
        # e.g. https://www.patreon.com/cw/RavensDagger/posts?filters%5Btag%5D=Black+Apron
        # e.g. https://www.patreon.com/collection/2375053?view=expanded
        if match := re.match(r'^https?://(?:www\.)?patreon\.com/collection/\d+.*', url):
            return match.group(0)
        if match := re.match(r'^(https?://(?:www\.)?patreon\.com/cw?/([^/]+))/?.*', url):
            return match.group(0)
        if match := re.match(r'^(https?://(?:www\.)?patreon\.com/([^/]+))/?.*', url):
            return match.group(0)

    def _campaign_from_vanity(self, vanity):
        # The page HTML is a Next.js payload that is hard to parse; the API gives the same data.
        response = self.session.get('https://www.patreon.com/api/campaigns', params={
            "filter[vanity]": vanity,
        }).json()
        if not response.get("data"):
            raise ValueError(f"No Patreon campaign found for {vanity}")
        return response["data"][0]["id"], response["data"][0]["attributes"]["name"]

    def _collection(self, collection_id):
        response = self.session.get(f'https://www.patreon.com/api/collection/{collection_id}', params={
            "include": "campaign",
        }).json()
        if not response.get("data"):
            raise ValueError(f"No Patreon collection found for {collection_id}")
        campaign = response["data"]["relationships"]["campaign"]["data"]["id"]
        author = next(
            item["attributes"]["name"] for item in response.get("included", [])
            if item["type"] == "campaign" and item["id"] == campaign
        )
        attributes = response["data"]["attributes"]
        # "original" is the uploaded file. The "default_*" sizes are resized from it, and can be upscaled.
        cover_url = (attributes.get("thumbnail") or {}).get("original") or ''
        return campaign, author, attributes["title"], cover_url

    def extract(self, url):
        parts = urlsplit(url)
        segments = [s for s in parts.path.split('/') if s]

        tag_filter = None
        cover_url = ''
        if segments[0] == 'collection':
            collection_id = segments[1]
            campaign, author, title, cover_url = self._collection(collection_id)
            # The API needs the campaign filter with the collection filter. The default sort is
            # publish order; "collection_order" follows the creator's order, which can be newest-first.
            params = {
                "filter[campaign_id]": campaign,
                "filter[collection_id]": collection_id,
            }
        else:
            vanity = segments[1] if segments[0] in ('c', 'cw') else segments[0]
            campaign, author = self._campaign_from_vanity(vanity)
            title = author
            params = {
                # "json-api-version": "1.0",
                # "sort": "-published_at",
                "filter[campaign_id]": campaign,
            }

        if tags := parse_qs(parts.query).get('filters[tag]'):
            tag_filter = tags[0]
            params["filter[tag]"] = tag_filter
            title = tag_filter

        story = Section(
            title=title,
            author=author,
            url=url,
            cover_url=cover_url,
        )

        tags = set()

        while params:
            # print("params", params)
            response = self.session.get('https://www.patreon.com/api/posts', params=params).json()
            # print(response.keys())

            for post in response["data"]:
                # print(f"post {post["id"]}, {post["type"]}, {post["attributes"]["title"]}")
                # "url"
                # "created_at": "2025-08-01T10:11:10.000+00:00"
                # "published_at": "2025-08-01T10:12:33.000+00:00"
                # "content"
                # "is_paid"
                # "current_user_can_view"
                # Patreon used to give HTML in "content"; it now gives null there and puts JSON in
                # "content_json_string". Locked posts have neither.
                if post["attributes"].get("content_json_string"):
                    logger.info("Extracting chapter: %s", post["attributes"]["title"])
                    content = render_tiptap(json.loads(post["attributes"]["content_json_string"]))
                elif post["attributes"].get("content"):
                    logger.info("Extracting chapter: %s", post["attributes"]["title"])
                    content = post["attributes"]["content"]
                elif teaser := render_teaser(post["attributes"]):
                    logger.warning("Extracting teaser chapter: %s", post["attributes"]["title"])
                    content = f'{teaser}<p>[<a href="{post["attributes"]["url"]}">On Patreon</a>]</p>'
                else:
                    logger.warning("Skipped chapter, no content: %s", post["attributes"]["title"])
                    continue
                story.add(Chapter(
                    title=post["attributes"]["title"],
                    contents=content,
                    date=datetime.datetime.fromisoformat(post["attributes"]["published_at"]),
                    # url=post["attributes"]["url"]
                ))

                for tag in post.get("relationships", {}).get("user_defined_tags", {}).get("data", []):
                    tags.add(tag["id"].replace("user_defined;", ""))

            cursor = response.get("meta", {}).get("pagination", {}).get("cursors", {}).get("next")
            if cursor:
                params["page[cursor]"] = cursor
            else:
                params = False

        story.tags = [tag for tag in tags if tag != tag_filter]

        self._finalize(story)

        return story
