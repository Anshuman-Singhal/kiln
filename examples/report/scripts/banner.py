import os, sys
title = os.environ.get("REPORT_TITLE", "Weekly report")
open(sys.argv[1], "w").write(f"=== {title} ===\n")
