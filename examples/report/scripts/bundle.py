import sys
# argv: banner.txt report.md bundle.py bundle.txt (inputs sorted, then output)
banner = open(sys.argv[1]).read()
report = open(sys.argv[2]).read()
open(sys.argv[-1], "w").write(banner + "\n" + report)
