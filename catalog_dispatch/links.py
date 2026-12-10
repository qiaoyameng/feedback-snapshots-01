"""Link resolution for catalog detail addresses.

A relative reference is only meaningful together with the site address that
publishes it. The same relative link published by two different catalog sites
resolves to two different absolute addresses and therefore two different
materials.
"""

from urllib.parse import urljoin, urlsplit, urlunsplit


def site_origin(base_url):
    """Return the scheme/host/port origin of a site base address."""
    parts = urlsplit(base_url)
    if not parts.scheme or not parts.netloc:
        raise ValueError("a site base address must be absolute, got %r" % (base_url,))
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def resolve_link(base_url, relative_link):
    """Resolve ``relative_link`` against ``base_url``.

    An absolute ``relative_link`` is returned unchanged (apart from stripping
    surrounding whitespace). The result is the coalescing key used by the
    coordinator: identical raw relative links under different bases produce
    different keys.
    """
    if relative_link is None:
        raise ValueError("a link is required")
    link = str(relative_link).strip()
    if not link:
        raise ValueError("a link must not be empty")
    if not base_url:
        return link
    base = str(base_url).strip()
    resolved = urljoin(base, link)
    return resolved


def address_key(base_url=None, link=None, url=None):
    """Return the canonical request key from either an absolute url or a
    base-plus-relative-link pair."""
    if url is not None:
        return str(url).strip()
    if link is None:
        raise ValueError("either url or link must be provided")
    return resolve_link(base_url, link)
