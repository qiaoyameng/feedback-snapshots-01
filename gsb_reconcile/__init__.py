"""HTML vendor-sheet reconciliation.

The package turns paginated, merged-cell vendor sheets into an event-sourced
regional manifest. It is intentionally independent of html5lib's parser
internals; html5lib is used only to obtain a repaired HTML tree.
"""

__version__ = "1.0.0"
