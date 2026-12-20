from .epub import make_epub, EpubFile
from .cover import make_cover, make_cover_from_url
from .image import get_image_from_url, get_image_identity

import hashlib
import html
import importlib.resources
import re
import unicodedata
import datetime
from attrs import define, asdict, field, converters

html_template = '''<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head>
    <title>{title}</title>
    <link rel="stylesheet" type="text/css" href="../Styles/base.css" />
</head>
<body>
<h1>{title}</h1>
{text}
</body>
</html>
'''

cover_template = '''<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <title>Cover</title>
    <link rel="stylesheet" type="text/css" href="Styles/base.css" />
</head>
<body>
<div class="cover">
<svg version="1.1" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
    width="100%" height="100%" viewBox="0 0 573 800" preserveAspectRatio="xMidYMid meet">
<image width="600" height="800" xlink:href="images/cover.png" />
</svg>
</div>
</body>
</html>
'''

frontmatter_template = '''<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <title>Front Matter</title>
    <link rel="stylesheet" type="text/css" href="Styles/base.css" />
</head>
<body>
<div class="cover title">
    <h1>{title}<br />By {author}</h1>
    <dl>
        <dt>Source</dt>
        <dd>{unique_id}</dd>
        <dt>Started</dt>
        <dd>{started:%Y-%m-%d}</dd>
        <dt>Updated</dt>
        <dd>{updated:%Y-%m-%d}</dd>
        <dt>Downloaded on</dt>
        <dd>{now:%Y-%m-%d}</dd>
        {extra}
    </dl>
</div>
</body>
</html>
'''


@define
class CoverOptions:
    fontname: str = None
    fontsize: int = None
    width: int = None
    height: int = None
    wrapat: int = None
    # JSON gives lists, but Pillow needs tuples.
    bgcolor: tuple = field(default=None, converter=converters.optional(tuple))
    textcolor: tuple = field(default=None, converter=converters.optional(tuple))
    cover_url: str = None


@define
class ImageOptions:
    image_fetch: bool = False
    image_format: str = "JPEG"
    always_convert_images: bool = False
    compress_images: bool = False
    max_image_size: int = 1_000_000


class ImageStore:
    """Download the images of a book, and keep one file for each distinct image."""

    def __init__(self, image_options, session):
        self.image_options = image_options
        self.session = session
        self.files = []
        self.by_url = {}
        self.by_identity = {}
        self.by_digest = {}

    def path_for(self, image, path):
        """
        Return the epub path of the file with this image's contents. If there is none, add a file at path, with
        an extension for the format that the image has after conversion.
        """
        if image.url in self.by_url:
            return self.by_url[image.url]

        # Some hosts tell us that two URLs serve the same image, so we need not download both.
        identity = get_image_identity(image.url, self.session)
        if identity in self.by_identity:
            canonical = self.by_identity[identity]
        else:
            contents, image_format, filetype = get_image_from_url(
                image.url,
                image_format=self.image_options.get('image_format'),
                compress_images=self.image_options.get('compress_images'),
                max_image_size=self.image_options.get('max_image_size'),
                always_convert=self.image_options.get('always_convert_images'),
                session=self.session
            )
            digest = hashlib.sha1(contents).hexdigest()
            canonical = self.by_digest.get(digest)
            if canonical is None:
                path = f'{path}.{image_format.lower()}'
                canonical = self.by_digest[digest] = path
                self.files.append(EpubFile(path=path, contents=contents, filetype=filetype))
            if identity:
                self.by_identity[identity] = canonical

        self.by_url[image.url] = canonical
        return canonical

    def rewrite(self, chapter, directory):
        """Return the chapter contents, with each image pointed at the file that is kept for it."""
        replacements = {}
        for image in chapter.images.values():
            canonical = self.path_for(image, f'{directory}/{image.path()}')
            if canonical.startswith(f'{directory}/'):
                replacements[image.path()] = canonical.removeprefix(f'{directory}/')
            else:
                # Chapter files are all one directory deep.
                replacements[image.path()] = f'../{canonical}'
        if not replacements:
            return chapter.contents
        pattern = re.compile('|'.join(re.escape(old) for old in replacements))
        return pattern.sub(lambda match: replacements[match.group(0)], chapter.contents)


def chapter_html(
    story,
    image_options,
    titleprefix=None,
    normalize=False,
    session=None,
    image_store=None
):
    is_top = image_store is None
    if is_top:
        image_store = ImageStore(image_options, session)
    chapters = []
    for i, chapter in enumerate(story):
        title = chapter.title or f'#{i}'
        if hasattr(chapter, '__iter__'):
            # This is a Section
            chapters.extend(chapter_html(
                chapter, image_options=image_options, titleprefix=title, normalize=normalize, session=session,
                image_store=image_store
            ))
        else:
            contents = image_store.rewrite(chapter, story.id)

            title = titleprefix and f'{titleprefix}: {title}' or title
            if normalize:
                title = unicodedata.normalize('NFKC', title)
                contents = unicodedata.normalize('NFKC', contents)
            chapters.append(EpubFile(
                title=title,
                path=f'{story.id}/chapter{i + 1}.html',
                contents=html_template.format(
                    title=html.escape(title), text=contents)
            ))

    if story.footnotes:
        chapters.append(EpubFile(title="Footnotes", path=f'{story.id}/footnotes.html', contents=html_template.format(
            title="Footnotes", text=image_store.rewrite(story.footnotes, story.id))))

    if is_top:
        chapters.extend(image_store.files)

    return chapters


def tags_html(tags):
    # Tags can be plain strings or Tag objects. Show one line for each
    # category, in the order that the site gives.
    groups = {}
    for tag in tags:
        groups.setdefault(getattr(tag, 'category', ''), []).append(html.escape(str(tag)))
    lines = []
    for category, names in groups.items():
        line = ', '.join(names)
        if category:
            line = f'<i>{html.escape(category)}</i>: {line}'
        lines.append(line)
    return '<br />'.join(lines)


def generate_epub(story, cover_options=None, image_options=None, output_filename=None, output_dir=None, normalize=False, allow_spaces=False, session=None, parser='lxml'):
    dates = list(story.dates())
    metadata = {
        'title': story.title,
        'author': story.author,
        'unique_id': story.url,
        'started': min(dates),
        'updated': max(dates),
        'extra': '',
    }
    extra_metadata = {}

    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0',
    })
    if story.url:
        session.headers.update({
            'Referer': story.url,
        })

    if story.summary:
        extra_metadata['Summary'] = story.summary
    if story.tags:
        extra_metadata['Tags'] = tags_html(story.tags)

    if extra_metadata:
        metadata['extra'] = '\n        '.join(
            f'<dt>{k}</dt><dd>{v}</dd>' for k, v in extra_metadata.items())

    valid_image_options = ('image_fetch', 'image_format', 'compress_images',
                           'max_image_size', 'always_convert_images')
    image_options = ImageOptions(
        **{k: v for k, v in (image_options or {}).items() if k in valid_image_options})
    image_options = asdict(image_options, filter=lambda k, v: v is not None)

    valid_cover_options = ('fontname', 'fontsize', 'width',
                           'height', 'wrapat', 'bgcolor', 'textcolor', 'cover_url')
    cover_options = CoverOptions(
        **{k: v for k, v in (cover_options or {}).items() if k in valid_cover_options})
    cover_options = asdict(cover_options, filter=lambda k, v: v is not None)

    cover_url = cover_options.pop('cover_url', None) or story.cover_url
    if cover_url:
        image = make_cover_from_url(cover_url, story.title, story.author, session=session, **cover_options)
    else:
        image = make_cover(story.title, story.author, **cover_options)

    return make_epub(
        output_filename or story.title + '.epub',
        [
            # The cover is static, and the only change comes from the image which we generate
            EpubFile(title='Cover', path='cover.html', contents=cover_template),
            EpubFile(title='Front Matter', path='frontmatter.html', contents=frontmatter_template.format(
                now=datetime.datetime.now(), **metadata)),
            *chapter_html(
                story,
                image_options=image_options,
                normalize=normalize,
                session=session
            ),
            EpubFile(
                path='Styles/base.css',
                contents=importlib.resources.files(__package__).joinpath('base.css').read_text(encoding='utf-8'),
                filetype='text/css'
            ),
            EpubFile(path='images/cover.png',
                     contents=image.read(), filetype='image/png'),
        ],
        metadata,
        output_dir=output_dir,
        allow_spaces=allow_spaces
    )
