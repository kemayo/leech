#!/usr/bin/env python3

import click
import http.client
import http.cookiejar
import io
import json
import logging
import os
import requests
import requests_cache
import urllib3
from curl_cffi import requests as curl_requests
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy
from urllib.parse import urlparse
from click_default_group import DefaultGroup
from functools import reduce
from pathlib import Path
from platformdirs import PlatformDirs

import sites
import ebook
import reader

__version__ = 2
USER_AGENT = f'Leech/{__version__} +http://davidlynch.org'

logger = logging.getLogger(__name__)

dirs = PlatformDirs('Leech', 'davidlynch.org', ensure_exists=True)


def likely_paths(*paths):
    yield Path('.')
    modpath = Path(__file__).resolve().parent
    if modpath.resolve() != Path.cwd():
        yield modpath
    yield from paths


def configure_logging(verbose):
    if verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="[%(name)s @ %(levelname)s] %(message)s"
        )
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="[%(name)s] %(message)s"
        )


class _CurlOriginalResponse:
    """The parts of http.client.HTTPResponse that requests and urllib3 use."""
    def __init__(self, msg):
        self.msg = msg

    def isclosed(self):
        return True


class CurlAdapter(HTTPAdapter):
    """Send requests through curl_cffi, which gives the TLS fingerprint of a real browser.

    Cloudflare blocks the TLS fingerprint of urllib3, also with a valid
    cf_clearance cookie. requests_cache operates above the adapter, so the cache
    is not changed.
    """
    # TODO: curl_cffi has its own response cache (new in 0.16). When it is more
    # mature, it can maybe replace requests and requests_cache. Currently it does
    # not mark cache hits, which _soup needs for from_cache, and it keeps each
    # response as a separate base64 JSON file.

    # curl decodes the body, so these headers do not apply to the result.
    DROP_REQUEST_HEADERS = frozenset({'accept-encoding', 'connection', 'content-length'})
    DROP_RESPONSE_HEADERS = frozenset({'content-encoding', 'content-length', 'transfer-encoding'})

    def __init__(self, impersonate='chrome', **kw):
        super().__init__(**kw)
        self.curl = curl_requests.Session(impersonate=impersonate)

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        headers = {k: v for k, v in request.headers.items() if k.lower() not in self.DROP_REQUEST_HEADERS}
        try:
            # requests does the redirects and cookies, so that the cache and cookie jar see each step.
            resp = self.curl.request(
                request.method, request.url,
                headers=headers, data=request.body, timeout=timeout, verify=verify, cert=cert,
                proxy=select_proxy(request.url, proxies),
                allow_redirects=False, discard_cookies=True, quote=False,
            )
        except curl_requests.exceptions.Timeout as e:
            raise requests.exceptions.Timeout(e, request=request) from e
        except curl_requests.exceptions.RequestException as e:
            raise requests.exceptions.ConnectionError(e, request=request) from e

        header_items = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in self.DROP_RESPONSE_HEADERS]
        # requests reads Set-Cookie from the original http.client message.
        msg = http.client.HTTPMessage()
        for k, v in header_items:
            msg[k] = v
        raw = urllib3.HTTPResponse(
            body=io.BytesIO(resp.content),
            headers=header_items,
            status=resp.status_code,
            reason=resp.reason,
            version=11,
            preload_content=False,
            decode_content=False,
            request_url=request.url,
            original_response=_CurlOriginalResponse(msg),
        )
        return self.build_response(request, raw)


def create_session(cache) -> requests_cache.CachedSession | requests.Session:
    if cache:
        session = requests_cache.CachedSession('leech', expire_after=4 * 3600, use_temp=True, backend='sqlite')
        logger.debug("CachedSession at %s", session.cache.db_path)
    else:
        session = requests.Session()
        logger.debug("Uncached session")
    adapter = CurlAdapter()
    session.mount('https://', adapter)
    session.mount('http://', adapter)

    lwp_cookiejar = http.cookiejar.LWPCookieJar()
    for directory in likely_paths(dirs.user_data_path):
        if not os.path.exists(directory / 'leech.cookies'):
            logger.debug("No leech.cookies present in %s", directory)
            continue
        try:
            lwp_cookiejar.load(str(directory / 'leech.cookies'), ignore_discard=True)
        except Exception:
            # This file is very much optional, so this log isn't really necessary
            logger.exception("Couldn't load cookies from leech.cookies in %s", dirs.user_data_path)
        break
    session.cookies.update(lwp_cookiejar)
    session.headers.update({
        'User-Agent': USER_AGENT,
        'Accept-Language': 'en-US,en;q=0.5',
        'Accept-Encoding': 'gzip, deflate',
        'Accept': '*/*',  # this is essential for imgur
    })
    return session


def load_on_disk_options(site):
    loaded = False
    for directory in likely_paths(dirs.user_config_path):
        if not os.path.exists(directory / 'leech.json'):
            logger.debug("No leech.json present in %s", directory)
            continue
        logger.debug("Loading leech.json from %s", directory)
        with open(directory / 'leech.json') as store_file:
            store = json.load(store_file)
            login = store.get('logins', {}).get(site.site_key(), False)
            cover_options = store.get('cover', {})
            image_options = store.get('images', {})
            consolidated_options = {
                **{k: v for k, v in store.items() if k not in ('cover', 'images', 'logins')},
                **store.get('site_options', {}).get(site.site_key(), {})
            }
        loaded = True
        break
    if not loaded:
        logger.info("Unable to locate leech.json. Continuing assuming it does not exist.")
        login = False
        image_options = {}
        cover_options = {}
        consolidated_options = {}
    return consolidated_options, login, cover_options, image_options


def create_options(site, site_options, unused_flags):
    """Compiles options provided from multiple different sources
    (e.g. on disk, via flags, via defaults, via JSON provided as a flag value)
    into a single options object."""
    default_site_options = site.get_default_options()

    flag_specified_site_options = site.interpret_site_specific_options(**unused_flags)

    configured_site_options, login, cover_options, image_options = load_on_disk_options(site)

    overridden_site_options = json.loads(site_options)

    # The final options dictionary is computed by layering the default, configured,
    # and overridden, and flag-specified options together in that order.
    options = dict(
        list(default_site_options.items()) +
        list(cover_options.items()) +
        list(image_options.items()) +
        list(configured_site_options.items()) +
        list(overridden_site_options.items()) +
        list(flag_specified_site_options.items())
    )
    return options, login


def open_story(site, url, session, login, options):
    handler = site(
        session,
        options=options
    )

    if login:
        logger.info("Attempting to log in as %s", login[0])
        handler.login(login)

    try:
        story = handler.extract(url)
    except sites.SiteException as e:
        logger.error(e)
        return
    if not story:
        logger.error("Couldn't extract story")
        return
    return story


def site_specific_options(f):
    option_list = sites.list_site_specific_options()
    return reduce(lambda cmd, decorator: decorator(cmd), [f] + option_list)


@click.group(cls=DefaultGroup, default='download', default_if_no_args=True)
def cli():
    """Top level click group. Uses click-default-group to preserve most behavior from leech v1."""


@cli.command()
@click.option('--verbose', '-v', is_flag=True, help="verbose output")
def flush(verbose):
    """Flushes the contents of the cache."""
    configure_logging(verbose)
    session = create_session(True)
    session.cache.clear()

    logger.info("Flushed cache")


@cli.command()
@click.argument('urls', nargs=-1, required=True)
@click.option(
    '--site-options',
    default='{}',
    help='JSON object encoding any site specific option.'
)
@click.option(
    '--output-dir',
    default=None,
    help='Directory to save generated ebooks'
)
@click.option(
    '--user-agent', '--ua',
    default=None,
    help='Custom user-agent header'
)
@click.option(
    '--cf',
    default=None,
    help='Cloudflare cf_clearance cookie value. Use the same user-agent as the browser it came from.'
)
@click.option('--cache/--no-cache', default=True)
@click.option('--normalize/--no-normalize', default=True, help="Whether to normalize strange unicode text")
@click.option('--verbose', '-v', is_flag=True, help="Verbose debugging output")
@site_specific_options  # Includes other click.options specific to sites
def download(urls, site_options, cache, verbose, normalize, output_dir, user_agent, cf, **other_flags):
    """Downloads a story and saves it on disk as an epub ebook."""
    configure_logging(verbose)
    session = create_session(cache)

    for url in urls:
        site, url = sites.get(url)
        options, login = create_options(site, site_options, other_flags)
        if UA := user_agent or options.get('user_agent'):
            logger.debug('USER_AGENT overridden to "%s"', UA)
            session.headers.update({'User-Agent': UA})
        if cf:
            # Cloudflare sets cf_clearance for the whole zone, not only the host.
            domain = urlparse(url).hostname.removeprefix('www.')
            session.cookies.set('cf_clearance', cf, domain=f'.{domain}')
        site_output_dir = Path(output_dir or options.get('output_dir', os.getcwd())).expanduser().resolve()
        if not os.path.exists(site_output_dir):
            logger.warning("output directory doesn't exist: %s", site_output_dir)
            return
        story = open_story(site, url, session, login, options)
        if story:
            filename = ebook.generate_epub(
                story, options,
                image_options={
                    'image_fetch': options.get('image_fetch', True),
                    'image_format': options.get('image_format', 'jpeg'),
                    'compress_images': options.get('compress_images', False),
                    'max_image_size': options.get('max_image_size', 1_000_000),
                    'always_convert_images': options.get('always_convert_images', False)
                },
                normalize=normalize,
                output_dir=site_output_dir,
                allow_spaces=options.get('allow_spaces', False),
                session=session,
                parser=options.get('parser', 'lxml')
            )
            logger.info("File created: " + filename)
        else:
            logger.warning("No ebook created")


@cli.command()
@click.argument('url')
@click.option(
    '--site-options',
    default='{}',
    help='JSON object encoding any site specific option.'
)
@click.option('--cache/--no-cache', default=True)
@click.option('--verbose', '-v', is_flag=True, help="Verbose debugging output")
@site_specific_options  # Includes other click.options specific to sites
def read(url, site_options, cache, verbose, **other_flags):
    """Launches an in terminal reader to preview or read a story."""
    configure_logging(verbose)
    session = create_session(cache)

    site, url = sites.get(url)
    options, login = create_options(site, site_options, other_flags)
    story = open_story(site, url, session, login, options)

    reader.launch_reader(story)


if __name__ == '__main__':
    cli()
