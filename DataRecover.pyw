"""DataRecover — guided recovery for failing USB and external drives. Entry point."""
import sys

from datarecover.ui_main import main

if __name__ == "__main__":
    sys.exit(main(sys.argv))
