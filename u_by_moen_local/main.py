"""Entry point of the Home Assistant app. Starts the converter service."""
import asyncio
import json
import os
from pathlib import Path

import service

if __name__ == '__main__':
    options_file = Path(os.environ.get('SHOWER_OPTIONS', '/data/options.json'))
    options = json.loads(options_file.read_text())
    asyncio.run(service.serve(options, options_file.with_name('registration.json'),
                              config=os.environ.get('SHOWER_CONFIG', '/config')))
