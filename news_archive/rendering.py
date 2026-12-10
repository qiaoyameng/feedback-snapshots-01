from __future__ import annotations

from dataclasses import dataclass
from html import escape
from urllib.parse import urljoin

import html5lib

from .model import NavigationEdge

XHTML_NAMESPACE = "http://www.w3.org/1999/xhtml"

TABLE_CONTEXT = "table"
BODY_CONTEXT = "body"

TABLE_BASE_URL = "https://news-archive.example/archive/table/"
BODY_BASE_URL = "https://news-archive.example/archive/articles/"


@dataclass(frozen=True)
class NavigationContext:
    name: str
    base_url: str

    def resolve(self, href: str) -> str:
        return urljoin(self.base_url, href)


DEFAULT_TABLE_CONTEXT = NavigationContext(TABLE_CONTEXT, TABLE_BASE_URL)
DEFAULT_BODY_CONTEXT = NavigationContext(BODY_CONTEXT, BODY_BASE_URL)

BODY_CONTEXT_OBJECT = DEFAULT_BODY_CONTEXT
TABLE_CONTEXT_OBJECT = DEFAULT_TABLE_CONTEXT


def navigation_fragment_html(
    edges: tuple[NavigationEdge, ...] | list[NavigationEdge],
    *,
    fragment_id: str = "news-navigation-fragment",
) -> str:
    parts = [f'<nav class="news-navigation" data-nav-fragment="{escape(fragment_id, quote=True)}">']
    for edge in edges:
        attributes = [
            ('data-edge-id', escape(edge.edge_id, quote=True)),
            ('data-article', escape(edge.article, quote=True)),
            ('data-version', str(edge.version)),
            ('data-column', escape(edge.column, quote=True)),
        ]
        if edge.context is not None:
            attributes.append(("data-nav-context", escape(edge.context, quote=True)))
        attribute_text = "".join(f' {name}="{value}"' for name, value in attributes)
        href = escape(edge.href, quote=True)
        label = escape(edge.label)
        parts.append(f'<a{attribute_text} href="{href}">{label}</a>')
    parts.append("</nav>")
    return "".join(parts)


def _set_class(element: object, class_name: str) -> None:
    classes = element.attrib.get("class", "").split()
    if class_name not in classes:
        classes.append(class_name)
    element.attrib["class"] = " ".join(classes)


def render_navigation(fragment_html: str, context: NavigationContext) -> str:
    tree = html5lib.parseFragment(fragment_html)
    for element in tree.iter():
        if element.tag != f"{{{XHTML_NAMESPACE}}}a":
            continue

        required_context = element.attrib.get("data-nav-context")
        if required_context is not None and required_context != context.name:
            element.attrib.pop("href", None)
            element.attrib["aria-disabled"] = "true"
            element.attrib["data-nav-state"] = "incomplete-context"
            _set_class(element, "nav-link--incomplete")
            continue

        href = element.attrib.get("href")
        if href is None:
            element.attrib["data-nav-state"] = "incomplete-missing-href"
            _set_class(element, "nav-link--incomplete")
            continue

        element.attrib["href"] = context.resolve(href)
        element.attrib["data-nav-context-rendered"] = context.name
        element.attrib["data-nav-state"] = "complete"
        _set_class(element, "nav-link--complete")

    return html5lib.serialize(tree, tree="etree", quote_attr_values="always")


def render_archive_page(
    publication: object,
    *,
    fragment_html: str | None = None,
    table_context: NavigationContext = DEFAULT_TABLE_CONTEXT,
    body_context: NavigationContext = DEFAULT_BODY_CONTEXT,
) -> str:
    edges = publication.edges
    shared_fragment = fragment_html or navigation_fragment_html(edges)
    table_navigation = render_navigation(shared_fragment, table_context)
    body_navigation = render_navigation(shared_fragment, body_context)

    article = escape(publication.article, quote=True)
    column = escape(publication.column, quote=True)
    title = escape(f"{publication.article} v{publication.version}")
    body_text = escape(publication.body.text).replace("\n", "<br>")
    navigation_revision = publication.navigation_revision
    revision_text = "none" if navigation_revision is None else str(navigation_revision)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>{title} - 新闻档案</title>
</head>
<body data-column="{column}">
  <main>
    <table class="archive-table" aria-label="新闻档案表格导航">
      <caption>新闻档案表格区</caption>
      <tbody>
        <tr>
          <td class="table-navigation-slot">
            {table_navigation}
          </td>
        </tr>
      </tbody>
    </table>
    <article class="archive-article" data-article="{article}" data-version="{publication.version}">
      <header>
        <p class="archive-column">{column}</p>
        <h1>{title}</h1>
        <p class="archive-revision">正文版本 v{publication.version}；导航修订 r{revision_text}</p>
      </header>
      <div class="article-body">
        <p>{body_text}</p>
      </div>
      <section class="body-navigation-slot" aria-label="普通正文区导航">
        {body_navigation}
      </section>
    </article>
  </main>
</body>
</html>
"""
