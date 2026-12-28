#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
eCan.ai CLI Entry Point

Run with:
    python ecan_cli.py [COMMAND] [OPTIONS]

Or after installation as a package:
    ecan [COMMAND] [OPTIONS]
"""

import sys
import os

# Force UTF-8 encoding for all file operations
os.environ.setdefault('PYTHONUTF8', '1')

# Add project root to path
project_root = os.path.dirname(os.path.abspath(__file__))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

# Same .env as main.py: it picks the app (ECAN_APP_ID=cn / intl), hence the cloud
from dotenv import load_dotenv
load_dotenv(os.path.join(project_root, '.env'))

# Set ECAN_MODE before importing anything else
os.environ.setdefault('ECAN_MODE', 'web')

from cli.main import main

if __name__ == "__main__":
    main()
