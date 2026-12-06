"""
Parsel lets you extract text from XML/HTML documents using XPath
or CSS selectors
"""

__author__ = "Scrapy project"
__email__ = "info@scrapy.org"
__version__ = "1.12.1"
__all__ = [
    "AbsoluteXPathWarning",
    "Batch",
    "BatchExtractor",
    "BatchMatch",
    "BatchReader",
    "BatchReport",
    "BatchRule",
    "BatchSelector",
    "NodeTextCache",
    "Selector",
    "SelectorList",
    "batch_extract_rules",
    "batch_re",
    "batch_re_first",
    "css2xpath",
    "xpathfuncs",
]

from parsel import xpathfuncs
from parsel.batch import (
    Batch,
    BatchExtractor,
    BatchMatch,
    BatchReader,
    BatchReport,
    BatchRule,
    BatchSelector,
    NodeTextCache,
    batch_extract_rules,
    batch_re,
    batch_re_first,
)
from parsel.csstranslator import css2xpath
from parsel.selector import AbsoluteXPathWarning, Selector, SelectorList

xpathfuncs.setup()
