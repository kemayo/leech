#!/usr/bin/python

import datetime
import os.path
import zipfile
import xml.etree.ElementTree as etree
import uuid
import string
from collections import namedtuple

"""
So, an epub is approximately a zipfile of HTML files, with
a bit of metadata thrown in for good measure.

This totally started from http://www.manuel-strehl.de/dev/simple_epub_ebooks_with_python.en.html
"""


EpubFile = namedtuple('EbookFile', 'path, contents, title, filetype', defaults=(False, False, "application/xhtml+xml"))


def sanitize_filename(s, allow_spaces=False):
    """Take a string and return a valid filename constructed from the string.
    Uses a whitelist approach: any characters not present in valid_chars are
    removed. Also spaces are replaced with underscores.

    Note: this method may produce invalid filenames such as ``, `.` or `..`
    When I use this method I prepend a date string like '2009_01_15_19_46_32_'
    and append a file extension like '.txt', so I avoid the potential of using
    an invalid filename.

    """
    valid_chars = f"-_.() {string.ascii_letters}{string.digits}"
    filename = ''.join(c for c in s if c in valid_chars)
    if not allow_spaces:
        filename = filename.replace(' ', '_')  # I don't like spaces in filenames.
    return filename


def make_epub(filename, files, meta, compress=True, output_dir=False, allow_spaces=False):
    unique_id = meta.get('unique_id', False)
    if not unique_id:
        unique_id = 'leech_book_' + str(uuid.uuid4())

    filename = sanitize_filename(filename, allow_spaces)
    if output_dir:
        filename = os.path.join(output_dir, filename)
    epub = zipfile.ZipFile(filename, 'w', compression=compress and zipfile.ZIP_DEFLATED or zipfile.ZIP_STORED)

    # The first file must be named "mimetype", and shouldn't be compressed
    epub.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)

    # We need an index file, that lists all other HTML files
    # This index file itself is referenced in the META_INF/container.xml
    # file
    container = etree.Element('container', version="1.0", xmlns="urn:oasis:names:tc:opendocument:xmlns:container")
    rootfiles = etree.SubElement(container, 'rootfiles')
    etree.SubElement(rootfiles, 'rootfile', {
        'full-path': "OEBPS/Content.opf",
        'media-type': "application/oebps-package+xml",
    })
    epub.writestr("META-INF/container.xml", etree.tostring(container))

    # EPUB 3, so that footnotes can use epub:type for popups. The NCX stays
    # for EPUB 2 readers.
    package = etree.Element('package', {
        'version': "3.0",
        'xmlns': "http://www.idpf.org/2007/opf",
        'unique-identifier': 'book_identifier',  # could plausibly be based on the name
    })

    # build the metadata
    metadata = etree.SubElement(package, 'metadata', {
        'xmlns:dc': "http://purl.org/dc/elements/1.1/",
        'xmlns:opf': "http://www.idpf.org/2007/opf",
    })
    etree.SubElement(metadata, 'dc:identifier', id='book_identifier').text = unique_id
    etree.SubElement(metadata, 'dc:title').text = meta.get('title', 'Untitled')
    etree.SubElement(metadata, 'dc:language').text = meta.get('language', 'en')
    etree.SubElement(metadata, 'dc:creator', id='creator').text = meta.get('author', 'Unknown')
    etree.SubElement(metadata, 'meta', {
        'refines': '#creator',
        'property': 'role',
        'scheme': 'marc:relators',
    }).text = 'aut'
    etree.SubElement(metadata, 'meta', property='dcterms:modified').text = (
        datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%dT%H:%M:%SZ'))
    etree.SubElement(metadata, 'meta', {'name': 'generator', 'content': 'leech'})

    # we'll need a manifest and spine
    manifest = etree.SubElement(package, 'manifest')
    spine = etree.SubElement(package, 'spine', toc="ncx")
    guide = etree.SubElement(package, 'guide')

    # ...and the ncx index
    ncx = etree.Element('ncx', {
        'xmlns': "http://www.daisy.org/z3986/2005/ncx/",
        'version': "2005-1",
        'xml:lang': "en-US",
    })
    etree.SubElement(etree.SubElement(ncx, 'head'), 'meta', name="dtb:uid", content=unique_id)
    etree.SubElement(etree.SubElement(ncx, 'docTitle'), 'text').text = meta.get('title', 'Untitled')
    etree.SubElement(etree.SubElement(ncx, 'docAuthor'), 'text').text = meta.get('author', 'Unknown')
    navmap = etree.SubElement(ncx, 'navMap')

    # ...and the EPUB 3 nav document
    nav_html = etree.Element('html', {
        'xmlns': "http://www.w3.org/1999/xhtml",
        'xmlns:epub': "http://www.idpf.org/2007/ops",
        'lang': meta.get('language', 'en'),
        'xml:lang': meta.get('language', 'en'),
    })
    etree.SubElement(etree.SubElement(nav_html, 'head'), 'title').text = meta.get('title', 'Untitled')
    nav = etree.SubElement(etree.SubElement(nav_html, 'body'), 'nav', {'epub:type': 'toc', 'id': 'toc'})
    etree.SubElement(nav, 'h1').text = 'Contents'
    nav_list = etree.SubElement(nav, 'ol')

    # Write each HTML file to the ebook, collect information for the index
    for i, file in enumerate(files):
        file_id = f'file_{i + 1}'
        item = etree.SubElement(manifest, 'item', {
            'id': file_id,
            'href': file.path,
            'media-type': file.filetype,
        })
        if file.filetype == "application/xhtml+xml":
            # EPUB 3 requires the manifest to declare inline SVG.
            if file.contents and '<svg' in str(file.contents):
                item.set('properties', 'svg')
            itemref = etree.SubElement(spine, 'itemref', idref=file_id)
            point = etree.SubElement(navmap, 'navPoint', {
                'class': "h1",
                'id': file_id,
            })
            etree.SubElement(etree.SubElement(point, 'navLabel'), 'text').text = file.title
            etree.SubElement(point, 'content', src=file.path)
            etree.SubElement(etree.SubElement(nav_list, 'li'), 'a', href=file.path).text = file.title

        if 'cover.html' == os.path.basename(file.path):
            etree.SubElement(guide, 'reference', {
                'type': 'cover',
                'title': 'Cover',
                'href': file.path,
            })
            itemref.set('linear', 'no')
        if 'images/cover.png' == file.path:
            item.set('properties', 'cover-image')
            etree.SubElement(metadata, 'meta', {
                'name': 'cover',
                'content': file_id,
            })

        # and add the actual html to the zip
        if file.contents:
            epub.writestr('OEBPS/' + file.path, file.contents)
        else:
            epub.write(file.path, 'OEBPS/' + file.path)

    # ...and add the ncx to the manifest
    etree.SubElement(manifest, 'item', {
        'id': 'ncx',
        'href': 'toc.ncx',
        'media-type': "application/x-dtbncx+xml",
    })
    epub.writestr('OEBPS/toc.ncx', etree.tostring(ncx))

    etree.SubElement(manifest, 'item', {
        'id': 'nav',
        'href': 'nav.xhtml',
        'media-type': "application/xhtml+xml",
        'properties': 'nav',
    })
    epub.writestr('OEBPS/nav.xhtml', etree.tostring(nav_html, encoding='utf-8', xml_declaration=True))

    # Finally, write the index
    epub.writestr('OEBPS/Content.opf', etree.tostring(package))

    epub.close()

    return filename


if __name__ == '__main__':
    make_epub('test.epub', [EpubFile(title='Chapter 1', path='a.html', contents="Test"), EpubFile(title='Chapter 2', path='test/b.html', contents="Still a test")], {})
