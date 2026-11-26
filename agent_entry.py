"""Launch the optional stdio tool adapter without opening a second backend."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_tools.mcp_server import main

if __name__ == '__main__':
    main()
