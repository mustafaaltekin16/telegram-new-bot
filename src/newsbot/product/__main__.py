"""`python -m newsbot.product <komut>`: paket kurulmadan `haber` komutuyla aynı."""

import sys

from .cli import main

sys.exit(main())
