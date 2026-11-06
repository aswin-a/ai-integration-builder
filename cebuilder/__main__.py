import sys

from .cli import main

if sys.version_info < (3, 10):
    sys.exit("Python 3.10+ required")
sys.exit(main())
