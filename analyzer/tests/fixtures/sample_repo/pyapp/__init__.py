"""Sample application package used as a golden input for the analyzer tests.

This package is *parsed*, never imported or executed. It deliberately contains a class
hierarchy, cross-package imports, an import cycle and a FastAPI router so the analyzer's
resolver, graph builder and endpoint detector all have something real to chew on.
"""

__version__ = "1.4.2"
