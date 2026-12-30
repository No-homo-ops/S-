import sys

if "--cleanup-userdata" in sys.argv[1:]:
    from app.cleanup import cleanup_userdata

    raise SystemExit(cleanup_userdata())

from app.main import main

if __name__ == "__main__":
    raise SystemExit(main())
